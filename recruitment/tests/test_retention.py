"""Client decision (December 2026): the office keeps an applicant's records for three years
after the application closes. Then the daily clean-up (services/retention.py, manage.py
erase_expired_applicant_data) erases the personal details and files and keeps a short record
without the name: "After that, we erase your personal details and files. Only a short record
without your name is kept." """

import csv
import io
import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from django.apps import apps
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import models
from django.test import Client, override_settings
from django.urls import reverse
from django.utils import timezone

from ..models import (
    ERASED_APPLICANT_LABEL,
    ApplicantEmailCode,
    AuditLog,
    AuditLogArchive,
    ComparativeAssessmentReport,
    ComparativeAssessmentReportItem,
    CompletionRequirement,
    EvidenceVaultItem,
    ExamSchedule,
    FinalSelection,
    Notification,
    NotificationLog,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    RoutingHistory,
    ScreeningRecord,
)
from ..services import (
    ERASED_CASE_MESSAGE,
    ERASED_FILE_NAME,
    ERASED_FILE_TAG,
    archive_audit_logs,
    download_audit_archive,
    end_of_local_day,
    erase_expired_records,
    expired_applications,
    record_application_withdrawal,
    record_final_selection,
    retention_cutoff,
    submit_application,
    transition_case,
)
from .base import BaseRecruitmentTestCase, User

# A day past the three-year keeping period.
LATER = timedelta(days=3 * 366 + 1)


def later():
    return timezone.now() + LATER


@override_settings(RECORD_RETENTION_YEARS=3)
class KeepingPeriodCleanupTests(BaseRecruitmentTestCase):
    FIRST, LAST = "Marisol", "Dumalagan"
    EMAIL, PHONE = "marisol.dumalagan@example.com", "09175550123"

    def _account(self, username="marisol-account", email=EMAIL, first=FIRST, last=LAST):
        return User.objects.create_user(
            username=username,
            password="testpass123",
            email=email,
            first_name=first,
            last_name=last,
            role=RecruitmentUser.Role.APPLICANT,
        )

    def _draft(self, position, account, *, first=FIRST, last=LAST, email=EMAIL, phone=PHONE):
        application = RecruitmentApplication.objects.create(
            applicant=account,
            position=position,
            applicant_first_name=first,
            applicant_last_name=last,
            applicant_email=email,
            applicant_phone=phone,
            checklist_privacy_consent=True,
            checklist_documents_complete=True,
            checklist_information_certified=True,
            qualification_summary=f"{first} {last}: ten years as a records clerk.",
            cover_letter=f"I am {first} {last}, applying for this post.",
            performance_rating_applicability=(
                RecruitmentApplication.PerformanceRatingApplicability.APPLICABLE
            ),
        )
        self.upload_required_applicant_documents(
            application, account, content_prefix=f"{account.username}-papers"
        )
        return application

    def _submitted(self, position, account, **details):
        application = self._draft(position, account, **details)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, account)
        application.refresh_from_db()
        return application

    def _withdrawn(self, position=None, account=None, **details):
        account = account or self._account()
        application = self._submitted(position or self.level1_position, account, **details)
        first = details.get("first", self.FIRST)
        last = details.get("last", self.LAST)
        email = details.get("email", self.EMAIL)
        record_application_withdrawal(
            application,
            self.secretariat,
            f"{first} {last} wrote from {email} to withdraw.",
        )
        application.refresh_from_db()
        return application

    def _traces(self, *needles):
        """Every stored text field (outside the encrypted archives) that still holds one of
        these values, as "Model.field"."""
        found = set()
        lowered = [needle.lower() for needle in needles]
        for model in apps.get_app_config("recruitment").get_models():
            fields = [
                field.attname
                for field in model._meta.concrete_fields
                if isinstance(field, (models.CharField, models.TextField, models.JSONField))
            ]
            if not fields:
                continue
            for row in model.objects.values(*fields):
                for name, value in row.items():
                    text = json.dumps(value) if isinstance(value, (dict, list)) else str(value or "")
                    if any(needle in text.lower() for needle in lowered):
                        found.add(f"{model.__name__}.{name}")
        return found

    def _staff_client(self, user):
        client = Client()
        self.force_login_with_mfa(client, user)
        return client

    # Which applications are due

    def test_only_records_past_the_keeping_period_are_due(self):
        withdrawn = self._withdrawn()
        draft = self._draft(self.cos_position, self._account("draft-account", "d@example.com"))
        still_open = self._submitted(
            self.level2_position, self._account("open-account", "o@example.com")
        )

        almost = withdrawn.closed_at + timedelta(days=3 * 365 - 2)
        self.assertEqual(list(expired_applications(almost)), [])
        due = set(expired_applications(later()))
        self.assertEqual(due, {withdrawn, draft})
        self.assertNotIn(still_open, due)

        # A result still waiting for the memo is left alone: the applicant was not told yet.
        RecruitmentApplication.objects.filter(pk=withdrawn.pk).update(
            result_held_at=timezone.now()
        )
        self.assertNotIn(withdrawn, set(expired_applications(later())))

    def test_the_keeping_period_follows_the_setting(self):
        withdrawn = self._withdrawn()
        one_year_on = withdrawn.closed_at + timedelta(days=367)
        self.assertEqual(list(expired_applications(one_year_on)), [])
        with override_settings(RECORD_RETENTION_YEARS=1):
            self.assertEqual(list(expired_applications(one_year_on)), [withdrawn])

    # The preview

    def test_the_preview_lists_case_numbers_and_changes_nothing(self):
        withdrawn = self._withdrawn()
        out = StringIO()
        as_of = timezone.localdate(later()).isoformat()
        call_command("erase_expired_applicant_data", "--dry-run", "--as-of", as_of, stdout=out)
        output = out.getvalue()

        self.assertIn(f"would erase {withdrawn.reference_label}", output)
        # The cut-off is shown in Manila time: the end of that day, three years earlier.
        cutoff = retention_cutoff(end_of_local_day(timezone.localdate(later())))
        self.assertIn(f"closed on or before {cutoff:%Y-%m-%d} 23:59 are due", output)
        self.assertIn("1 application(s) would be erased", output)
        self.assertNotIn(self.LAST, output)
        self.assertNotIn(self.EMAIL, output)
        withdrawn.refresh_from_db()
        self.assertEqual(withdrawn.applicant_last_name, self.LAST)
        self.assertIsNone(withdrawn.personal_data_erased_at)
        self.assertFalse(
            AuditLog.objects.filter(
                action__in=[
                    AuditLog.Action.APPLICANT_DETAILS_ERASED,
                    AuditLog.Action.OLD_RECORDS_CLEANED,
                ]
            ).exists()
        )

    def test_a_future_date_only_works_in_the_preview(self):
        with self.assertRaisesMessage(CommandError, "--as-of only works with --dry-run"):
            call_command("erase_expired_applicant_data", "--as-of", "2030-01-01", stdout=StringIO())
        with self.assertRaisesMessage(CommandError, "YYYY-MM-DD"):
            call_command(
                "erase_expired_applicant_data", "--dry-run", "--as-of", "next year", stdout=StringIO()
            )

    def test_the_daily_command_erases_nothing_today(self):
        withdrawn = self._withdrawn()
        out = StringIO()
        call_command("erase_expired_applicant_data", stdout=out)
        self.assertIn("Erased 0 application(s)", out.getvalue())
        withdrawn.refresh_from_db()
        self.assertEqual(withdrawn.applicant_email, self.EMAIL)

    # Erasing one applicant

    def test_erasing_keeps_only_a_short_record_without_the_name(self):
        withdrawn = self._withdrawn()
        case = withdrawn.case
        reference, closed_at = withdrawn.reference_number, withdrawn.closed_at
        old_token = withdrawn.public_token
        stored_files = EvidenceVaultItem.objects.filter(application=withdrawn).count()
        self.assertGreater(stored_files, 0)
        self.assertTrue(NotificationLog.objects.filter(application=withdrawn).exists())
        invitation = ExamSchedule.objects.create(
            application=withdrawn,
            recruitment_case=case,
            recruitment_entry=self.level1_position,
            review_stage=RecruitmentCase.Stage.SECRETARIAT_REVIEW,
            scheduled_by=self.secretariat,
            branch=withdrawn.branch,
            level=withdrawn.level,
            scheduled_for=timezone.now(),
            venue="Training Room A",
            instructions=f"Bring an ID, {self.FIRST} {self.LAST}.",
        )
        # The "My applications" code row for the email, used a month before the clean-up runs
        # (so only the erasure removes it, not its age).
        run_at = later()
        code_row = ApplicantEmailCode.objects.create(email=self.EMAIL)
        ApplicantEmailCode.objects.filter(pk=code_row.pk).update(
            updated_at=run_at - timedelta(days=30)
        )
        needles = (
            f"{self.FIRST} {self.LAST}",
            f"{self.LAST}, {self.FIRST}",
            self.EMAIL,
            self.PHONE,
        )
        self.assertTrue(self._traces(*needles))

        result = erase_expired_records(run_at)

        self.assertEqual(result.counts["applications"], 1)
        self.assertEqual(self._traces(*needles), set())
        withdrawn.refresh_from_db()
        # The short record: case number, vacancy, outcome and dates stay.
        self.assertEqual(withdrawn.reference_number, reference)
        self.assertEqual(withdrawn.status, RecruitmentApplication.Status.WITHDRAWN)
        self.assertEqual(withdrawn.closed_at, closed_at)
        self.assertEqual(withdrawn.position, self.level1_position)
        self.assertEqual(
            RecruitmentApplication.objects.filter(
                position=self.level1_position, closed_at__year=closed_at.year
            ).count(),
            1,
        )
        case.refresh_from_db()
        self.assertEqual(case.case_status, RecruitmentCase.CaseStatus.WITHDRAWN)
        # The details are gone.
        self.assertIsNotNone(withdrawn.personal_data_erased_at)
        for field in (
            "applicant_first_name",
            "applicant_last_name",
            "applicant_email",
            "applicant_phone",
            "cover_letter",
            "qualification_summary",
        ):
            self.assertEqual(getattr(withdrawn, field), "", field)
        self.assertEqual(withdrawn.applicant_display_name, ERASED_APPLICANT_LABEL)
        self.assertIsNone(withdrawn.tracking_code)
        self.assertNotEqual(withdrawn.public_token, old_token)
        # Every stored file is removed; its record stays.
        files = EvidenceVaultItem.objects.filter(application=withdrawn)
        self.assertEqual(files.count(), stored_files)
        for item in files:
            self.assertTrue(item.is_content_removed)
            self.assertTrue(item.is_archived)
            self.assertEqual(item.original_filename, ERASED_FILE_NAME)
            self.assertEqual(item.archive_tag, ERASED_FILE_TAG)
        self.assertFalse(withdrawn.document_parts.exists())
        self.assertFalse(ApplicantEmailCode.objects.filter(pk=code_row.pk).exists())
        invitation.refresh_from_db()
        self.assertEqual((invitation.venue, invitation.instructions), ("Training Room A", ""))
        # Notes typed about the person are emptied; the history stays.
        withdrawal_route = RoutingHistory.objects.get(
            application=withdrawn, route_type=RoutingHistory.RouteType.CLOSE
        )
        self.assertEqual(withdrawal_route.notes, "")
        self.assertEqual(
            withdrawal_route.description, "Closed as withdrawn at the applicant's request."
        )
        withdrawal_entry = AuditLog.objects.get(
            application=withdrawn, action=AuditLog.Action.APPLICATION_WITHDRAWN
        )
        self.assertEqual(withdrawal_entry.metadata["reason"], "")
        self.assertEqual(withdrawal_entry.case_reference, reference)
        self.assertEqual(withdrawal_entry.actor, self.secretariat)
        # Emails no longer say who received them or what they said.
        for log in NotificationLog.objects.filter(application=withdrawn):
            self.assertEqual(log.body, "")
            self.assertEqual(log.recipient_email, "")
        # The sign-in details of an account with nothing else kept are cleared.
        account = withdrawn.applicant
        account.refresh_from_db()
        self.assertEqual((account.first_name, account.last_name, account.email), ("", "", ""))
        self.assertFalse(account.is_active)
        self.assertFalse(account.has_usable_password())
        # Logged: one entry on the case, one with the counts.
        erased_entry = AuditLog.objects.get(
            application=withdrawn, action=AuditLog.Action.APPLICANT_DETAILS_ERASED
        )
        self.assertIn("3-year keeping period", erased_entry.description)
        summary = AuditLog.objects.get(action=AuditLog.Action.OLD_RECORDS_CLEANED)
        self.assertIsNone(summary.application)
        self.assertEqual(summary.metadata["applications"], 1)
        self.assertEqual(summary.metadata["files_removed"], stored_files)
        self.assertEqual(summary.metadata["sign_ins_cleared"], 1)

    def test_running_again_erases_nothing_more(self):
        self._withdrawn()
        erase_expired_records(later())
        result = erase_expired_records(later())
        self.assertEqual(result.counts["applications"], 0)
        self.assertEqual(AuditLog.objects.filter(action=AuditLog.Action.OLD_RECORDS_CLEANED).count(), 1)

    def test_a_run_that_fails_erases_nothing_and_the_next_run_tries_again(self):
        withdrawn = self._withdrawn()
        with mock.patch(
            "recruitment.services.retention.scrub_audit_archives",
            side_effect=RuntimeError("an archive could not be read"),
        ):
            with self.assertRaises(RuntimeError):
                erase_expired_records(later())
        withdrawn.refresh_from_db()
        self.assertIsNone(withdrawn.personal_data_erased_at)
        self.assertEqual(withdrawn.applicant_email, self.EMAIL)
        self.assertFalse(
            any(item.is_content_removed for item in EvidenceVaultItem.objects.filter(application=withdrawn))
        )
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.APPLICANT_DETAILS_ERASED).exists()
        )

        erase_expired_records(later())
        withdrawn.refresh_from_db()
        self.assertIsNotNone(withdrawn.personal_data_erased_at)

    def test_an_account_with_a_newer_application_keeps_its_details(self):
        account = self._account()
        old = self._withdrawn(account=account)
        newer = self._submitted(self.cos_position, account)
        run_at = old.closed_at + LATER
        code_row = ApplicantEmailCode.objects.create(email=self.EMAIL)
        ApplicantEmailCode.objects.filter(pk=code_row.pk).update(
            updated_at=run_at - timedelta(days=30)
        )

        erase_expired_records(run_at)

        old.refresh_from_db()
        newer.refresh_from_db()
        account.refresh_from_db()
        self.assertIsNotNone(old.personal_data_erased_at)
        self.assertEqual(old.applicant_display_name, ERASED_APPLICANT_LABEL)
        self.assertIsNone(newer.personal_data_erased_at)
        self.assertEqual(newer.applicant_email, self.EMAIL)
        self.assertEqual(account.email, self.EMAIL)
        self.assertEqual(account.last_name, self.LAST)
        # The email still has an application, so its "My applications" code row stays.
        self.assertTrue(ApplicantEmailCode.objects.filter(pk=code_row.pk).exists())

    def test_a_draft_never_sent_is_erased_after_the_period_too(self):
        draft = self._draft(self.cos_position, self._account())
        erase_expired_records(later())
        draft.refresh_from_db()
        self.assertIsNotNone(draft.personal_data_erased_at)
        self.assertEqual(draft.applicant_email, "")
        self.assertEqual(draft.status, RecruitmentApplication.Status.DRAFT)
        self.assertTrue(all(item.is_content_removed for item in draft.evidence_items.all()))
        entry = AuditLog.objects.get(
            application=draft, action=AuditLog.Action.APPLICANT_DETAILS_ERASED
        )
        self.assertIn("never sent", entry.description)

    def test_old_my_applications_codes_are_deleted(self):
        old = ApplicantEmailCode.objects.create(email="someone@example.com")
        recent = ApplicantEmailCode.objects.create(email="recent@example.com")
        ApplicantEmailCode.objects.filter(pk=old.pk).update(
            updated_at=timezone.now() - timedelta(days=4 * 366)
        )
        erase_expired_records()
        self.assertFalse(ApplicantEmailCode.objects.filter(pk=old.pk).exists())
        self.assertTrue(ApplicantEmailCode.objects.filter(pk=recent.pk).exists())

    def test_a_similar_name_elsewhere_is_left_alone(self):
        self._withdrawn(first="Ana", last="Cruz", email="ana.cruz@example.com")
        other = self._submitted(
            self.level1_position,
            self._account("cruzado", "ana.cruzado@example.com", "Ana", "Cruzado"),
            first="Ana",
            last="Cruzado",
            email="ana.cruzado@example.com",
            phone="09175550999",
        )
        RoutingHistory.objects.filter(application=other).update(
            notes="Compared with Ana Cruz; Ana Cruzado kept."
        )

        erase_expired_records(later())

        other.refresh_from_db()
        self.assertEqual(other.applicant_display_name, "Ana Cruzado")
        notes = set(RoutingHistory.objects.filter(application=other).values_list("notes", flat=True))
        self.assertIn("Compared with [erased]; Ana Cruzado kept.", notes)

    # After erasing

    def test_an_erased_case_never_moves_again(self):
        withdrawn = self._withdrawn()
        erase_expired_records(later())
        withdrawn.refresh_from_db()
        with self.assertRaisesMessage(ValueError, ERASED_CASE_MESSAGE):
            transition_case(
                withdrawn,
                self.hrm_chief,
                to_status=RecruitmentApplication.Status.SECRETARIAT_REVIEW,
                to_role=RecruitmentUser.Role.SECRETARIAT,
                route_type=RoutingHistory.RouteType.REOPEN,
                description="Tried to reopen an erased application.",
            )

    def test_the_case_page_says_so_and_removed_files_cannot_be_downloaded(self):
        withdrawn = self._withdrawn()
        item = EvidenceVaultItem.objects.filter(application=withdrawn).first()
        erase_expired_records(later())
        client = self._staff_client(self.secretariat)

        page = client.get(reverse("application-detail", kwargs={"pk": withdrawn.pk}))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "This applicant's details were erased")
        self.assertContains(page, ERASED_APPLICANT_LABEL)
        self.assertNotContains(page, self.LAST)
        self.assertNotContains(page, self.EMAIL)

        download = client.get(
            reverse("evidence-download", kwargs={"pk": withdrawn.pk, "evidence_pk": item.pk})
        )
        self.assertEqual(download.status_code, 403)

        package = client.get(reverse("application-export", kwargs={"pk": withdrawn.pk}))
        self.assertEqual(package.status_code, 200)
        self.assertEqual(package["Content-Type"], "application/zip")

    def test_the_audit_archives_lose_the_name_too(self):
        withdrawn = self._withdrawn()
        AuditLog.objects.filter(application=withdrawn).update(
            created_at=timezone.now() - timedelta(days=400)
        )
        archive = archive_audit_logs(self.sysadmin, timezone.localdate() - timedelta(days=200))
        before = download_audit_archive(archive, self.sysadmin).decode("utf-8")
        self.assertIn(self.EMAIL, before)
        old_digest = archive.sha256_digest

        result = erase_expired_records(later())

        archive.refresh_from_db()
        after = download_audit_archive(archive, self.sysadmin).decode("utf-8")
        self.assertNotIn(self.EMAIL, after)
        self.assertNotIn(f"{self.FIRST} {self.LAST}", after)
        self.assertNotEqual(archive.sha256_digest, old_digest)
        rows = list(csv.DictReader(io.StringIO(after)))
        self.assertEqual(len(rows), archive.entry_count)
        withdrawal = next(row for row in rows if row["action"] == AuditLog.Action.APPLICATION_WITHDRAWN)
        self.assertEqual(json.loads(withdrawal["metadata_json"])["reason"], "")
        self.assertEqual(withdrawal["case_reference"], withdrawn.reference_number)
        self.assertEqual(result.archives[0]["archive_id"], archive.pk)
        self.assertEqual(result.archives[0]["previous_sha256_digest"], old_digest)
        summary = AuditLog.objects.get(action=AuditLog.Action.OLD_RECORDS_CLEANED)
        self.assertEqual(summary.metadata["audit_archives_updated"][0]["sha256_digest"], archive.sha256_digest)
        self.assertTrue(AuditLogArchive.objects.filter(pk=archive.pk).exists())


@override_settings(RECORD_RETENTION_YEARS=3)
class SharedVacancyRecordsTests(BaseRecruitmentTestCase):
    """The CAR, the final choice and batch emails list several applicants: each keeps everyone
    still kept, and the erased applicant reads "Erased applicant"."""

    def _decided_vacancy(self):
        applications, report = self.prepare_ranked_level1_car(3)
        with self.captureOnCommitCallbacks(execute=True):
            record_final_selection(
                application=applications[0],
                actor=self.appointing,
                cleaned_data={
                    "selected_item": report.items.get(recruitment_case=applications[0].case),
                    "decision_notes": "Selected the board's recommended applicant.",
                },
            )
        self.send_results_for(self.level1_position)
        for application in applications:
            application.refresh_from_db()
        return applications, report

    def _close_through_completion(self, application):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        today = timezone.localdate().isoformat()
        payload = {
            "completion_reference": "APPT-2026-001",
            "completion_date": today,
            "announcement_reference": "ANN-2026-001",
            "announcement_date": today,
            "deadline": (timezone.localdate() + timedelta(days=7)).isoformat(),
            "remarks": "Ready to close.",
            "completion_requirements-TOTAL_FORMS": "1",
            "completion_requirements-INITIAL_FORMS": "0",
            "completion_requirements-MIN_NUM_FORMS": "0",
            "completion_requirements-MAX_NUM_FORMS": "1000",
            "completion_requirements-0-item_label": "Signed appointment paper",
            "completion_requirements-0-status": CompletionRequirement.RequirementStatus.COMPLETED,
            "completion_requirements-0-completed_on": "",
            "completion_requirements-0-notes": "Filed with Test Applicant's papers.",
        }
        client.post(reverse("completion-tracking", kwargs={"pk": application.pk}), payload)
        client.post(
            reverse("case-close", kwargs={"pk": application.pk}),
            {"closure_notes": "Completion finished."},
        )
        application.refresh_from_db()
        self.assertIsNotNone(application.closed_at, "the chosen applicant's application did not close")

    def _snapshot_names(self, report):
        report.refresh_from_db()
        sheet = report.consolidated_snapshot["sheet"]
        rows = sheet["candidates"] + sheet.get("others", [])
        return {row["case_id"]: row["name"] for row in rows}

    def test_erasing_the_others_keeps_the_chosen_applicant_on_the_car(self):
        applications, report = self._decided_vacancy()
        winner, erased = applications[0], applications[1:]
        for application in erased:
            self.assertEqual(application.status, RecruitmentApplication.Status.REJECTED)
            self.assertIsNotNone(application.closed_at)
        car_file = report.evidence_item
        self.assertFalse(car_file.is_content_removed)
        report.refresh_from_db()
        winner_row = next(
            row
            for row in report.consolidated_snapshot["ranked_candidates"]
            if row["application_reference"] == winner.reference_number
        )
        item_fields = ("recommendation", "decision_support_summary", "ranking_notes", "assessment_score")
        winner_items = ComparativeAssessmentReportItem.objects.filter(
            recruitment_case__application=winner
        ).order_by("pk")
        winner_items_before = list(winner_items.values_list(*item_fields))
        winner_screening = ScreeningRecord.objects.filter(application=winner).order_by("pk")
        winner_screening_before = list(winner_screening.values_list("screening_notes", flat=True))
        self.assertTrue(winner_items_before)
        self.assertTrue(any(winner_screening_before))

        erase_expired_records(later())

        names = self._snapshot_names(report)
        self.assertEqual(names[winner.case.pk], "Applicant, Test")
        for application in erased:
            self.assertEqual(names[application.case.pk], ERASED_APPLICANT_LABEL)
        ranked = {
            row["application_reference"]: row
            for row in report.consolidated_snapshot["ranked_candidates"]
        }
        self.assertEqual(ranked[winner.reference_number]["applicant_name"], "Test Applicant")
        # The chosen applicant's row is exactly as it was.
        self.assertEqual(ranked[winner.reference_number], winner_row)
        for application in erased:
            row = ranked[application.reference_number]
            self.assertEqual(row["applicant_name"], ERASED_APPLICANT_LABEL)
            self.assertEqual(row["ranking_notes"], "")
            # The numbers stay for the record.
            self.assertTrue(row["assessment_score"])
        for item in ComparativeAssessmentReportItem.objects.filter(
            recruitment_case__application__in=erased
        ):
            self.assertEqual((item.ranking_notes, item.decision_support_summary), ("", ""))
            self.assertIsNotNone(item.assessment_score)
        # The chosen applicant's own records are untouched.
        self.assertEqual(list(winner_items.values_list(*item_fields)), winner_items_before)
        self.assertEqual(
            list(winner_screening.values_list("screening_notes", flat=True)),
            winner_screening_before,
        )
        self.assertEqual(
            set(
                ScreeningRecord.objects.filter(application__in=erased).values_list(
                    "screening_notes", flat=True
                )
            ),
            {""},
        )
        # The stored CAR file listed everyone, so it goes; the CAR still prints from its figures.
        car_file.refresh_from_db()
        self.assertTrue(car_file.is_content_removed)
        # Nothing anywhere still names the erased applicants; the chosen one is untouched.
        for application, index in zip(erased, (2, 3)):
            traces = KeepingPeriodCleanupTests._traces(
                self,
                f"Candidate{index} Ranked",
                f"Ranked, Candidate{index}",
                f"ranked.car.{index}@example.com",
                f"09179990{index:03d}",
            )
            self.assertEqual(traces, set(), application.reference_number)
        winner.refresh_from_db()
        self.assertEqual(winner.applicant_display_name, "Test Applicant")
        selection = FinalSelection.objects.get(recruitment_entry=self.level1_position)
        self.assertEqual(selection.decision_notes, "Selected the board's recommended applicant.")
        self.assertIn("Test Applicant", json.dumps(selection.car_snapshot))

        # The CAR still prints from its saved figures, without the erased names.
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        printout = client.get(
            reverse("comparative-assessment-filing-copy", args=[self.level1_position.pk])
        )
        self.assertEqual(printout.status_code, 200)
        self.assertContains(printout, "Applicant, Test")
        self.assertContains(printout, ERASED_APPLICANT_LABEL)
        self.assertNotContains(printout, "Candidate2")

    def test_when_the_last_applicant_is_erased_the_vacancy_notes_go_too(self):
        applications, report = self._decided_vacancy()
        winner = applications[0]
        self._close_through_completion(winner)

        erase_expired_records(winner.closed_at + LATER)

        self.assertFalse(
            RecruitmentApplication.objects.filter(
                position=self.level1_position, personal_data_erased_at__isnull=True
            ).exists()
        )
        report = ComparativeAssessmentReport.objects.get(pk=report.pk)
        self.assertEqual(report.summary_notes, "")
        selection = FinalSelection.objects.get(recruitment_entry=self.level1_position)
        self.assertEqual(selection.decision_notes, "")
        self.assertEqual(set(self._snapshot_names(report).values()), {ERASED_APPLICANT_LABEL})
        # The panel's notices about the vacancy no longer name the chosen applicant.
        decided = Notification.objects.filter(
            application__isnull=True, kind=Notification.Kind.VACANCY_DECIDED
        )
        self.assertTrue(decided.exists())
        self.assertEqual(set(decided.values_list("body", flat=True)), {"[erased] was selected."})
        self.assertEqual(
            KeepingPeriodCleanupTests._traces(self, "Test Applicant", "Applicant, Test"), set()
        )

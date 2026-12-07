"""The Appointing Authority may select anyone who applied (HRMU, 7 December 2026).

The rule, word for word: "the Director can choose anyone who applied for the vacancy with no
exception, but yes with a written reason". So the decision is made on the vacancy's own page,
on the Comparative Assessment Report with everyone who applied; an applicant who is not ranked
may be selected; the "top five" rule and the deep-selection tick are gone; and a written reason
is needed whenever the pick is not the board's recommendation, always for an applicant who is
not ranked. Plantilla only.
"""

import io
import json
import zipfile
from datetime import timedelta

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.template.loader import render_to_string
from django.test import Client, RequestFactory
from django.urls import reverse
from django.utils import timezone

from ..forms import FinalSelectionForm
from ..models import (
    AuditLog,
    CompletionRecord,
    FinalDecision,
    FinalSelection,
    NotificationLog,
    PositionPosting,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    RoutingHistory,
    ScreeningRecord,
)
from ..services import (
    SELECTION_REASON_DEVIATION_MESSAGE,
    SELECTION_REASON_NOT_RANKED_MESSAGE,
    final_selection_needs_reason,
    get_final_selection_for_entry,
    held_results_for_entry,
    record_application_withdrawal,
    record_final_selection,
    reopen_recruitment_case,
    rescind_final_selection,
    submit_application,
    unranked_applicants_open_to_selection,
    user_can_record_final_selection,
)
from ..services.routing import case_state_snapshot
from ..templatetags.recruitment_ui import audit_detail_summary
from .base import BaseRecruitmentTestCase, User
from .test_crawl import says_case

REASON = "Longest service in the unit among everyone who applied."
NOTES = "Decided after reading the whole Comparative Assessment Report."
NOT_AN_APPLICANT = "This applicant is no longer an applicant of this vacancy and cannot be selected."


class AnyApplicantScenario(BaseRecruitmentTestCase):
    """One Plantilla vacancy with a finalized CAR: the ranked candidates (the first is rank 1
    and the board's recommendation) and applicants who are not ranked."""

    def _applicant(self, position, first, last, submit=True):
        username = f"any-applicant-{first.lower()}"
        applicant = User.objects.create_user(
            username=username,
            password="testpass123",
            email=f"{username}@example.com",
            role=RecruitmentUser.Role.APPLICANT,
        )
        application = RecruitmentApplication.objects.create(
            applicant=applicant,
            position=position,
            applicant_first_name=first,
            applicant_last_name=last,
            applicant_email=f"{username}@example.com",
            applicant_phone="09170000000",
            checklist_privacy_consent=True,
            checklist_documents_complete=True,
            checklist_information_certified=True,
            qualification_summary="Dummy applicant for the selection tests.",
            cover_letter="Applying.",
            performance_rating_applicability=(
                RecruitmentApplication.PerformanceRatingApplicability.APPLICABLE
            ),
        )
        self.upload_required_applicant_documents(
            application, applicant, content_prefix=username
        )
        if submit:
            self.verify_application_for_submission(application)
            with self.captureOnCommitCallbacks(execute=True):
                submit_application(application, applicant)
            application.refresh_from_db()
        return application

    def build_vacancy(self, position=None, ranked=2, with_withdrawn=False, spare_unranked=0):
        """Returns the finalized CAR. Sets ``self.ranked`` (rank order), ``self.unranked`` (did
        not meet the qualification standards), ``self.spares`` (more of the same) and, when
        asked, ``self.withdrawn``."""
        position = position or self.level1_position
        self.position = position
        office = (
            self.secretariat
            if position.level == PositionPosting.Level.LEVEL_1
            else self.hrm_chief
        )
        self.ranked = [
            self._applicant(position, f"Ranked{number}", "Candidate")
            for number in range(1, ranked + 1)
        ]
        self.unranked = self._applicant(position, "Nora", "Notranked")
        self.spares = [
            self._applicant(position, f"Spare{number}", "Notranked")
            for number in range(1, spare_unranked + 1)
        ]
        self.withdrawn = None
        if with_withdrawn:
            self.withdrawn = self._applicant(position, "Wilma", "Withdrew")
            with self.captureOnCommitCallbacks(execute=True):
                record_application_withdrawal(
                    self.withdrawn, office, "Applicant emailed to withdraw."
                )

        # The office screens the whole pool before anyone sits the exam.
        for index, application in enumerate(self.ranked, start=1):
            score = f"{96 - index}.00"
            self.finalize_screening_for_current_stage(
                application,
                office,
                education_score=score,
                training_score=score,
                experience_score=score,
            )
        for application in [self.unranked, *self.spares]:
            with self.captureOnCommitCallbacks(execute=True):
                self.finalize_screening_for_current_stage(
                    application,
                    office,
                    qualification_outcome=ScreeningRecord.QualificationOutcome.NOT_QUALIFIED,
                )
        self.finalize_applicant_pool_for_test(position)
        for index, application in enumerate(self.ranked, start=1):
            score = f"{96 - index}.00"
            application.refresh_from_db()
            self.finalize_exam_for_current_stage(
                application,
                office,
                exam_score=score,
                technical_score=score,
                general_score=score,
            )
        for index, application in enumerate(self.ranked, start=1):
            application.refresh_from_db()
            self.finalize_interview_for_current_stage(
                application, self.hrmpsb, rating_score=f"{96 - index}.00"
            )
        for index, application in enumerate(self.ranked, start=1):
            self.finalize_deliberation_for_current_stage(
                application, self.hrmpsb, ranking_position=index
            )
        report = self.finalize_car_for_current_stage(self.ranked[0], self.hrmpsb)
        self.refresh_everyone()
        return report

    def everyone(self):
        return [
            application
            for application in [*self.ranked, self.unranked, *self.spares, self.withdrawn]
            if application is not None
        ]

    def refresh_everyone(self):
        for application in self.everyone():
            application.refresh_from_db()
            application.case.refresh_from_db()

    def select_unranked(self, report, reason=REASON):
        form = FinalSelectionForm(
            {
                "selected_case": self.unranked.case.pk,
                "selection_reason": reason,
                "decision_notes": NOTES,
            },
            report=report,
        )
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            selection = record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data=form.cleaned_data,
            )
        self.refresh_everyone()
        return selection

    def staff_client(self, user):
        client = Client()
        self.force_login_with_mfa(client, user)
        return client

    def decision_url(self):
        return reverse("vacancy-batch-decision", kwargs={"pk": self.position.pk})

    def assertAtAppointingAuthorityStep(self, application):
        self.assertEqual(
            application.status, RecruitmentApplication.Status.APPOINTING_AUTHORITY_REVIEW
        )
        self.assertEqual(
            application.current_handler_role, RecruitmentUser.Role.APPOINTING_AUTHORITY
        )
        self.assertEqual(
            application.case.current_stage, RecruitmentCase.Stage.APPOINTING_AUTHORITY_REVIEW
        )
        self.assertEqual(application.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)
        self.assertFalse(application.case.is_stage_locked)
        self.assertIsNone(application.closed_at)

    def assertClosedAsNotSelected(self, application):
        self.assertEqual(application.status, RecruitmentApplication.Status.REJECTED)
        self.assertEqual(application.current_handler_role, "")
        self.assertEqual(application.case.current_stage, RecruitmentCase.Stage.CLOSED)
        self.assertEqual(application.case.case_status, RecruitmentCase.CaseStatus.REJECTED)
        self.assertTrue(application.case.is_stage_locked)


class SelectingAnApplicantWhoIsNotRankedTests(AnyApplicantScenario):
    def test_an_applicant_who_is_not_ranked_is_selected_with_a_written_reason(self):
        report = self.build_vacancy(ranked=2)
        unranked = self.unranked
        # The fixture: closed at screening, so never on the CAR.
        self.assertEqual(unranked.status, RecruitmentApplication.Status.REJECTED)
        self.assertEqual(unranked.case.current_stage, RecruitmentCase.Stage.CLOSED)
        self.assertFalse(report.items.filter(recruitment_case=unranked.case).exists())
        self.assertEqual(report.items.count(), 2)
        self.assertEqual(
            [application.pk for application in unranked_applicants_open_to_selection(report)],
            [unranked.pk],
        )
        stood_before = case_state_snapshot(unranked)

        selection = self.select_unranked(report, reason=f"  {REASON}  ")

        # The record: no CAR row, the reason, and where the applicant stood.
        self.assertIsNone(selection.selected_item_id)
        self.assertEqual(selection.selected_application_id, unranked.pk)
        self.assertEqual(selection.selected_case_id, unranked.case.pk)
        self.assertEqual(selection.deep_selection_justification, REASON)
        self.assertFalse(selection.is_deep_selection)
        self.assertEqual(selection.decision_notes, NOTES)
        self.assertTrue(selection.selected_prior_state)
        self.assertEqual(selection.selected_prior_state, stood_before)
        self.assertEqual(
            selection.selected_prior_state["status"], RecruitmentApplication.Status.REJECTED
        )
        self.assertEqual(get_final_selection_for_entry(self.position), selection)

        # The appointee goes to completion with the office of the vacancy's level.
        self.assertEqual(unranked.status, RecruitmentApplication.Status.APPROVED)
        self.assertEqual(unranked.case.current_stage, RecruitmentCase.Stage.COMPLETION)
        self.assertEqual(unranked.current_handler_role, RecruitmentUser.Role.SECRETARIAT)
        self.assertEqual(unranked.case.current_handler_role, RecruitmentUser.Role.SECRETARIAT)
        self.assertEqual(unranked.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)
        self.assertFalse(unranked.case.is_stage_locked)
        self.assertIsNone(unranked.case.closed_at)
        route = unranked.routing_history.order_by("-created_at", "-id").first()
        self.assertEqual(route.route_type, RoutingHistory.RouteType.FORWARD)
        self.assertIn("not ranked on the CAR", route.description)

        # Every ranked candidate is closed as not selected; the CAR itself is unchanged.
        for application in self.ranked:
            self.assertClosedAsNotSelected(application)
        self.assertEqual(report.items.count(), 2)

        # Nobody is told until the results are sent.
        for application in [unranked, *self.ranked]:
            self.assertTrue(application.result_is_held)
        self.assertEqual(
            {application.pk for application in held_results_for_entry(self.position)},
            {unranked.pk, *(application.pk for application in self.ranked)},
        )
        self.assertFalse(
            NotificationLog.objects.filter(
                application__position=self.position,
                notification_type=NotificationLog.NotificationType.SELECTED_APPLICANT,
            ).exists()
        )
        self.assertFalse(
            NotificationLog.objects.filter(
                application__in=self.ranked,
                notification_type=NotificationLog.NotificationType.NON_SELECTED_APPLICANT,
            ).exists()
        )

        # The audit trail says the appointee was not ranked, without the old wording.
        winner_log = AuditLog.objects.get(
            application=unranked,
            action=AuditLog.Action.DECISION_RECORDED,
            metadata__final_selection_id=selection.id,
        )
        self.assertEqual(winner_log.metadata["decision_outcome"], FinalDecision.Outcome.SELECTED)
        self.assertIs(winner_log.metadata["selected_outside_car"], True)
        self.assertIs(winner_log.metadata["selection_reason_recorded"], True)
        self.assertEqual(winner_log.metadata["car_item_id"], "")
        self.assertNotIn("is_deep_selection", winner_log.metadata)
        self.assertIn("not ranked on the CAR", winner_log.description)
        for application in self.ranked:
            closed_log = AuditLog.objects.get(
                application=application,
                action=AuditLog.Action.DECISION_RECORDED,
                metadata__final_selection_id=selection.id,
            )
            self.assertEqual(
                closed_log.metadata["decision_outcome"], FinalDecision.Outcome.NOT_SELECTED
            )
            self.assertIs(closed_log.metadata["selected_outside_car"], True)
            self.assertEqual(
                closed_log.metadata["car_item_id"],
                report.items.get(recruitment_case=application.case).id,
            )
        shown = audit_detail_summary(winner_log)
        self.assertIn("Not ranked on the CAR: Yes", shown)
        self.assertIn("Reason for the selection written: Yes", shown)

        # Once the memo is posted, each hears the right result.
        self.send_results_for(self.position)
        self.assertTrue(
            NotificationLog.objects.filter(
                application=unranked,
                notification_type=NotificationLog.NotificationType.SELECTED_APPLICANT,
            ).exists()
        )
        for application in self.ranked:
            self.assertTrue(
                NotificationLog.objects.filter(
                    application=application,
                    notification_type=NotificationLog.NotificationType.NON_SELECTED_APPLICANT,
                ).exists()
            )

    def test_a_level_2_appointee_who_is_not_ranked_goes_to_the_hrm_chief(self):
        report = self.build_vacancy(position=self.level2_position, ranked=1)
        selection = self.select_unranked(report)

        self.assertIsNone(selection.selected_item_id)
        self.assertEqual(self.unranked.status, RecruitmentApplication.Status.APPROVED)
        self.assertEqual(self.unranked.case.current_stage, RecruitmentCase.Stage.COMPLETION)
        self.assertEqual(self.unranked.current_handler_role, RecruitmentUser.Role.HRM_CHIEF)
        self.assertEqual(self.unranked.case.current_handler_role, RecruitmentUser.Role.HRM_CHIEF)
        self.assertClosedAsNotSelected(self.ranked[0])

    def test_without_a_written_reason_the_form_the_service_and_the_record_all_refuse(self):
        report = self.build_vacancy(ranked=2)
        unranked = self.unranked
        self.assertEqual(
            final_selection_needs_reason(report, unranked.case.pk, ranked=False),
            SELECTION_REASON_NOT_RANKED_MESSAGE,
        )

        for reason in ("", "   "):
            with self.subTest(reason=reason):
                form = FinalSelectionForm(
                    {
                        "selected_case": unranked.case.pk,
                        "selection_reason": reason,
                        "decision_notes": NOTES,
                    },
                    report=report,
                )
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.errors["selection_reason"], [SELECTION_REASON_NOT_RANKED_MESSAGE]
                )
                with self.assertRaisesMessage(ValueError, SELECTION_REASON_NOT_RANKED_MESSAGE):
                    record_final_selection(
                        application=self.ranked[0],
                        actor=self.appointing,
                        cleaned_data={
                            "selected_case": unranked.case,
                            "selection_reason": reason,
                            "decision_notes": NOTES,
                        },
                    )
                record = FinalSelection(
                    comparative_assessment_report=report,
                    recruitment_entry=self.position,
                    selected_item=None,
                    selected_application=unranked,
                    selected_case=unranked.case,
                    decided_by=self.appointing,
                    deep_selection_justification=reason,
                    decision_notes=NOTES,
                )
                with self.assertRaises(ValidationError) as refused:
                    record.full_clean()
                self.assertEqual(
                    refused.exception.message_dict["deep_selection_justification"],
                    [SELECTION_REASON_NOT_RANKED_MESSAGE],
                )

        # The record also refuses an applicant of another vacancy, reason or not.
        outsider = self._applicant(self.level2_position, "Olga", "Othervacancy")
        record = FinalSelection(
            comparative_assessment_report=report,
            recruitment_entry=self.position,
            selected_item=None,
            selected_application=outsider,
            selected_case=outsider.case,
            decided_by=self.appointing,
            deep_selection_justification=REASON,
            decision_notes=NOTES,
        )
        with self.assertRaises(ValidationError) as refused:
            record.full_clean()
        self.assertIn("selected_application", refused.exception.message_dict)

        # Nothing was recorded and nobody moved.
        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())
        self.refresh_everyone()
        self.assertEqual(unranked.status, RecruitmentApplication.Status.REJECTED)
        for application in self.ranked:
            self.assertAtAppointingAuthorityStep(application)

    def test_a_pick_named_by_neither_field_or_by_two_people_is_refused(self):
        report = self.build_vacancy(ranked=2)
        first_item = report.items.get(recruitment_case=self.ranked[0].case)

        form = FinalSelectionForm({"decision_notes": NOTES}, report=report)
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["selected_case"], ["Choose the applicant to appoint."])
        with self.assertRaisesMessage(ValueError, "Choose the applicant to appoint."):
            record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data={"decision_notes": NOTES},
            )

        # The CAR row and the applicant sent together must be the same person.
        not_the_same = "are not the same person. Choose one applicant."
        form = FinalSelectionForm(
            {
                "selected_item": first_item.pk,
                "selected_case": self.ranked[1].case.pk,
                "selection_reason": REASON,
                "decision_notes": NOTES,
            },
            report=report,
        )
        self.assertFalse(form.is_valid())
        self.assertIn(not_the_same, form.errors["selected_case"][0])
        with self.assertRaisesMessage(ValueError, not_the_same):
            record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data={
                    "selected_item": first_item,
                    "selected_case": self.ranked[1].case,
                    "selection_reason": REASON,
                    "decision_notes": NOTES,
                },
            )
        agreeing = FinalSelectionForm(
            {
                "selected_item": first_item.pk,
                "selected_case": self.ranked[0].case.pk,
                "decision_notes": NOTES,
            },
            report=report,
        )
        self.assertTrue(agreeing.is_valid(), agreeing.errors)
        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())


class SelectingARankedApplicantTests(AnyApplicantScenario):
    def test_a_ranked_pick_outside_the_first_five_needs_a_reason_and_no_tick(self):
        report = self.build_vacancy(ranked=6)
        sixth = self.ranked[5]
        sixth_item = report.items.get(recruitment_case=sixth.case)
        self.assertEqual(sixth_item.rank_order, 6)

        # The board's recommendation needs no reason.
        recommended = FinalSelectionForm(
            {"selected_case": self.ranked[0].case.pk, "decision_notes": NOTES}, report=report
        )
        self.assertTrue(recommended.is_valid(), recommended.errors)
        self.assertEqual(
            final_selection_needs_reason(report, self.ranked[0].case.pk, ranked=True), ""
        )

        # Any other ranked candidate without a reason is refused: rank 3 and rank 6 alike.
        for application in (self.ranked[2], sixth):
            with self.subTest(applicant=application.applicant_first_name):
                form = FinalSelectionForm(
                    {"selected_case": application.case.pk, "decision_notes": NOTES},
                    report=report,
                )
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.errors["selection_reason"], [SELECTION_REASON_DEVIATION_MESSAGE]
                )
                self.assertNotIn("is_deep_selection", form.errors)
                with self.assertRaisesMessage(ValueError, SELECTION_REASON_DEVIATION_MESSAGE):
                    record_final_selection(
                        application=self.ranked[0],
                        actor=self.appointing,
                        cleaned_data={"selected_case": application.case, "decision_notes": NOTES},
                    )

        # Rank 6 with a written reason, and nothing to tick.
        form = FinalSelectionForm(
            {
                "selected_case": sixth.case.pk,
                "selection_reason": REASON,
                "decision_notes": NOTES,
            },
            report=report,
        )
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("is_deep_selection", form.cleaned_data)
        with self.captureOnCommitCallbacks(execute=True):
            selection = record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data=form.cleaned_data,
            )
        self.refresh_everyone()

        self.assertEqual(selection.selected_item_id, sixth_item.pk)
        self.assertEqual(selection.selected_application_id, sixth.pk)
        self.assertFalse(selection.is_deep_selection)
        self.assertEqual(selection.deep_selection_justification, REASON)
        self.assertEqual(selection.selected_prior_state, {})
        self.assertEqual(sixth.status, RecruitmentApplication.Status.APPROVED)
        self.assertEqual(sixth.case.current_stage, RecruitmentCase.Stage.COMPLETION)
        for application in self.ranked[:5]:
            self.assertClosedAsNotSelected(application)
        # The applicant who is not ranked was not part of this decision.
        self.assertEqual(self.unranked.status, RecruitmentApplication.Status.REJECTED)
        self.assertFalse(self.unranked.result_is_held)
        decision_log = AuditLog.objects.get(
            application=sixth,
            action=AuditLog.Action.DECISION_RECORDED,
            metadata__final_selection_id=selection.id,
        )
        self.assertIs(decision_log.metadata["selected_outside_car"], False)
        self.assertIs(decision_log.metadata["selection_reason_recorded"], True)
        self.assertEqual(decision_log.metadata["car_item_id"], sixth_item.pk)

    def test_the_boards_recommendation_named_by_its_application_needs_no_reason(self):
        report = self.build_vacancy(ranked=2)
        recommended = self.ranked[0]
        item = report.items.get(recruitment_case=recommended.case)

        form = FinalSelectionForm(
            {"selected_case": recommended.case.pk, "decision_notes": NOTES}, report=report
        )
        self.assertTrue(form.is_valid(), form.errors)
        with self.captureOnCommitCallbacks(execute=True):
            selection = record_final_selection(
                application=recommended,
                actor=self.appointing,
                cleaned_data=form.cleaned_data,
            )
        self.refresh_everyone()

        # Named by the application, stored with its CAR row like any ranked pick.
        self.assertEqual(selection.selected_item_id, item.pk)
        self.assertEqual(selection.deep_selection_justification, "")
        self.assertEqual(selection.selected_prior_state, {})
        self.assertEqual(recommended.status, RecruitmentApplication.Status.APPROVED)
        self.assertClosedAsNotSelected(self.ranked[1])


class WhoCannotBeSelectedTests(AnyApplicantScenario):
    def test_those_who_are_no_longer_applicants_cannot_be_selected(self):
        report = self.build_vacancy(ranked=2, with_withdrawn=True, spare_unranked=4)
        cancelled, erased, never_submitted, approved = self.spares
        RecruitmentApplication.objects.filter(pk=cancelled.pk).update(
            status=RecruitmentApplication.Status.VACANCY_CANCELLED
        )
        RecruitmentCase.objects.filter(pk=cancelled.case.pk).update(
            case_status=RecruitmentCase.CaseStatus.VACANCY_CANCELLED
        )
        RecruitmentApplication.objects.filter(pk=erased.pk).update(
            personal_data_erased_at=timezone.now()
        )
        RecruitmentApplication.objects.filter(pk=never_submitted.pk).update(
            status=RecruitmentApplication.Status.DRAFT
        )
        RecruitmentApplication.objects.filter(pk=approved.pk).update(
            status=RecruitmentApplication.Status.APPROVED
        )
        # A draft as it really is: never submitted, so it has no record to name at all.
        true_draft = self._applicant(self.position, "Dora", "Draft", submit=False)
        self.assertFalse(RecruitmentCase.objects.filter(application=true_draft).exists())
        outsider = self._applicant(self.level2_position, "Olga", "Othervacancy")
        self.refresh_everyone()

        # Only the applicant who is still one is open to selection.
        self.assertEqual(
            [application.pk for application in unranked_applicants_open_to_selection(report)],
            [self.unranked.pk],
        )
        form = FinalSelectionForm(report=report)
        self.assertEqual(
            set(form.fields["selected_case"].queryset.values_list("pk", flat=True)),
            {self.ranked[0].case.pk, self.ranked[1].case.pk, self.unranked.case.pk},
        )
        self.assertEqual(form.unranked_case_ids, {self.unranked.case.pk})

        # The page lists them all, each without a "Select" button and with the reason why.
        page = self.staff_client(self.appointing).get(self.decision_url())
        self.assertEqual(page.status_code, 200)
        html = page.content.decode()
        for label in ("Withdrew", "Vacancy cancelled", "Record erased", "Not submitted", "Already selected"):
            self.assertContains(page, f'<span class="pick__blocked">{label}</span>')
        for application in (self.withdrawn, cancelled, erased, never_submitted, approved, outsider):
            self.assertNotRegex(html, rf'name="selected_case"\s+value="{application.case.pk}"')
        self.assertNotIn("Draft, Dora", html)
        self.assertEqual(page.context["decision_selectable_count"], 3)

        refusals = (
            (self.withdrawn, "This applicant withdrew the application and cannot be selected."),
            (cancelled, NOT_AN_APPLICANT),
            (erased, NOT_AN_APPLICANT),
            (never_submitted, NOT_AN_APPLICANT),
            (approved, NOT_AN_APPLICANT),
            (outsider, "Choose an applicant of this vacancy."),
        )
        for application, message in refusals:
            with self.subTest(applicant=application.applicant_first_name):
                form = FinalSelectionForm(
                    {
                        "selected_case": application.case.pk,
                        "selection_reason": REASON,
                        "decision_notes": NOTES,
                    },
                    report=report,
                )
                self.assertFalse(form.is_valid())
                self.assertEqual(
                    form.errors["selected_case"],
                    ["Choose an applicant of this vacancy who can still be selected."],
                )
                with self.assertRaisesMessage(ValueError, message):
                    record_final_selection(
                        application=self.ranked[0],
                        actor=self.appointing,
                        cleaned_data={
                            "selected_case": application.case,
                            "selection_reason": REASON,
                            "decision_notes": NOTES,
                        },
                    )

        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())
        self.refresh_everyone()
        for application in self.ranked:
            self.assertAtAppointingAuthorityStep(application)
        self.assertEqual(self.withdrawn.status, RecruitmentApplication.Status.WITHDRAWN)

    def test_a_ranked_candidate_who_withdrew_cannot_be_named_by_the_application(self):
        report = self.build_vacancy(ranked=3)
        withdrawn = self.ranked[1]
        with self.captureOnCommitCallbacks(execute=True):
            record_application_withdrawal(
                withdrawn, self.secretariat, "Withdrew after the CAR was finalized."
            )
        self.refresh_everyone()

        form = FinalSelectionForm(
            {
                "selected_case": withdrawn.case.pk,
                "selection_reason": REASON,
                "decision_notes": NOTES,
            },
            report=report,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("selected_case", form.errors)
        with self.assertRaisesMessage(
            ValueError, "This applicant withdrew the application and cannot be selected."
        ):
            record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data={
                    "selected_case": withdrawn.case,
                    "selection_reason": REASON,
                    "decision_notes": NOTES,
                },
            )
        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())


class TakingBackASelectionOfAnUnrankedApplicantTests(AnyApplicantScenario):
    def test_the_former_appointee_returns_to_where_the_application_stood(self):
        report = self.build_vacancy(ranked=2)
        unranked = self.unranked
        stood_before = case_state_snapshot(unranked)
        closed_before = unranked.closed_at
        self.assertTrue(stood_before["is_stage_locked"])
        self.assertTrue(stood_before["closed_at"])

        selection = self.select_unranked(report)
        self.assertNotEqual(case_state_snapshot(unranked), stood_before)
        completion = CompletionRecord.objects.create(
            application=unranked,
            recruitment_case=unranked.case,
            tracked_by=self.secretariat,
            deadline=timezone.localdate() + timedelta(days=5),
        )

        with self.captureOnCommitCallbacks(execute=True):
            rescinded, restored = rescind_final_selection(
                selection, self.appointing, "Recorded against the wrong applicant."
            )
        self.refresh_everyone()

        # Exactly where the saved record says: status, step, lock, locked step, closing date.
        self.assertEqual(case_state_snapshot(unranked), stood_before)
        self.assertEqual(unranked.status, RecruitmentApplication.Status.REJECTED)
        self.assertEqual(unranked.case.current_stage, RecruitmentCase.Stage.CLOSED)
        self.assertTrue(unranked.case.is_stage_locked)
        self.assertEqual(unranked.case.locked_stage, stood_before["locked_stage"])
        self.assertEqual(unranked.case.closed_at.isoformat(), stood_before["closed_at"])
        self.assertEqual(unranked.closed_at, closed_before)
        route = unranked.routing_history.order_by("-created_at", "-id").first()
        self.assertEqual(route.route_type, RoutingHistory.RouteType.REOPEN)
        self.assertEqual(
            route.description,
            "Returned to where it stood before the selection, after the selection was taken back.",
        )
        self.assertEqual(route.to_status, RecruitmentApplication.Status.REJECTED)
        self.assertEqual(route.to_stage, RecruitmentCase.Stage.CLOSED)

        # The ranked candidates are in the running again, at the Appointing Authority step.
        for application in self.ranked:
            self.assertAtAppointingAuthorityStep(application)
        self.assertEqual(
            {application.pk for application in restored},
            {unranked.pk, *(application.pk for application in self.ranked)},
        )

        # The completion record is voided, the original selection kept, nobody was told.
        completion.refresh_from_db()
        self.assertTrue(completion.is_voided)
        rescinded.refresh_from_db()
        self.assertTrue(rescinded.is_rescinded)
        self.assertIsNone(rescinded.selected_item_id)
        self.assertEqual(rescinded.selected_application_id, unranked.pk)
        self.assertEqual(rescinded.deep_selection_justification, REASON)
        self.assertIsNone(get_final_selection_for_entry(self.position))
        taken_back_log = AuditLog.objects.get(
            application=unranked, action=AuditLog.Action.FINAL_SELECTION_RESCINDED
        )
        self.assertIs(taken_back_log.metadata["returned_to_prior_state"], True)
        self.assertIs(taken_back_log.metadata["completion_record_voided"], True)
        self.assertIs(taken_back_log.metadata["was_selected"], True)
        for application in [unranked, *self.ranked]:
            self.assertFalse(application.result_is_held)
            self.assertFalse(
                NotificationLog.objects.filter(
                    application=application,
                    notification_type=NotificationLog.NotificationType.SELECTION_UNDER_REVIEW,
                ).exists()
            )

        # The vacancy can be decided again, by either kind of pick, and the two rows are linked.
        self.assertTrue(user_can_record_final_selection(self.appointing, self.ranked[0]))
        self.assertEqual(
            [application.pk for application in unranked_applicants_open_to_selection(report)],
            [unranked.pk],
        )
        with self.captureOnCommitCallbacks(execute=True):
            replacement = record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data={"selected_case": self.ranked[0].case, "decision_notes": NOTES},
            )
        self.refresh_everyone()
        self.assertEqual(replacement.supersedes_id, selection.id)
        self.assertEqual(get_final_selection_for_entry(self.position), replacement)
        self.assertEqual(self.ranked[0].status, RecruitmentApplication.Status.APPROVED)
        self.assertClosedAsNotSelected(self.ranked[1])
        # Still where the office left it at screening.
        self.assertEqual(case_state_snapshot(unranked), stood_before)

    def test_after_the_results_were_sent_the_former_appointee_is_told_and_held_again(self):
        report = self.build_vacancy(ranked=2)
        unranked = self.unranked
        stood_before = case_state_snapshot(unranked)
        selection = self.select_unranked(report)
        self.send_results_for(self.position)
        self.refresh_everyone()
        self.assertIsNotNone(unranked.result_sent_at)
        self.assertFalse(unranked.result_is_held)

        with self.captureOnCommitCallbacks(execute=True):
            rescind_final_selection(
                selection, self.appointing, "The appointee declined the appointment."
            )
        self.refresh_everyone()

        # Told that the result is no longer final...
        for application in [unranked, *self.ranked]:
            notice = NotificationLog.objects.get(
                application=application,
                notification_type=NotificationLog.NotificationType.SELECTION_UNDER_REVIEW,
            )
            self.assertEqual(
                notice.subject, f"Update on your application for {self.position.title}"
            )
        # ...and, back at an application that closed before the selection, held again so the
        # next results sent for this vacancy include it.
        self.assertEqual(case_state_snapshot(unranked), stood_before)
        self.assertEqual(unranked.status, RecruitmentApplication.Status.REJECTED)
        self.assertTrue(unranked.result_is_held)
        self.assertIsNone(unranked.result_sent_at)
        for application in self.ranked:
            self.assertAtAppointingAuthorityStep(application)
            self.assertFalse(application.result_is_held)

        # The same applicant can be selected again; the voided tracker is not needed for it.
        with self.captureOnCommitCallbacks(execute=True):
            replacement = record_final_selection(
                application=self.ranked[0],
                actor=self.appointing,
                cleaned_data={
                    "selected_case": unranked.case,
                    "selection_reason": "Accepted the appointment after all.",
                    "decision_notes": NOTES,
                },
            )
        self.refresh_everyone()
        self.assertEqual(replacement.supersedes_id, selection.id)
        self.assertIsNone(replacement.selected_item_id)
        self.assertEqual(replacement.selected_prior_state, stood_before)
        self.assertEqual(unranked.status, RecruitmentApplication.Status.APPROVED)
        self.send_results_for(self.position)
        self.assertEqual(
            NotificationLog.objects.filter(
                application=unranked,
                notification_type=NotificationLog.NotificationType.SELECTED_APPLICANT,
            ).count(),
            2,
        )

    def test_an_application_that_was_still_open_goes_back_to_its_own_step(self):
        # "Anyone who applied": an applicant whose application is open at an earlier step
        # may be selected too, and a take-back returns it to that step, not to the
        # Appointing Authority. The office cannot reopen an application that is not on a
        # final CAR (an existing rule), so an open one is rare; it is put there by hand.
        report = self.build_vacancy(ranked=1)
        unranked = self.unranked
        with self.assertRaisesMessage(
            ValueError, "is already final, and this application is not in it"
        ):
            reopen_recruitment_case(
                unranked, self.hrm_chief, "The screening result is being looked at again."
            )
        RecruitmentApplication.objects.filter(pk=unranked.pk).update(
            status=RecruitmentApplication.Status.SECRETARIAT_REVIEW,
            current_handler_role=RecruitmentUser.Role.SECRETARIAT,
            closed_at=None,
        )
        RecruitmentCase.objects.filter(pk=unranked.case.pk).update(
            current_stage=RecruitmentCase.Stage.SECRETARIAT_REVIEW,
            case_status=RecruitmentCase.CaseStatus.ACTIVE,
            current_handler_role=RecruitmentUser.Role.SECRETARIAT,
            is_stage_locked=False,
            locked_stage="",
            closed_at=None,
        )
        self.refresh_everyone()
        stood_before = case_state_snapshot(unranked)
        self.assertEqual(stood_before["case_status"], RecruitmentCase.CaseStatus.ACTIVE)
        self.assertNotEqual(
            stood_before["current_stage"], RecruitmentCase.Stage.APPOINTING_AUTHORITY_REVIEW
        )
        self.assertFalse(stood_before["is_stage_locked"])
        self.assertEqual(stood_before["closed_at"], "")
        self.assertEqual(
            [application.pk for application in unranked_applicants_open_to_selection(report)],
            [unranked.pk],
        )

        selection = self.select_unranked(report)
        self.assertEqual(selection.selected_prior_state, stood_before)
        self.assertEqual(unranked.status, RecruitmentApplication.Status.APPROVED)
        self.assertEqual(unranked.case.current_stage, RecruitmentCase.Stage.COMPLETION)

        with self.captureOnCommitCallbacks(execute=True):
            rescind_final_selection(selection, self.appointing, "Selected too early.")
        self.refresh_everyone()
        self.assertEqual(case_state_snapshot(unranked), stood_before)
        self.assertIsNone(unranked.closed_at)
        self.assertIsNone(unranked.case.closed_at)
        self.assertFalse(unranked.result_is_held)
        self.assertAtAppointingAuthorityStep(self.ranked[0])

    def test_a_selection_with_no_saved_standing_is_not_taken_back_blindly(self):
        report = self.build_vacancy(ranked=1)
        selection = self.select_unranked(report)
        FinalSelection.objects.filter(pk=selection.pk).update(selected_prior_state={})
        selection.refresh_from_db()

        with self.assertRaisesMessage(ValueError, "it cannot be taken back here"):
            rescind_final_selection(selection, self.appointing, "Mis-click.")
        selection.refresh_from_db()
        self.assertFalse(selection.is_rescinded)


class VacancyDecisionPageTests(AnyApplicantScenario):
    def test_the_appointing_authority_decides_on_the_cars_page(self):
        report = self.build_vacancy(ranked=2, with_withdrawn=True)
        client = self.staff_client(self.appointing)

        response = client.get(self.decision_url())
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "recruitment/vacancy_decision.html")
        self.assertTemplateUsed(response, "recruitment/car_sheet_table.html")
        html = response.content.decode()

        # The CAR in the office's layout, with everyone who applied.
        self.assertContains(response, "COMPARATIVE ASSESSMENT")
        self.assertContains(response, "Other applicants for this vacancy (not ranked)")
        self.assertContains(response, "Did not meet the qualification standards")
        for name in ("Candidate, Ranked1", "Candidate, Ranked2", "Notranked, Nora", "Withdrew, Wilma"):
            self.assertContains(response, name)
        sheet = response.context["decision_sheet"]
        self.assertEqual(len(sheet["candidates"]), 2)
        self.assertEqual(
            {row["case_id"] for row in sheet["others"]},
            {self.unranked.case.pk, self.withdrawn.case.pk},
        )
        self.assertEqual(
            sheet["applicant_count"],
            RecruitmentCase.objects.filter(application__position=self.position).count(),
        )

        # A radio only where the applicant can be selected.
        for application in (*self.ranked, self.unranked):
            self.assertRegex(html, rf'name="selected_case"\s+value="{application.case.pk}"')
        self.assertNotRegex(html, rf'name="selected_case"\s+value="{self.withdrawn.case.pk}"')
        self.assertEqual(html.count('type="radio" class="pick__radio"'), 3)
        self.assertContains(response, '<span class="pick__blocked">Withdrew</span>')
        self.assertContains(response, '<span class="pick__flag">Board\'s recommendation</span>', count=1)
        self.assertRegex(
            html, rf'(?s)value="{self.unranked.case.pk}".{{0,400}}?data-reason="unranked"'
        )
        self.assertRegex(
            html, rf'(?s)value="{self.ranked[1].case.pk}".{{0,400}}?data-reason="not_recommended"'
        )
        self.assertRegex(html, rf'(?s)value="{self.ranked[0].case.pk}".{{0,400}}?data-reason=""')

        # The rule in plain words; none of the old wording; "application", never "case".
        self.assertContains(response, "You may select any applicant of this vacancy.")
        self.assertContains(response, "Record this final selection")
        lowered = html.lower()
        for gone in ("deep selection", "deep-selection", "top five", "top-five", "top 5"):
            self.assertNotIn(gone, lowered)
        self.assertNotIn('name="is_deep_selection"', html)
        self.assertEqual(says_case(html), "")
        self.assertNotIn("RecruitGuard", html)

        # Opening a page with every applicant's scores is recorded.
        self.assertTrue(
            AuditLog.objects.filter(
                actor=self.appointing,
                action=AuditLog.Action.PROTECTED_RECORD_VIEWED,
                metadata__access_source="vacancy_decision",
            ).exists()
        )

        # "Vacancy Batches" opens the CAR, and the old list of applicants leads there too.
        batches = client.get(reverse("vacancy-batches"))
        self.assertContains(batches, "Open CAR")
        self.assertContains(batches, self.decision_url())
        batch = client.get(reverse("vacancy-batch-detail", kwargs={"pk": self.position.pk}))
        self.assertRedirects(batch, self.decision_url(), fetch_redirect_response=False)

        # An application's own page points to the CAR and carries no form.
        own_page = client.get(reverse("application-detail", kwargs={"pk": self.ranked[1].pk}))
        self.assertEqual(own_page.status_code, 200)
        self.assertContains(own_page, 'id="decision-on-vacancy-car"')
        self.assertContains(own_page, "Open the CAR for this vacancy")
        self.assertContains(own_page, self.decision_url())
        self.assertNotContains(own_page, 'name="selected_case"')
        self.assertNotContains(own_page, 'name="selected_item"')
        self.assertNotContains(own_page, "Record this final selection")
        self.assertNotIn("deep selection", own_page.content.decode().lower())
        self.assertEqual(report.items.count(), 2)

    def test_everyone_else_is_sent_away_from_the_page(self):
        self.build_vacancy(ranked=1)
        batch_url = reverse("vacancy-batch-detail", kwargs={"pk": self.position.pk})

        for user in (self.secretariat, self.hrm_chief, self.hrmpsb):
            with self.subTest(role=user.role):
                response = self.staff_client(user).get(self.decision_url())
                self.assertRedirects(response, batch_url, fetch_redirect_response=False)
                batches = self.staff_client(user).get(reverse("vacancy-batches"))
                self.assertNotContains(batches, "Open CAR")
        self.assertEqual(self.staff_client(self.sysadmin).get(self.decision_url()).status_code, 403)
        applicant_client = Client()
        applicant_client.force_login(self.ranked[0].applicant)
        self.assertNotEqual(applicant_client.get(self.decision_url()).status_code, 200)
        signed_out = Client().get(self.decision_url())
        self.assertEqual(signed_out.status_code, 302)
        self.assertNotIn("/decision/", signed_out["Location"].split("?")[0])
        # Nobody but the Appointing Authority left an entry for opening it.
        self.assertFalse(
            AuditLog.objects.filter(metadata__access_source="vacancy_decision").exists()
        )

        # Nor can another role post the decision.
        refused = self.staff_client(self.secretariat).post(
            reverse("final-selection-record", kwargs={"pk": self.ranked[0].pk}),
            {
                "selected_case": self.unranked.case.pk,
                "selection_reason": REASON,
                "decision_notes": NOTES,
            },
        )
        self.assertEqual(refused.status_code, 403)
        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())

    def test_a_cos_vacancy_has_no_car_page(self):
        application = self.make_application(self.cos_position)
        self.move_application_to_appointing_review(application)
        url = reverse("vacancy-batch-decision", kwargs={"pk": self.cos_position.pk})
        for user in (self.appointing, self.hrm_chief):
            with self.subTest(role=user.role):
                response = self.staff_client(user).get(url)
                self.assertRedirects(
                    response,
                    reverse("vacancy-batch-detail", kwargs={"pk": self.cos_position.pk}),
                    fetch_redirect_response=False,
                )

    def test_a_refused_selection_comes_back_on_the_cars_page_with_the_error(self):
        report = self.build_vacancy(ranked=2, with_withdrawn=True)
        client = self.staff_client(self.appointing)
        record_url = reverse("final-selection-record", kwargs={"pk": self.ranked[0].pk})

        # Not ranked, no reason.
        response = client.post(
            record_url,
            {"selected_case": self.unranked.case.pk, "decision_notes": NOTES, "from_vacancy": "1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "recruitment/vacancy_decision.html")
        self.assertContains(response, SELECTION_REASON_NOT_RANKED_MESSAGE)
        self.assertRegex(
            response.content.decode(),
            rf'name="selected_case"\s+value="{self.unranked.case.pk}"\s+checked',
        )
        self.assertContains(response, NOTES)

        # Ranked second, no reason.
        response = client.post(
            record_url, {"selected_case": self.ranked[1].case.pk, "decision_notes": NOTES}
        )
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "recruitment/vacancy_decision.html")
        self.assertContains(response, "Record the reason for the official record.")

        # Nobody chosen.
        response = client.post(record_url, {"decision_notes": NOTES})
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, "recruitment/vacancy_decision.html")
        self.assertContains(response, "Choose the applicant to appoint.")

        # Someone who withdrew.
        response = client.post(
            record_url,
            {
                "selected_case": self.withdrawn.case.pk,
                "selection_reason": REASON,
                "decision_notes": NOTES,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(
            response, "Choose an applicant of this vacancy who can still be selected."
        )
        self.assertContains(response, REASON)

        # No decision notes.
        response = client.post(
            record_url, {"selected_case": self.ranked[0].case.pk, "decision_notes": ""}
        )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "This field is required.")

        self.assertFalse(FinalSelection.objects.filter(recruitment_entry=self.position).exists())
        self.refresh_everyone()
        for application in self.ranked:
            self.assertAtAppointingAuthorityStep(application)
        self.assertEqual(report.items.count(), 2)

    def test_the_page_records_an_unranked_pick_and_takes_it_back(self):
        self.build_vacancy(ranked=2)
        client = self.staff_client(self.appointing)

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                reverse("final-selection-record", kwargs={"pk": self.ranked[0].pk}),
                {
                    "selected_case": self.unranked.case.pk,
                    "selection_reason": REASON,
                    "decision_notes": NOTES,
                    "from_vacancy": "1",
                    # A browser that still sends the old tick changes nothing.
                    "is_deep_selection": "on",
                },
            )
        self.assertEqual(response.status_code, 302)
        landed = client.get(response["Location"])
        self.assertEqual(landed.status_code, 200)
        selection = get_final_selection_for_entry(self.position)
        self.assertIsNone(selection.selected_item_id)
        self.assertEqual(selection.selected_application_id, self.unranked.pk)
        self.assertEqual(selection.deep_selection_justification, REASON)
        self.assertFalse(selection.is_deep_selection)
        self.refresh_everyone()
        self.assertEqual(self.unranked.status, RecruitmentApplication.Status.APPROVED)

        # A second press of the button is refused, as before, and records nothing more.
        pressed_again = client.post(
            reverse("final-selection-record", kwargs={"pk": self.ranked[0].pk}),
            {
                "selected_case": self.ranked[0].case.pk,
                "decision_notes": NOTES,
                "from_vacancy": "1",
            },
        )
        self.assertEqual(pressed_again.status_code, 403)
        self.assertEqual(
            FinalSelection.objects.filter(recruitment_entry=self.position).count(), 1
        )

        # The vacancy no longer waits for the decision: the page steps aside.
        after = client.get(self.decision_url())
        self.assertRedirects(
            after,
            reverse("vacancy-batch-detail", kwargs={"pk": self.position.pk}),
            fetch_redirect_response=False,
        )

        # The office that completes the appointment sees who was selected and why.
        office = self.staff_client(self.secretariat)
        appointee_page = office.get(reverse("application-detail", kwargs={"pk": self.unranked.pk}))
        self.assertEqual(appointee_page.status_code, 200)
        self.assertContains(appointee_page, "not ranked on the CAR")
        self.assertNotContains(appointee_page, "Applicant selected from CAR")

        with self.captureOnCommitCallbacks(execute=True):
            taken_back = client.post(
                reverse("final-selection-rescind", kwargs={"pk": self.unranked.pk}),
                {"reason": "Recorded against the wrong applicant."},
            )
        self.assertEqual(taken_back.status_code, 302)
        messages = " ".join(str(message) for message in get_messages(taken_back.wsgi_request))
        self.assertIn("The former appointee was not ranked on the CAR", messages)
        self.assertIn("2 application(s) are back at the Appointing Authority step", messages)
        self.assertEqual(client.get(taken_back["Location"]).status_code, 200)
        selection.refresh_from_db()
        self.assertTrue(selection.is_rescinded)
        self.refresh_everyone()
        self.assertEqual(self.unranked.status, RecruitmentApplication.Status.REJECTED)

        # Back for decision, with the earlier selection on show.
        again = client.get(self.decision_url())
        self.assertEqual(again.status_code, 200)
        self.assertContains(again, "Selection taken back")
        self.assertContains(again, "Recorded against the wrong applicant.")
        self.assertRegex(
            again.content.decode(), rf'name="selected_case"\s+value="{self.unranked.case.pk}"'
        )

    def test_no_appointment_and_returning_the_car_are_on_the_page(self):
        self.build_vacancy(ranked=1)
        client = self.staff_client(self.appointing)
        page = client.get(self.decision_url())
        self.assertContains(page, "No appointment (failure of search)")
        self.assertContains(page, reverse("no-appointment-record", kwargs={"pk": self.ranked[0].pk}))
        self.assertContains(page, "Return CAR for correction (ETE / recommendation)")
        self.assertContains(page, reverse("workflow-action", kwargs={"pk": self.ranked[0].pk}))

        blank = client.post(
            reverse("workflow-action", kwargs={"pk": self.ranked[0].pk}),
            {"action": "return_car_for_reassessment", "remarks": "", "from_vacancy": "1"},
        )
        self.assertEqual(blank.status_code, 200)
        self.assertTemplateUsed(blank, "recruitment/vacancy_decision.html")

        with self.captureOnCommitCallbacks(execute=True):
            response = client.post(
                reverse("no-appointment-record", kwargs={"pk": self.ranked[0].pk}),
                {"reason": "Failure of search declared.", "from_vacancy": "1"},
            )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(client.get(response["Location"]).status_code, 200)
        self.refresh_everyone()
        self.assertClosedAsNotSelected(self.ranked[0])
        # A failure of search closes the ranked candidates only.
        self.assertFalse(self.unranked.result_is_held)


class RecordsOfAnUnrankedSelectionTests(AnyApplicantScenario):
    def test_the_closed_records_and_the_export_show_an_unranked_appointee(self):
        report = self.build_vacancy(ranked=2)
        selection = self.select_unranked(report)
        self.send_results_for(self.position)
        self.refresh_everyone()
        office = self.staff_client(self.secretariat)

        # A candidate the selection closed: who was selected, that they were not ranked, why.
        sibling_page = office.get(reverse("application-detail", kwargs={"pk": self.ranked[0].pk}))
        self.assertEqual(sibling_page.status_code, 200)
        self.assertContains(sibling_page, "Not ranked on the CAR")
        self.assertContains(sibling_page, "Reason for this selection")
        self.assertContains(sibling_page, REASON)
        lowered = sibling_page.content.decode().lower()
        for gone in ("deep selection", "top five", "top-five", "how selected"):
            self.assertNotIn(gone, lowered)

        # The read-only decision record renders for a selection with no CAR row.
        request = RequestFactory().get("/")
        request.user = self.secretariat
        for template in (
            "internal_includes/final_selection_locked_body.html",
            "internal_includes/completion_locked_body.html",
        ):
            with self.subTest(template=template):
                html = render_to_string(
                    template,
                    {"latest_final_selection": selection, "application": self.ranked[0]},
                    request=request,
                )
                self.assertIn("Not ranked on the CAR", html)
                self.assertIn("Reason for this selection", html)
                self.assertIn(REASON, html)
                self.assertNotIn("deep selection", html.lower())

        # The export manifest: no CAR row, no rank, the reason.
        for application, outcome in ((self.unranked, "selected"), (self.ranked[0], "not_selected")):
            with self.subTest(export=application.applicant_first_name):
                response = office.get(reverse("application-export", kwargs={"pk": application.pk}))
                self.assertEqual(response.status_code, 200)
                archive = zipfile.ZipFile(io.BytesIO(response.content))
                manifest = json.loads(
                    archive.read(
                        f"{application.export_name}/records/application_manifest.json"
                    ).decode("utf-8")
                )
                recorded = manifest["final_selection"]
                self.assertEqual(recorded["id"], selection.id)
                self.assertIsNone(recorded["selected_item_id"])
                self.assertIsNone(recorded["selected_rank_order"])
                self.assertIs(recorded["ranked_on_car"], False)
                self.assertEqual(recorded["selected_application_id"], self.unranked.pk)
                self.assertEqual(recorded["selection_reason"], REASON)
                self.assertIs(recorded["is_deep_selection"], False)
                self.assertEqual(recorded["decision_outcome_for_this_application"], outcome)

    def test_the_appointees_own_status_page_waits_for_the_results_like_any_other(self):
        report = self.build_vacancy(ranked=1)
        unranked = self.unranked

        def status_page():
            return self.applicant_status_verified_client(unranked).get(
                reverse("applicant-status-link", kwargs={"token": unranked.public_token})
            )

        selection = self.select_unranked(report)
        held = status_page()
        self.assertEqual(held.status_code, 200)
        self.assertContains(held, "Under Processing")
        self.assertNotContains(held, "Congratulations")

        self.send_results_for(self.position)
        told = status_page()
        self.assertEqual(told.status_code, 200)
        self.assertContains(told, "Congratulations")

        with self.captureOnCommitCallbacks(execute=True):
            rescind_final_selection(selection, self.appointing, "The appointee declined.")
        taken_back = status_page()
        self.assertEqual(taken_back.status_code, 200)
        self.assertNotContains(taken_back, "Congratulations")
        self.assertEqual(says_case(taken_back.content.decode()), "")

    def test_older_audit_entries_do_not_print_the_old_wording(self):
        older = AuditLog(
            action=AuditLog.Action.DECISION_RECORDED,
            metadata={
                "is_deep_selection": True,
                "deep_selection_justification_recorded": True,
                "decision_outcome": FinalDecision.Outcome.SELECTED,
            },
        )
        lines = audit_detail_summary(older)
        self.assertIn("Reason for the selection written: Yes", lines)
        self.assertNotIn("deep", " ".join(lines).lower())

    def test_the_admin_site_shows_the_reason_under_its_present_name(self):
        report = self.build_vacancy(ranked=1)
        self.select_unranked(report)
        superuser = User.objects.create_superuser(
            username="root-admin",
            password="testpass123",
            email="root-admin@example.com",
            role=RecruitmentUser.Role.SYSTEM_ADMIN,
        )
        client = Client()
        client.force_login(superuser)
        page = client.get(f"/admin/recruitment/positionposting/{self.position.pk}/change/")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Reason for the selection")
        self.assertContains(page, REASON)
        self.assertNotIn("deep selection", page.content.decode().lower())

"""Error-proofing (December 2026).

The office saw the examination page take a score for a candidate marked absent. After that
fix, every stage was tried with input that makes no sense (docs/error-proofing-2026-12.md).
Each fault that was found has its test here, named by its number in that list.
"""

from datetime import date, timedelta
from unittest import mock

from django.contrib.messages import get_messages
from django.core.exceptions import ValidationError
from django.forms.models import model_to_dict
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ..forms import (
    CompetencyDefinitionFormSet,
    CompletionRequirementFormSet,
    CompletionTrackingForm,
    ExamRecordForm,
    ExamScheduleForm,
    FinalSelectionForm,
    InterviewSessionForm,
    OfficePolicyForm,
    ReminderNotificationForm,
    WorkflowActionForm,
)
from ..models import (
    AttendanceException,
    AttendanceOutcome,
    AuditLog,
    ComparativeAssessmentReport,
    CompetencyDefinition,
    CompletionRecord,
    CompletionRequirement,
    ExamRecord,
    InterviewSession,
    PositionPosting,
    PositionReference,
    RecruitmentUser,
)
from ..services import (
    account_leaving_notes,
    build_first_deliberation_note,
    clock,
    check_exam_validity_window,
    create_competency_rating_template,
    generate_comparative_assessment_report,
    get_comparative_assessment_readiness,
    get_completion_record,
    get_interview_session,
    get_office_policy,
    get_pending_attendance_exception,
    mark_interview_absent,
    record_final_selection,
    resolve_attendance_absence,
    save_exam_record,
    save_interview_rating,
    save_interview_session,
    save_vacancy_exam_schedule,
    save_vacancy_cos_interview_ratings,
    save_vacancy_exam_scores,
    set_vacancy_panel_end_users,
    submit_application,
    update_applicant_contact,
    update_recruitment_entry_status,
)
from ..views.common import _format_form_errors
from .base import (
    BaseRecruitmentTestCase,
    BatchExamHelpers,
    InterviewSessionHelpers,
    User,
)


# The test base switches the "has the event taken place?" check off; the real one is kept
# here for the test that is about that check.
_REAL_EVENT_HELD_BY = clock.event_held_by


def _messages(response):
    """The notices of a response. After follow=True they are the ones the last page showed."""
    if getattr(response, "context", None) and "messages" in response.context:
        return " | ".join(str(message) for message in response.context["messages"])
    return " | ".join(str(message) for message in get_messages(response.wsgi_request))


class LeftBehindCandidateTests(BatchExamHelpers, BaseRecruitmentTestCase):
    """F10: one candidate misses the exam and is rescheduled. The CAR of the vacancy waits
    for them instead of going to the Appointing Authority without them."""

    def _one_ready_one_waiting(self):
        ready, waiting = self._two_qualified(self.level1_position)
        self.finalize_exam_for_current_stage(ready, self.secretariat)
        self.schedule_exam_for_current_stage(waiting, self.secretariat)
        save_exam_record(
            application=waiting,
            actor=self.secretariat,
            cleaned_data={
                "exam_type": ExamRecord.ExamType.TECHNICAL_PRACTICAL,
                "exam_status": ExamRecord.ExamStatus.ABSENT,
                "exam_result": "",
                "technical_score": "",
                "technical_result": "",
                "general_score": "",
                "general_result": "",
                "exam_date": timezone.localdate(),
                "administered_by": ExamRecord.AdministeredBy.HRMS,
                "valid_from": None,
                "valid_until": None,
                "exam_notes": "Did not appear at the scheduled examination.",
            },
            finalize=True,
        )
        self.file_letter_of_intent(get_pending_attendance_exception(waiting), self.secretariat)
        resolve_attendance_absence(
            get_pending_attendance_exception(waiting),
            self.secretariat,
            AttendanceException.Outcome.RESCHEDULED,
            "Letter of intent accepted; another sitting will be scheduled.",
        )
        ready.refresh_from_db()
        self.finalize_interview_for_current_stage(ready, self.hrmpsb)
        ready.refresh_from_db()
        waiting.refresh_from_db()
        return ready, waiting

    def test_f10_the_car_waits_for_a_candidate_who_will_take_the_exam_again(self):
        ready, waiting = self._one_ready_one_waiting()

        readiness = get_comparative_assessment_readiness(ready)
        self.assertFalse(readiness["can_prepare_draft"])
        self.assertFalse(readiness["can_finalize"])
        self.assertIn(waiting.reference_label, readiness["prepare_block_message"])
        self.assertIn("waiting to take the exam again", readiness["prepare_block_message"])
        with self.assertRaisesMessage(ValueError, "waiting to take the exam again"):
            generate_comparative_assessment_report(
                application=ready,
                actor=self.secretariat,
                cleaned_data={"summary_notes": "Draft without the waiting candidate."},
                finalize=False,
            )
        self.assertFalse(
            ComparativeAssessmentReport.objects.filter(
                recruitment_entry=self.level1_position
            ).exists()
        )

    def test_f10_the_application_page_says_why_the_car_waits(self):
        ready, _waiting = self._one_ready_one_waiting()
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        page = client.get(reverse("application-detail", args=[ready.pk]))
        self.assertContains(page, "waiting to take the exam again")
        self.assertNotContains(page, "below to compile the finalized screening")

    def test_f10_the_car_goes_ahead_once_the_candidate_has_caught_up(self):
        ready, waiting = self._one_ready_one_waiting()
        self.finalize_exam_for_current_stage(waiting, self.secretariat)
        waiting.refresh_from_db()
        self.finalize_interview_for_current_stage(waiting, self.hrmpsb)

        self.assertTrue(get_comparative_assessment_readiness(ready)["can_prepare_draft"])
        self.finalize_deliberation_for_current_stage(ready, self.hrmpsb)
        report = self.finalize_car_for_current_stage(ready, self.hrmpsb)
        self.assertEqual(report.items.count(), 2)


class PositionReferenceAndVacancyTests(BaseRecruitmentTestCase):
    def _submitted(self, position):
        application = self.make_application(position)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        application.refresh_from_db()
        return application

    def _edit_payload(self, entry, **overrides):
        payload = {
            "position_reference": entry.position_reference_id,
            "branch": entry.branch,
            "item_number": entry.item_number or "",
            "intake_mode": entry.intake_mode,
            "status": entry.status,
            "publication_date": "",
            "opening_date": entry.opening_date.isoformat() if entry.opening_date else "",
            "closing_date": entry.closing_date.isoformat() if entry.closing_date else "",
            "qualification_reference": entry.qualification_reference or "",
        }
        payload.update(overrides)
        return payload

    def _new_cos_payload(self, **overrides):
        payload = {
            "position_reference": self.project_assistant_position.pk,
            "branch": PositionPosting.Branch.COS,
            "intake_mode": PositionPosting.IntakeMode.OPENING_BASED,
            "status": PositionPosting.EntryStatus.DRAFT,
            "publication_date": "",
            "opening_date": timezone.localdate().isoformat(),
            "closing_date": (timezone.localdate() + timedelta(days=14)).isoformat(),
            "qualification_reference": "Error-proofing test vacancy.",
        }
        payload.update(overrides)
        return payload

    def test_f21_a_vacancy_with_applications_keeps_its_title_and_level(self):
        application = self._submitted(self.level1_position)
        reference = self.admin_aide_position
        reference.position_title = "Renamed Later"
        reference.salary_grade = 30
        reference.level_classification = PositionReference.LevelClassification.SECOND_LEVEL
        reference.save()

        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        entry = PositionPosting.objects.get(pk=self.level1_position.pk)
        response = client.post(
            reverse("recruitment-entry-update", args=[entry.pk]), self._edit_payload(entry)
        )
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))

        entry.refresh_from_db()
        application.refresh_from_db()
        self.assertEqual(entry.title, "Administrative Aide VI")
        self.assertEqual(entry.level, PositionPosting.Level.LEVEL_1)
        self.assertEqual(application.level, PositionPosting.Level.LEVEL_1)

    def test_f21_a_vacancy_without_applications_still_follows_its_reference(self):
        reference = self.project_assistant_position
        reference.position_title = "Project Assistant (renamed)"
        reference.save()
        entry = PositionPosting.objects.get(pk=self.cos_position.pk)
        entry.save()
        entry.refresh_from_db()
        self.assertEqual(entry.title, "Project Assistant (renamed)")

    def test_f22_a_vacancy_keeps_a_retired_reference_and_can_still_be_edited(self):
        self._submitted(self.level1_position)
        PositionReference.objects.filter(pk=self.admin_aide_position.pk).update(is_active=False)

        entry = PositionPosting.objects.get(pk=self.level1_position.pk)
        entry.full_clean()  # used to say: Inactive position references cannot be used
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        later = entry.closing_date + timedelta(days=3)
        response = client.post(
            reverse("recruitment-entry-update", args=[entry.pk]),
            self._edit_payload(entry, closing_date=later.isoformat()),
        )
        self.assertEqual(response.status_code, 302, getattr(response, "context", None))
        entry.refresh_from_db()
        self.assertEqual(entry.closing_date, later)

    def test_f22_a_retired_reference_is_still_refused_for_a_new_vacancy(self):
        PositionReference.objects.filter(pk=self.project_assistant_position.pk).update(
            is_active=False
        )
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        before = PositionPosting.objects.count()
        response = client.post(reverse("recruitment-entry-create"), self._new_cos_payload())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(PositionPosting.objects.count(), before)

    def test_f18_a_vacancy_with_applications_cannot_go_back_to_draft(self):
        self._submitted(self.level1_position)
        with self.assertRaisesMessage(ValidationError, "can't go back to Draft"):
            update_recruitment_entry_status(
                self.level1_position, self.secretariat, PositionPosting.EntryStatus.DRAFT
            )
        self.level1_position.refresh_from_db()
        self.assertEqual(self.level1_position.status, PositionPosting.EntryStatus.ACTIVE)

        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        client.post(
            reverse(
                "recruitment-entry-status",
                args=[self.level1_position.pk, PositionPosting.EntryStatus.DRAFT],
            )
        )
        self.level1_position.refresh_from_db()
        self.assertEqual(self.level1_position.status, PositionPosting.EntryStatus.ACTIVE)

    def test_f18_a_vacancy_without_applications_may_go_back_to_draft(self):
        update_recruitment_entry_status(
            self.level2_position, self.hrm_chief, PositionPosting.EntryStatus.DRAFT
        )
        self.level2_position.refresh_from_db()
        self.assertEqual(self.level2_position.status, PositionPosting.EntryStatus.DRAFT)

    def test_f16_f17_a_new_vacancy_refuses_a_mistyped_year(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        before = PositionPosting.objects.count()
        today = timezone.localdate()
        cases = (
            ({"opening_date": "1990-01-01"}, "opening_date", "more than a year ago"),
            ({"closing_date": "2099-12-31"}, "closing_date", "more than a year from now"),
            (
                {"publication_date": (today + timedelta(days=40)).isoformat()},
                "publication_date",
                "can't be after the closing date",
            ),
            ({"publication_date": "2099-01-15"}, "publication_date", "more than a year from now"),
        )
        for overrides, field, expected in cases:
            with self.subTest(overrides=overrides):
                response = client.post(
                    reverse("recruitment-entry-create"), self._new_cos_payload(**overrides)
                )
                self.assertEqual(response.status_code, 200)
                self.assertIn(expected, " ".join(response.context["form"].errors[field]))
        self.assertEqual(PositionPosting.objects.count(), before)

        response = client.post(reverse("recruitment-entry-create"), self._new_cos_payload())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(PositionPosting.objects.count(), before + 1)


class InterviewFaultTests(InterviewSessionHelpers, BaseRecruitmentTestCase):
    def _session_with_one_rating(self):
        application = self._plantilla_session_awaiting_ratings()
        self._rate(application)
        return application

    def _rate(self, application):
        template = self.publish_competency_rating_sheet(application.position)
        save_interview_rating(
            application=application,
            actor=self.hrmpsb,
            cleaned_data={
                "competency_scores": {
                    competency: 3 for competency in template.competencies.all()
                },
                "rating_notes": "Saved for the wrong candidate.",
                "justification": "Consistent competency performance recorded by the panel.",
            },
        )

    def test_f8_an_absence_can_be_recorded_after_ratings_were_saved_by_mistake(self):
        application = self._session_with_one_rating()

        with self.assertRaisesMessage(ValueError, "Remove the saved ratings"):
            mark_interview_absent(application, self.secretariat, notes="Did not attend.")
        self.assertEqual(get_interview_session(application).ratings.count(), 1)

        session = mark_interview_absent(
            application, self.secretariat, notes="Did not attend.", remove_ratings=True
        )
        self.assertEqual(session.attendance_outcome, AttendanceOutcome.ABSENT)
        self.assertTrue(session.is_finalized)
        self.assertFalse(session.ratings.exists())
        self.assertIsNotNone(get_pending_attendance_exception(application))
        entry = AuditLog.objects.get(action=AuditLog.Action.INTERVIEW_RATINGS_REMOVED)
        self.assertEqual(entry.actor, self.secretariat)
        self.assertEqual(len(entry.metadata["removed_ratings"]), 1)
        self.assertEqual(
            entry.metadata["removed_ratings"][0]["rated_by"],
            self.hrmpsb.get_full_name() or self.hrmpsb.username,
        )

    def test_f8_the_interview_page_keeps_mark_absent_and_offers_the_tick_box(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        application = self._plantilla_session_awaiting_ratings()
        self.finalize_applicant_pool_for_test(application.position)
        url = reverse("vacancy-batch-interview", args=[application.position.pk])

        page = client.get(url)
        self.assertContains(page, 'value="mark_absent"')
        self.assertNotContains(page, "Remove the saved ratings")

        self._rate(application)
        page = client.get(url)
        self.assertContains(page, 'value="mark_absent"')  # used to disappear with the first rating
        self.assertContains(page, "Remove the saved ratings (1)")

        absent = {"operation": "mark_absent", "case_id": application.case.id, "notes": "Did not attend."}
        response = client.post(url, absent, follow=True)
        self.assertIn("Remove the saved ratings", _messages(response))
        self.assertEqual(get_interview_session(application).ratings.count(), 1)

        response = client.post(url, {**absent, "remove_ratings": "on"}, follow=True)
        self.assertIn("The ratings saved earlier were removed", _messages(response))
        session = get_interview_session(application)
        self.assertEqual(session.attendance_outcome, AttendanceOutcome.ABSENT)
        self.assertFalse(session.ratings.exists())

    def test_f8_a_cos_score_saved_by_mistake_goes_when_the_candidate_is_marked_absent(self):
        application = self.make_application(self.cos_position)
        self.move_application_to_hrm_chief_review(application)
        self.finalize_screening_for_current_stage(application, self.hrm_chief)
        self.finalize_exam_for_current_stage(application, self.hrm_chief)
        save_interview_session(
            application=application,
            actor=self.hrm_chief,
            cleaned_data=self.session_payload(),
            finalize=False,
        )
        self.finalize_applicant_pool_for_test(self.cos_position)
        case_id = application.case.id
        save_vacancy_cos_interview_ratings(
            self.cos_position, self.hrm_chief, {case_id: {"rating_score": "75"}}
        )
        self.assertEqual(get_interview_session(application).ratings.count(), 1)

        # Absent with the old score still in the box is a slip, and is refused.
        with self.assertRaisesMessage(ValueError, "an absence never carries a score"):
            save_vacancy_cos_interview_ratings(
                self.cos_position,
                self.hrm_chief,
                {case_id: {"rating_score": "75", "attendance_outcome": "absent"}},
            )
        # Absent with the box emptied removes the score, and the batch can be finalized.
        with self.captureOnCommitCallbacks(execute=True):
            save_vacancy_cos_interview_ratings(
                self.cos_position,
                self.hrm_chief,
                {case_id: {"attendance_outcome": "absent"}},
                finalize=True,
            )
        session = get_interview_session(application)
        self.assertFalse(session.ratings.exists())
        self.assertTrue(session.is_finalized)
        self.assertTrue(
            AuditLog.objects.filter(action=AuditLog.Action.INTERVIEW_RATINGS_REMOVED).exists()
        )
        self.assertIsNotNone(get_pending_attendance_exception(application))

    def test_f9_the_first_deliberation_cannot_be_dated_before_the_last_interview(self):
        application = self._plantilla_session_awaiting_ratings()
        InterviewSession.objects.filter(pk=get_interview_session(application).pk).update(
            scheduled_for=timezone.now() - timedelta(days=2)
        )
        today = timezone.localdate()
        with mock.patch("recruitment.services.clock.event_held_by", _REAL_EVENT_HELD_BY):
            with self.assertRaisesMessage(ValueError, "before the last interview"):
                build_first_deliberation_note(
                    application.position, (today - timedelta(days=10)).isoformat(), "3"
                )
            self.assertIn(
                "First deliberation held on",
                build_first_deliberation_note(application.position, today.isoformat(), "3"),
            )

    def test_f9_the_first_deliberation_record_is_checked(self):
        application = self._plantilla_session_awaiting_ratings()
        posting = application.position
        today = timezone.localdate()
        for held_on, members, expected in (
            ("2099-01-01", "", "can't be in the future"),
            ("the first of May", "", "as a date"),
            ("", "9", "from 3 to 5"),
            ("", "2", "from 3 to 5"),
            ("", "many", "from 3 to 5"),
            ("", "-4", "from 3 to 5"),
        ):
            with self.subTest(held_on=held_on, members=members):
                with self.assertRaisesMessage(ValueError, expected):
                    build_first_deliberation_note(posting, held_on, members)

        self.assertEqual(build_first_deliberation_note(posting, "", ""), "")
        self.assertEqual(
            build_first_deliberation_note(posting, today.isoformat(), "4"),
            f"First deliberation held on {today:%B} {today.day}, {today.year}, members present 4.",
        )

    def test_f9_a_bad_first_deliberation_date_stops_the_finalize_button(self):
        application = self._plantilla_session_awaiting_ratings()
        self.finalize_applicant_pool_for_test(application.position)
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        response = client.post(
            reverse("vacancy-batch-interview", args=[application.position.pk]),
            {"operation": "finalize", "first_deliberation_date": "2099-01-01"},
        )
        self.assertIn("can't be in the future", _messages(response))
        self.assertFalse(get_interview_session(application).is_finalized)
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.DELIBERATION_RECORDED).exists()
        )


class DecisionAndResultsTests(BaseRecruitmentTestCase):
    def test_f12_a_posted_deep_selection_tick_is_ignored_and_never_recorded(self):
        # F12 was: the tick was accepted for a top-ranked candidate, so the record called an
        # ordinary appointment a "deep selection". December 2026 (HRMU): the tick and the
        # top-five rule are gone, so nothing a browser sends can make a record say so.
        applications, report = self.prepare_ranked_level1_car(2)
        top = report.items.order_by("rank_order").first()
        data = {
            "selected_item": top.pk,
            "is_deep_selection": "on",
            "deep_selection_justification": "Ticked by mistake.",
            "decision_notes": "Selected the top-ranked applicant.",
        }
        form = FinalSelectionForm(data, report=report)
        self.assertNotIn("is_deep_selection", form.fields)
        self.assertNotIn("deep_selection_justification", form.fields)
        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn("is_deep_selection", form.cleaned_data)

        with self.captureOnCommitCallbacks(execute=True):
            selection = record_final_selection(
                application=applications[0],
                actor=self.appointing,
                # A caller that still passes the old flag changes nothing either.
                cleaned_data={**form.cleaned_data, "is_deep_selection": True},
            )
        selection.refresh_from_db()
        self.assertFalse(selection.is_deep_selection)
        self.assertEqual(selection.deep_selection_justification, "")
        self.assertEqual(selection.selected_item_id, top.pk)
        decision_log = AuditLog.objects.get(
            application=applications[0],
            action=AuditLog.Action.DECISION_RECORDED,
            metadata__final_selection_id=selection.id,
        )
        self.assertNotIn("is_deep_selection", decision_log.metadata)
        self.assertIs(decision_log.metadata["selected_outside_car"], False)
        self.assertIs(decision_log.metadata["selection_reason_recorded"], False)

    def test_f13_the_memo_cannot_be_dated_before_the_decision(self):
        application = self.make_selected_application(self.level1_position, send_results=False)
        with self.assertRaisesMessage(ValueError, "before the decision it announces"):
            self.send_results_for(
                application.position, memo_posted_on=timezone.localdate() - timedelta(days=30)
            )
        application.refresh_from_db()
        self.assertTrue(application.result_is_held)

        release = self.send_results_for(application.position)
        self.assertEqual(release.selected_count, 1)

    def test_f11_the_reason_box_names_itself_in_its_message(self):
        applications, _report = self.prepare_ranked_level1_car(2)
        form = WorkflowActionForm(
            {"action": "return_car_for_reassessment", "remarks": ""},
            application=applications[0],
            user=self.appointing,
        )
        self.assertFalse(form.is_valid())
        self.assertEqual(form.errors["remarks"], ["Add a short reason before you continue."])
        message = _format_form_errors(form, "fallback")
        self.assertIn("Reason: Add a short reason before you continue.", message)
        self.assertNotIn("Field:", message)


class DateSanityTests(BatchExamHelpers, BaseRecruitmentTestCase):
    """F3, F4, F1, F15: a date that can only be a mistyped year is refused when it is typed."""

    def test_f3_schedules_refuse_a_date_more_than_a_year_away(self):
        far = "2099-01-01T09:00"
        soon = (timezone.localtime() + timedelta(days=7)).strftime("%Y-%m-%dT%H:%M")
        exam = {"venue": "Examination Room", "instructions": "", "notice_delivery": "system_email"}
        interview = {"location": "Conference Room A", "session_notes": ""}

        form = ExamScheduleForm({**exam, "scheduled_for": far})
        self.assertFalse(form.is_valid())
        self.assertIn("more than a year from now", " ".join(form.errors["scheduled_for"]))
        self.assertTrue(ExamScheduleForm({**exam, "scheduled_for": soon}).is_valid())

        form = InterviewSessionForm({**interview, "scheduled_for": far})
        self.assertFalse(form.is_valid())
        self.assertIn("more than a year from now", " ".join(form.errors["scheduled_for"]))
        self.assertTrue(InterviewSessionForm({**interview, "scheduled_for": soon}).is_valid())

    def test_f3_a_reminder_deadline_refuses_a_mistyped_year(self):
        form = ReminderNotificationForm(
            {"reminder_subject": "Reminder", "reminder_message": "Please comply.", "deadline": "2099-12-31"}
        )
        self.assertFalse(form.is_valid())
        self.assertIn("more than a year from now", " ".join(form.errors["deadline"]))

    def test_f1_f4_the_validity_window_rule(self):
        exam_day = date(2026, 12, 7)
        for valid_from, valid_until, expected in (
            (date(2026, 12, 7), date(2026, 12, 1), "cannot be earlier"),
            (date(2020, 1, 1), date(2020, 12, 31), "before the exam itself"),
            (date(2090, 1, 1), date(2091, 1, 1), "more than a year after"),
            (date(2026, 12, 7), date(2207, 12, 7), "more than 10 years"),
        ):
            with self.subTest(valid_from=valid_from, valid_until=valid_until):
                with self.assertRaisesMessage(ValueError, expected):
                    check_exam_validity_window(valid_from, valid_until, exam_day)
        check_exam_validity_window(date(2026, 12, 7), date(2027, 12, 7), exam_day)
        check_exam_validity_window(None, None, exam_day)
        # Without an exam day only the order of the two dates is checked.
        check_exam_validity_window(date(2020, 1, 1), date(2020, 12, 31))

    def test_f1_a_draft_of_the_exam_batch_refuses_reversed_dates(self):
        first, second = self._two_qualified(self.cos_position)
        with self.captureOnCommitCallbacks(execute=True):
            save_vacancy_exam_schedule(self.cos_position, self.secretariat, self._schedule_payload())
        today = timezone.localdate()
        rows = {
            first.case.id: {"general_score": "80", "technical_score": "85"},
            second.case.id: {"general_score": "70", "technical_score": "75"},
        }
        with self.assertRaisesMessage(ValueError, "cannot be earlier"):
            save_vacancy_exam_scores(
                self.cos_position,
                self.secretariat,
                rows,
                finalize=False,
                valid_from=today + timedelta(days=30),
                valid_until=today + timedelta(days=1),
            )
        self.assertFalse(ExamRecord.objects.filter(application__in=[first, second]).exists())

        save_vacancy_exam_scores(
            self.cos_position,
            self.secretariat,
            rows,
            finalize=False,
            valid_from=today,
            valid_until=today + timedelta(days=365),
        )
        self.assertEqual(ExamRecord.objects.filter(application__in=[first, second]).count(), 2)

    def test_f2_a_made_up_exam_outcome_is_refused(self):
        first, second = self._two_qualified(self.cos_position)
        with self.captureOnCommitCallbacks(execute=True):
            save_vacancy_exam_schedule(self.cos_position, self.secretariat, self._schedule_payload())
        with self.assertRaisesMessage(ValueError, "choose Completed, Absent or Waived"):
            save_vacancy_exam_scores(
                self.cos_position,
                self.secretariat,
                {
                    first.case.id: {
                        "exam_status": "cheated",
                        "general_score": "80",
                        "technical_score": "85",
                    }
                },
                finalize=False,
            )
        self.assertFalse(ExamRecord.objects.filter(application__in=[first, second]).exists())

    def _completion_form(self, application, **overrides):
        data = {
            "completion_reference": "APPT-001",
            "completion_date": timezone.localdate().isoformat(),
            "deadline": (timezone.localdate() + timedelta(days=14)).isoformat(),
            "announcement_reference": "",
            "announcement_date": "",
            "remarks": "",
        }
        data.update(overrides)
        return CompletionTrackingForm(
            data,
            instance=get_completion_record(application),
            application=application,
            actor=self.secretariat,
        )

    def test_f15_completion_dates_refuse_a_mistyped_year(self):
        application = self.make_selected_application(self.level1_position)
        for overrides, field, expected in (
            ({"completion_date": "2019-01-01"}, "completion_date", "before the application was submitted"),
            ({"completion_date": "2099-01-01"}, "completion_date", "more than a year from now"),
            ({"announcement_date": "2019-03-01"}, "announcement_date", "before the application was submitted"),
            ({"deadline": "2099-12-31"}, "deadline", "more than a year from now"),
        ):
            with self.subTest(overrides=overrides):
                form = self._completion_form(application, **overrides)
                self.assertFalse(form.is_valid())
                self.assertIn(expected, " ".join(form.errors[field]))
        self.assertTrue(self._completion_form(application).is_valid())

    def test_f15_a_requirement_cannot_be_received_before_the_application_existed(self):
        application = self.make_selected_application(self.level1_position)
        record = CompletionRecord(
            application=application, recruitment_case=application.case, tracked_by=self.secretariat
        )

        def formset(received_on):
            return CompletionRequirementFormSet(
                {
                    "completion_requirements-TOTAL_FORMS": "1",
                    "completion_requirements-INITIAL_FORMS": "0",
                    "completion_requirements-MIN_NUM_FORMS": "0",
                    "completion_requirements-MAX_NUM_FORMS": "1000",
                    "completion_requirements-0-item_label": "Medical certificate",
                    "completion_requirements-0-status": CompletionRequirement.RequirementStatus.COMPLETED,
                    "completion_requirements-0-completed_on": received_on,
                    "completion_requirements-0-notes": "",
                },
                instance=record,
                prefix="completion_requirements",
            )

        bad = formset("2019-01-01")
        self.assertFalse(bad.is_valid())
        self.assertIn(
            "before the application was submitted", " ".join(bad.forms[0].errors["completed_on"])
        )
        self.assertTrue(formset(timezone.localdate().isoformat()).is_valid())

    def test_f4_the_single_application_exam_form_uses_the_same_window_rule(self):
        application = self.make_application(self.cos_continuous_position)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        form = ExamRecordForm(
            {
                "exam_type": ExamRecord.ExamType.END_USER_ASSESSMENT,
                "exam_status": ExamRecord.ExamStatus.COMPLETED,
                "general_score": "80",
                "technical_score": "80",
                "exam_date": timezone.localdate().isoformat(),
                "administered_by": ExamRecord.AdministeredBy.END_USER,
                "valid_from": "2020-01-01",
                "valid_until": "2020-12-31",
                "exam_notes": "",
            },
            application=application,
        )
        self.assertFalse(form.is_valid())
        self.assertIn("before the exam itself", " ".join(form.errors["valid_until"]))


class PanelAndAccountTests(InterviewSessionHelpers, BaseRecruitmentTestCase):
    def _members(self, count):
        return [
            User.objects.create_user(
                username=f"panel-member-{index}",
                password="testpass123",
                email=f"panel.member.{index}@example.com",
                first_name="Panel",
                last_name=f"Member {index}",
                role=RecruitmentUser.Role.HRMPSB_MEMBER,
            )
            for index in range(count)
        ]

    def _policy_form(self, members):
        policy = get_office_policy()
        fields = [name for name in OfficePolicyForm.Meta.fields if name != "core_panel_members"]
        data = model_to_dict(policy, fields=fields)
        data["core_panel_members"] = [member.pk for member in members]
        return OfficePolicyForm(data, instance=policy)

    def test_f19_the_standing_panel_needs_three_members_or_none(self):
        members = self._members(3)
        for chosen in (members[:1], members[:2]):
            form = self._policy_form(chosen)
            self.assertFalse(form.is_valid())
            self.assertIn("at least 3 members", " ".join(form.errors["core_panel_members"]))
        self.assertTrue(self._policy_form(members).is_valid(), self._policy_form(members).errors)
        self.assertTrue(self._policy_form([]).is_valid())

    def test_f20_the_administrator_is_told_what_stops_when_an_account_is_switched_off(self):
        self.assertIn(
            "only active Appointing Authority", " ".join(account_leaving_notes(self.appointing))
        )
        client = Client()
        self.force_login_with_mfa(client, self.sysadmin)
        page = client.get(reverse("internal-user-detail", args=[self.appointing.pk]))
        self.assertContains(page, "is the only active Appointing Authority")

        response = client.post(
            reverse("internal-user-toggle-active", args=[self.appointing.pk]),
            {"next": "detail"},
            follow=True,
        )
        self.appointing.refresh_from_db()
        self.assertFalse(self.appointing.is_active)  # never refused: it may be a security step
        self.assertIn("is the only active Appointing Authority", _messages(response))

        # Switching it back on says nothing more.
        response = client.post(
            reverse("internal-user-toggle-active", args=[self.appointing.pk]),
            {"next": "detail"},
            follow=True,
        )
        self.assertNotIn("only active", _messages(response))

    def test_f20_a_second_holder_of_the_role_means_no_note(self):
        User.objects.create_user(
            username="appointing-two",
            password="testpass123",
            email="appointing.two@example.com",
            role=RecruitmentUser.Role.APPOINTING_AUTHORITY,
        )
        self.assertEqual(account_leaving_notes(self.appointing), [])

    def test_f20_the_standing_panel_note_counts_who_is_left(self):
        members = self._members(3)
        get_office_policy().core_panel_members.set(members)
        notes = " ".join(account_leaving_notes(members[0]))
        self.assertIn("standing HRMPSB panel", notes)
        self.assertIn("it has 2 members", notes)

    def _account_payload(self, user, **overrides):
        payload = {
            "first_name": user.first_name or "Panel",
            "last_name": user.last_name or "Member",
            "email": user.email,
            "username": user.username,
            "role": user.role,
            "office_name": user.office_name or "",
            "employee_id": user.employee_id or "",
            "is_active": "on",
        }
        payload.update(overrides)
        return payload

    def test_f20_a_member_with_ratings_in_an_open_interview_keeps_the_role(self):
        application = self._plantilla_session_awaiting_ratings()
        template = self.publish_competency_rating_sheet(application.position)
        save_interview_rating(
            application=application,
            actor=self.hrmpsb,
            cleaned_data={
                "competency_scores": {
                    competency: 3 for competency in template.competencies.all()
                },
                "rating_notes": "Interview responses addressed the competency requirements.",
                "justification": "Consistent competency performance recorded by the panel.",
            },
        )
        client = Client()
        self.force_login_with_mfa(client, self.sysadmin)
        response = client.post(
            reverse("internal-user-update", args=[self.hrmpsb.pk]),
            self._account_payload(self.hrmpsb, role=RecruitmentUser.Role.SECRETARIAT),
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("not finalized yet", " ".join(response.context["form"].errors["role"]))
        self.hrmpsb.refresh_from_db()
        self.assertEqual(self.hrmpsb.role, RecruitmentUser.Role.HRMPSB_MEMBER)

    def test_f20_a_role_change_says_what_stops(self):
        client = Client()
        self.force_login_with_mfa(client, self.sysadmin)
        response = client.post(
            reverse("internal-user-update", args=[self.hrm_chief.pk]),
            self._account_payload(self.hrm_chief, role=RecruitmentUser.Role.SECRETARIAT),
        )
        self.assertEqual(response.status_code, 302)
        self.hrm_chief.refresh_from_db()
        self.assertEqual(self.hrm_chief.role, RecruitmentUser.Role.SECRETARIAT)
        self.assertIn("is the only active HRM Chief", _messages(response))

    def test_f6_the_vacancy_panel_takes_only_members_from_the_list(self):
        posting = self.level1_position
        for sent in (["abc"], [str(self.secretariat.pk)], ["999999"]):
            with self.subTest(sent=sent):
                with self.assertRaisesMessage(ValueError, "from the list"):
                    set_vacancy_panel_end_users(posting, self.secretariat, sent)
        self.assertEqual(posting.panel_end_users.count(), 0)

        chosen = set_vacancy_panel_end_users(posting, self.secretariat, [str(self.hrmpsb.pk)])
        self.assertEqual(chosen, {self.hrmpsb.pk})

    def test_f7_the_same_competency_cannot_be_on_the_sheet_twice(self):
        template = create_competency_rating_template(self.level1_position, self.secretariat)
        existing = list(template.competencies.order_by("order"))
        data = {
            "competencies-TOTAL_FORMS": str(len(existing) + 1),
            "competencies-INITIAL_FORMS": str(len(existing)),
            "competencies-MIN_NUM_FORMS": "0",
            "competencies-MAX_NUM_FORMS": "1000",
        }
        for index, competency in enumerate(existing):
            data[f"competencies-{index}-id"] = str(competency.id)
            data[f"competencies-{index}-group"] = competency.group
            data[f"competencies-{index}-name"] = competency.name
            data[f"competencies-{index}-weight"] = "1.00"
        new_index = len(existing)
        data[f"competencies-{new_index}-id"] = ""
        data[f"competencies-{new_index}-group"] = CompetencyDefinition.Group.TECHNICAL
        data[f"competencies-{new_index}-weight"] = "1.00"

        data[f"competencies-{new_index}-name"] = f"  {existing[0].name.upper()} "
        formset = CompetencyDefinitionFormSet(data, instance=template)
        self.assertFalse(formset.is_valid())
        self.assertIn("already on the rating sheet", " ".join(formset.forms[new_index].errors["name"]))

        data[f"competencies-{new_index}-name"] = "Data Recording and Reporting"
        self.assertTrue(CompetencyDefinitionFormSet(data, instance=template).is_valid())


class SmallFaultTests(BaseRecruitmentTestCase):
    def test_f5_a_contact_update_that_changes_nothing_is_refused(self):
        application = self.make_application(self.level1_position)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        application.refresh_from_db()
        # The number on file is written 0917…; typed again it is read as +63917….
        self.assertEqual(application.applicant_phone, "09171234567")
        with self.assertRaisesMessage(ValueError, "unchanged"):
            update_applicant_contact(
                application,
                self.secretariat,
                application.applicant_email,
                "0917 123 4567",
                "Nothing really changed.",
            )
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.APPLICANT_CONTACT_UPDATED).exists()
        )

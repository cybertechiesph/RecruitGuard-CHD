"""Error-proofing, second hunt (December 2026).

The first hunt left three areas untried: the COS pick pages, the HRM Chief's own path, and
the exports and audit filters; and it could not try two presses at the same instant. The
second hunt covered them and found twelve more faults, F23 to F34
(docs/error-proofing-2026-12.md). Each has its test here, named by its number.

Two presses at the same instant (F26) cannot be raced on the SQLite database the tests use.
What is tested here is that each guarded step takes the row lock, and that a pick sent from
a page that is out of date is refused. The race itself was run on PostgreSQL by hand; the
method is in the document.
"""

import inspect

from django.contrib.messages import get_messages
from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ..models import (
    AttendanceException,
    AuditLog,
    CosSelectionRound,
    NotificationLog,
    PositionPosting,
    RecruitmentApplication,
    RecruitmentCase,
    ScreeningRecord,
    WorkflowOverride,
)
from ..services import (
    ROUND_NOTE_LIMIT,
    candidates_not_yet_at_the_pick_message,
    close_cos_selection_round_short,
    cos_selection_state_token,
    exam_waiting_for_the_rest_note,
    get_pending_attendance_exception,
    open_cos_selection_round,
    record_application_withdrawal,
    reopen_recruitment_case,
    rescind_cos_vacancy_deliberation,
    rescind_final_selection,
    resolve_attendance_absence,
    return_car_for_reassessment,
    save_cos_vacancy_deliberation,
    save_interview_session,
    save_vacancy_cos_interview_ratings,
    save_vacancy_exam_schedule,
    vacancies_with_held_results,
    vacancy_exam_pool,
)
from .base import BaseRecruitmentTestCase, BatchExamHelpers, InterviewSessionHelpers


def _messages(response):
    """The notices of a response. After follow=True they are the ones the last page showed."""
    if getattr(response, "context", None) and "messages" in response.context:
        return " | ".join(str(message) for message in response.context["messages"])
    return " | ".join(str(message) for message in get_messages(response.wsgi_request))


class _CosStaging(BatchExamHelpers, InterviewSessionHelpers):
    """Moves a COS Level 1 application through its two passes (Secretariat, then HRM Chief)."""

    def _cos_submitted(self, position, suffix):
        return self._extra_submitted_application(position, suffix)

    def _cos_with_the_chief(self, application):
        """Through the Secretariat's screening and exam; now with the HRM Chief."""
        if application.case.current_stage == RecruitmentCase.Stage.SECRETARIAT_REVIEW:
            self.finalize_screening_for_current_stage(application, self.secretariat)
            self.finalize_exam_for_current_stage(application, self.secretariat)
            application.refresh_from_db()
        return application

    def _cos_at_the_interview(self, application):
        """The HRM Chief's screening and exam are done; the interview is next."""
        self._cos_with_the_chief(application)
        self.finalize_screening_for_current_stage(application, self.hrm_chief)
        self.finalize_exam_for_current_stage(application, self.hrm_chief)
        application.refresh_from_db()
        return application

    def _cos_at_the_pick(self, application):
        self._cos_at_the_interview(application)
        self.finalize_interview_for_current_stage(application, self.hrm_chief)
        application.refresh_from_db()
        return application

    def _close_at_screening(self, application):
        """Not qualified at the Secretariat's screening: closed, and reopenable."""
        self.finalize_screening_for_current_stage(
            application,
            self.secretariat,
            qualification_outcome=ScreeningRecord.QualificationOutcome.NOT_QUALIFIED,
        )
        application.refresh_from_db()
        case = application.case
        if not case.is_stage_locked:
            # The outcome alone does not close the application on every path; close it the
            # way the routing does.
            case.case_status = RecruitmentCase.CaseStatus.REJECTED
            case.is_stage_locked = True
            case.locked_stage = RecruitmentCase.Stage.SECRETARIAT_REVIEW
            case.save(
                update_fields=["case_status", "is_stage_locked", "locked_stage", "updated_at"]
            )
        application.refresh_from_db()
        return application


class CosPickWaitsForEveryoneTests(_CosStaging, BaseRecruitmentTestCase):
    """F23: a one-batch COS vacancy picks once, among everyone. The pick waits for a
    candidate who is still on the way, as the CAR does for Plantilla (F10)."""

    def _one_ready_one_given_another_interview(self):
        ready = self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        late = self._cos_at_the_interview(self._cos_submitted(self.cos_position, "2"))
        save_interview_session(
            application=late,
            actor=self.hrm_chief,
            cleaned_data=self.session_payload(),
            finalize=False,
        )
        self.finalize_applicant_pool_for_test(self.cos_position)
        with self.captureOnCommitCallbacks(execute=True):
            save_vacancy_cos_interview_ratings(
                self.cos_position,
                self.hrm_chief,
                {late.case.id: {"attendance_outcome": "absent"}},
                finalize=True,
            )
        return ready, late

    def test_f23_the_pick_waits_while_an_absence_is_not_decided(self):
        ready, late = self._one_ready_one_given_another_interview()
        self.assertIsNotNone(get_pending_attendance_exception(late))

        with self.assertRaisesMessage(ValueError, "the office has not decided yet"):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, ready.case.id, "Chosen.", finalize=True
            )
        self.assertFalse(CosSelectionRound.objects.filter(recruitment_entry=self.cos_position).exists())

    def test_f23_the_pick_waits_for_a_candidate_given_another_interview(self):
        ready, late = self._one_ready_one_given_another_interview()
        self.file_letter_of_intent(get_pending_attendance_exception(late), self.hrm_chief)
        resolve_attendance_absence(
            get_pending_attendance_exception(late),
            self.hrm_chief,
            AttendanceException.Outcome.RESCHEDULED,
            "Letter of intent received; another interview is set.",
        )

        message = candidates_not_yet_at_the_pick_message(self.cos_position)
        self.assertIn(late.applicant_display_name, message)
        self.assertIn("waiting to be interviewed again", message)
        # Neither a draft nor the final pick goes ahead without the candidate.
        for finalize in (False, True):
            with self.assertRaisesMessage(ValueError, "not reached this step yet"):
                save_cos_vacancy_deliberation(
                    self.cos_position, self.hrm_chief, ready.case.id, "Chosen.", finalize=finalize
                )

        # The page says so in place of the form.
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.get(reverse("vacancy-batch-cos-deliberation", args=[self.cos_position.pk]))
        self.assertContains(response, "The pick has to wait.")
        self.assertNotContains(response, 'id="cosDelibForm"')

        # Once the candidate is interviewed, the pick is made among both, and nobody is
        # left behind: the one not picked is closed with the round.
        self.finalize_interview_for_current_stage(late, self.hrm_chief)
        self.assertEqual(candidates_not_yet_at_the_pick_message(self.cos_position), "")
        with self.captureOnCommitCallbacks(execute=True):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, ready.case.id, "Chosen.", finalize=True
            )
        late.refresh_from_db()
        self.assertNotEqual(late.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)

    def test_f23_an_open_pool_does_not_wait_for_newer_applicants(self):
        position = self.cos_continuous_position
        ready = self._cos_at_the_pick(self._cos_submitted(position, "1"))
        newer = self._cos_submitted(position, "2")  # still at the Secretariat's screening

        self.assertEqual(candidates_not_yet_at_the_pick_message(position), "")
        with self.captureOnCommitCallbacks(execute=True):
            pick = save_cos_vacancy_deliberation(
                position, self.hrm_chief, ready.case.id, "Chosen.", finalize=True
            )
        self.assertTrue(pick.is_finalized)
        # The newer applicant was never compared: still active, told nothing, and free to
        # join the next round.
        newer.refresh_from_db()
        self.assertEqual(newer.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)
        self.assertFalse(
            NotificationLog.objects.filter(
                application=newer,
                notification_type=NotificationLog.NotificationType.NON_SELECTED_APPLICANT,
            ).exists()
        )


class LetterBeforeReschedulingTests(_CosStaging, BaseRecruitmentTestCase):
    """Office decision (December 2026), question 1 of the first hunt: a candidate who missed
    the exam or the interview is rescheduled only with a letter of intent on file."""

    def _absent_from_the_interview(self):
        application = self._cos_at_the_interview(self._cos_submitted(self.cos_position, "1"))
        save_interview_session(
            application=application,
            actor=self.hrm_chief,
            cleaned_data=self.session_payload(),
            finalize=False,
        )
        self.finalize_applicant_pool_for_test(self.cos_position)
        with self.captureOnCommitCallbacks(execute=True):
            save_vacancy_cos_interview_ratings(
                self.cos_position,
                self.hrm_chief,
                {application.case.id: {"attendance_outcome": "absent"}},
                finalize=True,
            )
        return application, get_pending_attendance_exception(application)

    def test_rescheduling_is_refused_until_the_letter_is_on_file(self):
        application, absence = self._absent_from_the_interview()

        with self.assertRaisesMessage(ValueError, "only on a letter of intent"):
            resolve_attendance_absence(
                absence, self.hrm_chief, AttendanceException.Outcome.RESCHEDULED, "She asked by phone."
            )
        absence.refresh_from_db()
        self.assertTrue(absence.is_pending)

        self.file_letter_of_intent(absence, self.hrm_chief)
        resolve_attendance_absence(
            absence, self.hrm_chief, AttendanceException.Outcome.RESCHEDULED, "Letter accepted."
        )
        absence.refresh_from_db()
        self.assertEqual(absence.outcome, AttendanceException.Outcome.RESCHEDULED)

    def test_ending_the_application_needs_no_letter(self):
        application, absence = self._absent_from_the_interview()
        with self.captureOnCommitCallbacks(execute=True):
            resolve_attendance_absence(
                absence, self.hrm_chief, AttendanceException.Outcome.TERMINAL, "No letter came."
            )
        application.refresh_from_db()
        self.assertEqual(application.status, RecruitmentApplication.Status.REJECTED)

    def test_the_page_says_the_letter_comes_first_and_refuses_the_press(self):
        application, absence = self._absent_from_the_interview()
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        page = client.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertContains(page, "data-letter-needed")
        self.assertContains(page, "file the letter of intent first")

        response = client.post(
            reverse("attendance-exception-manage", args=[application.pk, absence.pk]),
            {
                "operation": "decide",
                "outcome": AttendanceException.Outcome.RESCHEDULED,
                "reason": "She asked by phone.",
            },
            follow=True,
        )
        self.assertIn("only on a letter of intent", _messages(response))
        absence.refresh_from_db()
        self.assertTrue(absence.is_pending)

        # With the letter on file the note is gone and the choice reads as before.
        self.file_letter_of_intent(absence, self.hrm_chief)
        page = client.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertNotContains(page, "data-letter-needed")
        self.assertNotContains(page, "file the letter of intent first")


class OpenPoolExamTests(_CosStaging, BaseRecruitmentTestCase):
    """F24 and F29: who the exam page serves when a vacancy's applications are split between
    the Secretariat and the HRM Chief."""

    def test_f24_a_newer_applicant_does_not_shut_the_chief_out_of_the_exam(self):
        position = self.cos_continuous_position
        earlier = self._cos_with_the_chief(self._cos_submitted(position, "1"))
        self.finalize_screening_for_current_stage(earlier, self.hrm_chief)
        newer = self._cos_submitted(position, "2")  # with the Secretariat, not screened yet
        self.assertEqual(newer.case.current_stage, RecruitmentCase.Stage.SECRETARIAT_REVIEW)

        # Each office works the batch at its own step.
        self.assertEqual(vacancy_exam_pool(position, actor=self.hrm_chief), [earlier])
        self.assertEqual(vacancy_exam_pool(position, actor=self.secretariat), [])
        with self.captureOnCommitCallbacks(execute=True):
            scheduled = save_vacancy_exam_schedule(position, self.hrm_chief, self._schedule_payload())
        self.assertEqual(scheduled, [earlier])

        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.get(reverse("vacancy-batch-exam", args=[position.pk]))
        self.assertEqual(response.status_code, 200)

        # The Secretariat's own batch is untouched by it.
        self.finalize_screening_for_current_stage(newer, self.secretariat)
        self.assertEqual(vacancy_exam_pool(position, actor=self.secretariat), [newer])
        self.assertEqual(vacancy_exam_pool(position, actor=self.hrm_chief), [earlier])

    def test_f29_the_chief_is_told_who_a_one_batch_exam_is_waiting_for(self):
        earlier = self._cos_with_the_chief(self._cos_submitted(self.cos_position, "1"))
        self.finalize_screening_for_current_stage(earlier, self.hrm_chief)
        behind = self._cos_submitted(self.cos_position, "2")  # still with the Secretariat

        # One batch takes the exam together, so it waits; but it now says for whom.
        self.assertEqual(vacancy_exam_pool(self.cos_position, actor=self.hrm_chief), [])
        note = exam_waiting_for_the_rest_note(self.cos_position, self.hrm_chief)
        self.assertIn("still with the Secretariat", note)
        self.assertIn(behind.applicant_display_name, note)
        self.assertEqual(exam_waiting_for_the_rest_note(self.cos_position, self.secretariat), "")

        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.get(
            reverse("vacancy-batch-exam", args=[self.cos_position.pk]), follow=True
        )
        self.assertIn("still with the Secretariat", _messages(response))
        self.assertContains(response, "The exam of this batch is waiting.")


class ReopenAfterTheComparisonTests(_CosStaging, BaseRecruitmentTestCase):
    """F25: an application closed before its vacancy's comparison does not come back into a
    comparison that is already final without it."""

    def test_f25_no_reopen_into_a_final_car_until_the_car_is_returned(self):
        left_out = self._close_at_screening(self._cos_submitted(self.level1_position, "9"))
        applications, _report = self.prepare_ranked_level1_car(2)

        with self.assertRaisesMessage(ValueError, "return the CAR first"):
            reopen_recruitment_case(left_out, self.hrm_chief, "Appeal granted.")
        left_out.refresh_from_db()
        self.assertTrue(left_out.case.is_stage_locked)

        with self.captureOnCommitCallbacks(execute=True):
            return_car_for_reassessment(applications[0], self.appointing, "Assess again.")
        reopen_recruitment_case(left_out, self.hrm_chief, "Appeal granted.")
        left_out.refresh_from_db()
        self.assertFalse(left_out.case.is_stage_locked)

    def test_f25_no_reopen_into_a_one_batch_selection_already_made(self):
        left_out = self._close_at_screening(self._cos_submitted(self.cos_position, "9"))
        winner = self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        with self.captureOnCommitCallbacks(execute=True):
            pick = save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, winner.case.id, "Chosen.", finalize=True
            )
            rescind_cos_vacancy_deliberation(pick, self.hrm_chief, "Declined the offer.")

        # The replacement is chosen among those who competed; nobody else joins now.
        with self.assertRaisesMessage(ValueError, "took no part in"):
            reopen_recruitment_case(left_out, self.hrm_chief, "Appeal granted.")

    def test_f25_a_reopened_applicant_joins_a_round_that_holds_only_a_draft(self):
        left_out = self._close_at_screening(self._cos_submitted(self.cos_position, "9"))
        ready = self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        save_cos_vacancy_deliberation(self.cos_position, self.hrm_chief, ready.case.id, "Draft.")

        reopen_recruitment_case(left_out, self.hrm_chief, "Appeal granted.")
        left_out.refresh_from_db()
        with self.assertRaisesMessage(ValueError, "not reached this step yet"):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, ready.case.id, "Chosen.", finalize=True
            )

        self.finalize_screening_for_current_stage(left_out, self.secretariat)
        self.finalize_exam_for_current_stage(left_out, self.secretariat)
        left_out.refresh_from_db()
        self._cos_at_the_pick(left_out)
        with self.captureOnCommitCallbacks(execute=True):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, ready.case.id, "Chosen.", finalize=True
            )
        selection_round = CosSelectionRound.objects.get(recruitment_entry=self.cos_position)
        self.assertTrue(selection_round.members.filter(recruitment_case=left_out.case).exists())
        left_out.refresh_from_db()
        self.assertNotEqual(left_out.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)

    def test_f32_the_applicant_is_told_when_a_withdrawn_application_is_opened_again(self):
        application = self._cos_submitted(self.level1_position, "1")
        with self.captureOnCommitCallbacks(execute=True):
            record_application_withdrawal(application, self.secretariat, "Asked by email.")
        mail.outbox.clear()

        with self.captureOnCommitCallbacks(execute=True):
            reopen_recruitment_case(application, self.hrm_chief, "Withdrawal recorded by mistake.")

        self.assertTrue(
            NotificationLog.objects.filter(
                application=application,
                notification_type=NotificationLog.NotificationType.APPLICATION_REOPENED,
            ).exists()
        )
        self.assertTrue(any("is open again" in message.subject for message in mail.outbox))

    def test_f32_other_reopens_send_the_applicant_nothing(self):
        application = self._close_at_screening(self._cos_submitted(self.level1_position, "1"))
        with self.captureOnCommitCallbacks(execute=True):
            reopen_recruitment_case(application, self.hrm_chief, "Appeal granted.")
        self.assertFalse(
            NotificationLog.objects.filter(
                notification_type=NotificationLog.NotificationType.APPLICATION_REOPENED
            ).exists()
        )


class SameInstantTests(_CosStaging, BaseRecruitmentTestCase):
    """F26: what can be tested without a second database connection."""

    def test_f26_each_guarded_step_takes_the_row_lock(self):
        for step in (
            open_cos_selection_round,
            save_cos_vacancy_deliberation,
            close_cos_selection_round_short,
            reopen_recruitment_case,
            record_application_withdrawal,
            return_car_for_reassessment,
        ):
            self.assertTrue(getattr(step, "locks_workflow_row", False), step.__name__)
        # These three are called with a record, not an application or a vacancy: they take
        # the lock themselves and read their record again before the "already done" check.
        for step, lock in (
            (rescind_cos_vacancy_deliberation, "lock_vacancy_row"),
            (rescind_final_selection, "lock_vacancy_row"),
            (resolve_attendance_absence, "lock_case_row"),
        ):
            source = inspect.getsource(step)
            self.assertIn(lock, source, step.__name__)
            self.assertLess(
                source.index(lock), source.index("refresh_from_db"), step.__name__
            )

    def test_f26_a_pick_from_a_page_that_is_out_of_date_is_refused(self):
        position = self.cos_continuous_position
        first = self._cos_at_the_pick(self._cos_submitted(position, "1"))
        second = self._cos_at_the_pick(self._cos_submitted(position, "2"))
        open_cos_selection_round(position, self.hrm_chief, slot_count=1)
        page_state = cos_selection_state_token(position)

        with self.captureOnCommitCallbacks(execute=True):
            save_cos_vacancy_deliberation(
                position, self.hrm_chief, first.case.id, "Chosen.",
                finalize=True, expected_state=page_state,
            )
        # The second press carries what the page showed before the first one landed. On an
        # open pool it used to open round 2 and select a second person for a one-slot need.
        with self.assertRaisesMessage(ValueError, "changed while this page was open"):
            save_cos_vacancy_deliberation(
                position, self.hrm_chief, second.case.id, "Chosen.",
                finalize=True, expected_state=page_state,
            )
        self.assertEqual(CosSelectionRound.objects.filter(recruitment_entry=position).count(), 1)
        second.refresh_from_db()
        self.assertEqual(second.case.case_status, RecruitmentCase.CaseStatus.ACTIVE)

    def test_f26_the_page_sends_the_state_it_showed(self):
        position = self.cos_continuous_position
        first = self._cos_at_the_pick(self._cos_submitted(position, "1"))
        second = self._cos_at_the_pick(self._cos_submitted(position, "2"))
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        url = reverse("vacancy-batch-cos-deliberation", args=[position.pk])
        page_state = client.get(url).context["selection_state"]

        client.post(
            url,
            {"operation": "finalize", "chosen_case": first.case.id, "selection_state": page_state},
        )
        response = client.post(
            url,
            {"operation": "finalize", "chosen_case": second.case.id, "selection_state": page_state},
            follow=True,
        )
        self.assertIn("changed while this page was open", _messages(response))
        self.assertEqual(CosSelectionRound.objects.filter(recruitment_entry=position).count(), 1)

    def test_f26_saving_a_draft_twice_is_harmless(self):
        ready = self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        page_state = cos_selection_state_token(self.cos_position)
        for _press in range(2):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, ready.case.id, "Draft.",
                expected_state=page_state,
            )
        selection_round = CosSelectionRound.objects.get(recruitment_entry=self.cos_position)
        self.assertEqual(selection_round.picks.count(), 1)


class CosPickPageTests(_CosStaging, BaseRecruitmentTestCase):
    def test_f27_the_pick_page_is_closed_to_roles_with_no_part_in_the_vacancy(self):
        self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        url = reverse("vacancy-batch-cos-deliberation", args=[self.cos_position.pk])

        for outsider in (self.hrmpsb, self.appointing):
            client = Client()
            self.force_login_with_mfa(client, outsider)
            self.assertEqual(client.get(url).status_code, 404, outsider.role)
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        self.assertEqual(client.get(url).status_code, 200)

    def test_f31_someone_already_picked_is_not_offered_or_pre_filled_again(self):
        position = self.cos_continuous_position
        first = self._cos_at_the_pick(self._cos_submitted(position, "1"))
        second = self._cos_at_the_pick(self._cos_submitted(position, "2"))
        open_cos_selection_round(position, self.hrm_chief, slot_count=2)
        with self.captureOnCommitCallbacks(execute=True):
            save_cos_vacancy_deliberation(
                position, self.hrm_chief, first.case.id, "Notes about the first pick.", finalize=True
            )

        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.get(reverse("vacancy-batch-cos-deliberation", args=[position.pk]))
        self.assertEqual(
            [candidate["case_id"] for candidate in response.context["candidates"]],
            [second.case.id],
        )
        self.assertIsNone(response.context["pick"])
        self.assertEqual(response.context["round_member_count"], 2)
        # The first pick's notes are shown once, beside the name, and not in the box for
        # the next pick.
        self.assertContains(response, "Notes about the first pick.", count=1)

    def test_f34_the_note_on_a_round_has_a_limit(self):
        position = self.cos_continuous_position
        self._cos_at_the_pick(self._cos_submitted(position, "1"))
        with self.assertRaisesMessage(ValueError, f"{ROUND_NOTE_LIMIT} characters or fewer"):
            open_cos_selection_round(
                position, self.hrm_chief, notes="x" * (ROUND_NOTE_LIMIT + 1)
            )
        self.assertFalse(CosSelectionRound.objects.filter(recruitment_entry=position).exists())

    def test_f34_a_take_back_names_the_box_that_is_wrong(self):
        winner = self._cos_at_the_pick(self._cos_submitted(self.cos_position, "1"))
        with self.captureOnCommitCallbacks(execute=True):
            save_cos_vacancy_deliberation(
                self.cos_position, self.hrm_chief, winner.case.id, "Chosen.", finalize=True
            )
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.post(
            reverse("cos-pick-rescind", args=[winner.pk]),
            {"reason": "Declined the offer.", "reference": "r" * 300},
            follow=True,
        )
        notices = _messages(response)
        self.assertIn("Supporting authority or reference", notices)
        self.assertNotIn("Record why", notices)


class AuditFilterTests(BatchExamHelpers, BaseRecruitmentTestCase):
    """F28 and F33: a filter that is not valid is named, and never widens a report."""

    def setUp(self):
        super().setUp()
        application = self._submit(self.make_application(self.level1_position), self.applicant)
        self.finalize_screening_for_current_stage(application, self.secretariat)
        self.client = Client()
        self.force_login_with_mfa(self.client, self.sysadmin)

    def test_f28_one_bad_filter_no_longer_drops_the_others(self):
        everything = self.client.get(reverse("audit-log-list")).context["result_count"]
        response = self.client.get(
            reverse("audit-log-list"), {"actor_role": "secretariat", "date_from": "not-a-date"}
        )

        self.assertEqual(response.context["filter_problems"], ["From: Enter a valid date."])
        self.assertContains(response, "left out")
        self.assertTrue(response.context["audit_logs"])
        self.assertTrue(
            all(entry.actor_role == "secretariat" for entry in response.context["audit_logs"])
        )
        self.assertLess(response.context["result_count"], everything)

    def test_f28_no_report_is_made_while_a_filter_is_not_valid(self):
        for name in ("audit-log-export-csv", "audit-log-report"):
            before = AuditLog.objects.filter(action=AuditLog.Action.EXPORT_GENERATED).count()
            response = self.client.get(
                reverse(name), {"actor_role": "secretariat", "date_from": "not-a-date"}, follow=True
            )
            self.assertEqual(response.redirect_chain[0][0].split("?")[0], reverse("audit-log-list"))
            self.assertIn("The report was not made", _messages(response))
            self.assertEqual(
                AuditLog.objects.filter(action=AuditLog.Action.EXPORT_GENERATED).count(), before
            )
        # With valid filters the report is made as before.
        response = self.client.get(reverse("audit-log-export-csv"), {"actor_role": "secretariat"})
        self.assertEqual(response["Content-Type"], "text/csv")

    def test_f33_from_after_to_is_said_out_loud(self):
        today = timezone.localdate()
        response = self.client.get(
            reverse("audit-log-list"),
            {"date_from": today.isoformat(), "date_to": today.replace(day=1).isoformat()}
            if today.day > 1
            else {"date_from": today.replace(day=2).isoformat(), "date_to": today.isoformat()},
        )
        self.assertEqual(
            response.context["filter_problems"], ['To: This date is before the "From" date.']
        )


class SmallFaultTests(BatchExamHelpers, BaseRecruitmentTestCase):
    def test_f30_one_application_cannot_be_lent_on_its_own(self):
        application = self._submit(self.make_application(self.level2_position), self.applicant)
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        response = client.post(
            reverse("workflow-override", kwargs={"pk": application.pk}),
            {"reason": "Lend just this one."},
            follow=True,
        )
        self.assertIn("can't be lent on its own", _messages(response))
        self.assertFalse(WorkflowOverride.objects.filter(application=application).exists())
        application.refresh_from_db()
        self.assertEqual(application.current_handler_role, self.hrm_chief.role)

    def test_f34_a_page_number_that_is_not_a_number_shows_the_first_page(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        for name in ("workflow-closed", "workflow-queue"):
            for page in ("abc", "9999"):
                response = client.get(reverse(name), {"page": page})
                self.assertEqual(response.status_code, 200, f"{name} page={page}")

    def test_f34_results_waiting_leave_out_a_vacancy_the_staff_member_applied_for(self):
        application = self._submit(self.make_application(self.level1_position), self.applicant)
        RecruitmentApplication.objects.filter(pk=application.pk).update(
            status=RecruitmentApplication.Status.REJECTED, result_held_at=timezone.now()
        )
        self.assertEqual(len(vacancies_with_held_results(self.secretariat)), 1)

        own = self._extra_submitted_application(self.level1_position, "7")
        RecruitmentApplication.objects.filter(pk=own.pk).update(
            applicant_email=self.secretariat.email
        )
        self.assertTrue(self.secretariat.email)
        self.assertEqual(vacancies_with_held_results(self.secretariat), [])

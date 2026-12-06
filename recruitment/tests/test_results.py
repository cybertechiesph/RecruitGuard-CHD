"""Client fix (December 2026): the final results wait for the memo.

HRMU asked that a chosen applicant not be told at once "because they will make the memo first",
and the office decided: "They have to post the memo first before announcing anything." Recording
the final decision holds every result it settles; the office that owns the vacancy's level
confirms the memo is posted and sends them all at once.
"""

from datetime import timedelta

from django.core import mail
from django.test import Client
from django.urls import reverse
from django.utils import timezone

from ..forms import CompletionTrackingForm
from ..models import (
    AuditLog,
    Notification,
    NotificationLog,
    RecruitmentApplication,
    RecruitmentUser,
    ResultRelease,
)
from ..notification_services import (
    RESULT_HELD_MESSAGE,
    send_requirement_checklist_notification,
    user_can_send_reminder_notification,
    user_can_send_requirement_checklist_notification,
)
from ..services import (
    close_recruitment_case,
    held_results_for_entry,
    notify_results_ready,
    record_final_selection,
    rescind_final_selection,
    send_vacancy_results,
    user_can_close_case,
    user_can_send_results,
    vacancies_with_held_results,
)
from .base import BaseRecruitmentTestCase


RESULT_EMAIL_TYPES = (
    NotificationLog.NotificationType.SELECTED_APPLICANT,
    NotificationLog.NotificationType.NON_SELECTED_APPLICANT,
)


class ResultsWaitForTheMemoTests(BaseRecruitmentTestCase):
    def _select_rank_one(self, candidate_count=3):
        applications, report = self.prepare_ranked_level1_car(candidate_count)
        mail.outbox.clear()
        with self.captureOnCommitCallbacks(execute=True):
            selection = record_final_selection(
                application=applications[0],
                actor=self.appointing,
                cleaned_data={
                    "selected_item": report.items.get(recruitment_case=applications[0].case),
                    "decision_notes": "Selected the board's recommended applicant.",
                },
            )
        for application in applications:
            application.refresh_from_db()
        return applications, selection

    def _status_page(self, application):
        return self.applicant_status_verified_client(application).get(
            reverse("applicant-status-link", kwargs={"token": application.public_token})
        )

    def _staff_client(self, user):
        client = Client()
        self.force_login_with_mfa(client, user)
        return client

    def _result_emails(self, applications):
        return NotificationLog.objects.filter(
            application__in=applications, notification_type__in=RESULT_EMAIL_TYPES
        )

    def test_the_final_selection_holds_every_result_and_emails_nobody(self):
        applications, _selection = self._select_rank_one()
        winner, others = applications[0], applications[1:]

        self.assertEqual(winner.status, RecruitmentApplication.Status.APPROVED)
        for application in applications:
            self.assertTrue(application.result_is_held)
            self.assertIsNone(application.result_sent_at)
        for application in others:
            self.assertEqual(application.status, RecruitmentApplication.Status.REJECTED)
        self.assertFalse(self._result_emails(applications).exists())
        applicant_emails = {application.applicant_email for application in applications}
        self.assertFalse([message for message in mail.outbox if set(message.to) & applicant_emails])
        # The selected applicant first, then the rest.
        self.assertEqual(
            [application.pk for application in held_results_for_entry(self.level1_position)][0],
            winner.pk,
        )
        self.assertEqual(len(held_results_for_entry(self.level1_position)), 3)

        # The status page keeps saying the final decision is in progress, for both outcomes.
        for application in applications:
            page = self._status_page(application)
            self.assertContains(page, "Under Processing")
            self.assertNotContains(page, "Congratulations")
            self.assertNotContains(page, "was not selected for this position")
            self.assertNotContains(page, "data-completion-checklist")

    def test_checklist_reminders_and_closing_wait_for_the_results(self):
        applications, _selection = self._select_rank_one(candidate_count=2)
        winner = applications[0]

        self.assertFalse(user_can_send_requirement_checklist_notification(self.secretariat, winner))
        self.assertFalse(user_can_send_reminder_notification(self.secretariat, winner))
        self.assertFalse(user_can_close_case(self.secretariat, winner))
        with self.assertRaisesMessage(ValueError, RESULT_HELD_MESSAGE):
            send_requirement_checklist_notification(winner, self.secretariat)
        with self.assertRaisesMessage(ValueError, "Post the memo and send the vacancy's results"):
            close_recruitment_case(winner, self.secretariat, "Tried to close before the memo.")
        response = self._staff_client(self.secretariat).post(
            reverse("notification-checklist", kwargs={"pk": winner.pk}), {}
        )
        self.assertEqual(response.status_code, 403)

        # The completion deadline says it should count from the send.
        form = CompletionTrackingForm(application=winner, actor=self.secretariat)
        self.assertIn("has not been told the result yet", form.fields["deadline"].help_text)

        self.send_results_for(self.level1_position)
        winner.refresh_from_db()
        self.assertTrue(user_can_send_reminder_notification(self.secretariat, winner))
        form = CompletionTrackingForm(application=winner, actor=self.secretariat)
        self.assertIn("when the applicant was told the result", form.fields["deadline"].help_text)
        self.assertEqual(
            form.fields["deadline"].initial,
            timezone.localdate(winner.result_sent_at) + timedelta(days=14),
        )

    def test_the_secretariat_sends_level1_results_after_confirming_the_memo(self):
        applications, _selection = self._select_rank_one()
        winner, others = applications[0], applications[1:]
        secretariat = self._staff_client(self.secretariat)
        results_url = reverse("vacancy-results", kwargs={"pk": self.level1_position.pk})

        # The vacancy console lists it for the office that sends it, and only for them.
        console = secretariat.get(reverse("vacancy-batches"))
        self.assertContains(console, "data-results-waiting-list")
        self.assertContains(console, results_url)
        self.assertNotContains(
            self._staff_client(self.hrm_chief).get(reverse("vacancy-batches")),
            "data-results-waiting-list",
        )

        page = secretariat.get(results_url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Send the results to 3 applicants")
        self.assertContains(page, 'data-held-result="approved"', count=1)
        self.assertContains(page, 'data-held-result="rejected"', count=2)

        # The memo has to be confirmed, and it can't be dated in the future.
        today = timezone.localdate()
        unticked = secretariat.post(results_url, {"memo_posted_on": today.isoformat()})
        self.assertEqual(unticked.status_code, 200)
        self.assertContains(unticked, "Post the memo first, then tick this box.")
        future = secretariat.post(
            results_url,
            {"memo_posted": "on", "memo_posted_on": (today + timedelta(days=1)).isoformat()},
        )
        self.assertContains(future, "can&#x27;t be later than today")
        self.assertFalse(ResultRelease.objects.exists())
        self.assertFalse(self._result_emails(applications).exists())

        with self.captureOnCommitCallbacks(execute=True):
            response = secretariat.post(
                results_url,
                {
                    "memo_posted": "on",
                    "memo_posted_on": today.isoformat(),
                    "memo_reference": "Memo No. 2026-118",
                },
            )
        self.assertRedirects(response, results_url)

        release = ResultRelease.objects.get()
        self.assertEqual(release.sent_by, self.secretariat)
        self.assertEqual(release.sent_by_role, RecruitmentUser.Role.SECRETARIAT)
        self.assertEqual(release.memo_posted_on, today)
        self.assertEqual(release.memo_reference, "Memo No. 2026-118")
        self.assertEqual((release.selected_count, release.not_selected_count), (1, 2))
        self.assertTrue(
            NotificationLog.objects.filter(
                application=winner,
                notification_type=NotificationLog.NotificationType.SELECTED_APPLICANT,
            ).exists()
        )
        for application in others:
            self.assertTrue(
                NotificationLog.objects.filter(
                    application=application,
                    notification_type=NotificationLog.NotificationType.NON_SELECTED_APPLICANT,
                ).exists()
            )
        for application in applications:
            application.refresh_from_db()
            self.assertFalse(application.result_is_held)
            self.assertIsNone(application.result_held_at)
            self.assertIsNotNone(application.result_sent_at)
            self.assertEqual(application.result_release, release)
            self.assertTrue(
                AuditLog.objects.filter(
                    application=application,
                    action=AuditLog.Action.RESULTS_SENT,
                    metadata__result_release_id=release.id,
                ).exists()
            )
        system_audit = AuditLog.objects.get(
            application__isnull=True, action=AuditLog.Action.RESULTS_SENT
        )
        self.assertEqual(
            sorted(system_audit.metadata["application_ids"]),
            sorted(application.pk for application in applications),
        )
        self.assertEqual(system_audit.metadata["selected_application_ids"], [winner.pk])
        self.assertEqual(system_audit.metadata["memo_reference"], "Memo No. 2026-118")

        # The applicants now see their result.
        self.assertContains(self._status_page(winner), "Congratulations")
        for application in others:
            self.assertContains(self._status_page(application), "was not selected for this position")

        # Nothing waits any more; the send stays on the page as history.
        after = secretariat.get(results_url)
        self.assertContains(after, "No results are waiting")
        self.assertContains(after, "data-results-history")
        self.assertContains(after, "Memo No. 2026-118")
        self.assertNotContains(secretariat.get(reverse("vacancy-batches")), "data-results-waiting-list")
        with self.assertRaisesMessage(ValueError, "There are no results waiting to be sent"):
            send_vacancy_results(self.level1_position, self.secretariat, memo_posted_on=today)

    def test_only_the_office_that_owns_the_level_can_send(self):
        level1 = self.level1_position
        self._select_rank_one(candidate_count=2)
        level1_url = reverse("vacancy-results", kwargs={"pk": level1.pk})
        for user in (self.hrm_chief, self.appointing, self.hrmpsb):
            self.assertFalse(user_can_send_results(user, level1))
            self.assertEqual(self._staff_client(user).get(level1_url).status_code, 404)
        with self.assertRaisesMessage(ValueError, "Only the Secretariat sends the results"):
            send_vacancy_results(level1, self.hrm_chief, memo_posted_on=timezone.localdate())
        self.assertEqual(vacancies_with_held_results(self.hrm_chief), [])
        anonymous = Client().get(level1_url)
        self.assertEqual(anonymous.status_code, 302)

        # Level 2: the HRM Chief sends, the Secretariat does not.
        application = self.make_selected_application(self.level2_position, send_results=False)
        self.assertTrue(application.result_is_held)
        level2_url = reverse("vacancy-results", kwargs={"pk": self.level2_position.pk})
        self.assertTrue(user_can_send_results(self.hrm_chief, self.level2_position))
        self.assertFalse(user_can_send_results(self.secretariat, self.level2_position))
        self.assertEqual(self._staff_client(self.secretariat).get(level2_url).status_code, 404)
        self.assertEqual(self._staff_client(self.hrm_chief).get(level2_url).status_code, 200)
        self.assertEqual(
            [group["entry"].pk for group in vacancies_with_held_results(self.hrm_chief)],
            [self.level2_position.pk],
        )
        release = self.send_results_for(self.level2_position)
        self.assertEqual(release.sent_by, self.hrm_chief)

    def test_taking_back_a_selection_before_the_results_are_sent_emails_nobody(self):
        applications, selection = self._select_rank_one(candidate_count=2)
        with self.captureOnCommitCallbacks(execute=True):
            _rescinded, restored = rescind_final_selection(
                selection,
                self.appointing,
                "The recorded selection must be reconsidered.",
            )
        self.assertEqual({application.pk for application in restored}, {a.pk for a in applications})
        for application in applications:
            application.refresh_from_db()
            self.assertIsNone(application.result_held_at)
            self.assertFalse(application.result_is_held)
        self.assertFalse(
            NotificationLog.objects.filter(
                application__in=applications,
                notification_type__in=(
                    *RESULT_EMAIL_TYPES,
                    NotificationLog.NotificationType.SELECTION_UNDER_REVIEW,
                ),
            ).exists()
        )
        self.assertEqual(held_results_for_entry(self.level1_position), [])
        self.assertEqual(vacancies_with_held_results(self.secretariat), [])

    def test_the_ready_to_send_reminder_comes_once_and_clears_on_send(self):
        self._select_rank_one(candidate_count=2)
        results_url = reverse("vacancy-results", kwargs={"pk": self.level1_position.pk})
        reminders = Notification.objects.filter(
            kind=Notification.Kind.RESULTS_READY, related_url=results_url
        )
        self.assertEqual(list(reminders.values_list("recipient", flat=True)), [self.secretariat.pk])
        notify_results_ready(self.level1_position)
        self.assertEqual(reminders.count(), 1)

        self.send_results_for(self.level1_position)
        self.assertFalse(reminders.filter(read_at__isnull=True).exists())

    def test_the_case_page_says_the_result_is_waiting_and_who_sends_it(self):
        applications, _selection = self._select_rank_one(candidate_count=2)
        winner = applications[0]
        detail_url = reverse("application-detail", kwargs={"pk": winner.pk})
        results_url = reverse("vacancy-results", kwargs={"pk": self.level1_position.pk})

        secretariat_page = self._staff_client(self.secretariat).get(detail_url)
        self.assertContains(secretariat_page, 'data-result-hold="held"')
        self.assertContains(secretariat_page, "The applicant has not been told the result yet")
        self.assertContains(secretariat_page, results_url)

        authority_page = self._staff_client(self.appointing).get(detail_url)
        self.assertContains(authority_page, 'data-result-hold="held"')
        self.assertContains(authority_page, "The Secretariat sends them.")
        self.assertNotContains(authority_page, results_url)

        self.send_results_for(self.level1_position, memo_reference="Memo No. 2026-120")
        sent_page = self._staff_client(self.secretariat).get(detail_url)
        self.assertContains(sent_page, 'data-result-hold="sent"')
        self.assertContains(sent_page, "Memo No. 2026-120")
        self.assertNotContains(sent_page, 'data-result-hold="held"')

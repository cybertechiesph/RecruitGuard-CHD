"""A staff member takes no part in a vacancy they applied for themselves (December 2026).

Access used to be by role only, and an applicant is always a separate account, so a
Secretariat, a panel member and the Appointing Authority could each screen, score, rate and
select an application that was their own. The rule (recruitment/services/access.py): an
account stays out of every vacancy for which an application was sent in with the account's
own email address.
"""

from django.test import Client
from django.urls import reverse

from ..models import AuditLog, RecruitmentApplication, RecruitmentUser
from ..services import (
    get_queue_for_user,
    own_application_vacancy_ids,
    submit_application,
    user_applied_to_vacancy,
    user_can_manage_screening,
    user_can_process_application,
    user_can_view_application,
)
from .base import BaseRecruitmentTestCase, BatchExamHelpers, User


class OwnApplicationTests(BatchExamHelpers, BaseRecruitmentTestCase):
    def _submitted(self, position, *, email=None):
        application = self.make_application(position)
        if email:
            RecruitmentApplication.objects.filter(pk=application.pk).update(applicant_email=email)
            application.refresh_from_db()
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        application.refresh_from_db()
        return application

    def _client(self, user):
        client = Client()
        self.force_login_with_mfa(client, user)
        return client

    def test_staff_cannot_open_or_screen_their_own_application(self):
        own = self._submitted(self.level1_position, email="Secretariat@Example.com")
        self.assertTrue(user_applied_to_vacancy(self.secretariat, self.level1_position))
        self.assertFalse(user_can_view_application(self.secretariat, own))
        self.assertFalse(user_can_process_application(self.secretariat, own))
        self.assertFalse(user_can_manage_screening(self.secretariat, own))
        self.assertNotIn(own, get_queue_for_user(self.secretariat))

        client = self._client(self.secretariat)
        page = client.get(reverse("application-detail", args=[own.pk]))
        self.assertEqual(page.status_code, 403)
        self.assertContains(page, "You applied for this vacancy", status_code=403)
        self.assertContains(page, "sent in with your own email address", status_code=403)

        response = client.post(
            reverse("screening-review", args=[own.pk]),
            {"operation": "finalize", "qualification_outcome": "qualified"},
        )
        self.assertEqual(response.status_code, 403)
        own.refresh_from_db()
        self.assertFalse(own.screening_records.filter(is_finalized=True).exists())

    def test_the_whole_vacancy_is_closed_to_them_not_only_their_own_application(self):
        self._submitted(self.level1_position, email=self.secretariat.email)
        competitor = self._extra_submitted_application(self.level1_position, "rival")
        self.assertFalse(user_can_view_application(self.secretariat, competitor))
        self.assertFalse(user_can_process_application(self.secretariat, competitor))

        client = self._client(self.secretariat)
        for url in (
            reverse("application-detail", args=[competitor.pk]),
            reverse("screening-review", args=[competitor.pk]),
            reverse("workflow-action", args=[competitor.pk]),
            reverse("vacancy-batch-detail", args=[self.level1_position.pk]),
            reverse("vacancy-batch-exam", args=[self.level1_position.pk]),
            reverse("vacancy-batch-interview", args=[self.level1_position.pk]),
            reverse("recruitment-entry-update", args=[self.level1_position.pk]),
            reverse("vacancy-assessment-weights", args=[self.level1_position.pk]),
        ):
            with self.subTest(url=url):
                self.assertEqual(client.get(url).status_code, 403)
                self.assertEqual(client.post(url, {}).status_code, 403)

    def test_other_vacancies_and_other_staff_are_not_affected(self):
        self._submitted(self.level1_position, email=self.secretariat.email)
        elsewhere = self._extra_submitted_application(self.cos_position, "cos")
        self.assertFalse(user_applied_to_vacancy(self.secretariat, self.cos_position))
        self.assertFalse(user_applied_to_vacancy(self.hrm_chief, self.level1_position))

        page = self._client(self.secretariat).get(
            reverse("recruitment-entry-update", args=[self.cos_position.pk])
        )
        self.assertEqual(page.status_code, 200)
        self.assertEqual(own_application_vacancy_ids(self.hrmpsb), frozenset())
        self.assertIsNotNone(elsewhere)

    def test_an_ordinary_application_changes_nothing(self):
        application = self._submitted(self.level1_position)
        self.assertEqual(own_application_vacancy_ids(self.secretariat), frozenset())
        self.assertTrue(user_can_view_application(self.secretariat, application))
        self.assertTrue(user_can_process_application(self.secretariat, application))
        self.assertIn(application, get_queue_for_user(self.secretariat))
        page = self._client(self.secretariat).get(
            reverse("application-detail", args=[application.pk])
        )
        self.assertEqual(page.status_code, 200)

    def test_a_draft_that_was_never_sent_does_not_count(self):
        draft = self.make_application(self.level1_position)
        RecruitmentApplication.objects.filter(pk=draft.pk).update(
            applicant_email=self.secretariat.email
        )
        self.assertFalse(user_applied_to_vacancy(self.secretariat, self.level1_position))

    def test_the_email_on_the_applicant_account_counts_too(self):
        self._submitted(self.level1_position)
        RecruitmentUser.objects.filter(pk=self.applicant.pk).update(email="HRMPSB@example.com")
        self.assertTrue(user_applied_to_vacancy(self.hrmpsb, self.level1_position))

    def test_every_role_is_kept_out(self):
        application = self._submitted(self.level1_position)
        for staff in (self.hrm_chief, self.hrmpsb, self.appointing, self.sysadmin):
            with self.subTest(role=staff.role):
                RecruitmentApplication.objects.filter(pk=application.pk).update(
                    applicant_email=staff.email
                )
                self.assertTrue(user_applied_to_vacancy(staff, self.level1_position))
                self.assertFalse(user_can_view_application(staff, application))
                page = self._client(staff).get(
                    reverse("application-detail", args=[application.pk])
                )
                self.assertEqual(page.status_code, 403)
                self.assertContains(page, "You applied for this vacancy", status_code=403)

    def test_the_applicant_still_sees_their_own_application(self):
        application = self._submitted(self.level1_position, email=self.secretariat.email)
        self.assertEqual(own_application_vacancy_ids(self.applicant), frozenset())
        self.assertTrue(user_can_view_application(self.applicant, application))

    def test_a_refused_attempt_is_written_to_the_audit_log(self):
        own = self._submitted(self.level1_position, email=self.secretariat.email)
        self._client(self.secretariat).get(reverse("application-detail", args=[own.pk]))
        entry = AuditLog.objects.get(action=AuditLog.Action.OWN_APPLICATION_ACCESS_REFUSED)
        self.assertEqual(entry.actor, self.secretariat)
        self.assertEqual(entry.metadata["entry_code"], self.level1_position.job_code)
        self.assertEqual(entry.metadata["method"], "GET")
        self.assertIn(AuditLog.Action.OWN_APPLICATION_ACCESS_REFUSED, AuditLog.SENSITIVE_ACTIONS)

    def test_someone_not_signed_in_is_sent_to_sign_in_as_before(self):
        own = self._submitted(self.level1_position, email=self.secretariat.email)
        response = Client().get(reverse("application-detail", args=[own.pk]))
        self.assertEqual(response.status_code, 302)
        self.assertIn(reverse("login"), response["Location"])
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.OWN_APPLICATION_ACCESS_REFUSED).exists()
        )

    def test_the_administrator_sees_which_vacancy_an_account_is_kept_out_of(self):
        self._submitted(self.level1_position, email=self.secretariat.email)
        client = self._client(self.sysadmin)
        page = client.get(reverse("internal-user-detail", args=[self.secretariat.pk]))
        self.assertContains(page, "data-own-application-note")
        self.assertContains(page, self.level1_position.vacancy_number)
        other = client.get(reverse("internal-user-detail", args=[self.hrm_chief.pk]))
        self.assertNotContains(other, "data-own-application-note")

    def test_a_new_staff_account_with_an_applicants_email_is_kept_out_at_once(self):
        application = self._submitted(self.level1_position)
        newcomer = User.objects.create_user(
            username="second-secretariat",
            password="testpass123",
            email=application.applicant_email.upper(),
            role=RecruitmentUser.Role.SECRETARIAT,
        )
        self.assertTrue(user_applied_to_vacancy(newcomer, self.level1_position))
        self.assertFalse(user_can_view_application(newcomer, application))
        self.assertTrue(user_can_view_application(self.secretariat, application))

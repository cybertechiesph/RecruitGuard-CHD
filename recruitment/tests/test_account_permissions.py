"""Client fix (December 2026): permissions per account, besides the role.

The IT department asked to be able to give one account a certain action, or stop it, without
changing its role. The System Administrator does it on the account's Permissions page; every
change needs a reason and is written to the audit log. An account nobody has touched works
exactly as before (recruitment/action_permissions.py)."""

from types import SimpleNamespace

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.test import Client
from django.urls import reverse

from .. import action_permissions
from ..models import AccountPermission, AuditLog, RecruitmentUser
from ..notification_services import user_can_email_applicants
from ..services import (
    cancel_recruitment_entry,
    clear_permission_changes_for_new_role,
    hand_off_vacancy_batch,
    save_account_permissions,
    send_vacancy_results,
    submit_application,
    user_can_export_application,
    user_can_lend_batches,
    user_can_manage_comparative_assessment_report,
    user_can_manage_completion,
    user_can_manage_exam,
    user_can_manage_screening,
    user_can_record_withdrawal,
    user_can_reopen_case,
    user_can_send_results,
    user_can_update_applicant_contact,
    vacancies_with_held_results,
)
from ..services.common import EXPORT_ROLES, SCREENING_REVIEW_ROLES
from ..services.completion import COMPLETION_REVIEW_ROLES
from ..services.entries import ENTRY_MANAGER_ROLES
from ..services.exam import EXAM_REVIEW_ROLES
from ..services.reopen import CASE_REOPEN_ROLES
from .base import BaseRecruitmentTestCase, BatchExamHelpers


User = get_user_model()
Role = RecruitmentUser.Role
INTERNAL_ROLES = (
    Role.SECRETARIAT,
    Role.HRM_CHIEF,
    Role.HRMPSB_MEMBER,
    Role.APPOINTING_AUTHORITY,
    Role.SYSTEM_ADMIN,
)


def fresh(user):
    """The account as saved now (permission checks are read once per user object)."""
    return User.objects.get(pk=user.pk)


class PermissionCatalogTests(BaseRecruitmentTestCase):
    def test_every_action_is_well_formed(self):
        group_keys = {group.key for group in action_permissions.GROUPS}
        keys = [action.key for action in action_permissions.ACTIONS]
        self.assertEqual(len(keys), len(set(keys)))
        for action in action_permissions.ACTIONS:
            with self.subTest(action=action.key):
                self.assertIn(action.group, group_keys)
                self.assertTrue(action.label and action.description)
                self.assertTrue(action.default_roles)
                self.assertLessEqual(set(action.default_roles), set(RecruitmentUser.internal_roles()))
                self.assertLessEqual(set(action.givable_roles), set(RecruitmentUser.internal_roles()))
                # Nobody is "given" what their role already has.
                self.assertFalse(set(action.default_roles) & set(action.givable_roles))
                self.assertLessEqual(set(action.fixed_roles), set(action.default_roles))
                # The panel and the final choice stay fixed: no action is given to them.
                self.assertNotIn(Role.HRMPSB_MEMBER, action.givable_roles)
                self.assertNotIn(Role.APPOINTING_AUTHORITY, action.givable_roles)

    def test_the_role_defaults_are_what_each_role_could_do_before(self):
        # The defaults must equal the role sets the workflow already used, so an account
        # nobody has touched works exactly as before.
        defaults = {
            action.key: set(action.default_roles) for action in action_permissions.ACTIONS
        }
        self.assertEqual(defaults["manage_vacancies"], set(ENTRY_MANAGER_ROLES))
        self.assertEqual(defaults["cancel_vacancies"], set(ENTRY_MANAGER_ROLES))
        self.assertEqual(defaults["screen_applications"], set(SCREENING_REVIEW_ROLES))
        self.assertEqual(defaults["run_exams"], set(EXAM_REVIEW_ROLES))
        self.assertEqual(defaults["track_completion"], set(COMPLETION_REVIEW_ROLES))
        self.assertEqual(defaults["reopen_steps"], set(CASE_REOPEN_ROLES))
        self.assertEqual(defaults["export_case_records"], set(EXPORT_ROLES))
        self.assertEqual(defaults["change_office_policy"], {Role.HRM_CHIEF})
        self.assertEqual(defaults["view_audit_log"], {Role.SYSTEM_ADMIN})
        self.assertEqual(
            defaults["manage_position_references"],
            {Role.SECRETARIAT, Role.HRM_CHIEF, Role.SYSTEM_ADMIN},
        )
        self.assertEqual(defaults["prepare_car"], {Role.SECRETARIAT})

    def test_an_untouched_account_follows_its_role(self):
        accounts = [self.secretariat, self.hrm_chief, self.hrmpsb, self.appointing, self.sysadmin]
        for account in accounts:
            for action in action_permissions.ACTIONS:
                with self.subTest(role=account.role, action=action.key):
                    self.assertEqual(
                        action_permissions.allows(account, action.key),
                        account.role in action.default_roles,
                    )
                    self.assertFalse(action_permissions.taken_away(account, action.key))

    def test_only_some_actions_can_be_given_to_another_role(self):
        self.assertEqual(
            [action.key for action in action_permissions.actions_for_role(Role.HRMPSB_MEMBER)],
            [],
        )
        self.assertEqual(
            [
                action.key
                for action in action_permissions.actions_for_role(Role.APPOINTING_AUTHORITY)
            ],
            ["export_case_records"],
        )
        self.assertEqual(
            [action.key for action in action_permissions.actions_for_role(Role.SYSTEM_ADMIN)],
            ["manage_position_references"],
        )
        secretariat_keys = {
            action.key for action in action_permissions.actions_for_role(Role.SECRETARIAT)
        }
        self.assertIn("change_office_policy", secretariat_keys)
        self.assertNotIn("reopen_steps", secretariat_keys)
        self.assertNotIn("view_audit_log", secretariat_keys)
        chief_keys = {action.key for action in action_permissions.actions_for_role(Role.HRM_CHIEF)}
        self.assertIn("view_audit_log", chief_keys)
        self.assertNotIn("prepare_car", chief_keys)


class PermissionsPageTests(BaseRecruitmentTestCase):
    def setUp(self):
        super().setUp()
        self.admin_client = Client()
        self.force_login_with_mfa(self.admin_client, self.sysadmin)

    def permissions_url(self, account):
        return reverse("internal-user-permissions", kwargs={"pk": account.pk})

    def payload(self, account, reason="", **changes):
        """The page's form as the administrator would send it: every switch as it is now,
        except the ones in ``changes``."""
        account = fresh(account)
        data = {"reason": reason}
        for action in action_permissions.actions_for_role(account.role):
            allowed = changes.get(action.key, action_permissions.allows(account, action.key))
            if allowed:
                data[f"allow_{action.key}"] = "on"
        return data

    def save(self, account, reason="", client=None, **changes):
        return (client or self.admin_client).post(
            self.permissions_url(account), self.payload(account, reason, **changes), follow=True
        )

    def test_only_the_system_administrator_opens_the_permissions_page(self):
        for user in (self.secretariat, self.hrm_chief, self.hrmpsb, self.appointing):
            with self.subTest(role=user.role):
                client = Client()
                self.force_login_with_mfa(client, user)
                self.assertEqual(client.get(self.permissions_url(self.secretariat)).status_code, 403)
                response = client.post(
                    self.permissions_url(self.secretariat),
                    {"reason": "Trying.", "allow_change_office_policy": "on"},
                )
                self.assertEqual(response.status_code, 403)
        self.assertFalse(AccountPermission.objects.exists())

        response = self.admin_client.get(self.permissions_url(self.secretariat))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-permission="screen_applications"')
        self.assertContains(response, 'data-permission="change_office_policy"')
        self.assertNotContains(response, 'data-permission="view_audit_log"')
        self.assertContains(response, "data-fixed-rules")
        self.assertNotContains(response, "data-own-permissions")

    def test_applicant_accounts_have_no_permissions_page(self):
        self.assertEqual(self.admin_client.get(self.permissions_url(self.applicant)).status_code, 404)

    def test_an_administrator_cannot_change_their_own_permissions(self):
        response = self.admin_client.get(self.permissions_url(self.sysadmin))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "data-own-permissions")
        self.assertContains(response, "disabled")
        self.assertNotContains(response, "Save permissions")

        response = self.save(
            self.sysadmin, "Removing my own access.", manage_position_references=False
        )
        self.assertContains(response, "You can&#x27;t change your own permissions")
        self.assertFalse(AccountPermission.objects.exists())
        with self.assertRaisesMessage(ValueError, "You can't change your own permissions"):
            save_account_permissions(
                self.sysadmin,
                self.sysadmin,
                {"manage_position_references": False},
                "Removing my own access.",
            )

    def test_taking_screening_away_stops_that_account_only(self):
        other_secretariat = User.objects.create_user(
            username="secretariat-two",
            password="testpass123",
            email="secretariat.two@example.com",
            role=Role.SECRETARIAT,
        )
        application = self.make_application(self.level1_position)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        application.refresh_from_db()
        self.assertTrue(user_can_manage_screening(fresh(self.secretariat), application))

        response = self.save(
            self.secretariat,
            "Moved to the records unit for now.",
            screen_applications=False,
        )

        self.assertContains(response, "took away “Screen applications”")
        change = AccountPermission.objects.get(account=self.secretariat)
        self.assertEqual(change.action, "screen_applications")
        self.assertEqual(change.effect, AccountPermission.Effect.TAKEN_AWAY)
        self.assertEqual(change.role, Role.SECRETARIAT)
        self.assertEqual(change.reason, "Moved to the records unit for now.")
        self.assertEqual(change.set_by, self.sysadmin)
        event = AuditLog.objects.get(action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED)
        self.assertEqual(event.actor, self.sysadmin)
        self.assertEqual(event.metadata["target_username"], self.secretariat.username)
        self.assertEqual(event.metadata["permission"], "screen_applications")
        self.assertEqual(event.metadata["change"], "taken_away")
        self.assertEqual(event.metadata["reason"], "Moved to the records unit for now.")
        self.assertFalse(event.metadata["now_allowed"])

        secretariat = fresh(self.secretariat)
        self.assertFalse(user_can_manage_screening(secretariat, application))
        self.assertTrue(user_can_manage_screening(other_secretariat, application))
        # The rest of the account is untouched, and the case still opens for reading.
        self.assertTrue(action_permissions.allows(secretariat, "run_exams"))
        client = Client()
        self.force_login_with_mfa(client, secretariat)
        response = client.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertEqual(response.status_code, 200)
        # The step says why it is read-only, not that it is "not yet available".
        self.assertContains(response, 'data-step-taken-away="screen_applications"')
        self.assertContains(response, "You can only read this step")
        self.assertNotContains(response, "Screening not yet available")
        other_client = Client()
        self.force_login_with_mfa(other_client, other_secretariat)
        response = other_client.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertNotContains(response, "data-step-taken-away")
        response = client.post(
            reverse("screening-review", kwargs={"pk": application.pk}),
            {"operation": "save"},
        )
        self.assertEqual(response.status_code, 403)
        with self.assertRaisesMessage(ValueError, action_permissions.TAKEN_AWAY_MESSAGE):
            self.finalize_screening_for_current_stage(application, secretariat)

    def test_every_change_needs_a_reason(self):
        response = self.save(self.secretariat, "", screen_applications=False)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Write why you are changing these permissions.")
        self.assertFalse(AccountPermission.objects.exists())
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED).exists()
        )
        with self.assertRaisesMessage(ValueError, "Write why you are changing these permissions."):
            save_account_permissions(
                self.secretariat, self.sysadmin, {"screen_applications": False}, "  "
            )

    def test_saving_with_nothing_changed_records_nothing(self):
        response = self.save(self.secretariat, "")
        self.assertContains(response, "Nothing changed.")
        self.assertFalse(AccountPermission.objects.exists())
        self.assertFalse(
            AuditLog.objects.filter(action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED).exists()
        )

    def test_putting_it_back_removes_the_change(self):
        self.save(self.secretariat, "Covering the records unit.", run_exams=False)
        self.assertTrue(AccountPermission.objects.filter(account=self.secretariat).exists())

        response = self.save(self.secretariat, "Back on the exam team.", run_exams=True)

        self.assertContains(response, "“Run the exam” is back to the usual")
        self.assertFalse(AccountPermission.objects.filter(account=self.secretariat).exists())
        self.assertTrue(action_permissions.allows(fresh(self.secretariat), "run_exams"))
        changes = list(
            AuditLog.objects.filter(action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED)
            .order_by("created_at", "id")
            .values_list("metadata__change", flat=True)
        )
        self.assertEqual(changes, ["taken_away", "back_to_usual"])

    def test_a_role_cannot_be_given_what_it_may_not_have(self):
        with self.assertRaisesMessage(ValueError, "can't be changed for this account's role"):
            save_account_permissions(
                self.hrmpsb, self.sysadmin, {"screen_applications": True}, "Helping out."
            )
        with self.assertRaisesMessage(ValueError, "can't be changed for this account's role"):
            save_account_permissions(
                self.secretariat, self.sysadmin, {"reopen_steps": True}, "Helping out."
            )
        with self.assertRaisesMessage(ValueError, "can't be changed for this account's role"):
            save_account_permissions(
                self.secretariat, self.sysadmin, {"no_such_action": True}, "Helping out."
            )
        # A switch the page does not show is ignored if someone adds it to the form.
        response = self.admin_client.post(
            self.permissions_url(self.hrmpsb),
            {"reason": "Helping out.", "allow_screen_applications": "on"},
            follow=True,
        )
        self.assertContains(response, "data-nothing-to-change")
        self.assertContains(response, "Nothing changed.")
        self.assertFalse(AccountPermission.objects.exists())
        self.assertFalse(action_permissions.allows(fresh(self.hrmpsb), "screen_applications"))

    def test_the_office_policy_can_be_given_to_a_secretariat_account(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        self.assertEqual(client.get(reverse("office-policy")).status_code, 403)
        self.assertNotContains(client.get(reverse("dashboard"), follow=True), reverse("office-policy"))

        response = self.save(
            self.secretariat,
            "Acting HRM Chief while the Chief is on leave.",
            change_office_policy=True,
        )

        self.assertContains(response, "gave “Change the Office Policy”")
        self.assertEqual(
            AccountPermission.objects.get(account=self.secretariat).effect,
            AccountPermission.Effect.GIVEN,
        )
        self.assertEqual(client.get(reverse("office-policy")).status_code, 200)
        self.assertContains(client.get(reverse("dashboard"), follow=True), reverse("office-policy"))

    def test_the_office_policy_can_be_taken_from_the_hrm_chief(self):
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        self.assertEqual(client.get(reverse("office-policy")).status_code, 200)

        self.save(self.hrm_chief, "The policy is frozen until the audit ends.", change_office_policy=False)

        self.assertEqual(client.get(reverse("office-policy")).status_code, 403)
        self.assertEqual(client.post(reverse("office-policy"), {}).status_code, 403)
        self.assertNotContains(client.get(reverse("dashboard"), follow=True), reverse("office-policy"))

    def test_the_audit_log_can_be_given_to_the_hrm_chief(self):
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        self.assertEqual(client.get(reverse("audit-log-list")).status_code, 403)

        self.save(self.hrm_chief, "The Chief reviews the office's activity monthly.", view_audit_log=True)

        self.assertEqual(client.get(reverse("audit-log-list")).status_code, 200)
        self.assertEqual(client.get(reverse("audit-log-export-csv")).status_code, 200)
        self.assertContains(client.get(reverse("dashboard"), follow=True), reverse("audit-log-list"))
        # The archives stay with the System Administrator.
        self.assertEqual(client.get(reverse("audit-log-archive")).status_code, 403)
        self.assertNotContains(client.get(reverse("audit-log-list")), reverse("audit-log-archive"))

    def test_the_audit_log_is_never_taken_from_a_system_administrator(self):
        other_admin = User.objects.create_user(
            username="sysadmin-two",
            password="testpass123",
            email="sysadmin.two@example.com",
            role=Role.SYSTEM_ADMIN,
        )
        with self.assertRaisesMessage(ValueError, "can't be changed for this account's role"):
            save_account_permissions(
                self.sysadmin, other_admin, {"view_audit_log": False}, "Hiding the trail."
            )
        # Even a row written straight into the database does not hide the trail.
        AccountPermission.objects.create(
            account=self.sysadmin,
            action="view_audit_log",
            effect=AccountPermission.Effect.TAKEN_AWAY,
            role=Role.SYSTEM_ADMIN,
            reason="Written by hand.",
            set_by=other_admin,
        )
        self.assertTrue(action_permissions.allows(fresh(self.sysadmin), "view_audit_log"))
        self.assertEqual(self.admin_client.get(reverse("audit-log-list")).status_code, 200)

    def test_another_administrator_can_change_an_administrator(self):
        other_admin = User.objects.create_user(
            username="sysadmin-two",
            password="testpass123",
            email="sysadmin.two@example.com",
            role=Role.SYSTEM_ADMIN,
        )
        other_client = Client()
        self.force_login_with_mfa(other_client, other_admin)

        self.save(
            self.sysadmin,
            "The HR office keeps the position list now.",
            client=other_client,
            manage_position_references=False,
        )

        self.assertEqual(self.admin_client.get(reverse("position-reference-list")).status_code, 403)
        self.assertNotContains(
            self.admin_client.get(reverse("internal-user-list")), reverse("position-reference-list")
        )
        self.assertEqual(other_client.get(reverse("position-reference-list")).status_code, 200)

    def test_a_role_change_puts_the_account_back_on_the_new_roles_usual(self):
        self.save(self.secretariat, "Covering the records unit.", screen_applications=False)
        self.assertTrue(AccountPermission.objects.filter(account=self.secretariat).exists())

        response = self.admin_client.post(
            reverse("internal-user-update", kwargs={"pk": self.secretariat.pk}),
            {
                "username": self.secretariat.username,
                "first_name": self.secretariat.first_name,
                "last_name": self.secretariat.last_name,
                "email": self.secretariat.email,
                "employee_id": self.secretariat.employee_id,
                "office_name": self.secretariat.office_name,
                "role": Role.HRM_CHIEF,
                "is_active": "on",
            },
            follow=True,
        )

        self.assertContains(response, "Their permission changes were cleared because the role changed.")
        self.assertFalse(AccountPermission.objects.filter(account=self.secretariat).exists())
        event = AuditLog.objects.filter(
            action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED,
            metadata__change="cleared_for_role_change",
        ).get()
        self.assertEqual(event.metadata["previous_role"], Role.SECRETARIAT)
        self.assertEqual(event.metadata["permissions"], ["screen_applications"])
        account = fresh(self.secretariat)
        self.assertTrue(action_permissions.allows(account, "screen_applications"))
        self.assertTrue(action_permissions.allows(account, "change_office_policy"))
        self.assertEqual(clear_permission_changes_for_new_role(account, self.sysadmin, Role.SECRETARIAT), 0)

    def test_a_change_made_for_another_role_does_not_count(self):
        # A role changed outside the account page (the Django admin, say) leaves the old row
        # behind; it was made for the old role, so it no longer counts.
        AccountPermission.objects.create(
            account=self.secretariat,
            action="screen_applications",
            effect=AccountPermission.Effect.TAKEN_AWAY,
            role=Role.SECRETARIAT,
            reason="Covering the records unit.",
            set_by=self.sysadmin,
        )
        self.assertTrue(action_permissions.taken_away(fresh(self.secretariat), "screen_applications"))
        User.objects.filter(pk=self.secretariat.pk).update(role=Role.HRM_CHIEF)

        account = fresh(self.secretariat)
        self.assertFalse(action_permissions.taken_away(account, "screen_applications"))
        self.assertTrue(action_permissions.allows(account, "screen_applications"))
        response = self.admin_client.get(reverse("internal-user-list"))
        self.assertNotContains(response, "data-permissions-changed")
        response = self.admin_client.get(reverse("internal-user-detail", kwargs={"pk": account.pk}))
        self.assertNotContains(response, "data-permission-changes")

    def test_the_account_pages_show_the_changes(self):
        self.save(self.secretariat, "Covering the records unit.", screen_applications=False)

        response = self.admin_client.get(reverse("internal-user-list"))
        self.assertContains(response, "data-permissions-changed", count=1)
        response = self.admin_client.get(
            reverse("internal-user-detail", kwargs={"pk": self.secretariat.pk})
        )
        self.assertContains(response, "data-permission-changes")
        self.assertContains(response, "Screen applications")
        self.assertContains(response, "Covering the records unit.")
        self.assertContains(response, self.permissions_url(self.secretariat))
        response = self.admin_client.get(self.permissions_url(self.secretariat))
        self.assertContains(response, 'data-permission-change="taken_away"')
        self.assertContains(response, 'data-permission="screen_applications" data-allowed="no"')

    def test_the_page_warns_when_no_other_account_can_do_it(self):
        # The only account of its role: one note at the top, not one on every row.
        response = self.admin_client.get(self.permissions_url(self.secretariat))
        self.assertContains(response, "data-only-account", count=1)
        self.assertContains(response, "This is the only active Secretariat account.")
        self.assertNotContains(response, "data-only-one-can")

        other_secretariat = User.objects.create_user(
            username="secretariat-two",
            password="testpass123",
            email="secretariat.two@example.com",
            role=Role.SECRETARIAT,
        )
        response = self.admin_client.get(self.permissions_url(self.secretariat))
        self.assertNotContains(response, "data-only-account")
        self.assertNotContains(response, "data-only-one-can")

        # Another account shares the role but cannot screen: the screening row warns.
        self.save(other_secretariat, "Covering the records unit.", screen_applications=False)
        response = self.admin_client.get(self.permissions_url(self.secretariat))
        self.assertContains(response, "data-only-one-can", count=1)
        self.assertContains(
            response, "No other active Secretariat account can do this.", count=1
        )
        self.assertNotContains(response, "data-only-account")

    def test_the_change_shows_in_the_audit_log(self):
        self.save(self.secretariat, "Covering the records unit.", screen_applications=False)
        response = self.admin_client.get(reverse("audit-log-list"))
        self.assertContains(response, "Permission Changed")
        # The details read as words, not codes.
        self.assertContains(response, "Change: Taken away")
        self.assertContains(response, "Role: Secretariat")
        self.assertContains(response, "Permission: Screen applications")
        self.assertContains(response, "Reason: Covering the records unit.")
        self.assertNotContains(response, "taken_away")
        self.assertNotContains(response, "screen_applications")

        # A role change lists what it cleared by name.
        clear_permission_changes_for_new_role(
            User.objects.filter(pk=self.secretariat.pk).get(), self.sysadmin, Role.SECRETARIAT
        )
        response = self.admin_client.get(reverse("audit-log-list"))
        self.assertContains(response, "Change: Cleared because the role changed")
        self.assertContains(response, "Permissions cleared: Screen applications")


class TakenAwayCaseWorkTests(BatchExamHelpers, BaseRecruitmentTestCase):
    """Taking an action away stops that account at the service, whatever page it comes from;
    the routing still decides everything else."""

    def take_away(self, account, *keys):
        save_account_permissions(
            account, self.sysadmin, {key: False for key in keys}, "Reassigned for this test."
        )
        return fresh(account)

    def submitted_level1_application(self):
        application = self.make_application(self.level1_position)
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, self.applicant)
        application.refresh_from_db()
        return application

    def test_the_exam(self):
        first, _second = self._two_qualified(self.level1_position)
        self.assertTrue(user_can_manage_exam(self.secretariat, first))
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        batch_url = reverse("vacancy-batch-detail", args=[self.level1_position.pk])
        self.assertContains(client.get(batch_url), "Open batch exam")

        secretariat = self.take_away(self.secretariat, "run_exams")

        self.assertFalse(user_can_manage_exam(secretariat, first))
        with self.assertRaisesMessage(ValueError, action_permissions.TAKEN_AWAY_MESSAGE):
            self.schedule_exam_for_current_stage(first, secretariat)
        self.assertNotContains(client.get(batch_url), "Open batch exam")
        response = client.get(reverse("vacancy-batch-exam", args=[self.level1_position.pk]))
        self.assertRedirects(
            response,
            reverse("vacancy-batch-detail", args=[self.level1_position.pk]),
            fetch_redirect_response=False,
        )

    def test_withdrawals_contact_details_exports_and_batch_lending(self):
        application = self.submitted_level1_application()
        self.assertTrue(user_can_record_withdrawal(self.secretariat, application))
        self.assertTrue(user_can_update_applicant_contact(self.secretariat, application))
        self.assertTrue(user_can_export_application(self.secretariat, application))
        self.assertTrue(user_can_lend_batches(self.secretariat))

        secretariat = self.take_away(
            self.secretariat,
            "record_withdrawals",
            "correct_applicant_contact",
            "export_case_records",
            "lend_batches",
        )

        self.assertFalse(user_can_record_withdrawal(secretariat, application))
        self.assertFalse(user_can_update_applicant_contact(secretariat, application))
        self.assertFalse(user_can_export_application(secretariat, application))
        self.assertFalse(user_can_lend_batches(secretariat))
        with self.assertRaisesMessage(ValueError, action_permissions.TAKEN_AWAY_MESSAGE):
            hand_off_vacancy_batch(self.level1_position, secretariat, "Lending the batch.")
        # The HRM Chief is not affected.
        self.assertTrue(user_can_lend_batches(self.hrm_chief))

    def test_the_car(self):
        application = self.make_application(self.level1_position)
        self.move_application_to_hrmpsb_review(application)
        self.finalize_interview_for_current_stage(application, self.hrmpsb)
        self.finalize_deliberation_for_current_stage(application, self.hrmpsb, ranking_position=1)
        application.refresh_from_db()
        self.assertTrue(user_can_manage_comparative_assessment_report(self.secretariat, application))

        self.secretariat = self.take_away(self.secretariat, "prepare_car")

        self.assertFalse(
            user_can_manage_comparative_assessment_report(self.secretariat, application)
        )
        with self.assertRaisesMessage(ValueError, action_permissions.TAKEN_AWAY_MESSAGE):
            self.finalize_car_for_current_stage(application, self.hrmpsb)

    def test_completion_results_and_reminders(self):
        application = self.make_selected_application(self.level1_position, send_results=False)
        self.assertTrue(user_can_manage_completion(self.secretariat, application))
        self.assertTrue(user_can_send_results(self.secretariat, self.level1_position))
        self.assertEqual(
            [group["entry"] for group in vacancies_with_held_results(self.secretariat)],
            [self.level1_position],
        )
        self.assertTrue(user_can_email_applicants(self.secretariat))

        self.secretariat = self.take_away(
            self.secretariat, "track_completion", "send_results", "email_applicants"
        )

        self.assertFalse(user_can_manage_completion(self.secretariat, application))
        self.assertFalse(user_can_send_results(self.secretariat, self.level1_position))
        self.assertEqual(vacancies_with_held_results(self.secretariat), [])
        self.assertFalse(user_can_email_applicants(self.secretariat))
        with self.assertRaisesMessage(ValueError, action_permissions.TAKEN_AWAY_MESSAGE):
            send_vacancy_results(
                self.level1_position,
                self.secretariat,
                memo_posted_on=application.created_at.date(),
                memo_reference="Memo No. 2026-001",
            )
        application.refresh_from_db()
        self.assertTrue(application.result_is_held)

    def test_reopening_a_finished_step(self):
        case = SimpleNamespace(is_stage_locked=True, locked_stage="hrmpsb_review")
        self.assertTrue(user_can_reopen_case(self.hrm_chief, case))

        hrm_chief = self.take_away(self.hrm_chief, "reopen_steps")

        self.assertFalse(user_can_reopen_case(hrm_chief, case))

    def test_vacancies(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        response = client.get(reverse("recruitment-entry-list"))
        self.assertContains(response, reverse("recruitment-entry-create"))
        self.assertContains(
            response, reverse("recruitment-entry-cancel", args=[self.level1_position.pk])
        )

        secretariat = self.take_away(self.secretariat, "manage_vacancies", "cancel_vacancies")

        response = client.get(reverse("recruitment-entry-list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.level1_position.vacancy_number)
        self.assertNotContains(response, reverse("recruitment-entry-create"))
        self.assertNotContains(
            response, reverse("recruitment-entry-cancel", args=[self.level1_position.pk])
        )
        self.assertEqual(client.get(reverse("recruitment-entry-create")).status_code, 403)
        response = client.post(
            reverse("recruitment-entry-cancel", args=[self.level1_position.pk]),
            {"reason": "Budget withdrawn."},
        )
        self.assertEqual(response.status_code, 403)
        with self.assertRaisesMessage(ValidationError, action_permissions.TAKEN_AWAY_MESSAGE):
            cancel_recruitment_entry(self.level1_position, secretariat, "Budget withdrawn.")
        # The HRM Chief can still cancel it.
        hrm_client = Client()
        self.force_login_with_mfa(hrm_client, self.hrm_chief)
        self.assertContains(
            hrm_client.get(reverse("recruitment-entry-list")),
            reverse("recruitment-entry-cancel", args=[self.level1_position.pk]),
        )

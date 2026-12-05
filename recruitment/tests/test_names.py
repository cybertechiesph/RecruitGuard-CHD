"""Applicant names are shown by default (client request, December 2026: "do not censor any
names"). The Office Policy switch "Hide applicant names" brings back the blind review: case
numbers for staff and candidate codes for the HRMPSB panel."""

from django.test import Client
from django.urls import reverse

from .. import blinding
from ..services import submit_application
from ..models import AuditLog, Notification, OfficePolicy
from .base import BaseRecruitmentTestCase


def _submitted(test, position):
    application = test.make_application(position)
    test.verify_application_for_submission(application)
    submit_application(application, test.applicant)
    application.refresh_from_db()
    Notification.objects.all().delete()
    return application


class ApplicantNamesShownByDefaultTests(BaseRecruitmentTestCase):
    def _panel_case(self):
        application = self.make_application(self.level1_position)
        self.move_application_to_hrmpsb_review(application)
        application.refresh_from_db()
        Notification.objects.all().delete()
        return application

    def test_switch_is_off_by_default(self):
        self.assertFalse(blinding.applicant_names_hidden())
        self.assertFalse(blinding.is_blind_viewer(self.hrmpsb))

    def test_panel_sees_the_applicant_name_on_the_queue_and_the_case(self):
        application = self._panel_case()
        client = Client()
        self.force_login_with_mfa(client, self.hrmpsb)

        queue = client.get(reverse("workflow-queue"))
        self.assertContains(queue, application.applicant_display_name)
        self.assertContains(queue, application.reference_number)
        self.assertNotContains(queue, f"Candidate {application.candidate_code}")

        case = client.get(reverse("application-detail", args=[application.pk]))
        self.assertContains(case, f'<h1 class="rg-cws-header__title">{application.applicant_display_name}</h1>', html=False)
        self.assertNotContains(case, f"Candidate {application.candidate_code}</h1>")

    def test_staff_see_the_applicant_name_beside_the_case_number(self):
        application = _submitted(self, self.level1_position)
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)

        queue = client.get(reverse("workflow-queue"))
        self.assertContains(queue, application.reference_number)
        self.assertContains(queue, f'<div class="rg-list-name">{application.applicant_display_name}</div>', html=False)

        case = client.get(reverse("application-detail", args=[application.pk]))
        self.assertContains(case, f'<h1 class="rg-cws-header__title">{application.applicant_display_name}</h1>', html=False)

    def test_shared_label_names_the_applicant(self):
        application = self._panel_case()
        self.assertEqual(blinding.shared_label(application), application.applicant_display_name)


class HideApplicantNamesSwitchTests(BaseRecruitmentTestCase):
    def setUp(self):
        super().setUp()
        self.hide_applicant_names()

    def test_panel_sees_candidate_codes_only(self):
        application = self.make_application(self.level1_position)
        self.move_application_to_hrmpsb_review(application)
        application.refresh_from_db()
        Notification.objects.all().delete()
        client = Client()
        self.force_login_with_mfa(client, self.hrmpsb)

        queue = client.get(reverse("workflow-queue"))
        self.assertContains(queue, f"Candidate {application.candidate_code}")
        self.assertNotContains(queue, application.applicant_display_name)
        self.assertNotContains(queue, application.reference_number)
        self.assertEqual(blinding.shared_label(application), f"Candidate {application.candidate_code}")

    def test_staff_see_the_case_number_only(self):
        application = _submitted(self, self.level1_position)
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        queue = client.get(reverse("workflow-queue"))
        self.assertContains(queue, application.reference_number)
        self.assertNotContains(queue, 'class="rg-list-name"')

        case = client.get(reverse("application-detail", args=[application.pk]))
        self.assertContains(case, f'<h1 class="rg-cws-header__title">{application.reference_label}</h1>', html=False)


class OfficePolicySwitchTests(BaseRecruitmentTestCase):
    def test_hrm_chief_can_turn_the_switch_on_and_it_is_recorded(self):
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        page = client.get(reverse("office-policy"))
        self.assertContains(page, "Hide applicant names")

        form = page.context["form"]
        data = {}
        for name, field in form.fields.items():
            value = form.initial.get(name, field.initial)
            if name == "core_panel_members":
                data[name] = [member.pk for member in (value or [])]
            elif isinstance(value, bool):
                if value:
                    data[name] = "on"
            elif value is not None:
                data[name] = value
        data["hide_applicant_names"] = "on"
        response = client.post(reverse("office-policy"), data)
        self.assertIn(response.status_code, (200, 302))
        self.assertTrue(OfficePolicy.objects.get(pk=OfficePolicy.SINGLETON_PK).hide_applicant_names)
        self.assertTrue(blinding.applicant_names_hidden())
        entry = AuditLog.objects.filter(action=AuditLog.Action.OFFICE_POLICY_UPDATED).latest("pk")
        self.assertIn("hide_applicant_names", entry.metadata["changed_fields"])
        self.assertEqual(entry.metadata["changes"]["hide_applicant_names"], {"old": False, "new": True})

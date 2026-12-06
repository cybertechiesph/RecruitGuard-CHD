"""Applicant names are shown by default (client request, December 2026: "do not censor any
names"). The Office Policy switch "Hide applicant names" brings back the blind review: application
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
        self.assertContains(queue, application.reference_label)
        self.assertNotContains(queue, f"Candidate {application.candidate_code}")

        case = client.get(reverse("application-detail", args=[application.pk]))
        self.assertContains(case, f'<h1 class="rg-cws-header__title">{application.applicant_display_name}</h1>', html=False)
        self.assertNotContains(case, f"Candidate {application.candidate_code}</h1>")

    def test_staff_see_the_applicant_name_beside_the_case_number(self):
        application = _submitted(self, self.level1_position)
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)

        queue = client.get(reverse("workflow-queue"))
        # The person first, the application number second (December 2026).
        self.assertContains(
            queue,
            f'<div class="rg-list-name rg-list-name--lead">{application.applicant_display_name}</div>',
            html=False,
        )
        self.assertContains(queue, f'<div class="rg-list-ref">{application.reference_label}</div>', html=False)
        self.assertNotContains(queue, "CASE-")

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
        self.assertNotContains(queue, application.reference_label)
        self.assertNotContains(queue, application.reference_number)
        self.assertEqual(blinding.shared_label(application), f"Candidate {application.candidate_code}")

    def test_staff_see_the_case_number_only(self):
        application = _submitted(self, self.level1_position)
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        queue = client.get(reverse("workflow-queue"))
        self.assertContains(
            queue,
            f'<div class="rg-list-ref rg-list-ref--lead">{application.reference_label}</div>',
            html=False,
        )
        self.assertNotContains(queue, 'class="rg-list-name')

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


class ApplicationWordingTests(BaseRecruitmentTestCase):
    """December 2026: the office reads "application", never "case". The stored number keeps
    its CASE- prefix; nothing a person reads shows it. Lists and notices name the applicant
    first and the number second."""

    def test_the_number_reads_application_no_and_the_stored_value_is_unchanged(self):
        application = _submitted(self, self.level1_position)
        self.assertRegex(application.reference_number, r"^CASE-\d{4}-\d{4,}$")
        short = application.reference_number.removeprefix("CASE-")
        self.assertEqual(application.case_number_short, short)
        self.assertEqual(application.reference_label, f"Application No. {short}")
        self.assertEqual(str(application), f"Application No. {short}")
        self.assertEqual(application.export_name, f"Application-{short}")
        entry = AuditLog.objects.filter(application=application).latest("pk")
        self.assertEqual(entry.case_reference, application.reference_number)
        self.assertEqual(entry.application_no, short)

    def test_search_finds_the_number_the_way_the_pages_print_it(self):
        from ..services.common import reference_search_term

        application = _submitted(self, self.level1_position)
        self.assertEqual(reference_search_term("Application No. 2026-0147"), "2026-0147")
        self.assertEqual(reference_search_term("application number 2026-0147"), "2026-0147")
        self.assertEqual(reference_search_term("Santos"), "Santos")
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        for typed in (application.reference_label, application.case_number_short):
            queue = client.get(reverse("workflow-queue"), {"q": typed})
            self.assertContains(queue, application.reference_label, msg_prefix=typed)

    def test_audit_details_never_print_the_old_word(self):
        from ..templatetags.recruitment_ui import application_no, audit_detail_summary

        entry = AuditLog(
            action=AuditLog.Action.EVIDENCE_UPLOADED,
            metadata={
                "case_reference": "CASE-2026-0147",
                "recommended_case_id": 7,
                "from_case_status": "active",
                "recruitment_case_id": 3,
                "candidate_references": ["CASE-2026-0147", "CASE-2026-0148"],
            },
        )
        lines = audit_detail_summary(entry)
        self.assertIn("Application No.: 2026-0147", lines)
        self.assertIn("Processing record ID: 3", lines)
        self.assertNotIn("case", " ".join(lines).lower())
        self.assertEqual(application_no("CASE-2026-0147"), "2026-0147")
        self.assertEqual(application_no(""), "")

    def test_a_notice_names_the_applicant_and_the_position_first(self):
        application = _submitted(self, self.level1_position)
        title = application.position.title
        self.assertEqual(
            blinding.subject_line(application, self.secretariat),
            f"{application.applicant_display_name} · {title}",
        )
        self.hide_applicant_names()
        self.assertEqual(blinding.subject_line(application, self.secretariat), title)
        self.assertEqual(
            blinding.subject_line(application, self.hrmpsb),
            f"Candidate {application.candidate_code_label} · {title}",
        )
        self.assertEqual(blinding.subject_line(None, self.secretariat), "")

    def test_the_bell_shows_who_a_notice_is_about(self):
        application = _submitted(self, self.level1_position)
        Notification.objects.create(
            recipient=self.secretariat,
            kind=Notification.Kind.CASE_ASSIGNED,
            title=f"{application.reference_label} is now in your queue",
            application=application,
        )
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        page = client.get(reverse("notification-list"))
        who = f"{application.applicant_display_name} · {application.position.title}"
        self.assertContains(page, f'<span class="rg-notif-page__who">{who}</span>', html=False)
        self.assertContains(page, f'<span class="rg-notif__item-who">{who}</span>', html=False)
        self.assertNotContains(page, "CASE-")

        self.hide_applicant_names()
        page = client.get(reverse("notification-list"))
        self.assertNotContains(page, application.applicant_display_name)
        self.assertContains(page, f'<span class="rg-notif-page__who">{application.position.title}</span>', html=False)

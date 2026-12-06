"""The office side of the form check (Round 9C of docs/form-check-plan.md): the Office Policy
choice for files that cannot be read, the audit entry for a refused upload, the note the
reviewer sees at screening, and the read-only admin view."""

from django.test import Client
from django.urls import reverse

from .. import form_gate
from ..applicant_documents import get_document_parts
from ..form_check import PageReading
from ..models import AuditLog, DocumentFormCheck, OfficePolicy, RecruitmentUser
from ..requirements import PERSONAL_DATA_SHEET, WORK_EXPERIENCE_SHEET
from ..services import get_current_applicant_document_map, get_office_policy
from ..templatetags.recruitment_ui import audit_detail_summary
from .base import BaseRecruitmentTestCase, User
from .form_samples import typed_certificate, typed_pds, typed_wes
from .test_form_gate import (
    FormGateHelpers,
    PhotoHelpers,
    ResubmissionHelpers,
    pdf_file,
)

PDS = PERSONAL_DATA_SHEET
WES = WORK_EXPERIENCE_SHEET
REFUSED = AuditLog.Action.DOCUMENT_UPLOAD_REFUSED


def accept_unread_files(accept=True):
    policy = get_office_policy()
    policy.unreadable_form_handling = (
        OfficePolicy.UnreadableFormHandling.ACCEPT_AND_MARK
        if accept
        else OfficePolicy.UnreadableFormHandling.REFUSE
    )
    policy.save()


BLURRY = PageReading(source="picture", readable=False)


class OfficeChoiceTests(PhotoHelpers, FormGateHelpers, BaseRecruitmentTestCase):
    """Office Policy: "When the system can't read a PDS or Work Experience Sheet"."""

    def test_the_office_starts_on_refuse(self):
        self.assertEqual(get_office_policy().unreadable_form_handling, "refuse")
        self.assertFalse(form_gate.accepts_unread_files())
        client, application = self.draft()
        response = self.add_photo(client, application, WES, BLURRY, "blurry.jpg")
        self.assertEqual(response.status_code, 400)

    def test_an_unreadable_work_experience_sheet_is_accepted_and_marked(self):
        accept_unread_files()
        client, application = self.draft()
        body = self.add_photo(client, application, WES, BLURRY, "blurry.jpg").json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(body["check"]["state"], "accepted_unread")
        self.assertTrue(body["check"]["ok"])
        # Accepted, but with a caution: the card does not show it as confirmed.
        self.assertFalse(body["check"]["confirmed"])
        self.assertIn("We could not read this well enough to confirm it is the Work Experience Sheet",
                      body["check"]["message"])
        self.assertFalse(AuditLog.objects.filter(action=REFUSED).exists())

    def test_an_unreadable_pds_still_needs_its_four_pages(self):
        accept_unread_files()
        client, application = self.draft()
        for number in (1, 2, 3):
            body = self.add_photo(client, application, PDS, BLURRY, f"p{number}.jpg").json()
        self.assertFalse(body["is_ready"])
        self.assertEqual(body["check"]["state"], "incomplete")
        self.assertIn("3 of 4 added so far", body["check"]["message"])
        body = self.add_photo(client, application, PDS, BLURRY, "p4.jpg").json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(body["check"]["state"], "accepted_unread")

    def test_wrong_files_are_refused_whatever_the_office_chose(self):
        accept_unread_files()
        client, application = self.draft()
        other = PageReading(source="picture", readable=True)
        self.assertEqual(self.add_photo(client, application, PDS, other, "cert.jpg").status_code, 400)
        wes_page = PageReading(source="picture", readable=True, wes_title=True, form_number=True)
        wrong_card = self.add_photo(client, application, PDS, wes_page, "wes.jpg")
        self.assertIn("looks like the Work Experience Sheet", wrong_card.json()["error"])
        self.assertEqual(self.add(client, application, PDS, pdf_file(typed_certificate())).status_code, 400)
        old = self.add(client, application, PDS, pdf_file(typed_pds(year="2017")))
        self.assertIn("This is the 2017 Personal Data Sheet", old.json()["error"])
        self.assertFalse(get_document_parts(application).exists())

    def test_one_unreadable_page_among_good_ones_does_not_hide_the_old_form(self):
        accept_unread_files()
        client, application = self.draft()
        self.assertEqual(self.add_photo(client, application, PDS, BLURRY, "p1.jpg").status_code, 200)
        self.assertEqual(
            self.add_photo(client, application, PDS, self.pds_page(2, "2017"), "p2.jpg").status_code, 200
        )
        third = self.add_photo(client, application, PDS, self.pds_page(3, "2017"), "p3.jpg")
        self.assertEqual(third.status_code, 400)
        self.assertIn("This is the 2017 Personal Data Sheet", third.json()["error"])

    def test_the_answer_kept_says_it_was_accepted_without_a_check(self):
        accept_unread_files()
        client, application = self.draft()
        self.add_everything_except(client, application, WES)
        self.add_photo(client, application, WES, BLURRY, "blurry.jpg")
        self.assertEqual(self.submit(client, application).status_code, 302)
        documents = get_current_applicant_document_map(application)
        kept = DocumentFormCheck.objects.get(evidence=documents[WES])
        self.assertEqual(kept.answer, DocumentFormCheck.Answer.ACCEPTED_UNREAD)
        note = form_gate.reviewer_note(documents[WES])
        self.assertTrue(note["needs_look"])
        self.assertIn("Accepted without a check", note["text"])
        self.assertIn("Check that it is the Work Experience Sheet", note["text"])

    def test_back_on_refuse_a_draft_holding_an_unreadable_file_cannot_be_sent(self):
        accept_unread_files()
        client, application = self.draft()
        self.add_everything_except(client, application, WES)
        self.add_photo(client, application, WES, BLURRY, "blurry.jpg")
        accept_unread_files(False)
        response = self.submit(client, application)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "We can&#x27;t read this well enough to tell which form it is")
        application.refresh_from_db()
        self.assertIsNone(application.submitted_at)

    def test_the_hrm_chief_changes_it_on_the_office_policy_page_and_it_is_audited(self):
        client = Client()
        self.force_login_with_mfa(client, self.hrm_chief)
        page = client.get(reverse("office-policy"))
        self.assertContains(page, "When the system can&#x27;t read a PDS or Work Experience Sheet")
        self.assertContains(page, "Accept it and mark it for the reviewer")
        policy = get_office_policy()
        response = client.post(
            reverse("office-policy"),
            {
                "allow_resubmission_deadline_extension": "on",
                "interview_absence_decided_by": policy.interview_absence_decided_by,
                "withdrawal_recorded_by_owning_office": "on",
                "rescind_cutoff": policy.rescind_cutoff,
                "require_reason_for_suspend_close": "on",
                "unreadable_form_handling": "accept_and_mark",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertTrue(form_gate.accepts_unread_files())
        entry = AuditLog.objects.get(action=AuditLog.Action.OFFICE_POLICY_UPDATED)
        self.assertEqual(entry.actor, self.hrm_chief)
        self.assertEqual(
            entry.metadata["changes"]["unreadable_form_handling"],
            {"old": "refuse", "new": "accept_and_mark"},
        )


class RefusedUploadAuditTests(ResubmissionHelpers, FormGateHelpers, BaseRecruitmentTestCase):
    def refusals(self, application):
        return AuditLog.objects.filter(application=application, action=REFUSED).order_by("pk")

    def test_a_refused_upload_leaves_one_entry_without_the_file(self):
        client, application = self.draft()
        response = self.add(client, application, PDS, pdf_file(typed_certificate(), "Juan Dela Cruz.pdf"))
        self.assertEqual(response.status_code, 400)
        entry = self.refusals(application).get()
        self.assertEqual(entry.actor, application.applicant)
        self.assertEqual(
            entry.description, "The form check refused a file for the Personal Data Sheet: not the form."
        )
        self.assertEqual(entry.metadata["document"], "Personal Data Sheet")
        self.assertEqual(entry.metadata["reason"], "Not the form")
        self.assertEqual(entry.metadata["file_kind"], "PDF")
        self.assertEqual(entry.metadata["pages_in_file"], 1)
        # Neither the file nor its name is kept.
        self.assertNotIn("Juan", str(entry.metadata) + entry.description)
        self.assertFalse(get_document_parts(application).exists())

    def test_the_entry_says_why(self):
        client, application = self.draft()
        self.add(client, application, PDS, pdf_file(typed_pds(year="2017")))
        self.add(client, application, PDS, pdf_file(typed_wes()))
        self.add(client, application, WES, pdf_file(typed_pds()))
        reasons = [entry.metadata["reason"] for entry in self.refusals(application)]
        self.assertEqual(
            reasons,
            ["Old form (2017)", "Looks like the Work Experience Sheet", "Looks like the Personal Data Sheet"],
        )
        lines = audit_detail_summary(self.refusals(application).first())
        self.assertIn("Document: Personal Data Sheet", lines)
        self.assertIn("Reason: Old form (2017)", lines)
        self.assertIn("Kind of file: PDF", lines)

    def test_accepted_files_and_other_documents_leave_no_entry(self):
        client, application = self.draft()
        self.assertEqual(self.add(client, application, PDS, pdf_file(typed_pds())).status_code, 200)
        other = next(
            requirement.code
            for requirement in self.requirements_of(application)
            if requirement.code not in (PDS, WES)
        )
        self.assertEqual(self.add(client, application, other, pdf_file(typed_certificate())).status_code, 200)
        self.assertFalse(AuditLog.objects.filter(action=REFUSED).exists())

    def test_the_log_cannot_be_filled_from_one_application(self):
        client, application = self.draft()
        limit = form_gate.REFUSALS_RECORDED_PER_APPLICATION
        for _attempt in range(limit + 3):
            response = self.add(client, application, PDS, pdf_file(typed_certificate()))
            self.assertEqual(response.status_code, 400)
        self.assertEqual(self.refusals(application).count(), limit)

    def test_a_refused_corrected_document_is_recorded_with_and_without_javascript(self):
        client, application = self.returned_pds()
        self.assertEqual(self.stage(client, application, pdf_file(typed_certificate())).status_code, 400)
        self.assertEqual(self.refusals(application).count(), 1)
        field = next(
            requirement.file_field_name
            for requirement in self.requirements_of(application)
            if requirement.code == PDS
        )
        self.resubmit(client, application, **{field: pdf_file(typed_certificate("again"))})
        # Two pages of four, sent as plain files: not the whole form.
        self.resubmit(client, application, **{field: pdf_file(typed_pds(pages=(1, 2), label="half"))})
        reasons = [entry.metadata["reason"] for entry in self.refusals(application)]
        self.assertEqual(reasons, ["Not the form", "Not the form", "Not the whole form"])

    def requirements_of(self, application):
        from ..requirements import get_applicant_document_requirements

        return get_applicant_document_requirements(application.position)

    def test_the_entry_is_filed_under_documents_and_files(self):
        from ..models import AUDIT_CATEGORY_BY_ACTION, audit_action_label

        self.assertEqual(AUDIT_CATEGORY_BY_ACTION[REFUSED], "files")
        self.assertEqual(audit_action_label(REFUSED), "Upload Refused by the Form Check")


class ScreeningNoteTests(FormGateHelpers, BaseRecruitmentTestCase):
    def screening_page(self, application):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        return client.get(reverse("application-detail", kwargs={"pk": application.pk}))

    def test_the_reviewer_sees_what_the_check_found(self):
        _client, application, _response = self.apply_through_portal("note@example.com")
        page = self.screening_page(application)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Recognised: Personal Data Sheet, Revised 2026, pages 1 to 4.")
        self.assertContains(page, "Recognised: Work Experience Sheet.")
        # Only the two forms carry a note, and neither needs a second look.
        self.assertContains(page, "data-form-check", count=2)
        self.assertNotContains(page, "data-needs-look")

    def test_a_file_that_needs_a_look_is_marked(self):
        _client, application, _response = self.apply_through_portal("look@example.com")
        documents = get_current_applicant_document_map(application)
        DocumentFormCheck.objects.filter(evidence=documents[PDS]).update(
            answer=DocumentFormCheck.Answer.YEAR_NOT_CONFIRMED, revision_year="", read_from="picture"
        )
        page = self.screening_page(application)
        self.assertContains(page, "Version not confirmed")
        self.assertContains(page, "Check that it is the Revised 2026 form.")
        self.assertContains(page, "data-needs-look", count=1)

    def test_the_words_for_each_answer(self):
        _client, application, _response = self.apply_through_portal("words@example.com")
        documents = get_current_applicant_document_map(application)
        kept = DocumentFormCheck.objects.filter(evidence=documents[WES])
        kept.update(answer=DocumentFormCheck.Answer.NOT_CHECKED)
        note = form_gate.reviewer_note(documents[WES])
        self.assertTrue(note["needs_look"])
        self.assertIn("the server has no text reader", note["text"])
        kept.delete()
        # Sent before the check existed, or a document with no official template: no note.
        self.assertIsNone(form_gate.reviewer_note(documents[WES]))
        self.assertIsNone(form_gate.reviewer_note(None))

    def test_photos_are_counted_not_numbered(self):
        _client, application, _response = self.apply_through_portal("count@example.com")
        documents = get_current_applicant_document_map(application)
        DocumentFormCheck.objects.filter(evidence=documents[PDS]).update(
            read_from="picture", pages_seen=[1, 3]
        )
        self.assertEqual(
            form_gate.reviewer_note(documents[PDS])["text"],
            "Recognised: Personal Data Sheet, Revised 2026, 4 pages.",
        )


class FormCheckAdminTests(FormGateHelpers, BaseRecruitmentTestCase):
    def test_the_answers_can_be_read_but_not_changed(self):
        _client, application, _response = self.apply_through_portal("admin-view@example.com")
        superuser = User.objects.create_superuser(
            username="root-admin",
            password="testpass123",
            email="root-admin@example.com",
            role=RecruitmentUser.Role.SYSTEM_ADMIN,
        )
        client = Client()
        client.force_login(superuser)
        listing = client.get("/admin/recruitment/documentformcheck/")
        self.assertEqual(listing.status_code, 200)
        self.assertContains(listing, application.reference_number)
        self.assertContains(listing, "Personal data sheet")
        kept = DocumentFormCheck.objects.first()
        detail = client.get(f"/admin/recruitment/documentformcheck/{kept.pk}/change/")
        self.assertEqual(detail.status_code, 200)
        self.assertNotContains(detail, 'name="_save"')
        self.assertEqual(client.get("/admin/recruitment/documentformcheck/add/").status_code, 403)
        self.assertEqual(
            client.post(f"/admin/recruitment/documentformcheck/{kept.pk}/delete/", {"post": "yes"}).status_code,
            403,
        )
        self.assertTrue(DocumentFormCheck.objects.filter(pk=kept.pk).exists())

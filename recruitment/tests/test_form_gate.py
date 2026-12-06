"""The form gate on the applicant portal (Round 9B of docs/form-check-plan.md): a wrong file
in the Personal Data Sheet or Work Experience Sheet slot is refused when it is added, and an
application or a returned document is not sent until those slots hold the form."""

import io
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .. import checks, form_check, form_gate
from ..applicant_documents import get_document_parts
from ..form_check import PageReading
from ..models import DocumentFormCheck, RecruitmentCase, ScreeningDocumentReview, ScreeningRecord
from ..requirements import (
    PERSONAL_DATA_SHEET,
    WORK_EXPERIENCE_SHEET,
    get_applicant_document_requirements,
)
from ..services import get_current_applicant_document_map, process_workflow_action
from .base import BaseRecruitmentTestCase
from .form_samples import FILLER, pds_footer, typed_certificate, typed_pdf, typed_pds, typed_wes

PDS = PERSONAL_DATA_SHEET
WES = WORK_EXPERIENCE_SHEET


def pdf_file(raw_bytes, name="file.pdf"):
    return SimpleUploadedFile(name, raw_bytes, content_type="application/pdf")


def photo_file(name="page.jpg", shade=200):
    buffer = io.BytesIO()
    Image.new("RGB", (900, 1270), (shade, shade, shade)).save(buffer, format="JPEG")
    return SimpleUploadedFile(name, buffer.getvalue(), content_type="image/jpeg")


class FormGateHelpers:
    def draft(self, email="gate@example.com", position=None):
        return self.open_portal_draft(email, position)

    def add(self, client, application, code, uploaded_file):
        return self.upload_portal_document(client, application, code, uploaded_file)

    def submit(self, client, application):
        return client.post(
            reverse("applicant-application", kwargs={"token": application.public_token}),
            {
                **self.portal_answers(application.position),
                "submission_confirmation": "on",
                # These tests add form files with no name on them. The name check then asks
                # once whether the files are the applicant's own; the answer is yes.
                "files_are_mine": "on",
                "action": "submit",
            },
        )

    def add_everything_except(self, client, application, *codes):
        self.save_portal_answers(client, application)
        self.upload_required_portal_documents(client, application, skip=codes)


class HelpPageTests(BaseRecruitmentTestCase):
    def test_the_help_page_explains_a_refused_form_in_both_languages(self):
        client = Client()
        page = client.get(reverse("applicant-help"))
        self.assertContains(page, "Why was my PDS or Work Experience Sheet not accepted?")
        self.assertContains(page, "It does not read your answers.")
        client.post(reverse("set_language"), {"language": "fil", "next": reverse("applicant-help")})
        page = client.get(reverse("applicant-help"))
        self.assertContains(page, "Bakit hindi tinanggap ang PDS o Work Experience Sheet ko?")
        self.assertContains(page, "Hindi nito binabasa ang mga sagot mo.")


class UploadGateTests(FormGateHelpers, BaseRecruitmentTestCase):
    def test_the_right_form_is_recognised_on_its_card(self):
        client, application = self.draft()
        response = self.add(client, application, PDS, pdf_file(typed_pds()))
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(body["check"]["state"], "recognised")
        self.assertEqual(body["check"]["message"], "Recognised: Personal Data Sheet (Revised 2026).")
        wes = self.add(client, application, WES, pdf_file(typed_wes())).json()
        self.assertEqual(wes["check"]["message"], "Recognised: Work Experience Sheet.")
        part = get_document_parts(application, PDS).get()
        self.assertEqual(part.form_check["page_count"], 4)
        # Only what was found is kept, never the words that were read.
        self.assertEqual(
            set(part.form_check["pages"][0]),
            {"source", "readable", "pds_title", "wes_title", "form_number", "years", "page_number"},
        )
        page = client.get(reverse("applicant-application", kwargs={"token": application.public_token}))
        self.assertContains(page, "Recognised: Personal Data Sheet (Revised 2026).")
        self.assertContains(page, "data-form-check", count=2)

    def test_another_document_is_refused_and_not_kept(self):
        client, application = self.draft()
        for code, name in ((PDS, "Personal Data Sheet"), (WES, "Work Experience Sheet")):
            response = self.add(client, application, code, pdf_file(typed_certificate(label=code)))
            self.assertEqual(response.status_code, 400)
            self.assertEqual(
                response.json()["error"],
                f"This file is not the {name}. Use the form you can download from this card.",
            )
        self.assertFalse(get_document_parts(application).exists())
        self.assertEqual(get_current_applicant_document_map(application), {})

    def test_a_nearly_empty_pdf_is_refused(self):
        client, application = self.draft()
        response = self.add(client, application, PDS, self.real_pdf_upload("pds"))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not the Personal Data Sheet", response.json()["error"])

    def test_the_two_forms_in_each_other_s_slot_are_named(self):
        client, application = self.draft()
        in_pds = self.add(client, application, PDS, pdf_file(typed_wes()))
        self.assertEqual(in_pds.status_code, 400)
        self.assertEqual(
            in_pds.json()["error"],
            "This looks like the Work Experience Sheet, not the Personal Data Sheet. "
            "Add it to the Work Experience Sheet card instead.",
        )
        in_wes = self.add(client, application, WES, pdf_file(typed_pds()))
        self.assertEqual(in_wes.status_code, 400)
        self.assertIn("This looks like the Personal Data Sheet", in_wes.json()["error"])
        self.assertFalse(get_document_parts(application).exists())

    def test_other_documents_are_not_checked(self):
        client, application = self.draft()
        code = next(
            requirement.code
            for requirement in get_applicant_document_requirements(application.position)
            if requirement.code not in (PDS, WES)
        )
        with patch.object(form_check, "read_file") as read_file:
            response = self.add(client, application, code, pdf_file(typed_certificate()))
        read_file.assert_not_called()
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.json()["check"])
        self.assertEqual(get_document_parts(application, code).get().form_check, {})

    def test_a_pds_can_be_added_page_by_page(self):
        client, application = self.draft()
        first = self.add(client, application, PDS, pdf_file(typed_pds(pages=(1,)), "p1.pdf")).json()
        self.assertFalse(first["is_ready"])
        self.assertEqual(first["check"]["state"], "incomplete")
        self.assertEqual(
            first["check"]["message"],
            "The Personal Data Sheet has 4 pages. 1 of 4 added so far. Add the rest before you submit.",
        )
        second = self.add(client, application, PDS, pdf_file(typed_pds(pages=(2, 3)), "p2-3.pdf")).json()
        self.assertEqual(
            second["check"]["message"],
            "The Personal Data Sheet has 4 pages. Not added yet: page 4. Add the rest before you submit.",
        )
        page = client.get(reverse("applicant-application", kwargs={"token": application.public_token}))
        self.assertContains(page, "Not ready yet")
        last = self.add(client, application, PDS, pdf_file(typed_pds(pages=(4,)), "p4.pdf")).json()
        self.assertTrue(last["is_ready"])
        self.assertEqual(last["check"]["state"], "recognised")

    def test_later_pages_alone_ask_for_page_one(self):
        client, application = self.draft()
        body = self.add(client, application, PDS, pdf_file(typed_pds(pages=(2,)))).json()
        self.assertFalse(body["is_ready"])
        self.assertIn("Page 1 of the Personal Data Sheet", body["check"]["message"])

    def test_removing_a_page_updates_the_card(self):
        client, application = self.draft()
        self.add(client, application, PDS, pdf_file(typed_pds(pages=(1, 2)), "a.pdf"))
        whole = self.add(client, application, PDS, pdf_file(typed_pds(pages=(3, 4)), "b.pdf")).json()
        self.assertTrue(whole["is_ready"])
        removed = client.post(
            reverse(
                "applicant-document-part-delete",
                kwargs={"token": application.public_token, "part_id": whole["parts"][-1]["id"]},
            )
        ).json()
        self.assertFalse(removed["is_ready"])
        self.assertIn("Not added yet: page 3, 4", removed["check"]["message"])

    def test_messages_follow_the_page_language(self):
        client, application = self.draft()
        client.post(reverse("set_language"), {"language": "fil", "next": "/"})
        refused = self.add(client, application, PDS, pdf_file(typed_certificate()))
        self.assertIn("Hindi Personal Data Sheet ang file na ito", refused.json()["error"])
        accepted = self.add(client, application, PDS, pdf_file(typed_pds()))
        self.assertEqual(accepted.json()["check"]["message"], "Nakilala: Personal Data Sheet (Revised 2026).")

    def test_a_photo_is_accepted_unchecked_when_the_server_has_no_text_reader(self):
        client, application = self.draft()
        body = self.add(client, application, WES, photo_file()).json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(
            body["check"],
            {"ok": True, "confirmed": False, "state": "not_checked", "message": ""},
        )
        # The page count is still known: one photo is not a four-page PDS.
        pds = self.add(client, application, PDS, photo_file("p1.jpg", shade=180)).json()
        self.assertFalse(pds["is_ready"])
        self.assertIn("1 of 4 added so far", pds["check"]["message"])

    def test_the_deploy_check_says_when_the_text_reader_is_missing(self):
        warnings = checks.form_check_reader_is_installed(None)
        self.assertEqual([warning.id for warning in warnings], ["recruitment.W001"])
        with patch.object(form_check, "reader_command", return_value="tesseract"):
            self.assertEqual(checks.form_check_reader_is_installed(None), [])


class PhotoHelpers:
    """Photos, on a server with the text reader. The reader is stood in for: each photo
    "shows" what the test says it shows."""

    use_text_reader = True

    def setUp(self):
        super().setUp()
        reader = patch.object(form_check, "reader_command", return_value="reader")
        reader.start()
        self.addCleanup(reader.stop)

    def add_photo(self, client, application, code, reading, name):
        # Every photo is a different shade, because the portal refuses the same file twice.
        self.photos_made = getattr(self, "photos_made", 0) + 1
        with patch.object(form_check, "read_picture", return_value=(reading, 0)):
            return self.add(client, application, code, photo_file(name, shade=40 + 20 * self.photos_made))

    def pds_page(self, number, year="2026", title=None):
        return PageReading(
            source="picture", readable=True, pds_title=number == 1 if title is None else title,
            form_number=True, years=(year,) if year else (), page_number=number,
        )


class PhotoGateTests(PhotoHelpers, FormGateHelpers, BaseRecruitmentTestCase):
    def test_four_photos_of_the_pds_are_recognised(self):
        client, application = self.draft()
        for number in (1, 2, 3, 4):
            body = self.add_photo(client, application, PDS, self.pds_page(number), f"page{number}.jpg").json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(body["check"]["state"], "recognised")

    def test_a_photo_of_something_else_is_refused(self):
        client, application = self.draft()
        other = PageReading(source="picture", readable=True)
        response = self.add_photo(client, application, PDS, other, "certificate.jpg")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.json()["error"],
            "This does not look like a page of the Personal Data Sheet. If it is, take a clearer "
            "photo that shows the whole page. If it is another document, add it to its own card.",
        )
        self.assertFalse(get_document_parts(application).exists())

    def test_a_photo_that_cannot_be_read_is_refused(self):
        client, application = self.draft()
        blurry = PageReading(source="picture", readable=False)
        for code in (PDS, WES):
            response = self.add_photo(client, application, code, blurry, f"{code}.jpg")
            self.assertEqual(response.status_code, 400)
            self.assertIn("We can't read this. Take a clearer photo", response.json()["error"])
        self.assertFalse(get_document_parts(application).exists())

    def test_the_old_form_is_refused_once_two_pages_agree(self):
        client, application = self.draft()
        # One reading of a year is never trusted: page 1 alone is kept.
        first = self.add_photo(client, application, PDS, self.pds_page(1, "2017"), "old1.jpg")
        self.assertEqual(first.status_code, 200)
        second = self.add_photo(client, application, PDS, self.pds_page(2, "2017"), "old2.jpg")
        self.assertEqual(second.status_code, 400)
        self.assertIn("This is the 2017 Personal Data Sheet", second.json()["error"])
        self.assertEqual(get_document_parts(application, PDS).count(), 1)

    def test_the_year_not_read_is_accepted_with_a_note(self):
        client, application = self.draft()
        for number in (1, 2, 3, 4):
            body = self.add_photo(client, application, PDS, self.pds_page(number, year=""), f"p{number}.jpg").json()
        self.assertTrue(body["is_ready"])
        self.assertEqual(body["check"]["state"], "year_not_confirmed")
        self.assertIn("make sure it is the Revised 2026 form", body["check"]["message"])

    def test_a_soft_title_page_alone_asks_for_a_clearer_photo(self):
        client, application = self.draft()
        soft = PageReading(source="picture", readable=True, pds_title=True)
        body = self.add_photo(client, application, PDS, soft, "soft.jpg").json()
        self.assertFalse(body["is_ready"])
        self.assertEqual(body["check"]["state"], "cant_read")

    def test_a_blurry_work_experience_sheet_page_waits_for_the_title_page(self):
        client, application = self.draft()
        continuation = PageReading(source="picture", readable=True, form_number=True)
        body = self.add_photo(client, application, WES, continuation, "wes2.jpg").json()
        self.assertFalse(body["is_ready"])
        self.assertIn("first page of the Work Experience Sheet", body["check"]["message"])
        title = PageReading(source="picture", readable=True, wes_title=True, form_number=True)
        body = self.add_photo(client, application, WES, title, "wes1.jpg").json()
        self.assertTrue(body["is_ready"])


class SubmitGateTests(FormGateHelpers, BaseRecruitmentTestCase):
    def test_submit_waits_for_the_whole_pds(self):
        client, application = self.draft()
        self.add_everything_except(client, application, PDS)
        self.add(client, application, PDS, pdf_file(typed_pds(pages=(1, 2))))
        response = self.submit(client, application)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your application was not submitted yet.")
        self.assertContains(response, "Personal Data Sheet: The Personal Data Sheet has 4 pages. Not added yet: page 3, 4.")
        self.assertNotContains(response, "Missing document: Personal Data Sheet")
        application.refresh_from_db()
        self.assertIsNone(application.submitted_at)

        self.add(client, application, PDS, pdf_file(typed_pds(pages=(3, 4)), "rest.pdf"))
        response = self.submit(client, application)
        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertIsNotNone(application.submitted_at)

    def test_a_missing_page_among_four_is_named(self):
        client, application = self.draft()
        self.add_everything_except(client, application, PDS)
        with_a_gap = typed_pdf(
            [
                ["CS Form No. 212", "Revised 2026", "PERSONAL DATA SHEET", FILLER, pds_footer(1)],
                [FILLER, "II. FAMILY BACKGROUND", pds_footer(2)],
                [FILLER, "A page from another document that was put in by mistake"],
                [FILLER, "VIII. OTHER INFORMATION", pds_footer(4)],
            ]
        )
        body = self.add(client, application, PDS, pdf_file(with_a_gap)).json()
        self.assertFalse(body["is_ready"])
        self.assertEqual(
            body["check"]["message"],
            "The Personal Data Sheet has 4 pages. Not found: page 3. Add the missing page before you submit.",
        )
        self.assertEqual(self.submit(client, application).status_code, 200)
        application.refresh_from_db()
        self.assertIsNone(application.submitted_at)

    def test_the_answer_is_kept_with_the_stored_document(self):
        _client, application, _response = self.apply_through_portal("kept@example.com")
        documents = get_current_applicant_document_map(application)
        pds = DocumentFormCheck.objects.get(evidence=documents[PDS])
        self.assertEqual(pds.answer, DocumentFormCheck.Answer.RECOGNISED)
        self.assertEqual(pds.revision_year, "2026")
        self.assertEqual(pds.pages_seen, [1, 2, 3, 4])
        self.assertEqual(pds.page_count, 4)
        self.assertEqual(pds.read_from, "text")
        self.assertEqual(DocumentFormCheck.objects.get(evidence=documents[WES]).answer, "recognised")
        self.assertEqual(DocumentFormCheck.objects.count(), 2)

    def test_a_file_added_before_the_check_existed_is_read_at_submit(self):
        client, application = self.draft()
        self.add_everything_except(client, application, PDS)
        with patch.object(form_gate, "check_new_file", return_value={}):
            added = self.add(client, application, PDS, pdf_file(typed_certificate()))
        self.assertEqual(added.status_code, 200)
        self.assertIsNone(added.json()["check"])
        response = self.submit(client, application)
        self.assertContains(
            response, "Personal Data Sheet: This is not the Personal Data Sheet. Remove it and add the right file."
        )
        application.refresh_from_db()
        self.assertIsNone(application.submitted_at)
        self.assertTrue(get_document_parts(application, PDS).get().form_check)

    def test_a_reused_document_keeps_its_answer_without_being_read_again(self):
        self.apply_through_portal("reuse.gate@example.com")
        client, second = self.draft("reuse.gate@example.com", position=self.cos_position)
        page = client.get(reverse("applicant-application", kwargs={"token": second.public_token}))
        reusable = {slot["code"]: slot for slot in page.context["slots"]}[PDS]["reusable"]
        url = reverse("applicant-document-reuse", kwargs={"token": second.public_token, "code": PDS})
        with patch.object(form_check, "read_file") as read_file:
            response = client.post(url, {"evidence_id": reusable.pk})
        read_file.assert_not_called()
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["check"]["state"], "recognised")

    def test_a_reused_document_sent_before_the_check_existed_is_read_now(self):
        self.apply_through_portal("reuse.old@example.com")
        DocumentFormCheck.objects.all().delete()
        client, second = self.draft("reuse.old@example.com", position=self.cos_position)
        page = client.get(reverse("applicant-application", kwargs={"token": second.public_token}))
        reusable = {slot["code"]: slot for slot in page.context["slots"]}[PDS]["reusable"]
        url = reverse("applicant-document-reuse", kwargs={"token": second.public_token, "code": PDS})
        response = client.post(url, {"evidence_id": reusable.pk})
        self.assertEqual(response.json()["check"]["state"], "recognised")
        self.assertEqual(get_document_parts(second, PDS).get().form_check["page_count"], 4)


class ResubmissionHelpers:
    def returned_pds(self):
        """A submitted application whose PDS the office returned, and a verified browser."""
        from ..portal_views import STATUS_OTP_VERIFIED_SESSION_KEY

        _client, application, _response = self.apply_through_portal("returned@example.com")
        staff = Client()
        self.force_login_with_mfa(staff, self.secretariat)
        staff.post(
            reverse("screening-review", kwargs={"pk": application.pk}),
            {
                "completeness_status": ScreeningRecord.CompletenessStatus.INCOMPLETE,
                "completeness_notes": "A corrected document is required.",
                "qualification_outcome": ScreeningRecord.QualificationOutcome.NOT_QUALIFIED,
                "screening_notes": "Screening cannot continue until the document is corrected.",
                **self.screening_document_status_payload(
                    application,
                    overrides={PDS: ScreeningDocumentReview.ReviewStatus.RETURN_FOR_RESUBMISSION},
                ),
                f"document_remarks__{PDS}": "Page 4 is not signed.",
                "operation": "save",
            },
            follow=True,
        )
        with self.captureOnCommitCallbacks(execute=True):
            process_workflow_action(application, self.secretariat, "return_to_applicant", "Please resubmit.")
        application.refresh_from_db()
        self.assertEqual(application.case.case_status, RecruitmentCase.CaseStatus.AWAITING_RESUBMISSION)
        client = Client()
        session = client.session
        session[STATUS_OTP_VERIFIED_SESSION_KEY] = {str(application.pk): timezone.now().isoformat()}
        session.save()
        return client, application

    def stage(self, client, application, uploaded_file):
        return client.post(
            reverse("applicant-resubmit-part-upload", kwargs={"token": application.public_token, "code": PDS}),
            {"file": uploaded_file},
        )

    def resubmit(self, client, application, **files):
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(
                reverse("applicant-resubmit", kwargs={"token": application.public_token}),
                {"action": "resubmit", **files},
            )

    def case_status(self, application):
        application.case.refresh_from_db()
        return application.case.case_status


class ResubmissionGateTests(ResubmissionHelpers, FormGateHelpers, BaseRecruitmentTestCase):
    def test_a_wrong_file_cannot_be_staged_for_a_returned_pds(self):
        client, application = self.returned_pds()
        response = self.stage(client, application, pdf_file(typed_certificate()))
        self.assertEqual(response.status_code, 400)
        self.assertIn("not the Personal Data Sheet", response.json()["error"])
        self.assertFalse(get_document_parts(application).exists())

    def test_resubmit_waits_for_the_whole_pds(self):
        client, application = self.returned_pds()
        before = get_current_applicant_document_map(application)[PDS]
        staged = self.stage(client, application, pdf_file(typed_pds(pages=(1, 2), label="fixed")))
        self.assertFalse(staged.json()["is_ready"])
        response = self.resubmit(client, application)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Not added yet: page 3, 4")
        self.assertEqual(self.case_status(application), RecruitmentCase.CaseStatus.AWAITING_RESUBMISSION)
        self.assertEqual(get_current_applicant_document_map(application)[PDS].pk, before.pk)

        self.stage(client, application, pdf_file(typed_pds(pages=(3, 4), label="fixed"), "rest.pdf"))
        self.assertEqual(self.resubmit(client, application).status_code, 302)
        self.assertEqual(self.case_status(application), RecruitmentCase.CaseStatus.ACTIVE)
        current = get_current_applicant_document_map(application)[PDS]
        self.assertNotEqual(current.pk, before.pk)
        self.assertEqual(DocumentFormCheck.objects.get(evidence=current).pages_seen, [1, 2, 3, 4])

    def test_the_page_without_javascript_is_checked_too(self):
        client, application = self.returned_pds()
        field = next(
            requirement.file_field_name
            for requirement in get_applicant_document_requirements(application.position)
            if requirement.code == PDS
        )
        wrong = self.resubmit(client, application, **{field: pdf_file(typed_certificate())})
        self.assertEqual(wrong.status_code, 200)
        self.assertContains(wrong, "Personal Data Sheet: This file is not the Personal Data Sheet.")
        self.assertEqual(self.case_status(application), RecruitmentCase.CaseStatus.AWAITING_RESUBMISSION)

        right = self.resubmit(client, application, **{field: pdf_file(typed_pds(label="corrected"))})
        self.assertEqual(right.status_code, 302)
        self.assertEqual(self.case_status(application), RecruitmentCase.CaseStatus.ACTIVE)
        current = get_current_applicant_document_map(application)[PDS]
        self.assertEqual(DocumentFormCheck.objects.get(evidence=current).answer, "recognised")

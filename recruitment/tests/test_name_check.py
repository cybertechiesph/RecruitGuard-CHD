"""The name check (Round 11 of docs/form-check-plan.md): is the applicant's own name on the
file they uploaded? The portal never refuses a file for it. It asks once before Submit about
the documents the name was not read on, records the answer, and tells the reviewer.

Most tests stand in for the text reader, so they run on any machine. The last class reads a
real picture and runs only where Tesseract OCR is installed."""

import io
from unittest import mock, skipUnless

from django.test import Client, SimpleTestCase
from django.urls import reverse
from PIL import Image

from .. import form_check, name_check, name_gate
from ..applicant_documents import get_document_parts
from ..models import AuditLog, DocumentNameCheck
from ..requirements import DIPLOMA, PERSONAL_DATA_SHEET, TRANSCRIPT_OF_RECORDS
from ..services import get_current_applicant_document_map
from .base import BaseRecruitmentTestCase
from .form_samples import typed_certificate, typed_pdf, typed_pds
from .test_form_check import drawn_page
from .test_form_gate import FormGateHelpers, ResubmissionHelpers, pdf_file, photo_file

PDF = "application/pdf"
JPEG = "image/jpeg"
CONFIRMED = AuditLog.Action.APPLICANT_CONFIRMED_FILES
ASK_HEADING = "We could not read your name on these documents:"
ASK_ERROR = "Tick this box after you make sure the files are yours."

# Fifty clear words that name nobody: a page the reader can read.
PLAIN_PAGE = " ".join(["certificate office position service training record"] * 9)


def photo(shade=255):
    buffer = io.BytesIO()
    Image.new("RGB", (900, 1270), (shade, shade, shade)).save(buffer, format="JPEG")
    return buffer.getvalue()


def seen(text):
    """What the reader returns for clear print: it is sure of every word."""
    return form_check.Seen(text, len(form_check.ORDINARY_WORD.findall(text)))


class FindNameTests(SimpleTestCase):
    """The rule for "found": the surname, and every first name close to it."""

    def found(self, text, first, last):
        return name_check.find_name([name_check.fold(text)], first, last)

    def test_the_ways_a_name_is_printed(self):
        for text in (
            "This certifies that MARIA CLARA R. SANTOS passed the examination",
            "Name: SANTOS, MARIA CLARA REYES   Student No. 2015-10234",
            "has conferred upon Maria Clara Reyes Santos the degree of",
            "LAST NAME SANTOS FIRST NAME MARIA CLARA MIDDLE NAME REYES",
        ):
            self.assertTrue(self.found(text, "Maria Clara", "Santos"), text)

    def test_ma_is_maria_and_accents_do_not_count(self):
        self.assertTrue(self.found("MARIA LOURDES G. PEÑAFLOR", "Ma. Lourdes", "Penaflor"))
        self.assertTrue(self.found("Ma. Lourdes G. Penaflor", "Maria Lourdes", "Peñaflor"))

    def test_a_surname_of_several_words_is_one_surname(self):
        for text in ("JUAN MIGUEL B. DELA CRUZ", "DE LA CRUZ, JUAN MIGUEL", "Juan Miguel Delacruz"):
            self.assertTrue(self.found(text, "Juan Miguel", "Dela Cruz"), text)
        self.assertTrue(self.found("ANGELO C. DE LOS REYES", "Angelo", "Delos Reyes"))

    def test_suffixes_and_initials_are_left_out(self):
        self.assertTrue(self.found("REYES, JOSE ANTONIO JR. VILLANUEVA", "Jose Antonio", "Reyes Jr."))
        self.assertTrue(self.found("JOSE ANTONIO V. REYES, JR.", "Jose Antonio V.", "Reyes"))

    def test_either_half_of_a_hyphenated_surname_is_enough(self):
        # A married applicant's school papers carry the maiden name.
        self.assertTrue(self.found("KRISTINE JOY T. MACAPAGAL", "Kristine Joy", "Macapagal-Villanueva"))
        self.assertTrue(self.found("KRISTINE JOY MACAPAGAL-VILLANUEVA", "Kristine Joy", "Macapagal-Villanueva"))
        # Too short a half proves nothing.
        self.assertFalse(self.found("JOHN PAUL GO", "John Paul", "Go-Villanueva"))

    def test_a_first_name_typed_with_a_hyphen(self):
        self.assertTrue(self.found("JOANN P. RAMOS", "Jo-Ann", "Ramos"))
        self.assertTrue(self.found("JO-ANN P. RAMOS", "Jo-Ann", "Ramos"))

    def test_the_reader_may_slip_on_a_long_word_never_on_a_short_one(self):
        self.assertTrue(self.found("RHEA MAE D. QUIAMBAQ", "Rhea Mae", "Quiambao"))
        self.assertTrue(self.found("MARIA CLARA R. SANTO5", "Maria Clara", "Santos"))
        self.assertFalse(self.found("JOSF ANTONIO V. REYES", "Jose Antonio", "Reyes"))
        self.assertFalse(self.found("JOHN PAUL L. GOT", "John Paul", "Go"))

    def test_another_person_is_not_found(self):
        paper = "This is to certify that Ms. Maria Clara R. Santos was employed in this office"
        self.assertFalse(self.found(paper, "Maria Cristina", "Santos"))  # a sister
        self.assertFalse(self.found(paper, "Maria Clara", "Reyes"))
        self.assertFalse(self.found(paper, "Juan Miguel", "Dela Cruz"))

    def test_the_first_name_must_stand_near_the_surname(self):
        # "Maria" is the signatory's, far from the applicant's surname.
        words = "JUAN B. SANTOS " + "word " * 30 + "MARIA TERESA G. CRUZ Director IV"
        self.assertFalse(self.found(words, "Maria", "Santos"))

    def test_there_must_be_a_name_to_look_for(self):
        self.assertFalse(name_check.can_look_for("", "Santos"))
        self.assertFalse(name_check.can_look_for("M.", "Santos"))
        self.assertFalse(name_check.can_look_for("Maria", ""))
        self.assertTrue(name_check.can_look_for("Maria", "Go"))


class ReadFileTests(SimpleTestCase):
    """Reading one file, and the answer for a document."""

    def answer(self, raw_bytes, content_type, first="Maria Clara", last="Santos"):
        reading = name_check.read_file(raw_bytes, content_type, first, last)
        return name_check.decide([reading], first, last)

    def test_a_typed_file_is_read_exactly(self):
        with_name = typed_pdf([["CERTIFICATE OF ELIGIBILITY", "This certifies that MARIA CLARA R. SANTOS", "x " * 40]])
        self.assertEqual(self.answer(with_name, PDF), name_check.SEEN)
        self.assertEqual(self.answer(typed_certificate(), PDF), name_check.NOT_IN_TYPED_FILE)

    def test_the_name_may_be_on_any_page(self):
        later = typed_pdf([["TRANSCRIPT OF RECORDS " + "x " * 40], ["Name: SANTOS, MARIA CLARA " + "x " * 40]])
        self.assertEqual(self.answer(later, PDF), name_check.SEEN)

    def test_a_page_with_no_words_and_no_scan_is_not_called_a_typed_file(self):
        # Print saved as drawings: nothing to read, so nothing can be said about the name.
        self.assertEqual(self.answer(typed_pdf([[]]), PDF), name_check.CANT_READ)

    def test_a_picture_is_not_checked_without_a_text_reader(self):
        with mock.patch.object(form_check, "reader_command", return_value=None):
            self.assertEqual(self.answer(photo(), JPEG), name_check.NOT_CHECKED)

    def looks(self, *what_the_reader_sees):
        """Read a photo; the reader returns the given text, look by look."""
        with mock.patch.object(form_check, "reader_command", return_value="reader"), mock.patch.object(
            form_check, "_ocr", side_effect=[seen(text) for text in what_the_reader_sees]
        ) as reader:
            answer = self.answer(photo(), JPEG)
        return answer, reader.call_count

    def test_reading_stops_as_soon_as_the_name_is_found(self):
        self.assertEqual(self.looks(PLAIN_PAGE + " MARIA CLARA R. SANTOS"), (name_check.SEEN, 1))

    def test_a_second_look_for_scattered_words(self):
        self.assertEqual(self.looks(PLAIN_PAGE, "MARIA CLARA SANTOS"), (name_check.SEEN, 2))

    def test_a_page_that_reads_well_without_the_name(self):
        self.assertEqual(self.looks(PLAIN_PAGE, PLAIN_PAGE), (name_check.NOT_SEEN, 2))

    def test_a_page_that_reads_as_few_words_is_tried_the_other_ways_up(self):
        # Upright it reads as nothing; turned, the name is there.
        self.assertEqual(
            self.looks("", "", "an", "This certifies that MARIA CLARA R. SANTOS passed"),
            (name_check.SEEN, 4),
        )

    def test_a_page_that_cannot_be_read_any_way_up(self):
        self.assertEqual(self.looks("", "", "", "", ""), (name_check.CANT_READ, 5))

    def test_one_document_of_several_files(self):
        typed = name_check.Reading(words=[["PLAIN", "PAGE"]], typed=True, readable=True)
        clear_photo = name_check.Reading(words=[["PLAIN", "PAGE"]], readable=True)
        dark_photo = name_check.Reading()
        unchecked = name_check.Reading(checked=False)
        with_name = name_check.Reading(words=[["SANTOS", "MARIA", "CLARA"]], readable=True)
        decide = lambda *readings: name_check.decide(readings, "Maria Clara", "Santos")  # noqa: E731
        self.assertEqual(decide(dark_photo, with_name), name_check.SEEN)  # page 1 of four
        self.assertEqual(decide(typed, typed), name_check.NOT_IN_TYPED_FILE)
        self.assertEqual(decide(typed, clear_photo), name_check.NOT_SEEN)
        self.assertEqual(decide(dark_photo, dark_photo), name_check.CANT_READ)
        self.assertEqual(decide(typed, unchecked), name_check.NOT_CHECKED)
        self.assertEqual(name_check.decide([typed], "", ""), name_check.NOT_CHECKED)


class NameAskTests(FormGateHelpers, BaseRecruitmentTestCase):
    """The applicant portal: one question before Submit, and what is kept."""

    def send(self, client, application, tick=False, **answers):
        data = {
            **self.portal_answers(application.position, **answers),
            "submission_confirmation": "on",
            "action": "submit",
        }
        if tick:
            data["files_are_mine"] = "on"
        with self.captureOnCommitCallbacks(execute=True):
            return client.post(
                reverse("applicant-application", kwargs={"token": application.public_token}), data
            )

    def draft_with_another_persons_diploma(self):
        """Every file carries the applicant's name except the diploma, which names someone else."""
        client, application = self.draft("name.ask@example.com")
        self.add_everything_except(client, application, DIPLOMA)
        body = self.add(client, application, DIPLOMA, pdf_file(typed_certificate(), "diploma.pdf")).json()
        return client, application, body

    def test_a_file_that_carries_the_name_is_not_listed(self):
        client, application = self.draft()
        body = self.add(
            client, application, DIPLOMA, self.form_pdf_upload(DIPLOMA, "mine", name="PAT R. APPLICANT")
        ).json()
        self.assertTrue(body["is_ready"])
        self.assertFalse(body["name_ask"])

    def test_a_file_without_the_name_is_kept_and_listed(self):
        client, application, body = self.draft_with_another_persons_diploma()
        # Never refused: a name that was not read proves little.
        self.assertTrue(body["is_ready"])
        self.assertTrue(body["name_ask"])
        self.assertEqual(body["title"], "Diploma")
        page = client.get(reverse("applicant-application", kwargs={"token": application.public_token}))
        self.assertContains(page, ASK_HEADING)
        self.assertContains(page, '<li><a href="#doc-diploma">Diploma</a></li>')

    def test_what_was_read_is_kept_encrypted(self):
        client, application, _body = self.draft_with_another_persons_diploma()
        part = get_document_parts(application, DIPLOMA).get()
        kept = bytes(part.name_reading)
        self.assertTrue(kept)
        for word in (b"MERCADO", b"Mercado", b"CERTIFICATE"):
            self.assertNotIn(word, kept)
        self.assertIn(["CERTIFICATE", "OF", "EMPLOYMENT"], [words[:3] for words in name_gate._opened(part).words])

    def test_submit_waits_for_the_one_tick(self):
        client, application, _body = self.draft_with_another_persons_diploma()
        response = self.send(client, application)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Your application was not submitted yet.")
        self.assertContains(response, ASK_HEADING)
        self.assertContains(response, ASK_ERROR)
        self.assertContains(response, '<li><a href="#doc-diploma">Diploma</a></li>')
        # Only the document in question is listed.
        self.assertNotContains(response, '<a href="#doc-personal_data_sheet">Personal Data Sheet</a></li>')
        application.refresh_from_db()
        self.assertIsNone(application.submitted_at)
        self.assertFalse(AuditLog.objects.filter(action=CONFIRMED).exists())

        response = self.send(client, application, tick=True)
        self.assertEqual(response.status_code, 302)
        application.refresh_from_db()
        self.assertIsNotNone(application.submitted_at)
        self.assertFalse(get_document_parts(application).exists())

    def test_the_tick_and_each_answer_are_kept(self):
        client, application, _body = self.draft_with_another_persons_diploma()
        self.send(client, application, tick=True)
        documents = get_current_applicant_document_map(application)
        diploma = DocumentNameCheck.objects.get(evidence=documents[DIPLOMA])
        self.assertEqual(diploma.answer, DocumentNameCheck.Answer.NOT_IN_TYPED_FILE)
        self.assertTrue(diploma.confirmed_by_applicant)
        pds = DocumentNameCheck.objects.get(evidence=documents[PERSONAL_DATA_SHEET])
        self.assertEqual(pds.answer, DocumentNameCheck.Answer.SEEN)
        self.assertFalse(pds.confirmed_by_applicant)
        entry = AuditLog.objects.get(action=CONFIRMED)
        self.assertEqual(entry.application, application)
        self.assertEqual(entry.metadata["documents"], ["Diploma"])
        self.assertEqual(
            entry.metadata["what_was_found"], {"Diploma": "Typed file, and the name is not in it"}
        )
        self.assertIn("confirmed before sending", entry.description)
        # The audit entry holds no file name and no words from the file.
        self.assertNotIn("Mercado", str(entry.metadata) + entry.description)

    def test_the_entry_is_filed_under_documents_and_files(self):
        from ..models import AUDIT_CATEGORY_BY_ACTION, audit_action_label

        self.assertEqual(AUDIT_CATEGORY_BY_ACTION[CONFIRMED], "files")
        self.assertEqual(audit_action_label(CONFIRMED), "Applicant Confirmed the Files Are Theirs")

    def test_no_question_when_every_file_carries_the_name(self):
        client, application = self.draft()
        self.add_everything_except(client, application)
        page = client.get(reverse("applicant-application", kwargs={"token": application.public_token}))
        self.assertContains(page, 'data-name-ask-box hidden')
        self.assertEqual(self.send(client, application).status_code, 302)
        self.assertFalse(AuditLog.objects.filter(action=CONFIRMED).exists())
        answers = set(DocumentNameCheck.objects.values_list("answer", flat=True))
        self.assertEqual(answers, {DocumentNameCheck.Answer.SEEN})

    def test_the_name_typed_on_the_portal_at_submit_is_the_one_looked_for(self):
        # The files say "Pat Applicant". The applicant then changes the name on the page.
        client, application = self.draft()
        self.add_everything_except(client, application)
        response = self.send(client, application, first_name="Liza", last_name="Mercado")
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, ASK_ERROR)
        # Put right again, nothing is asked: the files are not read a second time.
        with mock.patch.object(name_check, "read_file", side_effect=AssertionError("read again")):
            self.assertEqual(self.send(client, application).status_code, 302)

    def test_a_photo_is_not_asked_about_on_a_server_without_a_text_reader(self):
        client, application = self.draft()
        self.add_everything_except(client, application, DIPLOMA)
        body = self.add(client, application, DIPLOMA, photo_file("diploma.jpg")).json()
        self.assertFalse(body["name_ask"])
        self.assertEqual(self.send(client, application).status_code, 302)
        documents = get_current_applicant_document_map(application)
        kept = DocumentNameCheck.objects.get(evidence=documents[DIPLOMA])
        self.assertEqual(kept.answer, DocumentNameCheck.Answer.NOT_CHECKED)

    def test_a_file_added_before_the_check_existed_is_read_at_submit(self):
        client, application, _body = self.draft_with_another_persons_diploma()
        get_document_parts(application).update(name_reading=None, name_reading_nonce=None)
        # Nothing to say while the page is open...
        page = client.get(reverse("applicant-application", kwargs={"token": application.public_token}))
        self.assertContains(page, 'data-name-ask-box hidden')
        # ...and read when the application is sent.
        response = self.send(client, application)
        self.assertContains(response, '<li><a href="#doc-diploma">Diploma</a></li>')
        self.assertTrue(get_document_parts(application, DIPLOMA).get().name_reading)


class ReviewerNoteTests(ResubmissionHelpers, FormGateHelpers, BaseRecruitmentTestCase):
    """The office side: what the reviewer sees at screening."""

    def submitted_with_another_persons_diploma(self):
        client, application = self.draft("name.review@example.com")
        self.add_everything_except(client, application, DIPLOMA)
        self.add(client, application, DIPLOMA, pdf_file(typed_certificate(), "diploma.pdf"))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.submit(client, application).status_code, 302)
        application.refresh_from_db()
        return application

    def test_the_screening_page_names_the_files_to_look_at_first(self):
        application = self.submitted_with_another_persons_diploma()
        staff = Client()
        self.force_login_with_mfa(staff, self.secretariat)
        page = staff.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Look at these first: Diploma.")
        self.assertContains(page, "This is a typed file and the applicant&#x27;s name is not in it.")
        self.assertContains(page, "The applicant confirmed before sending that the file is theirs.")
        self.assertContains(page, "The applicant&#x27;s name was read on this file.")
        self.assertContains(page, "data-name-check data-needs-look", count=1)

    def test_nothing_is_said_when_every_name_was_read(self):
        _client, application, _response = self.apply_through_portal("all.read@example.com")
        staff = Client()
        self.force_login_with_mfa(staff, self.secretariat)
        page = staff.get(reverse("application-detail", kwargs={"pk": application.pk}))
        self.assertNotContains(page, "Look at these first")
        self.assertNotContains(page, "data-name-check data-needs-look")
        self.assertContains(page, "The applicant&#x27;s name was read on this file.")

    def test_the_words_for_each_answer(self):
        application = self.submitted_with_another_persons_diploma()
        evidence = get_current_applicant_document_map(application)[TRANSCRIPT_OF_RECORDS]
        answers = DocumentNameCheck.Answer

        def note(answer, confirmed=False):
            DocumentNameCheck.objects.update_or_create(
                evidence=evidence, defaults={"answer": answer, "confirmed_by_applicant": confirmed}
            )
            return name_gate.reviewer_note(evidence)

        self.assertFalse(note(answers.SEEN)["needs_look"])
        not_seen = note(answers.NOT_SEEN, confirmed=True)
        self.assertTrue(not_seen["needs_look"])
        self.assertIn("Handwriting, decorative lettering and unclear photos often cause this.", not_seen["text"])
        self.assertIn("The applicant confirmed", not_seen["text"])
        unread = note(answers.CANT_READ)
        self.assertTrue(unread["needs_look"])
        self.assertIn("could not be read", unread["text"])
        self.assertNotIn("The applicant confirmed", unread["text"])
        not_checked = note(answers.NOT_CHECKED)
        self.assertFalse(not_checked["needs_look"])
        self.assertIn("no text reader", not_checked["text"])
        # A document put in by the office, or sent before the check existed: no note.
        DocumentNameCheck.objects.filter(evidence=evidence).delete()
        self.assertIsNone(name_gate.reviewer_note(evidence))

    def test_a_returned_document_sent_again_is_read_and_the_applicant_is_not_asked(self):
        client, application = self.returned_pds()
        self.assertEqual(self.stage(client, application, pdf_file(typed_pds(label="again"))).status_code, 200)
        self.assertEqual(self.resubmit(client, application).status_code, 302)
        evidence = get_current_applicant_document_map(application)[PERSONAL_DATA_SHEET]
        kept = DocumentNameCheck.objects.get(evidence=evidence)
        self.assertEqual(kept.answer, DocumentNameCheck.Answer.NOT_IN_TYPED_FILE)
        self.assertFalse(kept.confirmed_by_applicant)
        self.assertNotIn("The applicant confirmed", name_gate.reviewer_note(evidence)["text"])


@skipUnless(form_check.reader_command(), "Tesseract OCR is not installed on this machine")
class RealReaderTests(SimpleTestCase):
    """A real picture, read by the real text reader."""

    def certificate(self):
        return drawn_page(
            [
                ("CERTIFICATE OF EMPLOYMENT", 60),
                ("TO WHOM IT MAY CONCERN:", 34),
                ("This is to certify that Ms. Maria Clara R. Santos was employed", 34),
                ("in this office as Nurse I from 1 January 2021 to 31 December 2025", 34),
                ("with a very satisfactory performance rating for all rating periods.", 34),
                ("This certification is issued upon the request of the above-named", 34),
                ("person for whatever legal purpose it may serve.", 34),
            ]
        )

    def answer(self, raw_bytes, first, last):
        return name_check.decide([name_check.read_file(raw_bytes, "image/png", first, last)], first, last)

    def test_the_owner_is_found_and_another_person_is_not(self):
        picture = self.certificate()
        self.assertEqual(self.answer(picture, "Maria Clara", "Santos"), name_check.SEEN)
        self.assertEqual(self.answer(picture, "Juan Miguel", "Dela Cruz"), name_check.NOT_SEEN)

    def test_a_page_on_its_side_is_turned(self):
        buffer = io.BytesIO()
        Image.open(io.BytesIO(self.certificate())).rotate(90, expand=True).save(buffer, format="PNG")
        self.assertEqual(self.answer(buffer.getvalue(), "Maria Clara", "Santos"), name_check.SEEN)

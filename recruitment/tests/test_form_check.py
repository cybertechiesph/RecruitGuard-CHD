"""The form check: is the file in the PDS or Work Experience Sheet slot really that form?
(client IT request, December 2026; docs/form-check-plan.md).

Most tests stand in for the text reader, so they run on any machine. The last class reads
real pictures and runs only where Tesseract OCR is installed."""

import io
import json
import tempfile
from pathlib import Path
from unittest import mock, skipUnless

from django.conf import settings
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from .. import form_check
from ..form_check import (
    CANT_READ,
    NOT_CHECKED,
    NOT_THE_FORM,
    OLD_FORM,
    RECOGNISED,
    YEAR_NOT_CONFIRMED,
    PageReading,
    check_form,
)
from .form_samples import FILLER, WARNING_LINE, pds_footer, typed_certificate, typed_pdf, typed_pds, typed_wes
from ..requirements import (
    DIPLOMA,
    PDS_CURRENT_REVISION,
    PERSONAL_DATA_SHEET,
    WORK_EXPERIENCE_SHEET,
)

PDF = "application/pdf"
JPEG = "image/jpeg"

def photo(shade=255):
    buffer = io.BytesIO()
    Image.new("RGB", (900, 1270), (shade, shade, shade)).save(buffer, format="JPEG")
    return buffer.getvalue()


def pds_page_1(years=(PDS_CURRENT_REVISION,), form_number=True):
    return PageReading(
        source="picture", readable=True, pds_title=True, form_number=form_number,
        years=tuple(years), page_number=1 if form_number else 0,
    )


def pds_later_page(page, years=(PDS_CURRENT_REVISION,)):
    return PageReading(source="picture", readable=True, form_number=True, years=tuple(years), page_number=page)


OTHER_READABLE_PAGE = PageReading(source="picture", readable=True)
UNREADABLE_PAGE = PageReading(source="picture", readable=False)


class TypedFormCheckTests(SimpleTestCase):
    """A typed PDF is read from its own text; no text reader is involved."""

    def setUp(self):
        patcher = mock.patch.object(form_check, "reader_command", return_value=None)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_typed_pds_is_recognised_with_its_year_and_pages(self):
        result = check_form(PERSONAL_DATA_SHEET, [(typed_pds(), PDF)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.year, PDS_CURRENT_REVISION)
        self.assertEqual(result.pages_seen, (1, 2, 3, 4))
        self.assertEqual(result.page_count, 4)
        self.assertEqual(result.read_from, "text")
        self.assertTrue(result.accepted)
        self.assertFalse(result.refused)

    def test_a_typed_pds_of_an_earlier_revision_is_an_old_form(self):
        result = check_form(PERSONAL_DATA_SHEET, [(typed_pds(year="2017"), PDF)])
        self.assertEqual(result.answer, OLD_FORM)
        self.assertEqual(result.year, "2017")
        self.assertTrue(result.refused)

    def test_a_revision_newer_than_the_portal_knows_is_not_called_old(self):
        result = check_form(PERSONAL_DATA_SHEET, [(typed_pds(year="2031"), PDF)])
        self.assertEqual(result.answer, YEAR_NOT_CONFIRMED)
        self.assertEqual(result.year, "2031")
        self.assertTrue(result.accepted)

    def test_another_document_is_not_the_form(self):
        result = check_form(PERSONAL_DATA_SHEET, [(typed_certificate(), PDF)])
        self.assertEqual(result.answer, NOT_THE_FORM)
        self.assertEqual(result.pages_seen, ())

    def test_the_csc_guide_is_not_taken_for_the_pds(self):
        # The guide's heading and text name the Personal Data Sheet and carry "Revised 2026",
        # but never as a title on a line of its own.
        guide = Path(settings.BASE_DIR, "static", "forms", "csc-pds-guide-revised-2026.pdf").read_bytes()
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(guide, PDF)]).answer, NOT_THE_FORM)
        self.assertEqual(check_form(WORK_EXPERIENCE_SHEET, [(guide, PDF)]).answer, NOT_THE_FORM)

    def test_the_title_inside_a_sentence_does_not_count(self):
        letter = typed_pdf(
            [[
                "Guide to Filling Out the Personal Data Sheet (CS Form No. 212, Revised 2026)",
                "Attached is my Personal Data Sheet and my Work Experience Sheet for your review.",
                FILLER,
            ]]
        )
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(letter, PDF)]).answer, NOT_THE_FORM)
        self.assertEqual(check_form(WORK_EXPERIENCE_SHEET, [(letter, PDF)]).answer, NOT_THE_FORM)

    def test_the_title_may_share_its_line_with_the_form_number_and_year(self):
        # Some PDF writers put the three heading items on one line.
        page = ["CS Form No. 212 Revised 2026 PERSONAL DATA SHEET", WARNING_LINE, FILLER, pds_footer(1)]
        result = check_form(PERSONAL_DATA_SHEET, [(typed_pdf([page]), PDF)])
        self.assertEqual(result.answer, RECOGNISED)

    def test_a_title_without_the_form_number_is_not_the_official_form(self):
        home_made = typed_pdf([["PERSONAL DATA SHEET", "Name: Liza Mercado   Address: Calamba City, Laguna", FILLER]])
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(home_made, PDF)]).answer, NOT_THE_FORM)

    def test_later_pages_alone_are_the_form_and_say_which_pages_they_are(self):
        result = check_form(PERSONAL_DATA_SHEET, [(typed_pds(pages=(2, 3, 4)), PDF)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.pages_seen, (2, 3, 4))

    def test_pages_added_as_separate_files_are_read_together(self):
        files = [(typed_pds(pages=(1, 2)), PDF), (typed_pds(pages=(3, 4)), PDF)]
        result = check_form(PERSONAL_DATA_SHEET, files)
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.pages_seen, (1, 2, 3, 4))
        self.assertEqual(result.page_count, 4)

    def test_a_typed_work_experience_sheet_is_recognised(self):
        result = check_form(WORK_EXPERIENCE_SHEET, [(typed_wes(), PDF)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.year, "")

    def test_the_two_forms_in_each_other_s_slot_are_refused_and_named(self):
        wes_in_pds_slot = check_form(PERSONAL_DATA_SHEET, [(typed_wes(), PDF)])
        self.assertEqual(wes_in_pds_slot.answer, NOT_THE_FORM)
        self.assertEqual(wes_in_pds_slot.looks_like, WORK_EXPERIENCE_SHEET)
        # PDS page 1 names the Work Experience Sheet in its warning line, never as a title.
        pds_in_wes_slot = check_form(WORK_EXPERIENCE_SHEET, [(typed_pds(), PDF)])
        self.assertEqual(pds_in_wes_slot.answer, NOT_THE_FORM)
        self.assertEqual(pds_in_wes_slot.looks_like, PERSONAL_DATA_SHEET)

    def test_a_nearly_empty_typed_page_is_not_the_form(self):
        # No picture on the page, so there is nothing for a text reader to do: it is a typed
        # page that says next to nothing.
        nearly_empty = typed_pdf([["Test document"]])
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(nearly_empty, PDF)]).answer, NOT_THE_FORM)

    def test_a_file_can_be_read_once_and_decided_later(self):
        pages, page_count = form_check.read_file(typed_pds(), PDF)
        kept = json.loads(json.dumps([page.as_dict() for page in pages]))
        result = form_check.decide(
            PERSONAL_DATA_SHEET, [PageReading.from_dict(page) for page in kept], page_count
        )
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.pages_seen, (1, 2, 3, 4))
        self.assertEqual(result.page_count, 4)
        self.assertIsNone(form_check.decide(DIPLOMA, pages, page_count))

    def test_a_document_without_an_official_template_is_not_checked(self):
        self.assertIsNone(check_form(DIPLOMA, [(typed_certificate(), PDF)]))
        self.assertFalse(form_check.is_checked_form(DIPLOMA))
        self.assertTrue(form_check.is_checked_form(PERSONAL_DATA_SHEET))

    def test_the_answer_can_be_stored_as_json(self):
        stored = json.loads(json.dumps(check_form(PERSONAL_DATA_SHEET, [(typed_pds(), PDF)]).as_dict()))
        self.assertEqual(stored["answer"], RECOGNISED)
        self.assertEqual(stored["pages_seen"], [1, 2, 3, 4])

    def test_without_a_text_reader_a_typed_form_is_still_checked_and_a_picture_is_not(self):
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(typed_pds(), PDF)]).answer, RECOGNISED)
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(photo(), JPEG)]).answer, NOT_CHECKED)
        self.assertEqual(check_form(WORK_EXPERIENCE_SHEET, [(photo(), JPEG)]).answer, NOT_CHECKED)


class PictureDecisionTests(SimpleTestCase):
    """What the check answers from pictures, given what the reader saw on each page."""

    def setUp(self):
        patcher = mock.patch.object(form_check, "reader_command", return_value="reader")
        patcher.start()
        self.addCleanup(patcher.stop)

    def check(self, requirement_code, readings):
        with mock.patch.object(
            form_check, "read_picture", side_effect=[(reading, 0) for reading in readings]
        ) as read_picture:
            result = check_form(requirement_code, [(photo(), JPEG)] * len(readings))
        self.assertEqual(read_picture.call_count, len(readings))
        return result

    def test_photos_of_the_pds_are_recognised_when_two_pages_agree_on_the_year(self):
        result = self.check(PERSONAL_DATA_SHEET, [pds_page_1(), pds_later_page(2), pds_later_page(3), pds_later_page(4)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.pages_seen, (1, 2, 3, 4))
        self.assertEqual(result.read_from, "picture")

    def test_one_misread_year_is_outvoted_by_the_other_pages(self):
        # Seen in testing: "2026" read as "2005" on one page.
        result = self.check(PERSONAL_DATA_SHEET, [pds_page_1(years=("2005",)), pds_later_page(2), pds_later_page(3)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.year, PDS_CURRENT_REVISION)

    def test_a_year_read_on_one_page_only_is_not_trusted(self):
        current = self.check(PERSONAL_DATA_SHEET, [pds_page_1(), pds_later_page(2, years=())])
        self.assertEqual(current.answer, YEAR_NOT_CONFIRMED)
        self.assertEqual(current.year, "")
        # ... so a file is never called old on a single reading either.
        old = self.check(PERSONAL_DATA_SHEET, [pds_page_1(years=("2017",)), pds_later_page(2, years=())])
        self.assertEqual(old.answer, YEAR_NOT_CONFIRMED)
        self.assertTrue(old.accepted)

    def test_two_pages_agreeing_on_an_earlier_year_make_an_old_form(self):
        result = self.check(PERSONAL_DATA_SHEET, [pds_page_1(years=("2017",)), pds_later_page(2, years=("2017",))])
        self.assertEqual(result.answer, OLD_FORM)
        self.assertEqual(result.year, "2017")

    def test_a_tie_between_two_years_confirms_neither(self):
        result = self.check(
            PERSONAL_DATA_SHEET,
            [pds_page_1(years=("2017",)), pds_later_page(2, years=("2017",)), pds_later_page(3), pds_later_page(4)],
        )
        self.assertEqual(result.answer, YEAR_NOT_CONFIRMED)

    def test_a_readable_picture_of_something_else_is_not_the_form(self):
        self.assertEqual(self.check(PERSONAL_DATA_SHEET, [OTHER_READABLE_PAGE]).answer, NOT_THE_FORM)
        self.assertEqual(self.check(WORK_EXPERIENCE_SHEET, [OTHER_READABLE_PAGE]).answer, NOT_THE_FORM)

    def test_a_picture_nobody_can_read_is_cant_read_not_wrong(self):
        self.assertEqual(self.check(PERSONAL_DATA_SHEET, [UNREADABLE_PAGE]).answer, CANT_READ)
        self.assertEqual(self.check(WORK_EXPERIENCE_SHEET, [UNREADABLE_PAGE]).answer, CANT_READ)
        mixed = self.check(PERSONAL_DATA_SHEET, [OTHER_READABLE_PAGE, UNREADABLE_PAGE])
        self.assertEqual(mixed.answer, CANT_READ)

    def test_the_heading_alone_is_not_enough_and_asks_for_a_clearer_picture(self):
        # A soft photo: the big title is readable, the small print is not.
        result = self.check(PERSONAL_DATA_SHEET, [pds_page_1(years=(), form_number=False)])
        self.assertEqual(result.answer, CANT_READ)

    def test_a_photo_of_the_work_experience_sheet_is_recognised(self):
        page = PageReading(source="picture", readable=True, wes_title=True, form_number=True)
        self.assertEqual(self.check(WORK_EXPERIENCE_SHEET, [page]).answer, RECOGNISED)
        in_pds_slot = self.check(PERSONAL_DATA_SHEET, [page])
        self.assertEqual(in_pds_slot.answer, NOT_THE_FORM)
        self.assertEqual(in_pds_slot.looks_like, WORK_EXPERIENCE_SHEET)

    def test_a_scanned_page_inside_a_pdf_goes_to_the_reader(self):
        from ..applicant_documents import combine_parts_to_pdf

        scanned = combine_parts_to_pdf([(photo(), JPEG), (photo(), JPEG)])
        with mock.patch.object(
            form_check, "read_picture", side_effect=[(pds_page_1(), 0), (pds_later_page(2), 0)]
        ) as read_picture:
            result = check_form(PERSONAL_DATA_SHEET, [(scanned, PDF)])
        self.assertEqual(read_picture.call_count, 2)
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.page_count, 2)

    def test_typed_and_scanned_pages_are_read_together(self):
        with mock.patch.object(form_check, "read_picture", side_effect=[(pds_later_page(2), 0)]):
            result = check_form(PERSONAL_DATA_SHEET, [(typed_pds(pages=(1,)), PDF), (photo(), JPEG)])
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.read_from, "picture and text")
        self.assertEqual(result.pages_seen, (1, 2))

    def test_a_blurry_work_experience_sheet_is_cant_read_not_another_document(self):
        # The sheet is headed "Attachment to CS Form No. 212". The number without the title is
        # a poor picture of the sheet.
        number_only = PageReading(source="picture", readable=True, form_number=True)
        self.assertEqual(self.check(WORK_EXPERIENCE_SHEET, [number_only]).answer, CANT_READ)

    def test_later_pds_pages_in_the_work_experience_slot_are_named(self):
        result = self.check(WORK_EXPERIENCE_SHEET, [pds_later_page(2), pds_later_page(3)])
        self.assertEqual(result.answer, NOT_THE_FORM)
        self.assertEqual(result.looks_like, PERSONAL_DATA_SHEET)

    def test_only_the_first_pages_are_read(self):
        readings = [OTHER_READABLE_PAGE] * form_check.MAX_PAGES_READ
        with mock.patch.object(
            form_check, "read_picture", side_effect=[(reading, 0) for reading in readings]
        ) as read_picture:
            result = check_form(PERSONAL_DATA_SHEET, [(photo(), JPEG)] * (form_check.MAX_PAGES_READ + 2))
        self.assertEqual(read_picture.call_count, form_check.MAX_PAGES_READ)
        self.assertEqual(result.page_count, form_check.MAX_PAGES_READ + 2)
        self.assertEqual(result.answer, NOT_THE_FORM)

    def test_when_the_time_is_used_up_the_answer_comes_from_the_pages_already_read(self):
        # A long wrong document must stay "not the form"; it must not turn into "can't read".
        with mock.patch.object(form_check, "CHECK_SECONDS", -1), mock.patch.object(
            form_check, "read_picture"
        ) as read_picture:
            nothing_read = check_form(PERSONAL_DATA_SHEET, [(photo(), JPEG)] * 3)
        read_picture.assert_not_called()
        self.assertEqual(nothing_read.answer, CANT_READ)
        self.assertEqual(nothing_read.page_count, 3)

        def reads_one_page_then_time_is_up(image, turn, deadline):
            clock.return_value = deadline + 1
            return OTHER_READABLE_PAGE, 0

        with mock.patch.object(form_check.time, "monotonic", return_value=100.0) as clock, mock.patch.object(
            form_check, "read_picture", side_effect=reads_one_page_then_time_is_up
        ) as read_picture:
            result = check_form(PERSONAL_DATA_SHEET, [(photo(), JPEG)] * 3)
        self.assertEqual(read_picture.call_count, 1)
        self.assertEqual(result.answer, NOT_THE_FORM)
        self.assertEqual(result.page_count, 3)

    def test_a_broken_picture_is_cant_read(self):
        with mock.patch.object(form_check, "read_picture") as read_picture:
            result = check_form(PERSONAL_DATA_SHEET, [(b"not a picture at all", JPEG)])
        read_picture.assert_not_called()
        self.assertEqual(result.answer, CANT_READ)


HEADING_SEEN = "CS Form No. 212\nRevised 2026\nPERSONAL DATA SHEET\nWARNING: Any misrepresentation made in the"
FOOTER_SEEN = "SIGNATURE DATE\nCS FORM 212 (Revised 2026), Page 1 of 4"
NOISE = "~| ;.,\n_ - |"
ORDINARY_TEXT = (
    "Republic of the Philippines certificate of employment this is to certify that the "
    "bearer has rendered satisfactory service in this office from January until present"
)


class ReadPictureTests(SimpleTestCase):
    """How one picture is read: which strips, which way up, and the second look."""

    def setUp(self):
        patcher = mock.patch.object(form_check, "reader_command", return_value="reader")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.page = Image.new("RGB", (900, 1270), "white")

    def read(self, seen, first_turn=0):
        """`seen` is what the reader returns, look by look. Plain text stands for clear print:
        the reader is sure of every word in it."""
        looks = [
            look
            if isinstance(look, form_check.Seen)
            else form_check.Seen(look, len(form_check.ORDINARY_WORD.findall(look)))
            for look in seen
        ]
        with mock.patch.object(form_check, "_ocr", side_effect=looks) as reader:
            reading, turn = form_check.read_picture(self.page, first_turn)
        return reading, turn, reader.call_count

    def test_an_upright_page_is_read_from_its_top_and_bottom_strips(self):
        reading, turn, calls = self.read([HEADING_SEEN, FOOTER_SEEN])
        self.assertEqual((turn, calls), (0, 2))
        self.assertTrue(reading.pds_title and reading.form_number and reading.readable)
        self.assertEqual(reading.years, ("2026",))
        self.assertEqual(reading.page_number, 1)
        self.assertEqual(reading.source, "picture")

    def test_an_upside_down_page_is_turned_until_it_reads(self):
        reading, turn, calls = self.read([NOISE, NOISE, HEADING_SEEN, FOOTER_SEEN])
        self.assertEqual((turn, calls), (180, 4))
        self.assertTrue(reading.pds_title)

    def test_the_next_page_starts_the_way_the_last_one_was_turned(self):
        reading, turn, calls = self.read([HEADING_SEEN, FOOTER_SEEN], first_turn=180)
        self.assertEqual((turn, calls), (180, 2))

    def test_a_second_look_finds_small_print_the_first_look_missed(self):
        seen = ["PERSONAL DATA SHEET\nWARNING: Any misrepresentation", NOISE, "CS Form No. 212\nRevised 2026", FOOTER_SEEN]
        reading, turn, calls = self.read(seen)
        self.assertEqual(calls, 4)
        self.assertTrue(reading.pds_title and reading.form_number)
        self.assertEqual(reading.years, ("2026",))
        self.assertEqual(reading.page_number, 1)

    def test_a_title_read_with_a_small_mistake_still_counts(self):
        reading, _, _ = self.read(["CS Form No. 212\nPERSONAL DATA SHEFT", FOOTER_SEEN])
        self.assertTrue(reading.pds_title)

    def test_the_guide_heading_is_not_the_title(self):
        seen = ["GUIDE TO FILLING OUT THE PERSONAL DATA SHEET\n" + ORDINARY_TEXT, NOISE] * 4
        reading, _, calls = self.read([*seen, NOISE])
        self.assertEqual(calls, 9)  # four ways up, then a closer look at the foot
        self.assertFalse(reading.pds_title)
        self.assertTrue(reading.readable)

    def test_the_work_experience_sheet_title_is_read(self):
        reading, _, calls = self.read(["WORK EXPERIENCE SHEET\nInstructions: 1. Include only the work", NOISE])
        self.assertEqual(calls, 2)
        self.assertTrue(reading.wes_title)
        self.assertFalse(reading.pds_title)

    def test_a_page_with_ordinary_words_and_no_form_wording_was_read(self):
        reading, _, calls = self.read([ORDINARY_TEXT, NOISE] * 4 + [NOISE])
        self.assertEqual(calls, 9)
        self.assertTrue(reading.readable)
        self.assertFalse(reading.pds_title or reading.wes_title or reading.form_number)

    def test_a_page_with_hardly_any_words_was_not_read(self):
        reading, _, calls = self.read([NOISE, "the of"] * 4)
        self.assertEqual(calls, 8)
        self.assertFalse(reading.readable)

    def test_letter_groups_the_reader_is_not_sure_of_are_noise_not_words(self):
        # A dark, grainy photo: plenty of "words", and the reader is sure of two of them.
        grain = form_check.Seen(ORDINARY_TEXT, 2)
        reading, _, calls = self.read([grain, grain] * 4)
        self.assertEqual(calls, 8)
        self.assertFalse(reading.readable)

    def test_a_clear_page_with_little_at_its_top_and_bottom_is_counted_whole(self):
        # A certificate: a short heading, an empty foot, and its words in the middle.
        heading = "Republic of the Philippines\nDepartment of Health\nCERTIFICATE OF EMPLOYMENT"
        reading, _, calls = self.read([heading, NOISE] * 4 + [ORDINARY_TEXT, NOISE])
        self.assertEqual(calls, 10)  # four ways up, the whole page, the foot
        self.assertTrue(reading.readable)
        self.assertFalse(reading.pds_title or reading.wes_title or reading.form_number)

    def test_a_sparse_page_that_reads_no_better_whole_was_not_read(self):
        heading = "Republic of the Philippines\nDepartment of Health\nCERTIFICATE OF EMPLOYMENT"
        reading, _, calls = self.read([heading, NOISE] * 4 + [NOISE])
        self.assertEqual(calls, 9)
        self.assertFalse(reading.readable)

    def test_a_closer_look_at_the_foot_finds_a_later_page_of_the_pds(self):
        # Page 3: nothing at the top says so, and the first look missed the footer's small print.
        seen = [NOISE, NOISE, ORDINARY_TEXT, NOISE, NOISE, NOISE, NOISE, NOISE]
        reading, turn, calls = self.read([*seen, "CS FORM 212 (Revised 2026), Page 3 of 4"])
        self.assertEqual((turn, calls), (180, 9))  # looked at the way up that read best
        self.assertTrue(reading.form_number and reading.readable)
        self.assertEqual((reading.page_number, reading.years), (3, ("2026",)))

    def test_the_reader_s_word_table_becomes_lines_and_a_count_of_sure_words(self):
        table = "\n".join(
            "\t".join(str(cell) for cell in row)
            for row in [
                ("level", "page_num", "block_num", "par_num", "line_num", "word_num",
                 "left", "top", "width", "height", "conf", "text"),
                (4, 1, 1, 1, 1, 0, 0, 0, 900, 40, -1, ""),
                (5, 1, 1, 1, 1, 1, 0, 0, 200, 40, 96.4, "PERSONAL"),
                (5, 1, 1, 1, 1, 2, 210, 0, 100, 40, 95.1, "DATA"),
                (5, 1, 1, 1, 1, 3, 320, 0, 120, 40, 93.0, "SHEET"),
                (5, 1, 1, 1, 2, 1, 0, 50, 120, 30, 31.5, "oeeni"),
                (5, 1, 1, 1, 2, 2, 130, 50, 60, 30, 88.0, "of"),
                (5, 1, 2, 1, 1, 1, 0, 400, 160, 30, 91.0, "Surname/Name"),
            ]
        )
        seen = form_check._seen_from(table)
        self.assertEqual(seen.text, "PERSONAL DATA SHEET\noeeni of\nSurname/Name")
        # "oeeni" is not sure, "of" is too short to count, "Surname/Name" is two words.
        self.assertEqual(seen.sure_words, 5)

    def test_reading_stops_when_the_time_is_used_up(self):
        with mock.patch.object(form_check, "_ocr") as reader:
            reading, _ = form_check.read_picture(self.page, 0, deadline=0)
        reader.assert_not_called()
        self.assertFalse(reading.readable)

    def test_a_reader_that_fails_gives_an_unread_strip_not_an_error(self):
        with mock.patch.object(form_check.subprocess, "run", side_effect=OSError("gone")):
            self.assertEqual(form_check._ocr(self.page, 6), form_check.Seen("", 0))


class FormCheckCommandTests(SimpleTestCase):
    def test_it_says_what_the_portal_would_answer_for_a_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "pds.pdf")
            path.write_bytes(typed_pds())
            out = io.StringIO()
            call_command("form_check", "--form", "pds", str(path), stdout=out)
        self.assertIn("Answer: Recognised", out.getvalue())
        self.assertIn("PDS pages seen: 1, 2, 3, 4", out.getvalue())

    def test_it_needs_to_know_which_document_and_refuses_other_file_types(self):
        with self.assertRaisesMessage(CommandError, "--form pds or --form wes"):
            call_command("form_check", "some.pdf")
        with self.assertRaisesMessage(CommandError, "only PDF, JPG and PNG"):
            call_command("form_check", "--form", "pds", "sheet.docx")

    def test_it_reports_a_missing_text_reader(self):
        with mock.patch.object(form_check, "reader_command", return_value=None):
            with self.assertRaisesMessage(CommandError, "Text reader: NOT FOUND"):
                call_command("form_check")

    def test_the_reader_can_be_switched_off_or_pointed_at_a_path(self):
        self.assertIsNone(form_check._find_reader("off"))
        self.assertIsNone(form_check._find_reader("no-such-text-reader-program"))


def drawn_page(lines, footer="", size=(1654, 2339)):
    """A page drawn the way a clean scan looks: big heading lines at the top, small print at
    the bottom. `lines` is a list of (text, letter height in pixels)."""
    page = Image.new("RGB", size, "white")
    draw = ImageDraw.Draw(page)
    y = 70
    for text, height in lines:
        draw.text((90, y), text, fill="black", font=ImageFont.load_default(size=height))
        y += round(height * 1.7)
    if footer:
        draw.text((90, size[1] - 110), footer, fill="black", font=ImageFont.load_default(size=30))
    buffer = io.BytesIO()
    page.save(buffer, format="PNG")
    return buffer.getvalue()


def drawn_pds(year=PDS_CURRENT_REVISION):
    first = drawn_page(
        [("CS Form No. 212", 30), (f"Revised {year}", 30), ("PERSONAL DATA SHEET", 64), (WARNING_LINE[:95], 26)],
        footer=pds_footer(1, year),
    )
    second = drawn_page([("VI. VOLUNTARY WORK OR INVOLVEMENT IN CIVIC ORGANIZATIONS", 30)], footer=pds_footer(2, year))
    return [(first, "image/png"), (second, "image/png")]


@skipUnless(form_check.reader_command(), "Tesseract OCR is not installed on this machine")
class RealReaderTests(SimpleTestCase):
    """The same answers from real pictures, read by the real text reader."""

    def test_pictures_of_the_pds_are_recognised(self):
        result = check_form(PERSONAL_DATA_SHEET, drawn_pds())
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.year, PDS_CURRENT_REVISION)
        self.assertEqual(result.pages_seen, (1, 2))
        self.assertEqual(result.read_from, "picture")

    def test_upside_down_pictures_are_still_recognised(self):
        turned = []
        for raw_bytes, content_type in drawn_pds():
            buffer = io.BytesIO()
            Image.open(io.BytesIO(raw_bytes)).rotate(180).save(buffer, format="PNG")
            turned.append((buffer.getvalue(), content_type))
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, turned).answer, RECOGNISED)

    def test_tilted_photos_are_straightened_and_recognised(self):
        tilted = []
        for raw_bytes, content_type in drawn_pds():
            buffer = io.BytesIO()
            page = Image.open(io.BytesIO(raw_bytes)).convert("RGB")
            # A phone held at an angle over a brown table.
            page.rotate(8, expand=True, fillcolor=(92, 70, 52)).save(buffer, format="PNG")
            tilted.append((buffer.getvalue(), content_type))
        result = check_form(PERSONAL_DATA_SHEET, tilted)
        self.assertEqual(result.answer, RECOGNISED)
        self.assertEqual(result.pages_seen, (1, 2))

    def test_a_level_page_is_left_as_it_is(self):
        page = Image.open(io.BytesIO(drawn_pds()[0][0])).convert("RGB")
        self.assertIs(form_check._level_page(page), page)

    def test_pictures_of_an_earlier_revision_are_an_old_form(self):
        result = check_form(PERSONAL_DATA_SHEET, drawn_pds(year="2017"))
        self.assertEqual(result.answer, OLD_FORM)
        self.assertEqual(result.year, "2017")

    def test_a_picture_of_another_document_is_not_the_form(self):
        other = drawn_page(
            [("CERTIFICATE OF EMPLOYMENT", 60)]
            + [(ORDINARY_TEXT[start:start + 70], 30) for start in range(0, 140, 70)],
            footer="This certificate is issued upon the request of the employee for whatever purpose",
        )
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(other, "image/png")]).answer, NOT_THE_FORM)
        self.assertEqual(check_form(WORK_EXPERIENCE_SHEET, [(other, "image/png")]).answer, NOT_THE_FORM)

    def test_a_picture_with_nothing_to_read_is_cant_read(self):
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(photo(shade=120), JPEG)]).answer, CANT_READ)

    def test_a_picture_of_the_work_experience_sheet_is_recognised(self):
        wes = drawn_page([("WORK EXPERIENCE SHEET", 60), ("Instructions: 1. Include only the work experiences relevant", 30)])
        self.assertEqual(check_form(WORK_EXPERIENCE_SHEET, [(wes, "image/png")]).answer, RECOGNISED)
        self.assertEqual(check_form(PERSONAL_DATA_SHEET, [(wes, "image/png")]).looks_like, WORK_EXPERIENCE_SHEET)

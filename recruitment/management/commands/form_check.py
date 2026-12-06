import io
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from PIL import Image, ImageDraw, ImageFont

from recruitment import form_check
from recruitment.requirements import PERSONAL_DATA_SHEET, WORK_EXPERIENCE_SHEET

FORMS = {"pds": PERSONAL_DATA_SHEET, "wes": WORK_EXPERIENCE_SHEET}
CONTENT_TYPES = {".pdf": "application/pdf", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png"}
ANSWERS = {
    form_check.RECOGNISED: "Recognised",
    form_check.YEAR_NOT_CONFIRMED: "It is the form, but the revision year could not be confirmed",
    form_check.OLD_FORM: "An old revision of the form",
    form_check.NOT_THE_FORM: "Not the form",
    form_check.CANT_READ: "Can't read it",
    form_check.NOT_CHECKED: "Not checked: it is a picture and no text reader is installed",
}


class Command(BaseCommand):
    help = (
        "The PDS / Work Experience Sheet form check. With no files: says whether the text "
        "reader (Tesseract OCR) is installed and working. With --form and files: says what "
        "the portal would answer for those files, taken together as one document."
    )

    def add_arguments(self, parser):
        parser.add_argument("--form", choices=sorted(FORMS), help="Which document the files are for.")
        parser.add_argument("files", nargs="*", help="PDF, JPG or PNG files, in page order.")

    def handle(self, *args, **options):
        if options["files"]:
            if not options["form"]:
                raise CommandError("Say which document the files are for: --form pds or --form wes.")
            return self._check_files(FORMS[options["form"]], options["files"])
        self._report_reader()

    def _report_reader(self):
        command = form_check.reader_command()
        if not command:
            raise CommandError(
                "Text reader: NOT FOUND. Typed PDFs are still checked; scans and photos cannot be "
                "read. Install Tesseract OCR, or set FORM_CHECK_TESSERACT_CMD to its full path."
            )
        self.stdout.write(f"Text reader: {command}")
        self.stdout.write(f"Version: {form_check.reader_version() or 'unknown'}")
        seen = form_check._ocr(self._test_picture(), 6)
        if "PERSONAL" not in seen.text.upper():
            raise CommandError(
                "The text reader started but could not read a test picture. Check that its "
                "English language file is installed (Ubuntu: the package tesseract-ocr-eng)."
            )
        self.stdout.write(self.style.SUCCESS("It read a test picture correctly."))

    def _test_picture(self):
        picture = Image.new("RGB", (1200, 220), "white")
        ImageDraw.Draw(picture).text(
            (60, 60), form_check.PDS_TITLE, fill="black", font=ImageFont.load_default(size=72)
        )
        return picture

    def _check_files(self, requirement_code, paths):
        files = []
        for name in paths:
            path = Path(name)
            content_type = CONTENT_TYPES.get(path.suffix.lower())
            if not content_type:
                raise CommandError(f"{name}: only PDF, JPG and PNG files can be checked.")
            if not path.is_file():
                raise CommandError(f"{name}: no such file.")
            files.append((path.read_bytes(), content_type))
        result = form_check.check_form(requirement_code, files)
        self.stdout.write(f"Answer: {ANSWERS[result.answer]}")
        if result.year:
            self.stdout.write(f"Revision year: {result.year}")
        if result.pages_seen:
            self.stdout.write("PDS pages seen: " + ", ".join(str(page) for page in result.pages_seen))
        self.stdout.write(f"Pages in the files: {result.page_count}")
        if result.read_from:
            self.stdout.write(f"Read from: {result.read_from}")
        if result.looks_like:
            self.stdout.write(f"It looks like the other form: {result.looks_like}")

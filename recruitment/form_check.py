"""The form check: is the file in the PDS or Work Experience Sheet slot really that form?

Client IT request, December 2026: "the system should check if a right file was sent on
templated documents" — the office does not want to receive a file that is wrong. Only two
required documents have an official template the portal itself hands out, the Personal Data
Sheet (CS Form No. 212) and its Work Experience Sheet, so only those two are checked
(docs/form-check-plan.md).

The check looks for the words printed on the form itself:

  * PDS page 1     -> "CS Form No. 212", "Revised <year>", and the title "PERSONAL DATA SHEET"
                      on a line of its own;
  * every PDS page -> the footer "CS FORM 212 (Revised <year>), Page N of 4";
  * WES page 1     -> the title "WORK EXPERIENCE SHEET" on a line of its own.

A typed PDF is read straight from its text (pypdf). A scan or a phone photo is a picture, so
the top and bottom strips of each page are read by Tesseract OCR, a separate program on the
server (settings.FORM_CHECK_TESSERACT_CMD). Nothing leaves the server, and the words the
reader saw are not kept: only the answer is.

Three rules learned from testing, each pinned by a test:

  * The title must stand on a line of its own. The CSC guide is headed "Guide to Filling Out
    the Personal Data Sheet", and PDS page 1 names the Work Experience Sheet in its warning
    line; matching the words anywhere would accept the wrong file.
  * The year is never trusted from one reading of a picture ("2026" was once read as "2005").
    Every page carries the year, so the year most pages agree on wins, and a file is never
    called old on a single reading.
  * A file is "not the form" only when it could be read. A blurry photo is "can't read".

Two more came from a second, harder set of pictures (Round 9D):

  * Noise is not words. In a dark, grainy photo the reader "sees" hundreds of letter groups,
    so only the words it is itself sure of count towards "could be read".
  * A letter or a certificate has little at its top and bottom. When those strips are clear
    but hold few words, the whole page is counted before the file is called unreadable.

The check says the file is the form. It does not say the form is filled in, true or signed:
that stays with the reviewer at screening.

This module only answers. What the portal does with an answer (refuse the upload, block
Submit, mark it for the reviewer) is decided by its callers.
"""

import collections
import difflib
import functools
import io
import os
import re
import shutil
import subprocess
import time
import typing
from dataclasses import asdict, dataclass

from django.conf import settings
from PIL import Image, ImageChops, ImageFilter, ImageOps, ImageStat
from pypdf import PdfReader

from .requirements import PDS_CURRENT_REVISION, PERSONAL_DATA_SHEET, WORK_EXPERIENCE_SHEET

CHECKED_FORMS = (PERSONAL_DATA_SHEET, WORK_EXPERIENCE_SHEET)

# The answers.
RECOGNISED = "recognised"                  # the form, and for the PDS the current revision
YEAR_NOT_CONFIRMED = "year_not_confirmed"  # the PDS, but its revision year could not be confirmed
OLD_FORM = "old_form"                      # the PDS of an earlier revision
NOT_THE_FORM = "not_the_form"              # readable, and it is something else
CANT_READ = "cant_read"                    # too blurry, dark or small to read
NOT_CHECKED = "not_checked"                # a picture, and no text reader is installed

ACCEPTED_ANSWERS = frozenset({RECOGNISED, YEAR_NOT_CONFIRMED})
REFUSED_ANSWERS = frozenset({OLD_FORM, NOT_THE_FORM})

PDS_PAGE_COUNT = 4

# How much work one check may do. A slot holds at most ten files; the form's own pages come
# first, so reading stops after the first pages or when the time is used up. The pages left
# over are counted but not read, and the answer comes from the pages that were read.
MAX_PAGES_READ = 8
CHECK_SECONDS = 25
OCR_CALL_SECONDS = 15

# A typed page has at least this many letters in its text; anything less is treated as a picture.
TYPED_PAGE_MIN_LETTERS = 60
# A picture was "read" when the reader was sure of at least this many ordinary words in it.
READABLE_MIN_WORDS = 12
# The reader scores each word 0-100 for how sure it is. Clear print scores 90 and up; the
# letter groups it makes out of grain or blur score under 40.
SURE_WORD_CONFIDENCE = 60
# Strips with at least this many sure words are clear, just sparse: count the whole page.
SPARSE_MIN_WORDS = 5
SMALLEST_PICTURE_EDGE_PX = 300

# Where the form's wording sits, as parts of the page.
TOP_STRIP = 0.24
BOTTOM_STRIP = 0.86
FIRST_LOOK_WIDTH_PX = 1700
# The second look magnifies the two corners that carry the small print (form number, year,
# page number) when the first look found the form but not all of it.
SECOND_LOOK_WIDTH_PX = 2600
SECOND_LOOK_TOP_LEFT = (0.0, 0.0, 0.45, 0.14)
SECOND_LOOK_BOTTOM = (0.0, 0.88, 1.0, 1.0)
TITLE_MATCH = 0.82
# A photo is straightened by up to this many degrees before it is read.
STRAIGHTEN_MAX_DEGREES = 12
# The table around a photographed sheet is cut away: a row or column counts as paper when it
# is at least this bright next to the brightest ones, and the sheet must fill at least this
# much of the picture each way (otherwise the picture is left alone).
PAPER_BRIGHTNESS = 0.6
SMALLEST_PAPER_PART = 0.5

PDS_TITLE = "PERSONAL DATA SHEET"
WES_TITLE = "WORK EXPERIENCE SHEET"
# Written loosely on purpose: a reader may see a zero for an O, or an l for a 1.
FORM_NUMBER = re.compile(r"CS\s*F[O0]RM\s*(?:N[O0]\.?)?\s*2[1lI]2", re.IGNORECASE)
REVISION_YEAR = re.compile(r"Revised\s*((?:19|20)[0-9]{2})", re.IGNORECASE)
PAGE_NUMBER = re.compile(r"Page\s*([1-4])\s*[o0]f\s*4", re.IGNORECASE)
ORDINARY_WORD = re.compile(r"\b(?=[A-Za-z]*[AEIOUaeiou])[A-Za-z]{4,}\b")


@dataclass(frozen=True)
class PageReading:
    """What one page showed. `source` is "text" (typed), "picture" (read by the text reader)
    or "unread" (a picture nobody could read: no reader, no time left, or nothing to look at)."""

    source: str
    readable: bool = False
    pds_title: bool = False
    wes_title: bool = False
    form_number: bool = False
    years: tuple = ()
    page_number: int = 0

    @property
    def shows_the_pds(self):
        return self.pds_title or self.form_number

    def as_dict(self):
        """For storing beside the file. Only what was found is kept, never the words read."""
        data = asdict(self)
        data["years"] = list(self.years)
        return data

    @classmethod
    def from_dict(cls, data):
        return cls(
            source=str(data.get("source") or "unread"),
            readable=bool(data.get("readable")),
            pds_title=bool(data.get("pds_title")),
            wes_title=bool(data.get("wes_title")),
            form_number=bool(data.get("form_number")),
            years=tuple(str(year) for year in data.get("years") or ()),
            page_number=int(data.get("page_number") or 0),
        )


@dataclass(frozen=True)
class FormCheckResult:
    form: str
    answer: str
    # The revision year most readings agree on ("" when none could be confirmed).
    year: str = ""
    # PDS page numbers read from the footers, in order (1 is also counted when the title
    # page was seen). Empty for the Work Experience Sheet.
    pages_seen: tuple = ()
    page_count: int = 0
    # "text", "picture", or "text and picture": how the pages were read.
    read_from: str = ""
    # The other checked form's code when the file is plainly that one (a WES in the PDS slot).
    looks_like: str = ""

    @property
    def accepted(self):
        return self.answer in ACCEPTED_ANSWERS

    @property
    def refused(self):
        return self.answer in REFUSED_ANSWERS

    def as_dict(self):
        data = asdict(self)
        data["pages_seen"] = list(self.pages_seen)
        return data


# ---------------------------------------------------------------------------
# The text reader (Tesseract OCR)
# ---------------------------------------------------------------------------


@functools.lru_cache(maxsize=8)
def _find_reader(configured):
    name = (configured or "tesseract").strip()
    if name.lower() in {"off", "none", "disabled"}:
        return None
    found = shutil.which(name)
    if found:
        return found
    if os.name == "nt" and name.lower() in {"tesseract", "tesseract.exe"}:
        # The Windows installer does not put itself on PATH.
        for variable in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
            base = os.environ.get(variable)
            if not base:
                continue
            for folder in ("Programs", ""):
                candidate = os.path.join(base, folder, "Tesseract-OCR", "tesseract.exe")
                if os.path.isfile(candidate):
                    return candidate
    return None


def reader_command():
    """Path of the text reader, or None when it is not installed (or is switched off)."""
    return _find_reader(getattr(settings, "FORM_CHECK_TESSERACT_CMD", "") or "tesseract")


def reader_version():
    command = reader_command()
    if not command:
        return ""
    try:
        done = subprocess.run(
            [command, "--version"], capture_output=True, timeout=OCR_CALL_SECONDS, **_quiet()
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    output = (done.stdout or done.stderr).decode("utf-8", "replace")
    return output.splitlines()[0].strip() if output.strip() else ""


def _quiet():
    # No console window flashes up on a Windows server.
    return {"creationflags": subprocess.CREATE_NO_WINDOW} if os.name == "nt" else {}


class Seen(typing.NamedTuple):
    """What the reader saw in one picture: the text, line by line, and how many ordinary
    words in it the reader was sure of."""

    text: str = ""
    sure_words: int = 0


def _seen_from(word_table):
    """Tesseract's word table (its "tsv" output: one row per word, with the line it is on
    and a 0-100 confidence) as text lines and a count of the sure words."""
    lines, sure_words = {}, 0
    for row in word_table.splitlines()[1:]:
        cells = row.split("\t")
        if len(cells) < 12 or not cells[11].strip():
            continue
        word = cells[11].strip()
        lines.setdefault(tuple(cells[1:5]), []).append(word)  # page, block, paragraph, line
        try:
            confidence = float(cells[10])
        except ValueError:
            continue
        if confidence >= SURE_WORD_CONFIDENCE:
            sure_words += len(ORDINARY_WORD.findall(word))
    return Seen("\n".join(" ".join(words) for words in lines.values()), sure_words)


def _ocr(image, mode):
    """What the reader sees in one picture. Nothing when it fails: an unreadable strip, not an
    error. `mode` is Tesseract's page segmentation mode: 6 for a block of text, 11 for
    scattered text."""
    command = reader_command()
    if not command:
        return Seen()
    buffer = io.BytesIO()
    image.save(buffer, format="PNG")
    try:
        done = subprocess.run(
            [command, "stdin", "stdout", "--psm", str(mode), "-l", "eng", "tsv"],
            input=buffer.getvalue(),
            capture_output=True,
            timeout=OCR_CALL_SECONDS,
            # One thread per call: the strips are small, and a busy server stays responsive.
            env={**os.environ, "OMP_THREAD_LIMIT": "1"},
            **_quiet(),
        )
    except (OSError, subprocess.SubprocessError):
        return Seen()
    return _seen_from(done.stdout.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# Finding the form's wording in text
# ---------------------------------------------------------------------------


def _letters(text):
    return re.sub(r"[^A-Z]", "", text.upper())


def _has_title_line(text, title, closeness):
    """True when one line is the title and nothing else. The form number and the year may share
    the line (they sit beside the PDS title), so they are taken out first."""
    wanted = _letters(title)
    for line in text.splitlines():
        line = REVISION_YEAR.sub(" ", FORM_NUMBER.sub(" ", line))
        seen = _letters(line)
        if not seen:
            continue
        if seen == wanted:
            return True
        if closeness < 1 and difflib.SequenceMatcher(None, seen, wanted).ratio() >= closeness:
            return True
    return False


def _reading_from(source, heading, footer, closeness, readable):
    whole = f"{heading}\n{footer}"
    page = PAGE_NUMBER.search(footer)
    return PageReading(
        source=source,
        readable=readable,
        pds_title=_has_title_line(heading, PDS_TITLE, closeness),
        wes_title=_has_title_line(heading, WES_TITLE, closeness),
        form_number=bool(FORM_NUMBER.search(whole)),
        years=tuple(sorted(set(REVISION_YEAR.findall(whole)))),
        page_number=int(page.group(1)) if page else 0,
    )


def _merged(first, second):
    return PageReading(
        source=first.source,
        readable=first.readable or second.readable,
        pds_title=first.pds_title or second.pds_title,
        wes_title=first.wes_title or second.wes_title,
        form_number=first.form_number or second.form_number,
        years=tuple(sorted(set(first.years) | set(second.years))),
        page_number=first.page_number or second.page_number,
    )


def read_typed_page(text):
    """A typed page: its text is exact, so the title must match letter for letter."""
    return _reading_from("text", text, text, closeness=1, readable=True)


# ---------------------------------------------------------------------------
# Reading a picture
# ---------------------------------------------------------------------------


def _tilt_of(image):
    """How far a photo must be turned to stand level, in degrees. Lines of print and ruled
    lines fall into rows when the page is level, so the level angle is the one where the rows
    differ most from each other.

    Only the marks are looked at: what is darker than its own surroundings. Looking at the
    whole picture let a shadow across the page, or the table under it, hide an 8-degree tilt
    on most of the test photos."""
    small = image.convert("L")
    small.thumbnail((700, 700))
    surroundings = small.filter(ImageFilter.GaussianBlur(8))
    marks = ImageChops.subtract(surroundings, small).point(lambda value: 255 if value > 24 else 0)

    def rows_stand_out(angle):
        turned = marks.rotate(angle, resample=Image.BILINEAR, fillcolor=0) if angle else marks
        return ImageStat.Stat(turned.resize((1, turned.height), Image.BOX)).var[0]

    half_degrees = range(-2 * STRAIGHTEN_MAX_DEGREES, 2 * STRAIGHTEN_MAX_DEGREES + 1)
    best = max((half / 2 for half in half_degrees), key=rows_stand_out)
    if not best or rows_stand_out(best) <= rows_stand_out(0) * 1.1:
        return 0
    return best


def _paper_box(small):
    """Where the sheet lies in a level picture, as parts of the picture, or None when the
    sheet fills it. Paper is the bright part: a row or a column that is mostly paper is kept,
    one that is mostly table (or the corners added by straightening) is cut away."""

    def kept(profile):
        paper = sorted(profile)[len(profile) * 9 // 10] * PAPER_BRIGHTNESS
        bright = [index for index, value in enumerate(profile) if value >= paper]
        return bright[0] / len(profile), (bright[-1] + 1) / len(profile)

    small = small.filter(ImageFilter.GaussianBlur(2))
    top, bottom = kept(list(small.resize((1, small.height), Image.BOX).getdata()))
    left, right = kept(list(small.resize((small.width, 1), Image.BOX).getdata()))
    if bottom - top < SMALLEST_PAPER_PART or right - left < SMALLEST_PAPER_PART:
        return None  # not a sheet on a darker table: leave the picture alone
    if (left, top, right, bottom) == (0, 0, 1, 1):
        return None
    edge = 0.01
    return max(0, left - edge), max(0, top - edge), min(1, right + edge), min(1, bottom + edge)


def _level_page(image):
    """The page as the reader should see it: level, and without the table around it. The
    form's wording is looked for in the top and bottom strips of the page, so the strips must
    be measured on the sheet, not on the photo."""
    angle = _tilt_of(image)
    small = image.convert("L")
    small.thumbnail((400, 400))
    if angle:
        image = image.rotate(angle, resample=Image.BICUBIC, expand=True, fillcolor=(255, 255, 255))
        small = small.rotate(angle, resample=Image.BILINEAR, expand=True, fillcolor=0)
    box = _paper_box(small)
    return _box(image, box) if box else image


def _prepared(image, width, sharpen=False):
    image = ImageOps.autocontrast(image.convert("L"), cutoff=1)
    if image.width != width:
        image = image.resize((width, max(1, round(image.height * width / image.width))), Image.LANCZOS)
    if sharpen:
        image = image.filter(ImageFilter.UnsharpMask(radius=2, percent=160, threshold=2))
    return image


def _box(image, box):
    width, height = image.size
    left, top, right, bottom = box
    return image.crop((round(width * left), round(height * top), round(width * right), round(height * bottom)))


def read_picture(image, first_turn=0, deadline=None):
    """Read one page that is a picture. Returns (PageReading, turn) where `turn` is how far
    the picture had to be rotated to be read, so the next page can start there."""
    if not reader_command():
        return PageReading(source="unread"), first_turn
    try:
        image = _level_page(image.convert("RGB"))
    except Exception:  # a damaged picture: nothing to read
        return PageReading(source="unread"), first_turn
    def time_is_up():
        return deadline is not None and time.monotonic() > deadline

    most_words, clearest, clearest_turn = 0, None, first_turn
    for turn in [first_turn] + [t for t in (0, 180, 90, 270) if t != first_turn]:
        if time_is_up():
            break
        page = image.rotate(turn, expand=True) if turn else image
        first_look = _prepared(page, FIRST_LOOK_WIDTH_PX)
        heading = _ocr(_box(first_look, (0, 0, 1, TOP_STRIP)), 6)
        footer = _ocr(_box(first_look, (0, BOTTOM_STRIP, 1, 1)), 6)
        reading = _reading_from(
            "picture", heading.text, footer.text, closeness=TITLE_MATCH, readable=True
        )
        if not (reading.pds_title or reading.wes_title or reading.form_number):
            words = heading.sure_words + footer.sure_words
            if clearest is None or words > most_words:
                most_words, clearest, clearest_turn = words, page, turn
            continue
        small_print_missing = reading.shows_the_pds and (
            not reading.years or not reading.form_number or not reading.page_number
        )
        if small_print_missing:
            second_look = _prepared(page, SECOND_LOOK_WIDTH_PX, sharpen=True)
            corner = _ocr(_box(second_look, SECOND_LOOK_TOP_LEFT), 11)
            bottom = _ocr(_box(second_look, SECOND_LOOK_BOTTOM), 11)
            reading = _merged(
                reading,
                _reading_from(
                    "picture", corner.text, bottom.text, closeness=TITLE_MATCH, readable=True
                ),
            )
        return reading, turn
    # No form wording any way up. Was the page read at all?
    sparse = clearest is not None and SPARSE_MIN_WORDS <= most_words < READABLE_MIN_WORDS
    if sparse and not time_is_up():
        # Clear, with little at the top and bottom (a letter, a certificate): count the page.
        most_words = _ocr(_prepared(clearest, FIRST_LOOK_WIDTH_PX), 6).sure_words
    if most_words < READABLE_MIN_WORDS:
        return PageReading(source="picture"), first_turn
    if not time_is_up():
        # Readable, and nothing says it is the form. Pages 2 to 4 of the PDS say so only in
        # the small print at the foot, so that gets a second, closer look.
        second_look = _prepared(clearest, SECOND_LOOK_WIDTH_PX, sharpen=True)
        bottom = _ocr(_box(second_look, SECOND_LOOK_BOTTOM), 11)
        reading = _reading_from("picture", "", bottom.text, closeness=TITLE_MATCH, readable=True)
        if reading.form_number:
            return reading, clearest_turn
    return PageReading(source="picture", readable=True), first_turn


# ---------------------------------------------------------------------------
# Reading the files of one slot
# ---------------------------------------------------------------------------


def _picture_on(pdf_page):
    """The scan inside a PDF page: (its largest picture, turned the way the page shows it;
    whether the page holds any picture at all). A page with pictures that cannot be used
    stays unread; a page with none is a typed page, however little it says."""
    best, has_pictures = None, False
    try:
        for embedded in pdf_page.images:
            has_pictures = True
            picture = embedded.image
            if picture is None or min(picture.size) < SMALLEST_PICTURE_EDGE_PX:
                continue
            if best is None or picture.width * picture.height > best.width * best.height:
                best = picture
        if best is not None and pdf_page.rotation:
            best = best.rotate(-pdf_page.rotation, expand=True)
    except Exception:  # an image format pypdf cannot unpack: the page stays unread
        return None, True
    return best, has_pictures


class _Reader:
    """Reads pages in order and keeps what later pages can reuse: the time left and the way
    the last picture had to be turned."""

    def __init__(self):
        self.deadline = time.monotonic() + CHECK_SECONDS
        self.turn = 0
        self.readings = []
        self.page_count = 0

    def _add_picture(self, image):
        if time.monotonic() > self.deadline:
            return
        reading, self.turn = read_picture(image, self.turn, self.deadline)
        self.readings.append(reading)

    def add_pdf(self, raw_bytes):
        try:
            pages = list(PdfReader(io.BytesIO(raw_bytes)).pages)
        except Exception:  # uploads are validated earlier; a PDF that still fails is unreadable
            self.page_count += 1
            self.readings.append(PageReading(source="unread"))
            return
        self.page_count += len(pages)
        for page in pages:
            if len(self.readings) >= MAX_PAGES_READ:
                break
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            if len(re.findall(r"[A-Za-z]", text)) >= TYPED_PAGE_MIN_LETTERS:
                self.readings.append(read_typed_page(text))
                continue
            picture, has_pictures = _picture_on(page)
            if picture is not None:
                self._add_picture(picture)
            elif has_pictures:
                self.readings.append(PageReading(source="unread"))
            else:
                # Nearly empty, and not a scan: a typed page that is not the form.
                self.readings.append(read_typed_page(text))

    def add_picture_file(self, raw_bytes):
        self.page_count += 1
        if len(self.readings) >= MAX_PAGES_READ:
            return
        try:
            with Image.open(io.BytesIO(raw_bytes)) as image:
                image = ImageOps.exif_transpose(image)
                image.load()
        except Exception:
            self.readings.append(PageReading(source="unread"))
            return
        self._add_picture(image)


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------


def _read_from(readings):
    sources = {reading.source for reading in readings if reading.source != "unread"}
    return " and ".join(sorted(sources))


def _agreed_year(readings):
    """The revision year most pages agree on. A typed page is exact and counts twice; a year
    read from pictures needs two pages to agree and must beat every other year."""
    votes = collections.Counter()
    for reading in readings:
        for year in reading.years:
            votes[year] += 2 if reading.source == "text" else 1
    ranked = votes.most_common(2)
    if not ranked or ranked[0][1] < 2:
        return ""
    if len(ranked) > 1 and ranked[1][1] == ranked[0][1]:
        return ""
    return ranked[0][0]


def _unsettled_answer(readings, partly_seen):
    """The answer when the form was not found: was the file readable at all?"""
    pictures = [reading for reading in readings if reading.source != "text"]
    if pictures and not reader_command():
        return NOT_CHECKED
    if partly_seen and pictures:
        return CANT_READ
    if readings and all(reading.readable for reading in readings):
        return NOT_THE_FORM
    return CANT_READ


def _decide_pds(readings, page_count):
    title_page = any(reading.pds_title for reading in readings)
    form_number = any(reading.form_number for reading in readings)
    numbered_pages = sorted({r.page_number for r in readings if r.form_number and r.page_number})
    common = {"form": PERSONAL_DATA_SHEET, "page_count": page_count, "read_from": _read_from(readings)}
    is_the_form = (title_page and form_number) or len(numbered_pages) >= 2
    if not is_the_form:
        looks_like = (
            WORK_EXPERIENCE_SHEET
            if any(r.wes_title for r in readings) and not title_page
            else ""
        )
        if looks_like:
            return FormCheckResult(answer=NOT_THE_FORM, looks_like=looks_like, **common)
        return FormCheckResult(
            answer=_unsettled_answer(readings, partly_seen=title_page or form_number), **common
        )
    pages_seen = tuple(sorted(set(numbered_pages) | ({1} if title_page else set())))
    year = _agreed_year(readings)
    if year == PDS_CURRENT_REVISION:
        answer = RECOGNISED
    elif year and year < PDS_CURRENT_REVISION:
        answer = OLD_FORM
    else:
        # No year two pages agree on, or a revision newer than the portal knows of.
        answer = YEAR_NOT_CONFIRMED
    return FormCheckResult(answer=answer, year=year, pages_seen=pages_seen, **common)


def _decide_wes(readings, page_count):
    common = {"form": WORK_EXPERIENCE_SHEET, "page_count": page_count, "read_from": _read_from(readings)}
    pds_pages = [reading for reading in readings if reading.form_number and reading.page_number]
    if pds_pages or any(reading.pds_title for reading in readings):
        return FormCheckResult(answer=NOT_THE_FORM, looks_like=PERSONAL_DATA_SHEET, **common)
    if any(reading.wes_title for reading in readings):
        return FormCheckResult(answer=RECOGNISED, **common)
    # The sheet is headed "Attachment to CS Form No. 212": the number without the title is a
    # picture of the sheet that could not be read well, not another document.
    partly_seen = any(reading.form_number for reading in readings)
    return FormCheckResult(answer=_unsettled_answer(readings, partly_seen=partly_seen), **common)


def is_checked_form(requirement_code):
    return requirement_code in CHECKED_FORMS


def read_file(raw_bytes, content_type):
    """What one file shows, page by page: (pages read, pages in the file). The portal keeps
    this beside each file an applicant adds, so a document made of several files is read
    once per file and not again every time another page is added."""
    reader = _Reader()
    if content_type == "application/pdf":
        reader.add_pdf(raw_bytes)
    else:
        reader.add_picture_file(raw_bytes)
    return tuple(reader.readings), reader.page_count


def decide(requirement_code, readings, page_count):
    """The answer for one document slot from the pages already read (see read_file)."""
    if not is_checked_form(requirement_code):
        return None
    readings = list(readings)
    if requirement_code == PERSONAL_DATA_SHEET:
        return _decide_pds(readings, page_count)
    return _decide_wes(readings, page_count)


def check_form(requirement_code, files):
    """Check the files of one document slot, in order.

    `files` is a sequence of (raw_bytes, content_type): each a PDF or a JPG/PNG picture, as
    the applicant added them. Returns a FormCheckResult, or None for a document that has no
    official template (nothing to check it against)."""
    if not is_checked_form(requirement_code):
        return None
    reader = _Reader()
    for raw_bytes, content_type in files:
        if content_type == "application/pdf":
            reader.add_pdf(raw_bytes)
        else:
            reader.add_picture_file(raw_bytes)
    return decide(requirement_code, reader.readings, reader.page_count)

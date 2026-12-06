"""The name check: is the applicant's own name on the file they uploaded?

The office wants to avoid, as far as it can, a file that belongs to someone else: a
brother's diploma picked by mistake, another person's certificate. This module reads a file
with what the server already has (pypdf for typed PDFs, the Tesseract text reader for
pictures, both offline) and looks for the applicant's name in it. What the portal does with
the answer is in recruitment/name_gate.py.

What a trial on 425 made-up pictures showed (docs/form-check-plan.md, Round 11), and why the
answers are worded as they are:

  * A name that is FOUND can be trusted. A wrong person's name was never "found".
  * A name that is NOT found proves little. Handwriting, decorative lettering on a diploma,
    a signature across the printed name, glare and poor photos all hide a name that is
    there. So "not seen" is never a refusal: the applicant is asked once to make sure the
    file is theirs, and the reviewer is told.
  * Only a typed file is read exactly. A typed file without the name is the one strong sign.

The rule for "found": the surname, and every first name within a few words of it. The
reader may slip on a letter or two of a long word, never on a short one (Go, Lim, Jose).
"Ma." is "Maria"; "Dela Cruz", "De la Cruz" and "Delacruz" are one surname; accents and
capitals do not count; Jr., Sr. and initials are left out. Either half of a hyphenated
surname is enough (a married applicant's school papers carry the maiden name).

It cannot tell a namesake apart, nor a person who is named on the paper as its signatory.
"""

import io
import re
import time
import unicodedata
from dataclasses import dataclass, field

from PIL import Image, ImageFilter, ImageOps
from pypdf import PdfReader

from . import form_check

# The answers for one document.
SEEN = "seen"                            # the name was read on it
NOT_IN_TYPED_FILE = "not_in_typed_file"  # typed, read exactly, and the name is not in it
NOT_SEEN = "not_seen"                    # the page was read; the name was not found on it
CANT_READ = "cant_read"                  # too blurry, dark or small to read at all
NOT_CHECKED = "not_checked"              # a picture and no text reader, or no name to look for

# The applicant is asked to make sure of these.
UNCONFIRMED_ANSWERS = frozenset({NOT_IN_TYPED_FILE, NOT_SEEN, CANT_READ})

NEAR_WORDS = 10          # how far from the surname a first name may stand
CHECK_SECONDS = 20       # no file is read for longer; what was read by then is judged
MAX_PICTURE_PAGES = 6    # scanned pages read in one PDF (typed pages are quick: all are read)
MAX_TYPED_PAGES = 60
LONG_SIDE_PX = 2000      # the page as the reader gets it
# A page that reads as fewer words than this may be lying on its side: the other three
# ways up are tried before the name is called "not seen".
FEW_WORDS = 40
HALF_SURNAME_MIN_LETTERS = 5
NAME_SUFFIXES = frozenset({"JR", "SR", "II", "III", "IV"})
MARIA = frozenset({"MA", "MARIA"})


# ---------------------------------------------------------------------------
# Finding a name in words
# ---------------------------------------------------------------------------


def fold(text):
    """Words in plain capitals: "Ma. Lourdes Peñaflor" -> MA, LOURDES, PENAFLOR."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(letter for letter in text if not unicodedata.combining(letter)).upper()
    return re.findall(r"[A-Z]+", text)


def _slips_allowed(word):
    return 0 if len(word) <= 4 else 1 if len(word) <= 7 else 2


def _distance(first, second, limit):
    """How many letters differ, counted no further than `limit` + 1."""
    if abs(len(first) - len(second)) > limit:
        return limit + 1
    row = list(range(len(second) + 1))
    for i, a in enumerate(first, 1):
        last, row[0] = row[0], i
        for j, b in enumerate(second, 1):
            last, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, last + (a != b))
        if min(row) > limit:
            return limit + 1
    return row[-1]


def _close(wanted, seen):
    limit = _slips_allowed(wanted)
    return wanted == seen if limit == 0 else _distance(wanted, seen, limit) <= limit


def _name_words(text):
    return [word for word in fold(text) if word not in NAME_SUFFIXES]


def _given_names(first_name):
    """The first names to look for. Initials and suffixes are not names."""
    return [word for word in _name_words(first_name) if len(word) >= 2]


def _surnames(last_name):
    """The surname as word lists: whole, and each half of a hyphenated one."""
    whole = _name_words(last_name)
    surnames = [whole] if whole else []
    if "-" in (last_name or ""):
        for half in last_name.split("-"):
            words = _name_words(half)
            if len("".join(words)) >= HALF_SURNAME_MIN_LETTERS and words not in surnames:
                surnames.append(words)
    return surnames


def can_look_for(first_name, last_name):
    """There is a name to look for: a surname and at least one first name."""
    return bool(_given_names(first_name)) and any(len("".join(s)) >= 2 for s in _surnames(last_name))


def _surname_places(words, surname):
    joined = "".join(surname)
    places = []
    for start in range(len(words)):
        for span in range(1, len(surname) + 2):
            if start + span > len(words):
                break
            if _close(joined, "".join(words[start:start + span])):
                places.append((start, start + span))
                break
    return places


def _given_found(given, beside):
    def one(wanted):
        return any((wanted in MARIA and seen in MARIA) or _close(wanted, seen) for seen in beside)

    if all(one(wanted) for wanted in given):
        return True
    # "Jo-Ann" typed on the portal, "JOANN" on the paper.
    joined = "".join(given)
    return len(given) > 1 and any(_close(joined, seen) for seen in beside)


def find_name(word_lists, first_name, last_name):
    """True when the name is in any of the word lists (one list per page, per reading)."""
    given = _given_names(first_name)
    surnames = _surnames(last_name)
    if not given or not surnames:
        return False
    for words in word_lists:
        for surname in surnames:
            for start, end in _surname_places(words, surname):
                beside = words[max(0, start - NEAR_WORDS):start] + words[end:end + NEAR_WORDS]
                if _given_found(given, beside):
                    return True
    return False


# ---------------------------------------------------------------------------
# Reading a file
# ---------------------------------------------------------------------------


@dataclass
class Reading:
    """What was read in one file. `words` holds the document's own words, so a Reading is
    kept encrypted (name_gate) and only for as long as the draft's files are."""

    words: list = field(default_factory=list)  # one list of plain-capital words per reading
    typed: bool = False     # every page was typed text, read exactly
    readable: bool = False  # at least one page could be read
    checked: bool = True    # False: a picture, and the server has no text reader

    def as_dict(self):
        return {"words": self.words, "typed": self.typed, "readable": self.readable, "checked": self.checked}

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(
            words=[list(words) for words in data.get("words") or []],
            typed=bool(data.get("typed")),
            readable=bool(data.get("readable")),
            checked=bool(data.get("checked", True)),
        )


class _FileReader:
    """Reads pages until the name is found, the pages run out or the time is up."""

    def __init__(self, first_name, last_name):
        self.first_name, self.last_name = first_name, last_name
        self.deadline = time.monotonic() + CHECK_SECONDS
        self.words = []
        self.typed_pages = 0
        self.picture_pages = 0  # every page that is not typed text
        self.readable = False
        self.checked = True
        self.found = False

    def time_is_up(self):
        return time.monotonic() > self.deadline

    def _keep(self, words):
        if words:
            self.words.append(words)
            self.found = self.found or find_name([words], self.first_name, self.last_name)

    def add_typed(self, text):
        self.typed_pages += 1
        self.readable = True
        self._keep(fold(text))

    def _look(self, picture, mode):
        """One reading of the whole page. Returns how many words the reader was sure of."""
        seen = form_check._ocr(picture, mode)
        if seen.sure_words >= form_check.READABLE_MIN_WORDS:
            self.readable = True
        self._keep(fold(seen.text))
        return seen.sure_words

    def add_picture(self, image):
        self.picture_pages += 1
        if not form_check.reader_command():
            self.checked = False
            return
        try:
            page = form_check._level_page(image.convert("RGB"))
        except Exception:  # a damaged picture: nothing to read
            return
        upright = _whole_page(page)
        # First the reader's own reading of the layout, then one for scattered words with
        # the grain smoothed away (a grainy photo read for scattered words takes minutes).
        most = self._look(upright, 3)
        if self.found or self.time_is_up():
            return
        most = max(most, self._look(upright.filter(ImageFilter.MedianFilter(3)), 11))
        if self.found or most >= FEW_WORDS:
            return
        best_turn = None
        for turn in (270, 90, 180):
            if self.time_is_up():
                return
            words = self._look(_whole_page(page.rotate(turn, expand=True)), 3)
            if self.found:
                return
            if words > most:
                most, best_turn = words, turn
        if best_turn is not None and not self.time_is_up():
            turned = _whole_page(page.rotate(best_turn, expand=True))
            self._look(turned.filter(ImageFilter.MedianFilter(3)), 11)

    def add_pdf(self, raw_bytes):
        try:
            pages = list(PdfReader(io.BytesIO(raw_bytes)).pages)
        except Exception:  # uploads are validated earlier; a PDF that still fails is unreadable
            self.picture_pages += 1
            return
        for page in pages[:MAX_TYPED_PAGES]:
            if self.found or self.time_is_up():
                break
            try:
                text = page.extract_text() or ""
            except Exception:
                text = ""
            if len(re.findall(r"[A-Za-z]", text)) >= form_check.TYPED_PAGE_MIN_LETTERS:
                self.add_typed(text)
                continue
            picture, has_pictures = form_check._picture_on(page)
            if picture is not None:
                if self.picture_pages < MAX_PICTURE_PAGES:
                    self.add_picture(picture)
                else:
                    self.picture_pages += 1
            elif has_pictures:
                self.picture_pages += 1  # a scan that cannot be unpacked: unread
            else:
                # Nearly empty and not a scan (print saved as drawings, a blank page): it
                # cannot be called a typed file that lacks the name.
                self._keep(fold(text))
                self.picture_pages += 1

    def add_picture_file(self, raw_bytes):
        try:
            with Image.open(io.BytesIO(raw_bytes)) as image:
                image = ImageOps.exif_transpose(image)
                image.load()
        except Exception:
            self.picture_pages += 1
            return
        self.add_picture(image)

    def reading(self):
        return Reading(
            words=self.words,
            typed=self.typed_pages > 0 and self.picture_pages == 0,
            readable=self.readable,
            checked=self.checked,
        )


def _whole_page(page):
    landscape = page.width >= page.height
    width = LONG_SIDE_PX if landscape else max(1, round(LONG_SIDE_PX * page.width / page.height))
    return form_check._prepared(page, width)


def read_file(raw_bytes, content_type, first_name="", last_name=""):
    """Read one uploaded file. Reading stops as soon as the given name is found."""
    reader = _FileReader(first_name, last_name)
    if content_type == "application/pdf":
        reader.add_pdf(raw_bytes)
    else:
        reader.add_picture_file(raw_bytes)
    return reader.reading()


# ---------------------------------------------------------------------------
# Deciding, for one document (which may be several files)
# ---------------------------------------------------------------------------


def decide(readings, first_name, last_name):
    """The answer for one document from the readings of its files."""
    readings = list(readings)
    if not readings or not can_look_for(first_name, last_name):
        return NOT_CHECKED
    if find_name([words for reading in readings for words in reading.words], first_name, last_name):
        return SEEN
    if any(not reading.checked for reading in readings):
        return NOT_CHECKED
    if all(reading.typed for reading in readings):
        return NOT_IN_TYPED_FILE
    if any(reading.readable for reading in readings):
        return NOT_SEEN
    return CANT_READ

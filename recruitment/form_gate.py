"""The form gate: what the applicant portal does with the form check's answers.

recruitment/form_check.py only answers "is this the form?". This module decides what happens
next for the two documents that have an official template, the Personal Data Sheet and the
Work Experience Sheet (docs/form-check-plan.md, Round 9B):

  * When a file is added. A file that is plainly something else, the other form, an older
    revision of the PDS, or a picture that cannot be read is refused and not kept. A file
    that is a piece of the form (one page of four, a continuation sheet) is kept: applicants
    add a PDS page by page.
  * When the application, or a returned document, is sent. The slot as a whole must be the
    form: the title page found, and for the PDS all four pages.

What each file showed is kept beside it (ApplicantDocumentPart.form_check), so a document
made of several files is read once per file. When the application is sent, the answer is
kept with the stored document (DocumentFormCheck) for the reviewer and for reuse.

One case is let through on purpose: a picture, on a server where no text reader is
installed. It cannot be checked, so it is accepted and marked "not checked" instead of
turning every photo away (`python manage.py form_check` tells whether the reader is there).

The office side (Round 9C):

  * Office Policy decides what happens to a file the reader cannot read: refused (the
    shipped value), or accepted and marked for the reviewer. The old form, the other form
    and a readable file that is another document are refused whatever the office chose.
  * A refused upload leaves one audit entry: which document and why, never the file.
  * At screening the reviewer sees the kept answer beside the document (`reviewer_note`).
"""

from dataclasses import dataclass

from django.utils.translation import gettext_lazy as _

from . import form_check
from .form_check import PageReading
from .models import AuditLog, DocumentFormCheck, OfficePolicy
from .requirements import PDS_CURRENT_REVISION, PERSONAL_DATA_SHEET, WORK_EXPERIENCE_SHEET

FORM_NAMES = {
    PERSONAL_DATA_SHEET: _("Personal Data Sheet"),
    WORK_EXPERIENCE_SHEET: _("Work Experience Sheet"),
}
OTHER_FORM = {
    PERSONAL_DATA_SHEET: WORK_EXPERIENCE_SHEET,
    WORK_EXPERIENCE_SHEET: PERSONAL_DATA_SHEET,
}

# What a slot can be. The first four let the application through.
RECOGNISED = form_check.RECOGNISED
YEAR_NOT_CONFIRMED = form_check.YEAR_NOT_CONFIRMED
NOT_CHECKED = form_check.NOT_CHECKED
# Could not be read, and Office Policy says to accept such a file and mark it.
ACCEPTED_UNREAD = "accepted_unread"
INCOMPLETE = "incomplete"  # pieces of the form, but not all of it yet
OLD_FORM = form_check.OLD_FORM
NOT_THE_FORM = form_check.NOT_THE_FORM
CANT_READ = form_check.CANT_READ
WRONG_SLOT = "other_form"  # the PDS in the Work Experience Sheet slot, or the other way round

ACCEPTED_STATES = frozenset({RECOGNISED, YEAR_NOT_CONFIRMED, NOT_CHECKED, ACCEPTED_UNREAD})

# Only inside this module: pieces of the form are there, but not the page with the title.
# The applicant sees it as INCOMPLETE.
_NO_TITLE_PAGE = "no_title_page"

# At most this many refused uploads are written to the audit log for one application, so a
# browser that keeps sending the same wrong file cannot fill the log.
REFUSALS_RECORDED_PER_APPLICATION = 30


def accepts_unread_files():
    """Office Policy: a PDS or Work Experience Sheet that cannot be read is accepted and
    marked for the reviewer (the shipped value refuses it)."""
    handling = (
        OfficePolicy.objects.filter(pk=OfficePolicy.SINGLETON_PK)
        .values_list("unreadable_form_handling", flat=True)
        .first()
    )
    return handling == OfficePolicy.UnreadableFormHandling.ACCEPT_AND_MARK


def is_checked_form(document_key):
    return form_check.is_checked_form(document_key)


class FormCheckRefused(ValueError):
    """A file the form check turned away. `reason` is one of the states above."""

    def __init__(self, message, reason, document_key, *, year="", picture=False, page_count=0):
        super().__init__(message)
        self.reason = reason
        self.document_key = document_key
        self.year = year
        self.picture = picture
        self.page_count = page_count


@dataclass(frozen=True)
class SlotCheck:
    """The form check's view of one document slot, with the words for the applicant."""

    code: str
    state: str
    message: str
    result: object
    pages: tuple

    @property
    def ok(self):
        return self.state in ACCEPTED_STATES

    @property
    def confirmed(self):
        """Accepted, and nothing is left for the applicant to make sure of (the card shows
        the line in green; an accepted file with a caution stays amber)."""
        return self.state == RECOGNISED


# ---------------------------------------------------------------------------
# The words the applicant sees
# ---------------------------------------------------------------------------


def _say(text, **values):
    return str(text).format(**{name: str(value) for name, value in values.items()})


def _refusal_message(code, reason, *, picture=False, year=""):
    form = FORM_NAMES[code]
    if reason == WRONG_SLOT:
        return _say(
            _("This looks like the {other}, not the {form}. Add it to the {other} card instead."),
            other=FORM_NAMES[OTHER_FORM[code]],
            form=form,
        )
    if reason == OLD_FORM:
        return _say(
            _(
                "This is the {year} Personal Data Sheet. The office accepts the Revised {current} "
                "form only. Download it from this card, fill it in, and upload it instead."
            ),
            year=year,
            current=PDS_CURRENT_REVISION,
        )
    if reason == NOT_THE_FORM and picture:
        return _say(
            _(
                "This does not look like a page of the {form}. If it is, take a clearer photo "
                "that shows the whole page. If it is another document, add it to its own card."
            ),
            form=form,
        )
    if reason == NOT_THE_FORM:
        return _say(
            _("This file is not the {form}. Use the form you can download from this card."),
            form=form,
        )
    return str(
        _(
            "We can't read this. Take a clearer photo: flat, in good light, with the whole page "
            "showing. Or upload the form as a PDF."
        )
    )


def _page_list(numbers):
    return ", ".join(str(number) for number in numbers)


# ---------------------------------------------------------------------------
# One file
# ---------------------------------------------------------------------------


def _record(pages, page_count):
    return {"pages": [page.as_dict() for page in pages], "page_count": page_count}


def _pages_of(record):
    return [PageReading.from_dict(page) for page in (record or {}).get("pages") or []]


def read_upload(document_key, raw_bytes, content_type):
    """What one file shows, as it is kept beside the file. {} for a document that has no
    official template."""
    if not form_check.is_checked_form(document_key):
        return {}
    pages, page_count = form_check.read_file(raw_bytes, content_type)
    return _record(pages, page_count)


def _is_piece(code, page):
    if code == PERSONAL_DATA_SHEET:
        return page.shows_the_pds
    # Every page of the Work Experience Sheet is headed "Attachment to CS Form No. 212".
    return page.wes_title or page.form_number


def _is_the_other_form(code, pages):
    if code == PERSONAL_DATA_SHEET:
        return any(page.wes_title for page in pages) and not any(page.pds_title for page in pages)
    return any(page.pds_title or (page.form_number and page.page_number) for page in pages)


def _judge_file(code, pages):
    """One file on its own: None when it may be kept, else why it is refused."""
    if _is_the_other_form(code, pages):
        return WRONG_SLOT
    if any(_is_piece(code, page) for page in pages):
        return None
    pictures = [page for page in pages if page.source != "text"]
    if pictures and not form_check.reader_command():
        return None  # nothing to read it with: accepted, and marked "not checked"
    if pages and all(page.readable for page in pages):
        return NOT_THE_FORM
    if accepts_unread_files():
        return None  # the office accepts a file that cannot be read, and marks it
    return CANT_READ


def _refuse_if_wrong(code, record, earlier_records=()):
    pages = _pages_of(record)
    picture = bool(pages) and all(page.source != "text" for page in pages)
    page_count = int((record or {}).get("page_count") or 0)
    reason = _judge_file(code, pages)
    if reason:
        raise FormCheckRefused(
            _refusal_message(code, reason, picture=picture),
            reason,
            code,
            picture=picture,
            page_count=page_count,
        )
    slot = _slot_check(code, [*earlier_records, record])
    if slot.state == OLD_FORM:
        raise FormCheckRefused(
            _refusal_message(code, OLD_FORM, year=slot.result.year),
            OLD_FORM,
            code,
            year=slot.result.year,
            picture=picture,
            page_count=page_count,
        )


def check_new_file(document_key, prepared, existing_parts, known_record=None):
    """Called before a file is stored in a slot. Returns what to keep beside the file, or
    raises FormCheckRefused. `known_record` is given for a reused document that was already
    read when it was first sent."""
    if not form_check.is_checked_form(document_key):
        return {}
    record = known_record or read_upload(document_key, prepared.raw_bytes, prepared.content_type)
    _refuse_if_wrong(document_key, record, [part.form_check for part in existing_parts if part.form_check])
    return record


# ---------------------------------------------------------------------------
# One slot
# ---------------------------------------------------------------------------


def _slot_check(code, records):
    pages = tuple(page for record in records for page in _pages_of(record))
    page_count = sum(int((record or {}).get("page_count") or 0) for record in records)
    result = form_check.decide(code, pages, page_count)
    if code == PERSONAL_DATA_SHEET:
        state, message = _pds_slot(result, pages)
    else:
        state, message = _wes_slot(result, pages)
    if _unread_pages_are_why(state, pages) and accepts_unread_files():
        state, message = _accepted_unread(code, result)
    if state == _NO_TITLE_PAGE:
        state = INCOMPLETE
    return SlotCheck(code=code, state=state, message=message, result=result, pages=pages)


def _unread_pages_are_why(state, pages):
    """The slot is held back only because something in it could not be read: nothing in it
    says it is the wrong file."""
    if state == CANT_READ:
        return True
    return state == _NO_TITLE_PAGE and any(not page.readable for page in pages)


def _accepted_unread(code, result):
    """Office Policy accepts a form that cannot be read. The pages can still be counted."""
    if code == PERSONAL_DATA_SHEET and result.page_count < form_check.PDS_PAGE_COUNT:
        return INCOMPLETE, _say(
            _(
                "The Personal Data Sheet has {total} pages. {count} of {total} added so far. "
                "Add the rest before you submit."
            ),
            total=form_check.PDS_PAGE_COUNT,
            count=result.page_count,
        )
    return ACCEPTED_UNREAD, _say(
        _(
            "We could not read this well enough to confirm it is the {form}. You may still "
            "submit it, and the HR office will check it. If it is not the right form, it "
            "will be sent back to you."
        ),
        form=FORM_NAMES[code],
    )


def _missing_pds_pages(result):
    """Words for a PDS that does not have its four pages, or "" when it does (or when the
    page numbers could not be read well enough to say)."""
    wanted = form_check.PDS_PAGE_COUNT
    missing = [number for number in range(1, wanted + 1) if number not in result.pages_seen]
    # Page numbers are exact in a typed file. In a picture they are often missed, so a
    # picture is only ever counted.
    numbers_are_exact = result.read_from == "text" and len(result.pages_seen) >= 2
    if result.page_count < wanted:
        if numbers_are_exact and missing:
            return _say(
                _(
                    "The Personal Data Sheet has {total} pages. Not added yet: page {pages}. "
                    "Add the rest before you submit."
                ),
                total=wanted,
                pages=_page_list(missing),
            )
        return _say(
            _(
                "The Personal Data Sheet has {total} pages. {count} of {total} added so far. "
                "Add the rest before you submit."
            ),
            total=wanted,
            count=result.page_count,
        )
    if numbers_are_exact and missing:
        return _say(
            _(
                "The Personal Data Sheet has {total} pages. Not found: page {pages}. "
                "Add the missing page before you submit."
            ),
            total=wanted,
            pages=_page_list(missing),
        )
    return ""


def _pds_slot(result, pages):
    code = PERSONAL_DATA_SHEET
    if result.answer == form_check.OLD_FORM:
        return OLD_FORM, _refusal_message(code, OLD_FORM, year=result.year)
    if result.accepted or result.answer == form_check.NOT_CHECKED:
        incomplete = _missing_pds_pages(result)
        if incomplete:
            return INCOMPLETE, incomplete
        if result.answer == form_check.RECOGNISED:
            return RECOGNISED, _say(
                _("Recognised: Personal Data Sheet (Revised {year})."), year=result.year
            )
        if result.answer == form_check.YEAR_NOT_CONFIRMED:
            return YEAR_NOT_CONFIRMED, _say(
                _(
                    "Recognised: Personal Data Sheet. We could not read the year printed on it. "
                    "Please make sure it is the Revised {current} form."
                ),
                current=PDS_CURRENT_REVISION,
            )
        return NOT_CHECKED, ""
    if any(page.shows_the_pds for page in pages):
        if not any(page.pds_title for page in pages):
            return _NO_TITLE_PAGE, str(
                _(
                    "Page 1 of the Personal Data Sheet (the page with the title) has not been "
                    "found yet. Add it before you submit. If you already added it, remove it "
                    "and take a clearer photo."
                )
            )
        return CANT_READ, str(
            _(
                "We could read the title, but not the form number printed on the page. Remove "
                "the unclear photo and take a clearer one: flat, in good light, with the whole "
                "page showing."
            )
        )
    if result.looks_like:
        return WRONG_SLOT, _refusal_message(code, WRONG_SLOT)
    if result.answer == form_check.NOT_THE_FORM:
        return NOT_THE_FORM, _slot_refusal(code, NOT_THE_FORM)
    return CANT_READ, _slot_refusal(code, CANT_READ)


def _wes_slot(result, pages):
    code = WORK_EXPERIENCE_SHEET
    if result.answer == form_check.RECOGNISED:
        return RECOGNISED, str(_("Recognised: Work Experience Sheet."))
    if result.answer == form_check.NOT_CHECKED:
        return NOT_CHECKED, ""
    if result.looks_like:
        return WRONG_SLOT, _refusal_message(code, WRONG_SLOT)
    if any(_is_piece(code, page) for page in pages):
        return _NO_TITLE_PAGE, str(
            _(
                "The first page of the Work Experience Sheet (the page with the title) has not "
                "been found yet. Add it before you submit. If you already added it, remove it "
                "and take a clearer photo."
            )
        )
    if result.answer == form_check.NOT_THE_FORM:
        return NOT_THE_FORM, _slot_refusal(code, NOT_THE_FORM)
    return CANT_READ, _slot_refusal(code, CANT_READ)


def _slot_refusal(code, reason):
    """Words for files that are already in a slot (added before the check existed)."""
    if reason == NOT_THE_FORM:
        return _say(
            _("This is not the {form}. Remove it and add the right file."), form=FORM_NAMES[code]
        )
    return str(
        _(
            "We can't read this well enough to tell which form it is. Remove it and add a "
            "clearer photo, or upload the form as a PDF."
        )
    )


def slot_check_for_parts(code, parts, *, read_missing=False):
    """The slot's check from what is kept beside its files. None when there is nothing to
    say: the document has no official template, the slot is empty, or a file was added
    before the check existed (it is read when the application is sent: `read_missing`)."""
    if not form_check.is_checked_form(code) or not parts:
        return None
    for part in parts:
        if part.form_check:
            continue
        if not read_missing:
            return None
        from .applicant_documents import read_applicant_document_part

        part.form_check = read_upload(code, read_applicant_document_part(part), part.content_type)
        part.save(update_fields=["form_check", "updated_at"])
    return _slot_check(code, [part.form_check for part in parts])


def _slot_check_for_document(code, evidence):
    """A stored document with no separate files beside it (a draft from the earlier
    one-file form): from its kept answer, else by reading it now."""
    kept = DocumentFormCheck.objects.filter(evidence=evidence).first()
    if kept is not None:
        record = {"pages": kept.pages, "page_count": kept.page_count}
    else:
        from .services import _decrypt_evidence_bytes

        record = read_upload(code, _decrypt_evidence_bytes(evidence), evidence.content_type)
    return _slot_check(code, [record])


# ---------------------------------------------------------------------------
# Sending the application, or a returned document
# ---------------------------------------------------------------------------


def _slot_checks(application, codes=None, *, staged_only=False):
    """{code: SlotCheck} for the checked forms this application holds a file for."""
    from .applicant_documents import get_document_parts
    from .services import get_current_applicant_document_map

    parts_by_code = {}
    for part in get_document_parts(application):
        parts_by_code.setdefault(part.document_key, []).append(part)
    documents = {} if staged_only else get_current_applicant_document_map(application)
    checks = {}
    for code in form_check.CHECKED_FORMS:
        if codes is not None and code not in codes:
            continue
        if parts_by_code.get(code):
            checks[code] = slot_check_for_parts(code, parts_by_code[code], read_missing=True)
        elif documents.get(code) is not None:
            checks[code] = _slot_check_for_document(code, documents[code])
    return checks


def submit_problems(application, codes=None, *, staged_only=False):
    """The slots that stop the application (or a resubmission) from being sent. With
    `staged_only`, only files waiting to be sent are looked at: a returned-documents page
    must not judge again the documents that were not returned."""
    checks = _slot_checks(application, codes, staged_only=staged_only)
    return [check for check in checks.values() if not check.ok]


def _keep_answer(evidence, check):
    DocumentFormCheck.objects.update_or_create(
        evidence=evidence,
        defaults={
            "form": check.code,
            "answer": check.state,
            "revision_year": check.result.year,
            "pages_seen": list(check.result.pages_seen),
            "page_count": check.result.page_count,
            "read_from": check.result.read_from,
            "pages": [page.as_dict() for page in check.pages],
        },
    )


def keep_answers(application, codes=None, *, staged_only=False):
    """Keep each accepted slot's answer with its stored document. Call it while the files
    are still beside the document (before they are purged)."""
    from .services import get_current_applicant_document_map

    documents = get_current_applicant_document_map(application)
    for code, check in _slot_checks(application, codes, staged_only=staged_only).items():
        evidence = documents.get(code)
        if evidence is not None and check.ok:
            _keep_answer(evidence, check)


def kept_record(evidence):
    """What was kept for a stored document, in the shape kept beside a file, or None."""
    kept = DocumentFormCheck.objects.filter(evidence=evidence).first()
    if kept is None:
        return None
    return {"pages": kept.pages, "page_count": kept.page_count}


def check_plain_uploads(uploads, application=None):
    """The returned-documents page without JavaScript sends plain files. {code: file or
    [files]} -> ({code: SlotCheck}, [messages]). Files the portal cannot open are left
    for the usual upload checks to report. With `application`, each refusal is written to
    the audit log."""
    from .applicant_documents import prepare_part_upload

    checks, problems = {}, []
    for code, files in uploads.items():
        if not form_check.is_checked_form(code) or not files:
            continue
        records = []
        try:
            for uploaded_file in files if isinstance(files, (list, tuple)) else [files]:
                try:
                    prepared = prepare_part_upload(uploaded_file)
                except ValueError:
                    records = None
                    break
                finally:
                    uploaded_file.seek(0)
                record = read_upload(code, prepared.raw_bytes, prepared.content_type)
                _refuse_if_wrong(code, record, records)
                records.append(record)
        except FormCheckRefused as refused:
            problems.append(f"{FORM_NAMES[code]}: {refused}")
            record_refused_upload(application, refused)
            continue
        if not records:
            continue
        check = _slot_check(code, records)
        if check.ok:
            checks[code] = check
        else:
            problems.append(f"{FORM_NAMES[code]}: {check.message}")
            record_refused_upload(
                application,
                FormCheckRefused(
                    check.message,
                    check.state,
                    code,
                    picture=check.result.read_from not in ("text", ""),
                    page_count=check.result.page_count,
                ),
            )
    return checks, problems


def keep_plain_upload_answers(application, checks):
    from .services import get_current_applicant_document_map

    documents = get_current_applicant_document_map(application)
    for code, check in checks.items():
        if documents.get(code) is not None:
            _keep_answer(documents[code], check)


# ---------------------------------------------------------------------------
# The office side: the audit entry for a refused upload, the note at screening
# ---------------------------------------------------------------------------

# Plain words for the audit log and the reviewer. Staff pages are in English.
_STAFF_FORM_NAMES = {
    PERSONAL_DATA_SHEET: "Personal Data Sheet",
    WORK_EXPERIENCE_SHEET: "Work Experience Sheet",
}
_REFUSAL_REASONS = {
    OLD_FORM: "Old form",
    NOT_THE_FORM: "Not the form",
    CANT_READ: "Could not be read",
    INCOMPLETE: "Not the whole form",
}


def _refusal_reason(refused):
    if refused.reason == WRONG_SLOT:
        return f"Looks like the {_STAFF_FORM_NAMES[OTHER_FORM[refused.document_key]]}"
    if refused.reason == OLD_FORM and refused.year:
        return f"Old form ({refused.year})"
    return _REFUSAL_REASONS.get(refused.reason, "Not accepted")


def record_refused_upload(application, refused):
    """One audit entry for a file the form check turned away: which document and why. The
    file is not kept, and neither is its name (a file name often carries the person's name).
    Call it outside the transaction that refused the file, or the entry is rolled back."""
    if application is None or application.pk is None:
        return None
    from .services import audit

    already = AuditLog.objects.filter(
        application=application, action=AuditLog.Action.DOCUMENT_UPLOAD_REFUSED
    ).count()
    if already >= REFUSALS_RECORDED_PER_APPLICATION:
        return None
    document = _STAFF_FORM_NAMES[refused.document_key]
    reason = _refusal_reason(refused)
    return audit.record_audit_event(
        application=application,
        actor=application.applicant,
        action=AuditLog.Action.DOCUMENT_UPLOAD_REFUSED,
        description=(
            f"The form check refused a file for the {document}: "
            f"{reason[0].lower()}{reason[1:]}."
        ),
        metadata={
            "document": document,
            "reason": reason,
            "file_kind": "Picture" if refused.picture else "PDF",
            "pages_in_file": refused.page_count,
        },
    )


def _pages_phrase(kept):
    wanted = form_check.PDS_PAGE_COUNT
    if kept.read_from == "text" and list(kept.pages_seen) == list(range(1, wanted + 1)):
        return f"pages 1 to {wanted}"
    return f"{kept.page_count} page{'' if kept.page_count == 1 else 's'}"


def reviewer_note(evidence):
    """What the form check found for a stored document, for the screening page:
    {"text", "needs_look"}, or None when nothing was kept (a document with no official
    template, or one sent before the check existed)."""
    if evidence is None:
        return None
    kept = DocumentFormCheck.objects.filter(evidence=evidence).first()
    if kept is None:
        return None
    form = _STAFF_FORM_NAMES.get(kept.form, kept.form)
    answers = DocumentFormCheck.Answer
    if kept.answer == answers.RECOGNISED and kept.form == PERSONAL_DATA_SHEET:
        return {
            "text": f"Recognised: {form}, Revised {kept.revision_year}, {_pages_phrase(kept)}.",
            "needs_look": False,
        }
    if kept.answer == answers.RECOGNISED:
        return {"text": f"Recognised: {form}.", "needs_look": False}
    if kept.answer == answers.YEAR_NOT_CONFIRMED:
        return {
            "text": (
                f"Recognised: {form}, {_pages_phrase(kept)}. Version not confirmed: the year "
                f"printed on it could not be read. Check that it is the Revised "
                f"{PDS_CURRENT_REVISION} form."
            ),
            "needs_look": True,
        }
    if kept.answer == answers.ACCEPTED_UNREAD:
        return {
            "text": (
                f"Accepted without a check: the system could not read this file, and Office "
                f"Policy accepts such files. Check that it is the {form}."
            ),
            "needs_look": True,
        }
    return {
        "text": (
            f"Not checked: this is a picture and the server has no text reader. Check that "
            f"it is the {form}."
        ),
        "needs_look": True,
    }

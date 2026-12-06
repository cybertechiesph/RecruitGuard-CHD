"""The name gate: what the applicant portal does with the name check's answers.

recruitment/name_check.py only answers "was the applicant's name read on this file?". This
module decides what happens next (docs/form-check-plan.md, Round 11):

  * When a file is added, it is read once and what was read is kept beside the file,
    encrypted like the file. Nothing is refused: a name that was not read proves little.
  * Before the application is sent, the applicant is asked ONCE: the documents on which
    their name was not read are listed, and they tick that they made sure each one is
    theirs. The application is not sent without the tick. Documents on which the name was
    read are not mentioned, and neither is a picture on a server with no text reader.
  * The tick is written to the audit log, and each document's answer is kept with the stored
    document (DocumentNameCheck). At screening the reviewer sees it beside the file, and the
    documents to look at first are named above the list.

A returned document that is sent again is read too, and the reviewer sees the answer; the
applicant is not asked a second time there.
"""

import json
from dataclasses import dataclass

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from . import name_check
from .models import AuditLog, DocumentNameCheck


@dataclass(frozen=True)
class DocumentName:
    """The name check's answer for one document slot."""

    code: str
    title: str
    answer: str

    @property
    def ask(self):
        """The applicant is asked to make sure this document is theirs."""
        return self.answer in name_check.UNCONFIRMED_ANSWERS


def _name_of(application):
    return application.applicant_first_name, application.applicant_last_name


# ---------------------------------------------------------------------------
# One file: read it, keep what was read (encrypted), open it again
# ---------------------------------------------------------------------------


def read_upload(application, prepared):
    """What the name check reads in one file that is being added."""
    return name_check.read_file(prepared.raw_bytes, prepared.content_type, *_name_of(application))


def sealed(reading):
    """A reading as it is kept beside the file: (nonce, ciphertext)."""
    from .services import encrypt_evidence_bytes

    return encrypt_evidence_bytes(json.dumps(reading.as_dict()).encode("utf-8"))


def _opened(part):
    """The reading kept beside a file, or None when there is none (a file added before the
    check existed) or it cannot be opened."""
    if not part.name_reading or not part.name_reading_nonce:
        return None
    from .services import _get_aes_key

    try:
        raw = AESGCM(_get_aes_key()).decrypt(bytes(part.name_reading_nonce), bytes(part.name_reading), None)
        return name_check.Reading.from_dict(json.loads(raw.decode("utf-8")))
    except Exception:  # a key that changed, a damaged row: read the file again when needed
        return None


def _read_part_now(application, part):
    from .applicant_documents import read_applicant_document_part

    reading = name_check.read_file(
        read_applicant_document_part(part), part.content_type, *_name_of(application)
    )
    part.name_reading_nonce, part.name_reading = sealed(reading)
    part.save(update_fields=["name_reading_nonce", "name_reading", "updated_at"])
    return reading


# ---------------------------------------------------------------------------
# One document slot, and the list the applicant is asked about
# ---------------------------------------------------------------------------


def answer_for_parts(application, parts, *, read_missing=False):
    """The answer for one slot from its files. None when there is nothing to say yet: the
    slot is empty, or a file has no reading and may not be read now (`read_missing`)."""
    if not parts:
        return None
    readings = []
    for part in parts:
        reading = _opened(part)
        if reading is None:
            if not read_missing:
                return None
            reading = _read_part_now(application, part)
        readings.append(reading)
    return name_check.decide(readings, *_name_of(application))


def _titles(application):
    from .requirements import get_applicant_document_requirements

    return {
        requirement.code: str(requirement.title)
        for requirement in get_applicant_document_requirements(application.position)
    }


def document_names(application, codes=None, *, read_missing=False, staged_only=False):
    """[DocumentName] for the documents this application holds files for, in the order the
    requirements are listed. With `staged_only`, only files waiting to be sent are looked at
    (a returned-documents page must not judge the documents that were not returned)."""
    from .applicant_documents import get_document_parts
    from .services import _decrypt_evidence_bytes, get_current_applicant_document_map

    parts_by_code = {}
    for part in get_document_parts(application):
        parts_by_code.setdefault(part.document_key, []).append(part)
    documents = {} if staged_only else get_current_applicant_document_map(application)
    found = []
    for code, title in _titles(application).items():
        if codes is not None and code not in codes:
            continue
        if parts_by_code.get(code):
            answer = answer_for_parts(application, parts_by_code[code], read_missing=read_missing)
        elif read_missing and documents.get(code) is not None:
            # A draft from the earlier one-file form: a stored document with no files beside it.
            evidence = documents[code]
            reading = name_check.read_file(
                _decrypt_evidence_bytes(evidence), evidence.content_type, *_name_of(application)
            )
            answer = name_check.decide([reading], *_name_of(application))
        else:
            answer = None
        if answer is not None:
            found.append(DocumentName(code=code, title=title, answer=answer))
    return found


def ask_list(application, *, read_missing=False):
    """The documents the applicant must make sure of before sending the application."""
    return [name for name in document_names(application, read_missing=read_missing) if name.ask]


# ---------------------------------------------------------------------------
# Sending the application, or a returned document
# ---------------------------------------------------------------------------


def keep_answers(application, codes=None, *, staged_only=False, confirmed=()):
    """Keep each document's answer with its stored document. `confirmed`: the codes the
    applicant ticked as theirs. Call it while the files are still beside the document
    (before they are purged)."""
    from .services import get_current_applicant_document_map

    documents = get_current_applicant_document_map(application)
    confirmed = set(confirmed)
    for name in document_names(application, codes, read_missing=True, staged_only=staged_only):
        evidence = documents.get(name.code)
        if evidence is not None:
            DocumentNameCheck.objects.update_or_create(
                evidence=evidence,
                defaults={"answer": name.answer, "confirmed_by_applicant": name.code in confirmed},
            )


_STAFF_ANSWERS = {
    name_check.NOT_IN_TYPED_FILE: "Typed file, and the name is not in it",
    name_check.NOT_SEEN: "Name not read on the file",
    name_check.CANT_READ: "File could not be read",
}


def record_confirmation(application, asked):
    """One audit entry: the applicant ticked that the listed documents are theirs."""
    if not asked:
        return None
    from .services import audit

    titles = [name.title for name in asked]
    return audit.record_audit_event(
        application=application,
        actor=application.applicant,
        action=AuditLog.Action.APPLICANT_CONFIRMED_FILES,
        description=(
            "The name check did not read the applicant's name on "
            f"{len(titles)} document{'' if len(titles) == 1 else 's'} ({', '.join(titles)}). "
            "The applicant confirmed before sending that they are the applicant's own."
        ),
        metadata={
            "documents": titles,
            "what_was_found": {name.title: _STAFF_ANSWERS[name.answer] for name in asked},
        },
    )


# ---------------------------------------------------------------------------
# The office side: the note at screening
# ---------------------------------------------------------------------------


def reviewer_note(evidence):
    """What the name check found for a stored document, for the screening page:
    {"text", "needs_look"}, or None when nothing was kept (a document sent before the check
    existed, or put in by the office)."""
    if evidence is None:
        return None
    kept = DocumentNameCheck.objects.filter(evidence=evidence).first()
    if kept is None:
        return None
    answers = DocumentNameCheck.Answer
    confirmed = (
        " The applicant confirmed before sending that the file is theirs."
        if kept.confirmed_by_applicant
        else ""
    )
    if kept.answer == answers.SEEN:
        return {"text": "The applicant's name was read on this file.", "needs_look": False}
    if kept.answer == answers.NOT_IN_TYPED_FILE:
        return {
            "text": (
                "This is a typed file and the applicant's name is not in it."
                f"{confirmed} Check whose document it is."
            ),
            "needs_look": True,
        }
    if kept.answer == answers.NOT_SEEN:
        return {
            "text": (
                "The applicant's name was not read on this file. Handwriting, decorative "
                f"lettering and unclear photos often cause this.{confirmed} Check the name on it."
            ),
            "needs_look": True,
        }
    if kept.answer == answers.CANT_READ:
        return {
            "text": (
                "This file could not be read, so the name on it was not checked."
                f"{confirmed} Check the name on it."
            ),
            "needs_look": True,
        }
    return {
        "text": "The name on this file was not checked (a picture, and the server has no text reader).",
        "needs_look": False,
    }

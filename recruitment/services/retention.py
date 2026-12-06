"""The keeping-period clean-up of applicant records (client decision, December 2026).

The office keeps an applicant's records for ``settings.RECORD_RETENTION_YEARS`` years (three)
after the application closes, and the privacy notice tells applicants what happens next:
"After that, we erase your personal details and files. Only a short record without your name
is kept." This module does that. A daily job runs it (``manage.py
erase_expired_applicant_data``); ``--dry-run`` lists what it would erase and changes nothing.

Which applications: those closed (chosen and done, not chosen, screened out, withdrawn, or the
vacancy was cancelled) longer ago than the keeping period, and drafts that were never sent and
have not changed for that long. A result still waiting for the memo is left alone.

What is erased:
- the applicant's details on the application: name, email, phone, cover letter, qualification
  summary, withdrawal reason, verification-code data, and the tracking code and link that
  opened the status page;
- every stored file of the application and its case (each file's record stays, without its
  name), and the vacancy's stored CAR files, which list every applicant;
- notes typed about the applicant (screening, the exam and its invitation, interview, ratings,
  absences, deliberation, ETE, their CAR row, the decision, completion, routing) and the saved
  copies of those records;
- the emails sent about the application: who received them and what they said;
- the applicant's sign-in details (name and email), and the "My applications" code row for
  their email, once none of the person's applications is kept any more.

What is kept is the short record: the case number, the vacancy, branch and level, the dates,
the steps and their outcomes, scores and ranks, and who on the staff did what and when (the
audit log, also inside the audit archives, and the routing history, with the applicant's
name, email and phone taken out). The yearly counts still add up.

Records several applicants share (the CAR, the final choice, a COS deliberation, batch emails,
the panel's notices about the vacancy) keep everyone else: only this applicant's name and
contact details come out, and their row reads "Erased applicant". When the last applicant of a vacancy is erased, the notes on those
shared records are emptied too.
"""

import csv
import hashlib
import io
import json
import re
import uuid
from collections import Counter, defaultdict
from datetime import datetime, time

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from ..models import (
    ERASED_APPLICANT_LABEL,
    ApplicantDocumentPart,
    ApplicantEmailCode,
    ApplicationETERating,
    AttendanceException,
    AuditLog,
    AuditLogArchive,
    ComparativeAssessmentReport,
    ComparativeAssessmentReportItem,
    CompletionDeadlineChange,
    CompletionRecord,
    CompletionRequirement,
    CosSelectionRound,
    CosSelectionRoundMember,
    CosVacancyDeliberation,
    DeliberationRecord,
    EvidenceVaultItem,
    ExamRecord,
    ExamSchedule,
    FinalDecision,
    FinalSelection,
    InterviewFallbackRating,
    InterviewRating,
    InterviewSession,
    Notification,
    NotificationLog,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    RoutingHistory,
    ScreeningDocumentReview,
    ScreeningRecord,
    StageRecordVersion,
    WorkflowOverride,
)
from . import audit, clock, evidence_vault

# What takes the place of a name, email or phone inside a sentence that is kept.
ERASED_TEXT = "[erased]"
ERASED_FILE_NAME = "file-removed"
ERASED_FILE_TAG = "File removed: the keeping period after the application closed has ended"

CLOSED_STATUSES = (
    RecruitmentApplication.Status.APPROVED,
    RecruitmentApplication.Status.REJECTED,
    RecruitmentApplication.Status.WITHDRAWN,
    RecruitmentApplication.Status.VACANCY_CANCELLED,
)

# (model, the path from it to the application, its fields). Each list says what happens to
# those fields on the erased applicant's own records.

# Notes typed about the applicant: emptied.
OWN_NOTES = (
    (ScreeningRecord, "application", ("completeness_notes", "screening_notes")),
    (ScreeningDocumentReview, "screening_record__application", ("remarks",)),
    (ExamRecord, "application", ("exam_notes",)),
    (ExamSchedule, "application", ("instructions",)),
    (InterviewSession, "application", ("session_notes",)),
    (InterviewRating, "application", ("rating_notes", "justification")),
    (InterviewFallbackRating, "application", ("rating_notes", "justification", "remarks")),
    (AttendanceException, "application", ("absence_notes", "letter_notes", "decision_reason")),
    (StageRecordVersion, "application", ("reopen_reason",)),
    (
        DeliberationRecord,
        "application",
        (
            "deliberation_minutes",
            "recommendation",
            "decision_support_summary",
            "attendance_notes",
            "ranking_notes",
        ),
    ),
    (ApplicationETERating, "application", ("education_basis", "training_basis", "experience_basis")),
    (
        ComparativeAssessmentReportItem,
        "recruitment_case__application",
        ("recommendation", "decision_support_summary", "ranking_notes"),
    ),
    (FinalDecision, "application", ("decision_notes",)),
    (CompletionRecord, "application", ("remarks", "void_reason")),
    (CompletionRequirement, "completion_record__application", ("notes",)),
    (CompletionDeadlineChange, "completion_record__application", ("reason",)),
    (RoutingHistory, "application", ("notes",)),
    (NotificationLog, "application", ("body",)),
)

# Saved copies of records (JSON): personal details and notes emptied, numbers and dates kept.
OWN_COPIES = (
    (StageRecordVersion, "application", ("snapshot",)),
    (DeliberationRecord, "application", ("consolidated_snapshot",)),
    (ApplicationETERating, "application", ("source_facts_snapshot",)),
    (FinalDecision, "application", ("submission_packet_snapshot",)),
    (CosSelectionRoundMember, "recruitment_case__application", ("snapshot",)),
    (NotificationLog, "application", ("metadata",)),
    (AuditLog, "application", ("metadata",)),
)

# The history: kept as written, with the applicant's name, email and phone taken out.
OWN_HISTORY = (
    (AuditLog, "application", ("description",)),
    (RoutingHistory, "application", ("description",)),
    (WorkflowOverride, "application", ("reason",)),
    (NotificationLog, "application", ("subject", "failure_details")),
    (Notification, "application", ("title", "body")),
    (EvidenceVaultItem, "application", ("label",)),
    (EvidenceVaultItem, "recruitment_case__application", ("label",)),
)

# Records the whole vacancy shares. While other applicants are kept, only the erased
# applicant comes out of them; once the last one is erased, their notes are emptied.
VACANCY_NOTES = (
    (
        ComparativeAssessmentReport,
        "recruitment_entry",
        ("summary_notes", "recommendation_notes", "return_reason"),
    ),
    (
        FinalSelection,
        "recruitment_entry",
        ("deep_selection_justification", "decision_notes", "rescind_reason"),
    ),
    (CosVacancyDeliberation, "recruitment_entry", ("notes", "rescind_reason")),
    (CosSelectionRound, "recruitment_entry", ("notes", "closed_short_reason")),
)
VACANCY_COPIES = (
    (ComparativeAssessmentReport, "recruitment_entry", ("consolidated_snapshot",)),
    (FinalSelection, "recruitment_entry", ("car_snapshot",)),
)

# Keys inside saved copies. Contact keys are emptied wherever they describe the erased
# applicant; a name key becomes "Erased applicant" on the applicant's own entry in a list.
CONTACT_KEYS = frozenset(
    {
        "applicant_email",
        "applicant_phone",
        "applicant_first_name",
        "applicant_last_name",
        "first_name",
        "last_name",
        "email",
        "phone",
        "recipient_email",
        "old_email",
        "new_email",
        "old_phone",
        "new_phone",
        "filename",
        "original_filename",
        "tracking_code",
    }
)
NAME_KEYS = frozenset({"name", "applicant_name", "chosen_applicant", "selected_applicant_name"})
NOTE_KEYS = frozenset(
    {
        "notes",
        "remarks",
        "justification",
        "reason",
        "minutes",
        "recommendation",
        "comment",
        "comments",
        "message",
        "body",
        "cover_letter",
    }
)
NOTE_KEY_ENDINGS = (
    "_notes",
    "_remarks",
    "_justification",
    "_reason",
    "_minutes",
    "_basis",
    "_summary",
    "_recommendation",
)
# A CAR row's "Remarks" is the board's one-line outcome ("Not qualified", "Withdrew"), not a
# note about the person: a shared list keeps it while the vacancy has applicants left.
SHARED_OUTCOME_KEYS = frozenset({"remarks"})

# Keys that mark a JSON entry as one applicant's: an application, its reference, or its case.
# (A final choice or COS pick names the chosen case too, but it is the vacancy's record, kept
# like the shared records above; only the name inside it is taken out.)
MARKER_KEYS = {
    "application_id": "application",
    "application_reference": "reference",
    "reference_number": "reference",
    "case_reference": "reference",
    "case_id": "case",
    "recruitment_case_id": "case",
}

# Shorter values are not looked for inside text: they would match ordinary words.
MIN_NEEDLE_LENGTH = 5


def retention_years():
    return settings.RECORD_RETENTION_YEARS


def retention_cutoff(now=None):
    """Applications closed on or before this moment are due: the same day and time,
    ``RECORD_RETENTION_YEARS`` years earlier (28 February for a 29 February)."""
    now = now or timezone.now()
    years = retention_years()
    try:
        return now.replace(year=now.year - years)
    except ValueError:
        return now.replace(year=now.year - years, day=28)


def end_of_local_day(day):
    """The last moment of ``day`` in Manila time, for previewing a future date."""
    return timezone.make_aware(datetime.combine(day, time(23, 59, 59)))


def expired_applications(now=None):
    """The applications whose keeping period has ended and that still hold details."""
    cutoff = retention_cutoff(now)
    closed = Q(status__in=CLOSED_STATUSES, closed_at__isnull=False, closed_at__lte=cutoff)
    never_sent = Q(
        status=RecruitmentApplication.Status.DRAFT,
        submitted_at__isnull=True,
        updated_at__lte=cutoff,
    )
    return (
        RecruitmentApplication.objects.filter(personal_data_erased_at__isnull=True)
        .filter(closed | never_sent)
        # A result still waiting for the memo: the applicant has not been told yet.
        .exclude(result_held_at__isnull=False)
        .select_related("position", "applicant")
        .order_by("position_id", "closed_at", "updated_at", "pk")
    )


def kept_since(application):
    """When this application's keeping period started: its closing, or a never-sent draft's
    last change."""
    return application.closed_at or application.updated_at


def _name_forms(first, last):
    first = " ".join((first or "").split())
    last = " ".join((last or "").split())
    if not (first and last):
        return set()
    return {f"{first} {last}", f"{last}, {first}"}


def _needle_pattern(needles):
    """One pattern for every value to take out of text: case-insensitive, any spacing
    between words, and only whole words (so "Ana Cruz" leaves "Ana Cruzado" alone)."""
    parts = []
    for needle in sorted({value.strip() for value in needles if value}, key=len, reverse=True):
        words = [re.escape(word) for word in needle.split()]
        parts.append(r"\s*".join(words) if "," in needle else r"\s+".join(words))
    if not parts:
        return None
    return re.compile(r"(?<![\w@.])(?:" + "|".join(parts) + r")(?![\w@])", re.IGNORECASE)


def _as_int(value):
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _is_note_key(key):
    return key in NOTE_KEYS or key.endswith(NOTE_KEY_ENDINGS)


class ErasedApplicants:
    """The applications being erased together, and how to recognise them in kept records:
    their ids, case ids and case numbers in saved copies, and their names, emails and
    phones (including ones corrected earlier) inside text."""

    def __init__(self, applications):
        self.applications = list(applications)
        self.application_ids = {application.pk for application in self.applications}
        self.case_ids = set(
            RecruitmentCase.objects.filter(application_id__in=self.application_ids).values_list(
                "pk", flat=True
            )
        )
        self.references = {
            application.reference_number
            for application in self.applications
            if application.reference_number
        }
        self.account_ids = {application.applicant_id for application in self.applications}
        names, contacts = set(), set()
        for application in self.applications:
            names |= _name_forms(application.applicant_first_name, application.applicant_last_name)
            contacts |= {application.applicant_email, application.applicant_phone}
            account = application.applicant
            if account.role == RecruitmentUser.Role.APPLICANT:
                names |= _name_forms(account.first_name, account.last_name)
                contacts.add(account.email)
        corrections = AuditLog.objects.filter(
            application_id__in=self.application_ids,
            action=AuditLog.Action.APPLICANT_CONTACT_UPDATED,
        ).values_list("metadata", flat=True)
        for metadata in corrections:
            if isinstance(metadata, dict):
                contacts |= {
                    str(metadata.get(key) or "")
                    for key in ("old_email", "new_email", "old_phone", "new_phone")
                }
        contacts = {" ".join((value or "").split()) for value in contacts}
        self.emails = {value.lower() for value in contacts if "@" in value}
        self.pattern = _needle_pattern(
            {value for value in names | contacts if len(value) >= MIN_NEEDLE_LENGTH}
        )

    @classmethod
    def merged(cls, groups):
        """One matcher for several groups (the audit archives span every vacancy)."""
        merged = cls.__new__(cls)
        merged.applications = [application for group in groups for application in group.applications]
        merged.application_ids = set().union(*(group.application_ids for group in groups))
        merged.case_ids = set().union(*(group.case_ids for group in groups))
        merged.references = set().union(*(group.references for group in groups))
        merged.account_ids = set().union(*(group.account_ids for group in groups))
        merged.emails = set().union(*(group.emails for group in groups))
        patterns = [group.pattern.pattern for group in groups if group.pattern is not None]
        merged.pattern = re.compile("|".join(patterns), re.IGNORECASE) if patterns else None
        return merged

    def redact(self, text):
        if not isinstance(text, str) or not text or self.pattern is None:
            return text
        return self.pattern.sub(ERASED_TEXT, text)

    def marks(self, mapping):
        """Whether this JSON object is the entry of one of the erased applicants."""
        for key, kind in MARKER_KEYS.items():
            value = mapping.get(key)
            if value in (None, ""):
                continue
            if kind == "application" and _as_int(value) in self.application_ids:
                return True
            if kind == "case" and _as_int(value) in self.case_ids:
                return True
            if kind == "reference" and isinstance(value, str) and value in self.references:
                return True
        return False

    def scrub(self, value, owned=False):
        """A saved copy with the erased applicants taken out. ``owned``: the copy belongs to
        one of them, so every note and contact detail in it goes. Otherwise only their own
        entries lose notes and contact details, and their names are taken out of text."""
        if isinstance(value, dict):
            marked = self.marks(value)
            inside = owned or marked
            cleaned = {}
            for key, item in value.items():
                if inside and isinstance(item, str) and item:
                    if key in CONTACT_KEYS:
                        cleaned[key] = ""
                        continue
                    if marked and key in NAME_KEYS:
                        cleaned[key] = ERASED_APPLICANT_LABEL
                        continue
                    if _is_note_key(key) and (owned or key not in SHARED_OUTCOME_KEYS):
                        cleaned[key] = ""
                        continue
                cleaned[key] = self.scrub(item, inside)
            return cleaned
        if isinstance(value, list):
            return [self.scrub(item, owned) for item in value]
        if isinstance(value, str):
            return self.redact(value)
        return value


def _rows(model, link, ids):
    return model.objects.filter(**{f"{link}__in": ids})


def _rewrite(queryset, fields, change):
    """Apply ``change(value)`` to these fields of every row and save the rows that changed
    (straight to the database: no save() side effects, the "last changed" time kept).
    Returns how many rows changed."""
    # "[erased]" can be longer than a short name it replaces: a text field with a length limit
    # is cut to fit, or PostgreSQL would refuse the change and stop the clean-up.
    limits = {name: queryset.model._meta.get_field(name).max_length for name in fields}
    changed = 0
    for row in queryset.only("pk", *fields).iterator():
        updates = {}
        for name in fields:
            before = getattr(row, name)
            after = change(before)
            if limits[name] and isinstance(after, str):
                after = after[: limits[name]]
            if after != before:
                updates[name] = after
        if updates:
            queryset.model.objects.filter(pk=row.pk).update(**updates)
            changed += 1
    return changed


def _empty(queryset, fields):
    changed = 0
    for name in fields:
        changed += queryset.exclude(**{name: ""}).update(**{name: ""})
    return changed


def _remove_files(queryset, now):
    """Remove the files themselves; each file's record stays (type, version, size 0, the
    fingerprint it had) under a neutral name. Returns how many still held a file."""
    removed = queryset.filter(size_bytes__gt=0).count()
    queryset.update(
        nonce=b"",
        ciphertext=b"",
        size_bytes=0,
        original_filename=ERASED_FILE_NAME,
        archive_tag=ERASED_FILE_TAG,
    )
    queryset.filter(is_archived=False).update(is_archived=True, archived_at=now)
    return removed


def _own_files(ids):
    return EvidenceVaultItem.objects.filter(
        Q(application_id__in=ids) | Q(recruitment_case__application_id__in=ids)
    )


def _vacancy_files(vacancy_ids):
    """The vacancy's stored CAR files: each lists every applicant of the vacancy."""
    return EvidenceVaultItem.objects.filter(
        artifact_scope=EvidenceVaultItem.OwnerScope.ENTRY,
        recruitment_entry_id__in=vacancy_ids,
    )


def _vacancy_audit_rows(vacancy):
    """Vacancy-wide audit entries (results sent, a selection taken back, COS rounds): they
    carry no application but name the vacancy."""
    return AuditLog.objects.filter(application__isnull=True, metadata__entry_id=vacancy.pk)


def _vacancy_notices(vacancy):
    """In-app notices about the whole vacancy (its CAR is final, it was decided): they carry
    no application, name the vacancy in the title, and may name the chosen applicant."""
    if not vacancy.job_code:
        return Notification.objects.none()
    # Notices written before December 2026 name the vacancy by its stored number.
    return Notification.objects.filter(application__isnull=True).filter(
        Q(title__contains=f"({vacancy.vacancy_label})") | Q(title__contains=f"({vacancy.job_code})")
    )


def _take_out_of_shared_records(applicants, vacancy):
    """Take the erased applicants out of what the vacancy's other applicants and the vacancy
    itself keep."""
    others = list(
        vacancy.applications.exclude(pk__in=applicants.application_ids).values_list("pk", flat=True)
    )
    changed = 0
    if others:
        for model, link, fields in OWN_NOTES + OWN_HISTORY:
            changed += _rewrite(_rows(model, link, others), fields, applicants.redact)
        for model, link, fields in OWN_COPIES:
            changed += _rewrite(_rows(model, link, others), fields, applicants.scrub)
    for model, link, fields in VACANCY_NOTES:
        changed += _rewrite(_rows(model, link, [vacancy.pk]), fields, applicants.redact)
    for model, link, fields in VACANCY_COPIES:
        changed += _rewrite(_rows(model, link, [vacancy.pk]), fields, applicants.scrub)
    vacancy_rows = _vacancy_audit_rows(vacancy)
    changed += _rewrite(vacancy_rows, ("description",), applicants.redact)
    changed += _rewrite(vacancy_rows, ("metadata",), applicants.scrub)
    changed += _rewrite(_vacancy_notices(vacancy), ("title", "body"), applicants.redact)
    return changed


def _vacancy_has_no_one_left(vacancy):
    """Every application ever sent to the vacancy is erased (never-sent drafts appear on no
    shared record)."""
    return not vacancy.applications.filter(
        submitted_at__isnull=False,
        personal_data_erased_at__isnull=True,
    ).exists()


def _empty_vacancy_notes(applicants, vacancy):
    changed = 0
    for model, link, fields in VACANCY_NOTES:
        changed += _empty(_rows(model, link, [vacancy.pk]), fields)
    for model, link, fields in VACANCY_COPIES:
        changed += _rewrite(
            _rows(model, link, [vacancy.pk]),
            fields,
            lambda value: applicants.scrub(value, owned=True),
        )
    changed += _rewrite(
        _vacancy_audit_rows(vacancy),
        ("metadata",),
        lambda value: applicants.scrub(value, owned=True),
    )
    return changed


def _clear_email_recipients(applicants):
    """Emails sent to the applicant no longer say who they went to."""
    changed = 0
    logs = NotificationLog.objects.filter(application_id__in=applicants.application_ids)
    for log in logs.only("pk", "recipient_email").iterator():
        if (log.recipient_email or "").strip().lower() in applicants.emails:
            NotificationLog.objects.filter(pk=log.pk).update(
                recipient_email="", recipient_name=ERASED_APPLICANT_LABEL
            )
            changed += 1
    return changed


def _blank_applications(applicants, now):
    for application in applicants.applications:
        RecruitmentApplication.objects.filter(pk=application.pk).update(
            applicant_first_name="",
            applicant_last_name="",
            applicant_email="",
            applicant_phone="",
            cover_letter="",
            qualification_summary="",
            withdrawal_request_reason="",
            otp_hash="",
            submission_hash="",
            # The tracking code and the status-page link were the applicant's keys.
            tracking_code=None,
            public_token=uuid.uuid4(),
            personal_data_erased_at=now,
        )


def _clear_accounts(account_ids):
    """Clear an applicant's sign-in details once none of their applications is kept. The
    account itself stays (the history points at it) under its random portal username."""
    cleared = 0
    accounts = RecruitmentUser.objects.filter(
        pk__in=account_ids, role=RecruitmentUser.Role.APPLICANT
    )
    for account in accounts:
        if account.applications.filter(personal_data_erased_at__isnull=True).exists():
            continue
        if not (account.first_name or account.last_name or account.email or account.is_active):
            continue
        account.first_name = ""
        account.last_name = ""
        account.email = ""
        account.is_active = False
        account.last_login = None
        account.set_unusable_password()
        account.save(
            update_fields=["first_name", "last_name", "email", "is_active", "last_login", "password"]
        )
        cleared += 1
    return cleared


def _delete_email_codes(applicants):
    """The "My applications" code rows of the erased emails that no kept application or
    account uses any more (a row holds the email even after its code expired)."""
    deleted = 0
    for email in applicants.emails:
        still_used = (
            RecruitmentApplication.objects.filter(applicant_email__iexact=email).exists()
            or RecruitmentUser.objects.filter(email__iexact=email).exists()
        )
        if not still_used:
            deleted += ApplicantEmailCode.objects.filter(email__iexact=email).delete()[0]
    return deleted


def _record_erasure(application, now):
    if application.submitted_at:
        description = (
            f"Erased the applicant's personal details and files: the {retention_years()}-year "
            "keeping period after the application closed has ended. Only this short record is kept."
        )
    else:
        description = (
            f"Erased the details and files of a draft that was never sent: it had not changed "
            f"for {retention_years()} years."
        )
    since = kept_since(application)
    audit.record_audit_event(
        application=RecruitmentApplication.objects.get(pk=application.pk),
        actor=None,
        action=AuditLog.Action.APPLICANT_DETAILS_ERASED,
        description=description,
        metadata={
            "retention_years": retention_years(),
            "kept_since": since.isoformat() if since else "",
            "erased_at": now.isoformat(),
        },
    )


@transaction.atomic
def erase_applications(applications, now=None):
    """Erase these applications of ONE vacancy (see the module docstring). Returns the
    counts and the matcher used (None when another run already erased them)."""
    now = now or timezone.now()
    ids = [application.pk for application in applications]
    locked = list(
        RecruitmentApplication.objects.select_for_update()
        .filter(pk__in=ids, personal_data_erased_at__isnull=True)
        .select_related("position", "applicant")
        .order_by("pk")
    )
    counts = Counter()
    if not locked:
        return counts, None
    vacancy = locked[0].position
    if any(application.position_id != vacancy.pk for application in locked):
        raise ValueError("Erase one vacancy's applications at a time.")
    applicants = ErasedApplicants(locked)
    erased_ids = list(applicants.application_ids)

    counts["files"] += _remove_files(_own_files(erased_ids), now)
    counts["files"] += _remove_files(_vacancy_files([vacancy.pk]), now)
    counts["files"] += ApplicantDocumentPart.objects.filter(application_id__in=erased_ids).delete()[0]
    for model, link, fields in OWN_NOTES:
        counts["notes"] += _empty(_rows(model, link, erased_ids), fields)
    for model, link, fields in OWN_COPIES:
        counts["saved_copies"] += _rewrite(
            _rows(model, link, erased_ids),
            fields,
            lambda value: applicants.scrub(value, owned=True),
        )
    counts["emails"] += _clear_email_recipients(applicants)
    for model, link, fields in OWN_HISTORY:
        counts["history"] += _rewrite(_rows(model, link, erased_ids), fields, applicants.redact)
    counts["shared"] += _take_out_of_shared_records(applicants, vacancy)

    _blank_applications(applicants, now)
    counts["applications"] += len(locked)
    counts["accounts"] += _clear_accounts(applicants.account_ids)
    counts["email_codes"] += _delete_email_codes(applicants)
    if _vacancy_has_no_one_left(vacancy):
        counts["shared"] += _empty_vacancy_notes(applicants, vacancy)
    for application in locked:
        _record_erasure(application, now)
    return counts, applicants


def _decrypt_archive(archive):
    return AESGCM(evidence_vault._get_aes_key()).decrypt(
        bytes(archive.nonce), bytes(archive.ciphertext), None
    )


def scrub_audit_archives(applicants):
    """Take the erased applicants out of the encrypted audit archives too (old audit entries
    are moved there after six months). An archive that changes is encrypted again with its
    new fingerprint; the list returned goes into the clean-up's audit entry, so the old and
    new fingerprints both stay on record."""
    if applicants is None:
        return []
    rewritten = []
    for archive in AuditLogArchive.objects.order_by("pk"):
        rows = list(csv.reader(io.StringIO(_decrypt_archive(archive).decode("utf-8"))))
        if not rows:
            continue
        header, entries = rows[0], rows[1:]
        try:
            description_at = header.index("description")
            metadata_at = header.index("metadata_json")
            application_at = header.index("application_id")
        except ValueError:
            continue
        changed = 0
        for entry in entries:
            owned = _as_int(entry[application_at]) in applicants.application_ids
            description = applicants.redact(entry[description_at])
            metadata_text = entry[metadata_at]
            try:
                metadata = json.loads(metadata_text or "{}")
            except ValueError:
                metadata = None
            if metadata is not None:
                cleaned = applicants.scrub(metadata, owned=owned)
                if cleaned != metadata:
                    metadata_text = json.dumps(cleaned, default=str, ensure_ascii=False)
            else:
                metadata_text = applicants.redact(metadata_text)
            if description != entry[description_at] or metadata_text != entry[metadata_at]:
                entry[description_at] = description
                entry[metadata_at] = metadata_text
                changed += 1
        if not changed:
            continue
        buffer = io.StringIO()
        csv.writer(buffer).writerows([header, *entries])
        raw_bytes = buffer.getvalue().encode("utf-8")
        previous_digest = archive.sha256_digest
        archive.nonce, archive.ciphertext = evidence_vault.encrypt_evidence_bytes(raw_bytes)
        archive.sha256_digest = hashlib.sha256(raw_bytes).hexdigest()
        archive.file_size = len(raw_bytes)
        archive.save(update_fields=["nonce", "ciphertext", "sha256_digest", "file_size", "updated_at"])
        rewritten.append(
            {
                "archive_id": archive.pk,
                "file_name": archive.file_name,
                "entries_changed": changed,
                "previous_sha256_digest": previous_digest,
                "sha256_digest": archive.sha256_digest,
            }
        )
    return rewritten


def _delete_old_email_codes(cutoff):
    """A "My applications" code row only holds an email address once its code has expired;
    rows nobody has used for the whole keeping period go."""
    return ApplicantEmailCode.objects.filter(updated_at__lte=cutoff).delete()[0]


class CleanupResult:
    """What one run did, or would do (``dry_run``)."""

    def __init__(self, *, now, dry_run):
        self.now = now
        self.dry_run = dry_run
        self.years = retention_years()
        self.cutoff = retention_cutoff(now)
        self.applications = []
        self.counts = Counter()
        self.archives = []

    @property
    def application_count(self):
        return len(self.applications)


def _preview_counts(applications):
    ids = [application.pk for application in applications]
    vacancy_ids = {application.position_id for application in applications}
    due = set(ids)
    accounts = 0
    by_account = defaultdict(set)
    for application in applications:
        if application.applicant.role == RecruitmentUser.Role.APPLICANT:
            by_account[application.applicant_id].add(application.pk)
    for account_id in by_account:
        kept = set(
            RecruitmentApplication.objects.filter(
                applicant_id=account_id, personal_data_erased_at__isnull=True
            ).values_list("pk", flat=True)
        )
        if kept <= due:
            accounts += 1
    return Counter(
        {
            "applications": len(ids),
            "files": _own_files(ids).filter(size_bytes__gt=0).count()
            + _vacancy_files(vacancy_ids).filter(size_bytes__gt=0).count()
            + ApplicantDocumentPart.objects.filter(application_id__in=ids).count(),
            "accounts": accounts,
        }
    )


def erase_expired_records(now=None, *, dry_run=False):
    """The daily clean-up. ``dry_run`` only reports what it would erase. A real run is one
    transaction: if any step fails (the audit archives included), nothing is erased and the
    next day's run tries again, so no archive keeps a name the database already lost."""
    now = now or timezone.now()
    result = CleanupResult(now=now, dry_run=dry_run)
    due = list(expired_applications(now))
    result.applications = due
    if dry_run:
        result.counts = _preview_counts(due)
        return result
    by_vacancy = defaultdict(list)
    for application in due:
        by_vacancy[application.position_id].append(application)
    with transaction.atomic():
        groups = []
        for applications in by_vacancy.values():
            counts, applicants = erase_applications(applications, now)
            result.counts.update(counts)
            if applicants is not None:
                groups.append(applicants)
        if groups:
            result.archives = scrub_audit_archives(ErasedApplicants.merged(groups))
        result.counts["email_codes"] += _delete_old_email_codes(result.cutoff)
        if result.counts["applications"]:
            audit.record_system_audit_event(
                actor=None,
                action=AuditLog.Action.OLD_RECORDS_CLEANED,
                description=(
                    f"Clean-up: erased the personal details and files of "
                    f"{result.counts['applications']} application"
                    f"{'' if result.counts['applications'] == 1 else 's'} kept for "
                    f"{result.years} years, keeping a short record of each."
                ),
                metadata={
                    "retention_years": result.years,
                    "closed_on_or_before": result.cutoff.isoformat(),
                    "applications": result.counts["applications"],
                    "files_removed": result.counts["files"],
                    "notes_emptied": result.counts["notes"],
                    "saved_copies_cleaned": result.counts["saved_copies"],
                    "emails_cleared": result.counts["emails"],
                    "history_entries_cleaned": result.counts["history"],
                    "shared_records_cleaned": result.counts["shared"],
                    "sign_ins_cleared": result.counts["accounts"],
                    "email_codes_deleted": result.counts["email_codes"],
                    "audit_archives_updated": result.archives,
                },
            )
    return result


def describe_application(application):
    """One line for the preview: the case number (never the name), the vacancy and the date
    its keeping period started."""
    since = clock.local_day(kept_since(application))
    if application.submitted_at:
        return (
            f"{application.reference_label if application.reference_number else f'application #{application.pk}'} "
            f"({application.position.vacancy_label}, closed {since:%Y-%m-%d})"
        )
    return (
        f"never-sent draft #{application.pk} "
        f"({application.position.vacancy_label}, last changed {since:%Y-%m-%d})"
    )

"""The Comparative Assessment sheet: the CAR laid out like the office's own Excel template, with
every applicant of the vacancy (client request, December 2026: "it should look exactly like the
excel template ... contain all the applicants from the vacancy, including those who didn't pass
the screening stage").

The sheet is built when the CAR is prepared or finalized and stored with the report
(``consolidated_snapshot["sheet"]``), so a copy printed later shows what the board had. The same
data is drawn three ways: the printout (recruitment/car_sheet.html), the Excel download (the
office's template in recruitment/office_templates/, filled in) and the PDF kept in Secured Files.

Rows come in two groups. The candidates are the applicants the CAR ranks: the same rows, scores
and ranks as before. Every other applicant of the vacancy follows, with the scores they reached
and a remark saying why they are not ranked. Since December 2026 the Appointing Authority may
select any applicant of the vacancy, ranked or not, with a written reason
(services/selection.py); the sheet itself is the same either way.
"""

from copy import copy
from datetime import date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
from xml.sax.saxutils import escape

from django.utils import timezone
from openpyxl import load_workbook
from openpyxl.styles import Alignment, Border, Font, Side
from openpyxl.utils import get_column_letter
from openpyxl.utils.cell import range_boundaries
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_LEFT
from reportlab.lib.pagesizes import A4, landscape
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import (
    KeepTogether,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)

from ..models import (
    AttendanceOutcome,
    ExamRecord,
    OfficePolicy,
    RecruitmentCase,
    ScreeningRecord,
    format_weight_percentage,
)
from . import clock, interview

SHEET_VERSION = 1
# The office's template has five interview columns, one per panel member. More raters get more
# columns; fewer leave the extra columns blank, as on paper.
MIN_RATER_COLUMNS = 5
PORTAL_NAME = "DOH–CHD CALABARZON Recruitment Portal"
XLSX_CONTENT_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
TEMPLATE_PATH = (
    Path(__file__).resolve().parent.parent / "office_templates" / "comparative_assessment.xlsx"
)
# Where things sit in the office's template.
_TEMPLATE_SHEET = "TEMPLATE"
_FIRST_DATA_ROW = 12
_TEMPLATE_DATA_ROWS = 3
_STYLE_ROW = 13
_FOOTER_FIRST_ROW = 15
_TEMPLATE_LAST_ROW = 33
_FIRST_RATER_COLUMN = 9  # I
_LAST_TEMPLATE_RATER_COLUMN = 13  # M
_DATA_ROW_HEIGHT = 55.5
_FOOTER_ROW_HEIGHT = 15.75
_HEADER_ROW_HEIGHT = 20.25
_QS_LABEL_COLUMN = 10  # J: Education, Eligibility, Training, Experience
# The standards' text starts in L, not K: K stays empty so the label in J (16-point bold, wider
# than J) runs on into it, as it does in the template.
_QS_TEXT_COLUMN = 12

# The template's column widths (Excel character units). The printout and the PDF use the same
# proportions so the three copies look alike.
_WIDTH_RANK = 5
_WIDTH_NAME = 47.86
_WIDTHS_BEFORE_RATERS = (15.29, 12.14, 12.43, 15.43, 11.0, 10.57)
_WIDTH_RATER = 11.14
_WIDTHS_AFTER_RATERS = (12.29, 12.29, 12.29)
_WIDTH_REMARKS = 53.86

QUALIFICATION_LABELS = ("Education", "Eligibility", "Training", "Experience")
# Signature captions exactly as the template words them (rows 24 and 28; columns B, D and J).
RATED_BY_CAPTIONS = (
    ("HRMPSB Chairperson", "HRMPSB Vice-Chairperson", "Admin Officer V/ HRMO III"),
    ("RHEA 2nd Level Representative", "AD HOC MEMBER/ Medical Officer IV", ""),
)
OTHERS_HEADING = "Other applicants for this vacancy (not ranked)"

REMARK_RECOMMENDED = "Recommended by the board"
REMARK_WITHDREW = "Withdrew the application"
REMARK_VACANCY_CANCELLED = "Vacancy cancelled"
REMARK_RETURNED = "Documents returned for correction"
REMARK_NOT_QUALIFIED = "Did not meet the qualification standards"
REMARK_EXAM_ABSENT = "Absent from the examination"
REMARK_EXAM_WAIVED = "Waived the examination"
REMARK_INTERVIEW_ABSENT = "Absent from the interview"
REMARK_SELECTED = "Selected"
REMARK_DID_NOT_PROCEED = "Did not proceed"
REMARK_NOT_YET_ASSESSED = "Not yet assessed"


# ---------------------------------------------------------------------------------------------
# Building the sheet (stored with the report)
# ---------------------------------------------------------------------------------------------


def _decimal(value):
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None


def _text(value):
    """A number as stored text ("" when there is none). Kept exact; rounding is for display."""
    return "" if value is None else format(value, "f")


def _filing_name(application):
    """The office writes candidates as "Surname, First Name"."""
    last = (application.applicant_last_name or "").strip()
    first = (application.applicant_first_name or "").strip()
    if last and first:
        return f"{last}, {first}"
    return last or first or application.applicant_display_name


def _person_name(user):
    return user.get_full_name() if user is not None else ""


def _latest_finalized_records(application):
    """The finalized screening, exam and interview the CAR reads, picked the way the CAR's own
    consolidation picks them: the most recent finalized one of each."""
    screening_record = (
        application.screening_records.filter(is_finalized=True).order_by("created_at").last()
    )
    exam_record = application.exam_records.filter(is_finalized=True).order_by("created_at").last()
    session = (
        application.interview_sessions.filter(is_finalized=True)
        .prefetch_related("ratings__rated_by", "fallback_ratings__rated_by")
        .order_by("created_at")
        .last()
    )
    return screening_record, exam_record, session


def _rater_scores(session):
    """{rater's user id: (name, score)} for one interview session: ratings typed in the system
    and ratings encoded from the paper sheet, as the interview average counts both."""
    scores = {}
    if session is None:
        return scores
    for rating in list(session.ratings.all()) + list(session.fallback_ratings.all()):
        if rating.rated_by_id in scores or rating.rating_score is None:
            continue
        scores[rating.rated_by_id] = (_person_name(rating.rated_by), rating.rating_score)
    return scores


def _weights_snapshot(weights):
    return {
        "ete": format(weights.ete_weight, "f"),
        "exam": format(weights.exam_weight, "f"),
        "interview": format(weights.interview_weight, "f"),
        "exam_general": format(weights.exam_general_weight, "f"),
        "exam_technical": format(weights.exam_technical_weight, "f"),
    }


def _scored_row(case, weights, *, ete, exam_record, session, exam_rating=None,
                interview_average=None):
    """The numbers of one row. For a candidate, ``ete``, ``exam_rating`` and
    ``interview_average`` are the values the CAR ranked with; for anyone else they come from
    the finalized records. EPS (equivalent point score) = rating x the component's weight."""
    application = case.application
    general = technical = None
    if exam_record is not None and exam_record.exam_status == ExamRecord.ExamStatus.COMPLETED:
        general, technical = exam_record.general_score, exam_record.technical_score
        if exam_rating is None:
            exam_rating = exam_record.effective_score
    raters = _rater_scores(session)
    if interview_average is None and raters:
        interview_average = interview._average_interview_rating(session)
    ete = _decimal(ete)
    exam_rating = _decimal(exam_rating)
    interview_average = _decimal(interview_average)

    def eps(value, key):
        return None if value is None else value * Decimal(weights[key]) / Decimal("100")

    return {
        "case_id": case.id,
        "name": _filing_name(application),
        "candidate_code": application.candidate_code or "",
        "ete_rating": _text(ete),
        "ete_eps": _text(eps(ete, "ete")),
        "exam_general": _text(general),
        "exam_technical": _text(technical),
        "exam_rating": _text(exam_rating),
        "exam_eps": _text(eps(exam_rating, "exam")),
        "rater_scores": {str(user_id): _text(score) for user_id, (_name, score) in raters.items()},
        "interview_average": _text(interview_average),
        "interview_eps": _text(eps(interview_average, "interview")),
        "_raters": raters,
    }


def _other_applicant_remark(case, screening_record, exam_record, session):
    """Why an applicant of the vacancy is not among the ranked candidates, in plain words."""
    status = case.case_status
    if status == RecruitmentCase.CaseStatus.WITHDRAWN:
        return REMARK_WITHDREW
    if status == RecruitmentCase.CaseStatus.VACANCY_CANCELLED:
        return REMARK_VACANCY_CANCELLED
    if status == RecruitmentCase.CaseStatus.AWAITING_RESUBMISSION:
        return REMARK_RETURNED
    if (
        screening_record is not None
        and screening_record.qualification_outcome
        == ScreeningRecord.QualificationOutcome.NOT_QUALIFIED
    ):
        return REMARK_NOT_QUALIFIED
    if exam_record is not None and exam_record.exam_status == ExamRecord.ExamStatus.ABSENT:
        return REMARK_EXAM_ABSENT
    if exam_record is not None and exam_record.exam_status == ExamRecord.ExamStatus.WAIVED:
        return REMARK_EXAM_WAIVED
    if session is not None and session.attendance_outcome == AttendanceOutcome.ABSENT:
        return REMARK_INTERVIEW_ABSENT
    if status == RecruitmentCase.CaseStatus.APPROVED:
        return REMARK_SELECTED
    if status == RecruitmentCase.CaseStatus.REJECTED:
        return REMARK_DID_NOT_PROCEED
    return REMARK_NOT_YET_ASSESSED


def _candidate_remark(candidate, recommended_case_id):
    parts = []
    if recommended_case_id and candidate["case"].id == recommended_case_id:
        parts.append(REMARK_RECOMMENDED)
    if candidate["rank"] is not None and candidate["is_tied"]:
        parts.append(f"Tied at rank {candidate['rank']}")
    if candidate["overall"] in (None, ""):
        missing = [
            label
            for label, key in (("ETE", "ete"), ("examination", "exam_rating"),
                               ("interview", "interview_average"))
            if candidate[key] in (None, "")
        ]
        if missing:
            parts.append("Still needs the " + ", ".join(missing))
    return "; ".join(parts)


def _position_block(entry):
    reference = entry.position_reference
    level = ""
    if reference is not None and reference.level_classification:
        level = reference.get_level_classification_display()
    salary_grade = getattr(reference, "salary_grade", None)
    return {
        "title": entry.title,
        "job_code": entry.job_code,
        "salary_grade": str(salary_grade) if salary_grade else "",
        "level": level or entry.get_level_display(),
        "item_number": entry.item_number or "",
    }


def _qualification_block(entry):
    """[label, text] for Education, Eligibility, Training and Experience, in the template's
    order, plus the vacancy's own qualification text when none of the four could be found."""
    found = dict(entry.qualification_items) or dict(
        entry.parse_qualification_text(entry.qualification_reference)
    )
    reference = entry.position_reference
    rows = []
    for label in QUALIFICATION_LABELS:
        text = found.get(label, "")
        if not text and reference is not None:
            text = (getattr(reference, f"qs_{label.lower()}") or "").strip()
        rows.append([label, text])
    unlabelled = ""
    if not any(text for _label, text in rows):
        unlabelled = (entry.qualification_reference or "").strip()
    return rows, unlabelled


def _ordered_raters(rows):
    """The interview columns: the office's core panel first, then the other raters, by name."""
    names = {}
    for row in rows:
        for user_id, (name, _score) in row["_raters"].items():
            names.setdefault(user_id, name)
    policy = OfficePolicy.objects.filter(pk=OfficePolicy.SINGLETON_PK).first()
    core_ids = set(policy.core_panel_members.values_list("pk", flat=True)) if policy else set()
    ordered = sorted(
        names, key=lambda user_id: (user_id not in core_ids, names[user_id].lower(), user_id)
    )
    return [{"id": str(user_id), "name": names[user_id]} for user_id in ordered]


def build_car_sheet(entry, candidates, weights, *, recommended_case_id=None):
    """The full sheet for this vacancy, ready to store with the report.

    ``candidates`` are the ranked candidates, each a dict with ``case``, ``rank``, ``is_tied``,
    ``ete``, ``exam_rating``, ``interview_average`` and ``overall`` exactly as the CAR computed
    them, so the sheet and the ranking cannot disagree."""
    weights = _weights_snapshot(weights)
    candidate_rows = []
    interview_days = set()
    for candidate in candidates:
        case = candidate["case"]
        _screening_record, exam_record, session = _latest_finalized_records(case.application)
        row = _scored_row(
            case,
            weights,
            ete=candidate["ete"],
            exam_record=exam_record,
            session=session,
            exam_rating=candidate["exam_rating"],
            interview_average=candidate["interview_average"],
        )
        row["rank"] = candidate["rank"]
        row["is_tied"] = bool(candidate["is_tied"])
        row["overall"] = _text(_decimal(candidate["overall"]))
        row["remarks"] = _candidate_remark(candidate, recommended_case_id)
        if session is not None and session.scheduled_for:
            interview_days.add(clock.local_day(session.scheduled_for))
        candidate_rows.append(row)

    other_rows = []
    others = (
        RecruitmentCase.objects.select_related("application")
        .filter(application__position=entry)
        .exclude(id__in=[candidate["case"].id for candidate in candidates])
    )
    for case in others:
        screening_record, exam_record, session = _latest_finalized_records(case.application)
        attended = session is not None and session.attendance_outcome != AttendanceOutcome.ABSENT
        manual_ete = getattr(case.application, "ete_rating", None)
        row = _scored_row(
            case,
            weights,
            ete=manual_ete.rating if manual_ete else None,
            exam_record=exam_record,
            session=session if attended else None,
        )
        row["rank"] = None
        row["is_tied"] = False
        row["overall"] = ""
        row["remarks"] = _other_applicant_remark(case, screening_record, exam_record, session)
        if attended and row["rater_scores"] and session.scheduled_for:
            interview_days.add(clock.local_day(session.scheduled_for))
        other_rows.append(row)
    other_rows.sort(key=lambda row: (row["name"].lower(), row["case_id"]))

    raters = _ordered_raters(candidate_rows + other_rows)
    for row in candidate_rows + other_rows:
        del row["_raters"]
    qualification_rows, unlabelled = _qualification_block(entry)
    return {
        "version": SHEET_VERSION,
        "position": _position_block(entry),
        "qualification_standards": qualification_rows,
        "qualification_text": unlabelled,
        "weights": weights,
        "raters": raters,
        "candidates": candidate_rows,
        "others": other_rows,
        "interview_dates": [day.isoformat() for day in sorted(interview_days)],
    }


def candidate_entries_from_rows(candidate_rows):
    """The ranked candidates as the CAR generation computed them (``services.car`` rows)."""
    return [
        {
            "case": row["recruitment_case"],
            "rank": row["rank_order"],
            "is_tied": bool(row.get("is_tied")),
            "ete": row.get("ete_rating") or row.get("document_review_score"),
            "exam_rating": row.get("exam_score"),
            "interview_average": row.get("interview_average_score"),
            "overall": row.get("assessment_score"),
        }
        for row in candidate_rows
    ]


def candidate_entries_from_items(items):
    """The ranked candidates as a saved report holds them."""
    return [
        {
            "case": item.recruitment_case,
            "rank": item.rank_order,
            "is_tied": item.shares_rank,
            "ete": item.ete_rating if item.ete_rating is not None else item.document_review_score,
            "exam_rating": item.exam_score,
            "interview_average": item.interview_average_score,
            "overall": item.assessment_score,
        }
        for item in items
    ]


def car_sheet_for_report(report):
    """The sheet saved with this report. A CAR saved before the full sheet existed gets one
    rebuilt from its saved rows (its other applicants are read as they stand now)."""
    sheet = (report.consolidated_snapshot or {}).get("sheet")
    if isinstance(sheet, dict) and sheet.get("version") == SHEET_VERSION:
        return sheet
    items = report.items.select_related("recruitment_case__application").order_by(
        "rank_order", "recruitment_case__application__reference_number", "id"
    )
    return build_car_sheet(
        report.recruitment_entry,
        candidate_entries_from_items(items),
        report.assessment_weights_for_display,
        recommended_case_id=report.recommended_case_id if report.is_finalized else None,
    )


def car_report_facts(*, is_finalized, version_label, prepared_by, deliberated_on, recommends_none,
                 recommendation_notes, summary_notes):
    """The report-level lines around the table: who prepared it, the deliberation, the notes."""
    notes = []
    if is_finalized and recommends_none:
        notes.append(
            "Board recommendation: none — see notes."
            + (f" {recommendation_notes}" if recommendation_notes else "")
        )
    elif is_finalized and recommendation_notes:
        notes.append(f"Board's recommendation: {recommendation_notes}")
    if summary_notes:
        notes.append(f"Notes: {summary_notes}")
    return {
        "is_finalized": is_finalized,
        "version_label": version_label,
        "prepared_by": prepared_by,
        "deliberated_on": _long_date(deliberated_on) if deliberated_on else "",
        "notes": notes,
    }


def car_version_label(*, is_finalized, official_version, version_number):
    if is_finalized:
        return f"Final CAR, version {official_version}"
    return f"Draft CAR (draft {version_number}), not final"


def car_sheet_facts(report):
    """``report_facts`` for a saved report."""
    preparer = report.finalized_by if report.is_finalized and report.finalized_by_id else report.generated_by
    return car_report_facts(
        is_finalized=report.is_finalized,
        version_label=car_version_label(
            is_finalized=report.is_finalized,
            official_version=report.official_version,
            version_number=report.version_number,
        ),
        prepared_by=_person_name(preparer),
        deliberated_on=report.deliberated_on,
        recommends_none=report.recommends_none,
        recommendation_notes=report.recommendation_notes,
        summary_notes=report.summary_notes,
    )


# ---------------------------------------------------------------------------------------------
# Reading the sheet for display: one shape for the printout, the Excel file and the PDF
# ---------------------------------------------------------------------------------------------


def _long_date(day):
    return f"{day:%B} {day.day}, {day.year}"


def _two_places(value):
    number = _decimal(value)
    if number is None:
        return ""
    return format(number.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "f")


def _display_name(row, named):
    if named:
        return row["name"]
    if row["candidate_code"]:
        return f"Candidate {row['candidate_code']}"
    return "Applicant (no candidate code)"


def _column_widths(rater_columns):
    return [
        _WIDTH_RANK,
        _WIDTH_NAME,
        *_WIDTHS_BEFORE_RATERS,
        *([_WIDTH_RATER] * rater_columns),
        *_WIDTHS_AFTER_RATERS,
        _WIDTH_REMARKS,
    ]


def car_sheet_display(sheet, *, named):
    """Everything a copy of the sheet shows, in reading order: text for the printout and the
    PDF, exact numbers (``values``) for the Excel cells.

    ``named`` is False only while the Office Policy hides applicant names on a copy every role
    shares; rows then carry candidate codes instead of names."""
    weights = sheet["weights"]
    raters = sheet["raters"]
    rater_columns = max(MIN_RATER_COLUMNS, len(raters))

    def row_view(row):
        scores = [row["rater_scores"].get(rater["id"], "") for rater in raters]
        scores += [""] * (rater_columns - len(scores))
        ete_rating = _two_places(row["ete_rating"])
        return {
            "case_id": row["case_id"],
            "rank": "" if row["rank"] is None else row["rank"],
            "name": _display_name(row, named),
            "ete_rating": f"{ete_rating}%" if ete_rating else "",
            "ete_eps": _two_places(row["ete_eps"]),
            "exam_general": _two_places(row["exam_general"]),
            "exam_technical": _two_places(row["exam_technical"]),
            "exam_rating": _two_places(row["exam_rating"]),
            "exam_eps": _two_places(row["exam_eps"]),
            "interview_scores": [_two_places(score) for score in scores],
            "interview_average": _two_places(row["interview_average"]),
            "interview_eps": _two_places(row["interview_eps"]),
            "overall": _two_places(row["overall"]),
            "remarks": row["remarks"],
            "values": {
                "ete_rating": _decimal(row["ete_rating"]),
                "ete_eps": _decimal(row["ete_eps"]),
                "exam_general": _decimal(row["exam_general"]),
                "exam_technical": _decimal(row["exam_technical"]),
                "exam_rating": _decimal(row["exam_rating"]),
                "exam_eps": _decimal(row["exam_eps"]),
                "interview_scores": [_decimal(score) for score in scores],
                "interview_average": _decimal(row["interview_average"]),
                "interview_eps": _decimal(row["interview_eps"]),
                "overall": _decimal(row["overall"]),
            },
        }

    def percent(key):
        return format_weight_percentage(weights[key])

    widths = _column_widths(rater_columns)
    total_width = sum(widths)
    notes = []
    if (percent("ete"), percent("exam"), percent("interview")) != ("40", "20", "40"):
        notes.append(
            "This vacancy uses a different split from the office standard "
            "(ETE 40% / Examination 20% / Interview 40%)."
        )
    if not named:
        notes.append(
            "Applicants are shown by candidate code because the Office Policy hides applicant names."
        )
    return {
        "named": named,
        "position": sheet["position"],
        "qualification_standards": sheet["qualification_standards"],
        "qualification_text": sheet.get("qualification_text", ""),
        "headings": {
            "ete": f"ETE ({percent('ete')}%)",
            "exam": f"Examination ({percent('exam')}%)",
            "exam_general": f"Gen. Ability Test {percent('exam_general')}%",
            "exam_technical": f"Technical Test {percent('exam_technical')}%",
            "interview": f"Interview ({percent('interview')}%)",
        },
        "rater_columns": rater_columns,
        "rater_numbers": list(range(1, rater_columns + 1)),
        "rater_key": [
            {"number": number, "name": rater["name"]}
            for number, rater in enumerate(raters, start=1)
        ],
        "rater_key_text": "; ".join(
            f"{number} – {rater['name']}" for number, rater in enumerate(raters, start=1)
        ),
        "candidates": [row_view(row) for row in sheet["candidates"]],
        "others": [row_view(row) for row in sheet["others"]],
        "others_heading": OTHERS_HEADING,
        "interview_dates": "; ".join(
            _long_date(date.fromisoformat(day)) for day in sheet["interview_dates"]
        ),
        "column_percentages": [f"{width / total_width * 100:.2f}%" for width in widths],
        "applicant_count": len(sheet["candidates"]) + len(sheet["others"]),
        "sheet_notes": notes,
        "rated_by_captions": RATED_BY_CAPTIONS,
    }


# ---------------------------------------------------------------------------------------------
# The Excel copy: the office's template, filled in
# ---------------------------------------------------------------------------------------------


def build_car_workbook(display, facts):
    """The office's Comparative Assessment template with this CAR typed in. Values, not
    formulas: the file is a copy of the system's record, so it shows exactly what the system
    computed, and a viewer that cannot recalculate shows the same numbers."""
    workbook = load_workbook(TEMPLATE_PATH)
    sheet = workbook[_TEMPLATE_SHEET]
    sheet.title = "CAR"
    rater_columns = display["rater_columns"]
    if rater_columns > MIN_RATER_COLUMNS:
        _add_rater_columns(sheet, rater_columns - MIN_RATER_COLUMNS)
    after_raters = _FIRST_RATER_COLUMN + rater_columns  # AVE: column N in the template
    last_column = after_raters + 3  # Remarks: column Q in the template
    last_letter = get_column_letter(last_column)

    _fill_header(sheet, display, last_column)

    rows = list(display["candidates"])
    if display["others"]:
        rows.append(None)  # the "Other applicants" heading row
        rows.extend(display["others"])
    notes = facts["notes"] + display["sheet_notes"]
    data_rows = max(_TEMPLATE_DATA_ROWS, len(rows))
    shift = data_rows - _TEMPLATE_DATA_ROWS + (1 if notes else 0)

    row_style = {
        column: copy(sheet.cell(row=_STYLE_ROW, column=column)._style)
        for column in range(1, last_column + 1)
    }
    if shift:
        sheet.move_range(f"A{_FOOTER_FIRST_ROW}:{last_letter}{_TEMPLATE_LAST_ROW}", rows=shift)
        for row_number in range(_FOOTER_FIRST_ROW + shift, _TEMPLATE_LAST_ROW + shift + 1):
            sheet.row_dimensions[row_number].height = _FOOTER_ROW_HEIGHT
    for index in range(data_rows):
        row_number = _FIRST_DATA_ROW + index
        sheet.row_dimensions[row_number].height = _DATA_ROW_HEIGHT
        for column in range(1, last_column + 1):
            cell = sheet.cell(row=row_number, column=column)
            cell._style = copy(row_style[column])
            cell.value = None
        if index >= len(rows):
            continue
        if rows[index] is None:
            _write_others_heading(sheet, row_number, last_column)
        else:
            _write_row(sheet, row_number, rows[index], rater_columns)
    if notes:
        notes_row = _FIRST_DATA_ROW + data_rows
        cell = sheet.cell(row=notes_row, column=2, value="\n".join(notes))
        cell.font = Font(name="Arial", size=11, italic=True)
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.merge_cells(
            start_row=notes_row, start_column=2, end_row=notes_row, end_column=last_column
        )
        lines = sum(max(1, -(-len(line) // 200)) for line in notes)
        sheet.row_dimensions[notes_row].height = 16 * lines + 4

    last_row = _fill_footer(sheet, display, facts, _FOOTER_FIRST_ROW + shift, last_column)
    sheet.print_area = f"A1:{last_letter}{last_row}"
    sheet.print_title_rows = "10:11"
    # The template fits the whole sheet on one page; with many applicants it would shrink the
    # text to nothing, so keep it one page wide and let it run onto more pages.
    sheet.page_setup.fitToWidth = 1
    sheet.page_setup.fitToHeight = 0

    properties = workbook.properties
    properties.creator = PORTAL_NAME
    properties.lastModifiedBy = None
    vacancy_number = (display["position"]["job_code"] or "").removeprefix("VAC-")
    properties.title = f"Comparative Assessment — Vacancy No. {vacancy_number}"
    properties.created = properties.modified = timezone.now().replace(tzinfo=None)
    buffer = BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _fill_header(sheet, display, last_column):
    # openpyxl's sheet.cell(..., value=None) leaves a cell as it was, so every write here
    # assigns .value directly: an empty value must clear the template's text.
    position = display["position"]
    sheet["C5"].value = position["title"] or None
    salary_grade = position["salary_grade"]
    sheet["C6"].value = int(salary_grade) if salary_grade.isdigit() else (salary_grade or None)
    sheet["C7"].value = position["level"] or None
    sheet["C8"].value = position["item_number"] or None

    # About how many characters of 14-point Arial fit on one line of the merged L:last cell.
    width = sum(
        sheet.column_dimensions[get_column_letter(column)].width or 8.43
        for column in range(_QS_TEXT_COLUMN, last_column + 1)
    )
    per_line = max(20, int(width * 0.7))

    def lines_needed(text):
        return sum(max(1, -(-len(line) // per_line)) for line in (text or "").splitlines() or [""])

    font = Font(name="Arial", size=14)
    free_text = display["qualification_text"]
    if free_text:
        # Only unlabelled text was found: one "Standards" block across the four rows.
        label_cell = sheet.cell(row=5, column=_QS_LABEL_COLUMN)
        label_cell.value = "Standards"
        label_cell.alignment = Alignment(vertical="top")
        for row_number in range(6, 9):
            sheet.cell(row=row_number, column=_QS_LABEL_COLUMN).value = None
        cell = sheet.cell(row=5, column=_QS_TEXT_COLUMN)
        cell.value = free_text
        cell.font = font
        cell.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.merge_cells(
            start_row=5, start_column=_QS_TEXT_COLUMN, end_row=8, end_column=last_column
        )
        lines = lines_needed(free_text)
        if lines > 4:
            for row_number in range(5, 9):
                sheet.row_dimensions[row_number].height = _HEADER_ROW_HEIGHT * lines / 4
    else:
        for offset, (label, text) in enumerate(display["qualification_standards"]):
            row_number = 5 + offset
            lines = lines_needed(text)
            label_cell = sheet.cell(row=row_number, column=_QS_LABEL_COLUMN)
            label_cell.value = label or None
            cell = sheet.cell(row=row_number, column=_QS_TEXT_COLUMN)
            cell.value = text or None
            cell.font = font
            cell.alignment = Alignment(wrap_text=True, vertical="top" if lines > 1 else "bottom")
            sheet.merge_cells(
                start_row=row_number,
                start_column=_QS_TEXT_COLUMN,
                end_row=row_number,
                end_column=last_column,
            )
            if lines > 1:
                label_cell.alignment = Alignment(vertical="top")
                sheet.row_dimensions[row_number].height = _HEADER_ROW_HEIGHT * lines

    headings = display["headings"]
    sheet["C10"] = headings["ete"]
    sheet["E10"] = headings["exam"]
    sheet["E11"] = headings["exam_general"].replace(" Test ", " Test\n")
    sheet["F11"] = headings["exam_technical"].replace(" Test ", " Test\n")
    # The template says "Intrview"; the copy spells it out.
    sheet.cell(row=10, column=_FIRST_RATER_COLUMN, value=headings["interview"])
    for number in display["rater_numbers"]:
        sheet.cell(row=11, column=_FIRST_RATER_COLUMN + number - 1, value=number)


def _write_row(sheet, row_number, row, rater_columns):
    values = row["values"]
    ete = values["ete_rating"]
    cells = [
        row["rank"] or None,
        row["name"],
        None if ete is None else ete / Decimal("100"),  # the template shows ETE as a percentage
        values["ete_eps"],
        values["exam_general"],
        values["exam_technical"],
        values["exam_rating"],
        values["exam_eps"],
        *values["interview_scores"][:rater_columns],
        values["interview_average"],
        values["interview_eps"],
        values["overall"],
        row["remarks"] or None,
    ]
    for column, value in enumerate(cells, start=1):
        sheet.cell(row=row_number, column=column, value=value)


def _write_others_heading(sheet, row_number, last_column):
    cell = sheet.cell(row=row_number, column=2, value=OTHERS_HEADING)
    cell.font = Font(name="Arial", size=12, bold=True, italic=True)
    cell.alignment = Alignment(horizontal="left", vertical="center")
    # A merged range takes its outer borders from its first cell.
    thin, double = Side(style="thin"), Side(style="double")
    cell.border = Border(left=double, right=double, top=thin, bottom=thin)
    sheet.merge_cells(start_row=row_number, start_column=2, end_row=row_number, end_column=last_column)
    sheet.row_dimensions[row_number].height = 24


def _fill_footer(sheet, display, facts, top, last_column):
    """The template's footer, moved down to ``top`` (its row 15). Returns the last row used."""
    sheet.cell(row=top + 2, column=7).value = None  # a stray ". " in the template
    if facts["prepared_by"]:
        name = sheet.cell(row=top + 3, column=2, value=facts["prepared_by"])
        name.font = Font(name="Arial", size=12, bold=True)
    if display["rater_key_text"]:
        label = sheet.cell(row=top + 2, column=10, value="Raters:")
        label.font = copy(sheet.cell(row=top, column=10).font)
        label.alignment = copy(sheet.cell(row=top, column=10).alignment)
        key = sheet.cell(row=top + 2, column=11, value=display["rater_key_text"])
        key.font = copy(sheet.cell(row=top, column=11).font)
        key.alignment = Alignment(wrap_text=True, vertical="top")
        sheet.merge_cells(
            start_row=top + 2, start_column=11, end_row=top + 3, end_column=last_column
        )
    sheet.cell(row=top + 17, column=2).value = (
        f"Date of Interview: {display['interview_dates']}".rstrip()
    )
    sheet.cell(row=top + 18, column=2).value = (
        f"Date of Deliberation: {facts['deliberated_on']}".rstrip()
    )
    version = sheet.cell(
        row=top + 19,
        column=2,
        value=f"{facts['version_label']}. Filled in by the {PORTAL_NAME} on {_long_date(timezone.localdate())}.",
    )
    version.font = Font(name="Arial", size=9, italic=True, color="FF6B7280")
    return top + 19


def _add_rater_columns(sheet, extra):
    """Insert ``extra`` interview columns after the template's fifth (column M), keeping the
    merged headings, the column widths and the cell styles in step. openpyxl's insert_cols
    moves cells only, so the merges and widths are redone here."""
    insert_at = _LAST_TEMPLATE_RATER_COLUMN + 1
    merged = [str(cell_range) for cell_range in sheet.merged_cells.ranges]
    for cell_range in merged:
        sheet.unmerge_cells(cell_range)
    widths = {
        index: sheet.column_dimensions[get_column_letter(index)].width
        for index in range(insert_at, insert_at + 12)
    }
    sheet.insert_cols(insert_at, amount=extra)
    for index in sorted(widths, reverse=True):
        sheet.column_dimensions[get_column_letter(index + extra)].width = widths[index]
    rater_width = sheet.column_dimensions[get_column_letter(_LAST_TEMPLATE_RATER_COLUMN)].width
    for index in range(insert_at, insert_at + extra):
        sheet.column_dimensions[get_column_letter(index)].width = rater_width or _WIDTH_RATER
        for row_number in range(1, _TEMPLATE_LAST_ROW + 1):
            source = sheet.cell(row=row_number, column=_LAST_TEMPLATE_RATER_COLUMN)
            if source.has_style:
                sheet.cell(row=row_number, column=index)._style = copy(source._style)
    for cell_range in merged:
        min_col, min_row, max_col, max_row = range_boundaries(cell_range)
        if min_col >= insert_at:
            min_col += extra
        if max_col >= insert_at:
            max_col += extra
        sheet.merge_cells(
            start_row=min_row, start_column=min_col, end_row=max_row, end_column=max_col
        )


# ---------------------------------------------------------------------------------------------
# The PDF kept in Secured Files
# ---------------------------------------------------------------------------------------------

# The template printed on one landscape page comes out at a little over half its on-screen size;
# the PDF uses those printed sizes (a few of the smallest raised so they stay readable).
_PDF_DATA_ROW = 30
_PDF_HEAD_ROWS = (12, 33)
_PDF_OTHERS_HEADING_ROW = 13
_PDF_FOOTER_ROW = 9.5
_PDF_PADDING = 1.5
_PDF_DOUBLE_LINE = (0.6, colors.black, None, None, None, 2, 1.2)  # weight ... count, spacing
# Rows 4 to 8 of the template, by column: A | B | C-G (underlined) | H-I | J-K | L to the end.
_PDF_HEAD_SHARES = (5, 47.86, 66.29, 22.14, 21.29, 113.59)
# The footer's columns: A | B-C | D-I | J | K to the end (captions sit in B, D and J).
_PDF_FOOT_SHARES = (5, 63.15, 73.14, 9.86, 125.0)
_PDF_GRAY = colors.HexColor("#6B7280")


class _NumberedCanvas(Canvas):
    """Writes "Page N of M" at the foot of every page, as the template's page footer does. The
    pages are held back until the end so the total is known."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._held_pages = []

    def showPage(self):
        self._held_pages.append(dict(self.__dict__))
        self._startPage()

    def save(self):
        total = len(self._held_pages)
        for state in self._held_pages:
            self.__dict__.update(state)
            self.setFont("Helvetica-Oblique", 6)
            self.drawCentredString(
                self._pagesize[0] / 2, 5 * mm, f"Page {self._pageNumber} of {total}"
            )
            super().showPage()
        super().save()


def _shares(total, parts):
    whole = sum(parts)
    return [total * part / whole for part in parts]


def _fitting_size(word, font, width, largest):
    """The largest font size, up to ``largest``, at which ``word`` fits in ``width`` points."""
    one_point = stringWidth(word, font, 1)
    return min(largest, width / one_point) if one_point else largest


def build_car_pdf(display, facts, *, document_title):
    """The sheet as a landscape PDF laid out like the office's template, for the Secured Files
    copy: the same title, header, columns, borders and footer, at the template's printed sizes."""
    page_size = landscape(A4)
    margin = 10 * mm
    usable = page_size[0] - 2 * margin
    widths = [usable * float(share.rstrip("%")) / 100 for share in display["column_percentages"]]
    raters = display["rater_columns"]
    first_rater = 8  # column I
    average = first_rater + raters  # AVE, column N in the template
    overall = average + 2
    last = overall + 1  # Remarks
    # Scores must stay on one line; with many raters the columns narrow, so the figures shrink.
    figure_size = _fitting_size("100.00", "Helvetica-Bold", widths[first_rater] - 2 * _PDF_PADDING - 1, 9)
    overall_size = _fitting_size("OVERALL", "Helvetica-Bold", widths[overall] - 2 * _PDF_PADDING - 1, 6.5)

    def style(name, size, font="Helvetica", alignment=TA_LEFT, color=colors.black):
        return ParagraphStyle(name, fontName=font, fontSize=size, leading=size * 1.2,
                              alignment=alignment, textColor=color)

    styles = {
        "title": style("title", 10, "Helvetica-Bold", TA_CENTER),
        "subtitle": style("subtitle", 10, "Helvetica-BoldOblique", TA_CENTER),
        "label": style("label", 9, "Helvetica-Bold"),
        "standard": style("standard", 8),
        "candidates": style("candidates", 9, "Helvetica-Bold", TA_CENTER),
        "group": style("group", 6.5, "Helvetica-Bold", TA_CENTER),
        "head": style("head", 6, "Helvetica-Bold", TA_CENTER),
        "head_small": style("head_small", 5.5, "Helvetica-Bold", TA_CENTER),
        "overall": style("overall", overall_size, "Helvetica-Bold", TA_CENTER),
        "rank": style("rank", 5),
        "name": style("name", 9),
        "cell": style("cell", figure_size, alignment=TA_CENTER),
        "bold": style("bold", figure_size, "Helvetica-Bold", TA_CENTER),
        "remark": style("remark", 6, "Helvetica-Bold"),
        "others": style("others", 7, "Helvetica-BoldOblique"),
        "note": style("note", 6.5, "Helvetica-Oblique"),
        "foot": style("foot", 6.5),
        "foot_italic": style("foot_italic", 6.5, "Helvetica-Oblique"),
        "legend": style("legend", 6.5, "Helvetica-BoldOblique"),
        "caption": style("caption", 7.5, "Helvetica-Oblique"),
        "signer": style("signer", 7.5, "Helvetica-Bold"),
        "meta": style("meta", 5.5, "Helvetica-Oblique", color=_PDF_GRAY),
    }

    def text(value, style_name):
        return Paragraph(escape(str(value if value is not None else "")).replace("\n", "<br/>"),
                         styles[style_name])

    # Title and header (template rows 1 to 8).
    position = display["position"]
    standards = display["qualification_standards"]
    free_text = display["qualification_text"]
    if free_text:
        standards = [["Standards", free_text], ["", ""], ["", ""], ["", ""]]
    head_rows = [["", text("Qualification Standard:", "label"), "", "", "", ""]]
    for (label, value), (standard_label, standard_text) in zip(
        (("Position", position["title"]), ("Salary Grade", position["salary_grade"]),
         ("Level", position["level"]), ("Plantilla Item number", position["item_number"])),
        standards,
    ):
        head_rows.append(["", text(label, "label"), text(value, "label"), "",
                          text(standard_label, "label"), text(standard_text, "standard")])
    head_style = [
        ("VALIGN", (0, 0), (3, -1), "BOTTOM"),
        ("VALIGN", (4, 0), (5, -1), "TOP"),
        ("SPAN", (1, 0), (3, 0)),
        ("LINEBELOW", (2, 1), (2, 3), 0.5, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), 1),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]
    if free_text:
        head_style.append(("SPAN", (5, 1), (5, 4)))
    header = Table(head_rows, colWidths=_shares(usable, _PDF_HEAD_SHARES))
    header.setStyle(TableStyle(head_style))

    # The table (template rows 10 onwards).
    headings = display["headings"]
    candidates_heading = [
        text("CANDIDATES", "candidates"),
        Spacer(1, 12),
        text("(Surname, First Name MI)", "group"),
    ]
    data = [
        ["", candidates_heading, text(headings["ete"], "group"), "",
         text(headings["exam"], "group"), "", "", "",
         text(headings["interview"], "group"), *([""] * (raters + 1)),
         text("OVERALL", "overall"), text("Remarks", "head")],
        ["", "", text("Rating", "head"), text("EPS", "head"),
         text(headings["exam_general"], "head"), text(headings["exam_technical"], "head"),
         text("Rating", "head"), text("EPS", "head"),
         *[text(number, "head") for number in display["rater_numbers"]],
         text("AVE", "head_small"), text("EPS", "head_small"), "", ""],
    ]
    heights = list(_PDF_HEAD_ROWS)

    def add_row(row):
        name = text(row["name"], "name")
        remark = text(row["remarks"], "remark")
        needed = max(
            name.wrap(widths[1] - 2 * _PDF_PADDING, page_size[1])[1],
            remark.wrap(widths[last] - 2 * _PDF_PADDING, page_size[1])[1],
        ) + 2 * _PDF_PADDING
        data.append([
            text(row["rank"], "rank"), name,
            text(row["ete_rating"], "cell"), text(row["ete_eps"], "bold"),
            text(row["exam_general"], "cell"), text(row["exam_technical"], "cell"),
            text(row["exam_rating"], "bold"), text(row["exam_eps"], "bold"),
            *[text(score, "cell") for score in row["interview_scores"]],
            text(row["interview_average"], "bold"), text(row["interview_eps"], "bold"),
            text(row["overall"], "bold"), remark,
        ])
        heights.append(max(_PDF_DATA_ROW, needed))

    for row in display["candidates"]:
        add_row(row)
    table_style = [
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("VALIGN", (1, 0), (1, 1), "TOP"),
        ("SPAN", (1, 0), (1, 1)),
        ("SPAN", (2, 0), (3, 0)),
        ("SPAN", (4, 0), (7, 0)),
        ("SPAN", (first_rater, 0), (average + 1, 0)),
        ("SPAN", (overall, 0), (overall, 1)),
        ("SPAN", (last, 0), (last, 1)),
        ("INNERGRID", (1, 0), (last, -1), 0.5, colors.black),
        # The template's frame: double lines on top and at both sides, a single line below.
        ("LINEABOVE", (1, 0), (last, 0), *_PDF_DOUBLE_LINE),
        ("LINEBEFORE", (1, 0), (1, -1), *_PDF_DOUBLE_LINE),
        ("LINEAFTER", (last, 0), (last, -1), *_PDF_DOUBLE_LINE),
        ("LINEBELOW", (1, -1), (last, -1), 0.5, colors.black),
        ("TOPPADDING", (0, 0), (-1, -1), _PDF_PADDING),
        ("BOTTOMPADDING", (0, 0), (-1, -1), _PDF_PADDING),
        ("LEFTPADDING", (0, 0), (-1, -1), _PDF_PADDING),
        ("RIGHTPADDING", (0, 0), (-1, -1), _PDF_PADDING),
    ]
    if display["others"]:
        table_style.append(("SPAN", (1, len(data)), (last, len(data))))
        data.append(["", text(display["others_heading"], "others"), *([""] * (last - 1))])
        heights.append(_PDF_OTHERS_HEADING_ROW)
        for row in display["others"]:
            add_row(row)
    table = Table(data, colWidths=widths, rowHeights=heights, repeatRows=2)
    table.setStyle(TableStyle(table_style))

    # The footer (template rows 15 to 33): signatures, legend and dates.
    blank = [""] * 5
    foot_rows = [
        ["", text("Prepared by:", "foot"), "", text("EPS:", "legend"),
         text("Equivalent Point Score", "foot_italic")],
        ["", "", "", text("ETE:", "legend"), text("Education, Training and Experience", "foot_italic")],
        ["", "", "", text("Raters:", "legend") if display["rater_key_text"] else "",
         text(display["rater_key_text"], "foot_italic")],
        ["", text(facts["prepared_by"], "signer"), "", "", ""],
        ["", text("Secretariat", "caption"), "", "", ""],
        blank,
        ["", text("Rated by:", "foot_italic"), "", "", ""],
        blank,
        blank,
        ["", *[text(caption, "caption") for caption in RATED_BY_CAPTIONS[0]], ""],
        blank,
        blank,
        blank,
        ["", *[text(caption, "caption") for caption in RATED_BY_CAPTIONS[1]], ""],
        blank,
        blank,
        blank,
        ["", text(f"Date of Interview: {display['interview_dates']}", "foot_italic"), "", "", ""],
        ["", text(f"Date of Deliberation: {facts['deliberated_on']}", "foot_italic"), "", "", ""],
    ]
    foot_heights = [_PDF_FOOTER_ROW] * len(foot_rows)
    foot_heights[2] = None  # the raters' names may take two lines
    footer = Table(foot_rows, colWidths=_shares(usable, _PDF_FOOT_SHARES), rowHeights=foot_heights)
    footer.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("SPAN", (3, 9), (4, 9)),
        ("SPAN", (3, 13), (4, 13)),
        ("SPAN", (1, 17), (4, 17)),
        ("SPAN", (1, 18), (4, 18)),
        ("TOPPADDING", (0, 0), (-1, -1), 0),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 0),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
    ]))

    story = [
        text("COMPARATIVE ASSESSMENT", "title"),
        text("PROMOTION AND SELECTION BOARD", "subtitle"),
        Spacer(1, 4 * mm),
        header,
        Spacer(1, 3 * mm),
        table,
        Spacer(1, 1.5 * mm),
    ]
    story += [text(line, "note") for line in facts["notes"] + display["sheet_notes"]]
    story.append(KeepTogether([
        Spacer(1, 2 * mm),
        footer,
        Spacer(1, 1.5 * mm),
        text(f"{facts['version_label']}. Prepared in the {PORTAL_NAME}.", "meta"),
    ]))

    buffer = BytesIO()
    SimpleDocTemplate(
        buffer,
        pagesize=page_size,
        leftMargin=margin,
        rightMargin=margin,
        topMargin=margin,
        bottomMargin=margin + 2 * mm,
        title=document_title,
        author=PORTAL_NAME,
    ).build(story, canvasmaker=_NumberedCanvas)
    return buffer.getvalue()

"""The Appointing Authority's decision for a Plantilla vacancy (Round H; December 2026).

The decision is made on the vacancy's own page (views/vacancy_decision.py), on the
Comparative Assessment Report laid out as the office's sheet with everyone who applied.
This module builds what that page shows: the final selection form, the no-appointment form
and the sheet with one "Select" cell per applicant. An application's own page only points
there (the decision section of application_detail.html). The recorded decision itself
(shown again at Completion) is shared, in case_shared.
"""

from django.urls import reverse

from ..forms import FinalSelectionForm, NoAppointmentForm
from ..models import RecruitmentApplication, RecruitmentUser
from ..services import (
    FINAL_SELECTION_OUT_OF_CONTENTION_STATUSES,
    car_sheet_display,
    car_sheet_facts,
    car_sheet_for_report,
    final_selection_recommended_case_ids,
    get_queue_for_user,
    unranked_applicants_open_to_selection,
    user_can_record_final_selection,
    user_can_record_no_appointment,
    user_can_view_application,
)


# The "Select" column takes this share of the sheet's width; the office's own columns keep
# their proportions in what is left.
SELECT_COLUMN_PERCENT = 7.5
NOT_RANKED_LABEL = "Not ranked on the CAR"
# Why a listed applicant has no "Select" button, read from the application as it stands now.
NOT_SELECTABLE_BY_STATUS = {
    RecruitmentApplication.Status.WITHDRAWN: "Withdrew",
    RecruitmentApplication.Status.VACANCY_CANCELLED: "Vacancy cancelled",
    RecruitmentApplication.Status.APPROVED: "Already selected",
    RecruitmentApplication.Status.DRAFT: "Not submitted",
}
RECORD_ERASED_LABEL = "Record erased"
NOT_SELECTABLE_LABEL = "Cannot be selected"


def vacancy_decision_anchor(user, entry_pk):
    """The application the vacancy's decision is recorded through: the first application of
    this vacancy in the Appointing Authority's queue on which the final selection may be
    recorded now. None for every other role, and when the vacancy is not at that step."""
    if getattr(user, "role", None) != RecruitmentUser.Role.APPOINTING_AUTHORITY:
        return None
    for application in get_queue_for_user(user).filter(position_id=entry_pk):
        if user_can_record_final_selection(user, application):
            return application
    return None


def build(context, request, application):
    """The decision keys, given the shared context (which holds the CAR and its rows)."""
    user = request.user
    section = {}
    if user_can_record_final_selection(user, application):
        report = context["current_comparative_assessment_report"]
        section["final_selection_report"] = report
        section["final_selection_form"] = FinalSelectionForm(report=report)
        # The form itself is on the vacancy's page; an application's page links to it.
        section["vacancy_decision_url"] = reverse(
            "vacancy-batch-decision", kwargs={"pk": application.position_id}
        )
        if user_can_record_no_appointment(user, application):
            section["no_appointment_form"] = NoAppointmentForm()
    return section


def _posted_pick(form, report):
    """The application record id the form names as the pick (a form sent back with an error
    keeps its pick), as text; "" when none was sent."""
    if form is None:
        return ""
    if "selected_case" in form.fields:
        value = form["selected_case"].value()
        if value:
            return str(getattr(value, "pk", value))
    if "selected_item" in form.fields:
        # The older way to name a ranked pick: the CAR row.
        value = form["selected_item"].value()
        value = getattr(value, "pk", value)
        if value and str(value).isdigit():
            case_id = (
                report.items.filter(pk=int(value))
                .values_list("recruitment_case_id", flat=True)
                .first()
            )
            return str(case_id or "")
    return ""


def _not_selectable_label(application):
    if application is None:
        return "Record not available"
    label = NOT_SELECTABLE_BY_STATUS.get(application.status)
    if label:
        return label
    if application.personal_data_erased_at is not None:
        return RECORD_ERASED_LABEL
    return NOT_SELECTABLE_LABEL


def _blank_row(application, rater_columns):
    """A sheet row for an applicant the saved sheet does not list (the sheet was saved before
    this application reached the vacancy's record): the name, no scores."""
    last = (application.applicant_last_name or "").strip()
    first = (application.applicant_first_name or "").strip()
    name = f"{last}, {first}" if last and first else application.applicant_display_name
    return {
        "case_id": application.case.id,
        "rank": "",
        "name": name,
        "ete_rating": "",
        "ete_eps": "",
        "exam_general": "",
        "exam_technical": "",
        "exam_rating": "",
        "exam_eps": "",
        "interview_scores": [""] * rater_columns,
        "interview_average": "",
        "interview_eps": "",
        "overall": "",
        "remarks": "Not ranked",
    }


def build_sheet(context, user):
    """The CAR as the office's sheet with a "Select" cell on every row: ``decision_sheet``
    (what car_sheet_table.html draws) and the lines around it.

    Called after the forms are in ``context`` so a form sent back with an error keeps its
    pick. Names: the Appointing Authority's decision page has always named the applicants
    (the appointee must be identified), so the sheet here is named whatever the Office
    Policy says; the shared "Print CAR" copy keeps following the policy."""
    report = context.get("final_selection_report")
    form = context.get("final_selection_form")
    if report is None or form is None:
        return {}
    sheet = car_sheet_display(car_sheet_for_report(report), named=True)
    candidates = [dict(row) for row in sheet["candidates"]]
    others = [dict(row) for row in sheet["others"]]

    open_unranked = {
        application.case.id: application
        for application in unranked_applicants_open_to_selection(report)
    }
    # Everyone who applied is listed, even one the saved sheet has no row for.
    listed = {row["case_id"] for row in candidates + others}
    for case_id, application in open_unranked.items():
        if case_id not in listed:
            others.append(_blank_row(application, sheet["rater_columns"]))

    # Whether a row can be selected is read from the application as it stands now: the saved
    # sheet may be older than a withdrawal.
    live = {
        application.case.id: application
        for application in RecruitmentApplication.objects.select_related(
            "case", "position", "applicant"
        ).filter(case__id__in=[row["case_id"] for row in candidates + others])
    }
    recommended_case_ids = final_selection_recommended_case_ids(report)
    picked = _posted_pick(form, report)
    input_name = form["selected_case"].html_name if "selected_case" in form.fields else "selected_case"

    def mark(row, ranked):
        case_id = row["case_id"]
        application = live.get(case_id)
        if ranked:
            selectable = (
                application is not None
                and application.status not in FINAL_SELECTION_OUT_OF_CONTENTION_STATUSES
            )
        else:
            selectable = case_id in open_unranked
        # WF-03: the pick differs from the board's recommendation (the top rank stands in
        # when the board recorded none). An applicant who is not ranked always differs.
        differs = bool(
            report.recommends_none
            or (recommended_case_ids and case_id not in recommended_case_ids)
        )
        if not ranked:
            rank_label = NOT_RANKED_LABEL
        elif row["rank"] == "":
            rank_label = "No rank number"
        else:
            rank_label = f"#{row['rank']}"
        if not ranked:
            reason_kind = "unranked"
        elif differs:
            reason_kind = "not_recommended"
        else:
            reason_kind = ""
        row["pick"] = {
            "selectable": selectable,
            "checked": selectable and picked == str(case_id),
            "blocked_label": "" if selectable else _not_selectable_label(application),
            "input_name": input_name,
            "input_id": f"fs-pick-{case_id}",
            "ranked": ranked,
            "rank_label": rank_label,
            "recommended": bool(
                ranked and report.recommended_case_id and case_id == report.recommended_case_id
            ),
            "reason_kind": reason_kind if selectable else "",
            "differs": differs or not ranked,
            "appointee_name": application.applicant_display_name if application else row["name"],
            "reference_label": application.reference_label if application else "",
            "url": (
                reverse("application-detail", kwargs={"pk": application.pk})
                if application is not None and user_can_view_application(user, application)
                else ""
            ),
        }
        return row

    candidates = [mark(row, True) for row in candidates]
    others = [mark(row, False) for row in others]

    # The office's columns keep their proportions beside the "Select" column.
    scale = (100 - SELECT_COLUMN_PERCENT) / 100
    widths = [f"{SELECT_COLUMN_PERCENT:.2f}%"] + [
        f"{float(width.rstrip('%')) * scale:.2f}%" for width in sheet["column_percentages"]
    ]

    if report.recommends_none:
        recommendation = "No candidate"
    else:
        named_ids = recommended_case_ids or (
            {report.recommended_case_id} if report.recommended_case_id else set()
        )
        recommendation = "; ".join(
            "{name} (rank {rank}{gone})".format(
                name=row["pick"]["appointee_name"],
                rank=row["pick"]["rank_label"],
                gone=(
                    "" if row["pick"]["selectable"] else f", {row['pick']['blocked_label'].lower()}"
                ),
            )
            for row in candidates
            if row["case_id"] in named_ids
        )

    decision_sheet = dict(sheet)
    decision_sheet.update(
        candidates=candidates,
        others=others,
        column_percentages=widths,
        applicant_count=len(candidates) + len(others),
        pick_column=True,
    )
    return {
        "decision_sheet": decision_sheet,
        "decision_sheet_facts": car_sheet_facts(report),
        "decision_board_recommendation": recommendation,
        "decision_selectable_count": sum(
            1 for row in candidates + others if row["pick"]["selectable"]
        ),
    }

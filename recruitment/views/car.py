"""Deliberation and the Comparative Assessment Report: the form, print view and filing copy.
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from django.views import View

from .. import blinding
from ..forms import ComparativeAssessmentReportForm, DeliberationRecordForm
from ..models import AuditLog, PositionPosting, RecruitmentApplication
from ..permissions import WorkflowProcessorRequiredMixin
from ..services import (
    XLSX_CONTENT_TYPE,
    build_car_workbook,
    car_sheet_display,
    car_sheet_facts,
    car_sheet_for_report,
    record_audit_event,
    record_system_audit_event,
    application_has_finalized_applicant_pool,
    application_requires_finalized_applicant_pool,
    apply_car_ete_ratings,
    autosave_comparative_assessment_report_notes,
    generate_comparative_assessment_report,
    get_comparative_assessment_report,
    get_entry_finalized_car,
    user_can_generate_entry_car_filing_copy,
    get_applicant_pool_finalization_block_message,
    get_latest_finalized_comparative_assessment_report,
    save_deliberation_record,
    user_can_manage_comparative_assessment_report,
    user_can_manage_deliberation,
    user_can_view_application,
)
from .common import _autosave_response, _is_autosave_request


def _car_sheet_response(request, *, report, named, application, back_url, back_label, filing_copy):
    """The CAR sheet as a printout, or as the office's Excel template filled in
    (``?format=xlsx``). Both are recorded in the audit log: the sheet names every applicant of
    the vacancy."""
    entry = report.recruitment_entry
    sheet = car_sheet_display(car_sheet_for_report(report), named=named)
    facts = car_sheet_facts(report)
    as_excel = request.GET.get("format") == "xlsx"
    copy_name = "official CAR filing copy" if filing_copy else "Comparative Assessment Report"
    if as_excel:
        description = f"Downloaded the {copy_name} for {entry.vacancy_label} as an Excel file."
    elif filing_copy:
        description = f"Generated the official CAR filing copy (named) for {entry.vacancy_label}."
    else:
        description = f"Opened the Comparative Assessment Report for {entry.vacancy_label} for printing."
    metadata = {
        "report_id": report.id,
        "report_version": report.version_number,
        "entry_id": entry.id,
        "entry_code": entry.job_code,
        "candidate_count": len(sheet["candidates"]),
        "applicant_count": sheet["applicant_count"],
        "blinded": not named,
        "format": "xlsx" if as_excel else "print",
    }
    if application is not None:
        record_audit_event(
            application=application,
            actor=request.user,
            action=AuditLog.Action.EXPORT_GENERATED,
            description=description,
            metadata=metadata,
        )
    else:
        record_system_audit_event(
            actor=request.user,
            action=AuditLog.Action.EXPORT_GENERATED,
            description=description,
            metadata=metadata,
        )
    if as_excel:
        response = HttpResponse(build_car_workbook(sheet, facts), content_type=XLSX_CONTENT_TYPE)
        state = f"v{report.official_version}" if report.is_finalized else f"draft-{report.version_number}"
        filename = f"{slugify(entry.vacancy_number) or 'vacancy'}-comparative-assessment-{state}.xlsx"
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        return response
    return render(
        request,
        "recruitment/car_sheet.html",
        {
            "entry": entry,
            "report": report,
            "sheet": sheet,
            "facts": facts,
            "weights": report.assessment_weights_for_display,
            "filing_copy": filing_copy,
            "back_url": back_url,
            "back_label": back_label,
            "printed_by": request.user,
            "printed_at": timezone.now(),
        },
    )


class ComparativeAssessmentPrintView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    """REV-E: the printable Comparative Assessment Report, in the office's own layout with every
    applicant of the vacancy (client request, December 2026). Names follow the Office Policy:
    candidate codes while names are hidden, since every role opens this copy."""

    def get(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        if not user_can_view_application(request.user, application):
            raise PermissionDenied
        report = get_comparative_assessment_report(application)
        if report is None:
            report = get_latest_finalized_comparative_assessment_report(application)
        if report is None:
            messages.error(request, "No comparative assessment report exists for this application yet.")
            return redirect("application-detail", pk=application.pk)
        return _car_sheet_response(
            request,
            report=report,
            named=not blinding.applicant_names_hidden(),
            application=application,
            back_url=f"{reverse('application-detail', args=[application.pk])}?tab=deliberation",
            back_label="Back to application",
            filing_copy=False,
        )


class ComparativeAssessmentFilingCopyView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    """N1: the office's official filing copy of the finalized CAR, the copy that gets signed
    and filed. Always named, even while the Office Policy hides names elsewhere, because a
    signed record must identify people. Secretariat-only (the role that prepares the CAR), and
    every copy is recorded as an export in the audit log."""

    def get(self, request, pk):
        entry = get_object_or_404(PositionPosting, pk=pk)
        if not user_can_generate_entry_car_filing_copy(request.user, entry):
            raise PermissionDenied
        report = get_entry_finalized_car(entry)
        if report is None:
            messages.error(
                request,
                "The filing copy is generated from the finalized CAR — finalize it first.",
            )
            return redirect("recruitment-entry-list")
        return _car_sheet_response(
            request,
            report=report,
            named=True,
            application=None,
            back_url=reverse("recruitment-entry-list"),
            back_label="Back to vacancies",
            filing_copy=True,
        )


class DeliberationRecordView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        operation = request.POST.get("operation", "save")
        is_autosave = _is_autosave_request(request) and operation != "finalize"
        if (
            application_requires_finalized_applicant_pool(application)
            and not application_has_finalized_applicant_pool(application)
        ):
            if is_autosave:
                return _autosave_response(False)
            messages.error(request, get_applicant_pool_finalization_block_message(application))
            return redirect("application-detail", pk=pk)
        if not user_can_manage_deliberation(request.user, application):
            raise PermissionDenied

        is_finalize = operation == "finalize"
        form = DeliberationRecordForm(
            request.POST,
            application=application,
            draft=not is_finalize,
        )
        if form.is_valid():
            try:
                deliberation_record = save_deliberation_record(
                    application=application,
                    actor=request.user,
                    cleaned_data=form.cleaned_data,
                    finalize=is_finalize,
                    allow_partial=not is_finalize,
                    record_audit=not is_autosave,
                )
            except (ValueError, ValidationError) as exc:
                if is_autosave:
                    return _autosave_response(False)
                messages.error(request, str(exc))
            else:
                if is_autosave:
                    return _autosave_response()
                if deliberation_record.is_finalized:
                    if application.branch == PositionPosting.Branch.PLANTILLA:
                        messages.success(request, "HRMPSB recommendation endorsed and locked.")
                    else:
                        messages.success(request, "Deliberation record finalized and locked.")
                else:
                    messages.success(request, "Deliberation record saved.")
        else:
            if is_autosave:
                return _autosave_response(False)
            messages.error(request, "Complete the required deliberation fields before saving.")
        return redirect("application-detail", pk=pk)


class ComparativeAssessmentReportView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        # Authorize before touching any application-specific state so an
        # unauthorized actor cannot distinguish restricted cases by the
        # response they get (403 vs. a state-dependent redirect).
        if not user_can_manage_comparative_assessment_report(request.user, application):
            raise PermissionDenied
        operation = request.POST.get("operation", "save")
        is_autosave = _is_autosave_request(request) and operation != "finalize"
        if (
            application_requires_finalized_applicant_pool(application)
            and not application_has_finalized_applicant_pool(application)
        ):
            if is_autosave:
                return _autosave_response(False)
            messages.error(request, get_applicant_pool_finalization_block_message(application))
            return redirect("application-detail", pk=pk)

        form = ComparativeAssessmentReportForm(request.POST)
        if form.is_valid():
            try:
                if is_autosave:
                    autosave_comparative_assessment_report_notes(
                        application=application,
                        actor=request.user,
                        cleaned_data=form.cleaned_data,
                    )
                else:
                    # Persist any per-candidate ETE ratings typed on the draft, then
                    # regenerate so the ranking reflects them.
                    apply_car_ete_ratings(application, request.user, request.POST)
                    if operation == "finalize":
                        # The board's recommended applicant is chosen in the finalize modal.
                        form.cleaned_data["recommended_case_id"] = request.POST.get("recommended_case")
                    report = generate_comparative_assessment_report(
                        application=application,
                        actor=request.user,
                        cleaned_data=form.cleaned_data,
                        finalize=operation == "finalize",
                    )
            except (ValueError, ValidationError) as exc:
                if is_autosave:
                    return _autosave_response(False)
                messages.error(request, str(exc))
            else:
                if is_autosave:
                    return _autosave_response()
                if report.is_finalized:
                    messages.success(
                        request,
                        "Comparative Assessment Report finalized. The candidates' applications are now "
                        "with the Appointing Authority for the decision. The CAR filing copy "
                        "is on the Vacancies page.",
                    )
                else:
                    messages.success(
                        request,
                        "Draft CAR ready with the current scores. Check the ranking, then "
                        "finalize it after the board's deliberation.",
                    )
        else:
            if is_autosave:
                return _autosave_response(False)
            messages.error(request, "Provide the CAR notes before generating the report.")
        application.refresh_from_db()
        if not user_can_view_application(request.user, application):
            # Finalizing hands the pool to the Appointing Authority; the vacancy's batch
            # list is the preparer's next place to look, as after the other batch steps.
            return redirect("vacancy-batches")
        return redirect("application-detail", pk=pk)

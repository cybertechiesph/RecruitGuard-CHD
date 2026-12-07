"""The final selection, no appointment, and rescinding a selection or a COS pick.

December 2026: the Appointing Authority records the final selection and "no appointment" on
the vacancy's decision page (the CAR with everyone who applied), so a form that fails goes
back to that page, not to one application's page.
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError
from django.shortcuts import get_object_or_404, redirect
from django.views import View

from ..forms import (
    FinalSelectionForm,
    NoAppointmentForm,
    CosVacancyDeliberationRescindForm,
    FinalSelectionRescindForm,
)
from ..models import RecruitmentApplication, RecruitmentUser
from ..permissions import WorkflowProcessorRequiredMixin
from ..services import (
    get_cos_pick_for_case,
    rescind_cos_vacancy_deliberation,
    rescind_final_selection,
    user_can_rescind_cos_vacancy_deliberation,
    user_can_rescind_final_selection,
    get_final_selection_for_application,
    get_latest_finalized_comparative_assessment_report,
    record_final_selection,
    record_no_appointment,
    results_sender_role,
    user_can_record_final_selection,
    user_can_record_no_appointment,
    user_can_view_application,
)
from .common import _format_form_errors, logger
from .case import render_vacancy_decision


def _results_sender_label(application):
    """Client fix (December 2026): who sends the vacancy's results once the memo is posted."""
    return RecruitmentUser.Role(results_sender_role(application.position)).label


def _decision_page_with(request, pk, **forms):
    """The vacancy's decision page with the form that failed on it. When the vacancy no
    longer waits for this decision (it was recorded or sent back in the meantime), the page
    that follows instead; the error message travels with the redirect."""
    application = get_object_or_404(RecruitmentApplication, pk=pk)
    if user_can_record_final_selection(request.user, application):
        return render_vacancy_decision(request, application, **forms)
    return redirect("vacancy-batch-decision", pk=application.position_id)


def _page_after_decision(request, application_pk):
    """Where the Appointing Authority lands after an action that moved applications: the
    application's page when it can still be opened, otherwise the list of vacancies."""
    application = RecruitmentApplication.objects.filter(pk=application_pk).first()
    if application is not None and user_can_view_application(request.user, application):
        return redirect("application-detail", pk=application.pk)
    return redirect("vacancy-batches")


# The saved record keeps the written reason in a column with an older name.
_SELECTION_FORM_FIELD_FOR = {
    "deep_selection_justification": "selection_reason",
    "selected_application": "selected_case",
    "selected_item": "selected_case",
}


def _place_selection_errors(form, exc):
    """Put a refusal from the service on the field it is about: the written reason on
    "Reason for this selection", anything that names no field of the form on the pick."""

    def place(field_name, error):
        target = _SELECTION_FORM_FIELD_FOR.get(field_name, field_name)
        if target not in form.fields:
            target = "selected_case" if "selected_case" in form.fields else None
        form.add_error(target, error)

    error_dict = getattr(exc, "error_dict", None) if isinstance(exc, ValidationError) else None
    if error_dict:
        for field_name, errors in error_dict.items():
            for error in errors:
                place(field_name, error)
        return
    for message in getattr(exc, "messages", None) or [str(exc)]:
        place("", message)


def _refusal_text(exc):
    return " ".join(str(message) for message in getattr(exc, "messages", None) or [str(exc)])


class FinalSelectionRescindView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    """SL-14: void a recorded final selection so the vacancy can be decided again."""

    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        selection = get_final_selection_for_application(application)
        if not user_can_rescind_final_selection(request.user, selection):
            raise PermissionDenied
        form = FinalSelectionRescindForm(request.POST)
        if not form.is_valid():
            # Say what is actually wrong: a reason that is there with a reference that is too
            # long used to be answered with "Record why".
            fallback = "Record why this selection is being taken back."
            messages.error(
                request, fallback if "reason" in form.errors else _format_form_errors(form, fallback)
            )
            return redirect("application-detail", pk=pk)
        # An appointee who was not ranked on the CAR goes back to where that application
        # stood before the selection, not to the Appointing Authority step.
        appointee_was_unranked = selection.selected_item_id is None
        try:
            _selection, restored = rescind_final_selection(
                selection,
                request.user,
                form.cleaned_data["reason"],
                reference=form.cleaned_data.get("reference", ""),
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        else:
            if appointee_was_unranked:
                messages.success(
                    request,
                    "Selection taken back. The original decision stays on file. The former "
                    "appointee was not ranked on the CAR, so that application is back where "
                    f"it stood before the selection, and {max(len(restored) - 1, 0)} "
                    "application(s) are back at the Appointing Authority step so a "
                    "replacement decision can be recorded.",
                )
            else:
                messages.success(
                    request,
                    f"Selection taken back. The original decision stays on file, and "
                    f"{len(restored)} application(s) are back at the Appointing Authority step so a "
                    "replacement decision can be recorded.",
                )
        # The application may have left this user's view (an unranked appointee goes back
        # to another office), so check before sending them to it.
        return _page_after_decision(request, pk)


class CosVacancyDeliberationRescindView(
    LoginRequiredMixin, WorkflowProcessorRequiredMixin, View
):
    """SL-14 (COS): void a recorded COS deliberation pick so the round can be decided again."""

    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        pick = get_cos_pick_for_case(getattr(application, "case", None))
        if not user_can_rescind_cos_vacancy_deliberation(request.user, pick):
            raise PermissionDenied
        form = CosVacancyDeliberationRescindForm(request.POST)
        if not form.is_valid():
            fallback = "Record why this COS deliberation pick is being taken back."
            messages.error(
                request, fallback if "reason" in form.errors else _format_form_errors(form, fallback)
            )
            return redirect("application-detail", pk=pk)
        try:
            _pick, restored = rescind_cos_vacancy_deliberation(
                pick,
                request.user,
                form.cleaned_data["reason"],
                reference=form.cleaned_data.get("reference", ""),
            )
        except (ValueError, ValidationError) as exc:
            messages.error(request, "; ".join(getattr(exc, "messages", [str(exc)])))
        except IntegrityError:
            logger.exception(
                "The COS pick could not be taken back because another selection round is open."
            )
            messages.error(
                request,
                "This pick cannot be taken back right now because another selection round is open.",
            )
        else:
            messages.success(
                request,
                f"COS deliberation pick taken back. The original pick stays on file, and "
                f"{len(restored)} application(s) are back at the HRM Chief's deliberation step so "
                "a replacement pick can be recorded.",
            )
        # The case may have left this user's view on the way in or out, so check retained
        # access before sending them back to it (the WorkflowActionView pattern).
        if user_can_view_application(request.user, application):
            return redirect("application-detail", pk=pk)
        return redirect("workflow-queue")


class FinalSelectionView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    def _render_with_bound_form(self, request, application, form, message):
        if not form.errors:
            form.add_error("selected_case" if "selected_case" in form.fields else None, message)
        messages.error(request, message)
        return _decision_page_with(request, application.pk, final_selection_form=form)

    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        if not user_can_record_final_selection(request.user, application):
            raise PermissionDenied

        report = get_latest_finalized_comparative_assessment_report(application)
        form = FinalSelectionForm(request.POST, report=report)
        if form.is_valid():
            try:
                selection = record_final_selection(
                    application=application,
                    actor=request.user,
                    cleaned_data=form.cleaned_data,
                )
            except (ValueError, ValidationError) as exc:
                _place_selection_errors(form, exc)
                return self._render_with_bound_form(
                    request,
                    application,
                    form,
                    _refusal_text(exc),
                )
            else:
                messages.success(
                    request,
                    "Final selection recorded from the CAR. The applicants are not told yet: "
                    f"the {_results_sender_label(application)} sends the results after the "
                    "memo is posted.",
                )
                # An appointee who was not ranked on the CAR may be with an office whose
                # work the Appointing Authority does not open.
                return _page_after_decision(request, selection.selected_application_id)
        else:
            return self._render_with_bound_form(
                request,
                application,
                form,
                _format_form_errors(
                    form,
                    "Choose the appointee and write the decision notes.",
                ),
            )


class NoAppointmentView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    def post(self, request, pk):
        application = get_object_or_404(RecruitmentApplication, pk=pk)
        if not user_can_record_no_appointment(request.user, application):
            raise PermissionDenied

        form = NoAppointmentForm(request.POST)
        if not form.is_valid():
            messages.error(request, "Record why no appointment will be made.")
            return _decision_page_with(request, pk, no_appointment_form=form)
        try:
            report = record_no_appointment(
                application=application,
                actor=request.user,
                reason=form.cleaned_data["reason"],
            )
        except (ValueError, ValidationError) as exc:
            form.add_error("reason", _refusal_text(exc))
            messages.error(request, _refusal_text(exc))
            return _decision_page_with(request, pk, no_appointment_form=form)
        messages.success(
            request,
            "No appointment recorded. The remaining candidates were closed as not selected. "
            f"They are told when the {_results_sender_label(application)} sends the "
            "results, after the memo is posted.",
        )
        first_item = report.items.order_by("rank_order", "id").first()
        return _page_after_decision(
            request, first_item.application.pk if first_item else application.pk
        )

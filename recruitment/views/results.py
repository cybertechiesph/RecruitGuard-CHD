"""Send a vacancy's results (client fix, December 2026).

The final results wait until the memo is posted ("They have to post the memo first before
announcing anything"). This page lists every result being held for the vacancy and sends them
all at once. Only the office that owns the vacancy's level may open it (Level 1 the Secretariat,
Level 2 the HRM Chief); anyone else gets a 404, so the page never confirms another office's
vacancy.
"""

from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.views import View

from ..forms import ResultReleaseForm
from ..models import PositionPosting, RecruitmentApplication, RecruitmentUser, ResultRelease
from ..permissions import WorkflowProcessorRequiredMixin
from ..services import (
    held_results_for_entry,
    results_sender_role,
    send_vacancy_results,
    user_can_send_results,
)


class VacancyResultsView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    template_name = "recruitment/vacancy_results.html"

    def _entry(self, request, pk):
        entry = get_object_or_404(PositionPosting, pk=pk)
        if not user_can_send_results(request.user, entry):
            raise Http404("No results page is available for this vacancy.")
        return entry

    def _render(self, request, entry, form, status=200):
        held = held_results_for_entry(entry)
        context = {
            "entry": entry,
            "form": form,
            "held": held,
            "selected_count": sum(
                1 for application in held if application.status == RecruitmentApplication.Status.APPROVED
            ),
            "releases": ResultRelease.objects.filter(recruitment_entry=entry)
            .select_related("sent_by")
            .prefetch_related("applications")
            .order_by("-created_at"),
            "sender_label": RecruitmentUser.Role(results_sender_role(entry)).label,
        }
        context["not_selected_count"] = len(held) - context["selected_count"]
        return render(request, self.template_name, context, status=status)

    def get(self, request, pk):
        entry = self._entry(request, pk)
        return self._render(request, entry, ResultReleaseForm())

    def post(self, request, pk):
        entry = self._entry(request, pk)
        form = ResultReleaseForm(request.POST)
        if not form.is_valid():
            return self._render(request, entry, form)
        try:
            release = send_vacancy_results(
                entry,
                request.user,
                memo_posted_on=form.cleaned_data["memo_posted_on"],
                memo_reference=form.cleaned_data["memo_reference"],
            )
        except ValueError as exc:
            form.add_error(None, str(exc))
            return self._render(request, entry, form)
        told = release.selected_count + release.not_selected_count
        messages.success(
            request,
            f"Results sent. {told} applicant{'' if told == 1 else 's'} will get an email "
            f"({release.selected_count} selected, {release.not_selected_count} not selected), "
            "and their status pages now show the result.",
        )
        return redirect("vacancy-results", pk=entry.pk)

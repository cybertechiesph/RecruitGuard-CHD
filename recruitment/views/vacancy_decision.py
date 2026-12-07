"""The Appointing Authority's decision page for a Plantilla vacancy (December 2026).

The Director opens a vacancy from "Vacancy Batches" and lands on its Comparative Assessment
Report, laid out as the office's own sheet with everyone who applied, and records the final
selection there. The page is put together in `case` (render_vacancy_decision) from the same
builders as an application's page; the forms post to the existing actions.
"""

from django.contrib.auth.mixins import LoginRequiredMixin
from django.shortcuts import redirect
from django.views import View

from ..permissions import WorkflowProcessorRequiredMixin
from .case import render_vacancy_decision, vacancy_decision_anchor


class VacancyDecisionView(LoginRequiredMixin, WorkflowProcessorRequiredMixin, View):
    """Only the Appointing Authority, and only while the vacancy waits for the decision.
    Anyone else, and any other moment, goes to the vacancy's batch page, which answers the
    way it always has (the batch, a note that everything is closed, or "not found")."""

    def get(self, request, pk):
        anchor = vacancy_decision_anchor(request.user, pk)
        if anchor is None:
            return redirect("vacancy-batch-detail", pk=pk)
        return render_vacancy_decision(request, anchor)

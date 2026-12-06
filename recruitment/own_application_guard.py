"""A staff member takes no part in a vacancy they applied for themselves.

The rule is in recruitment/services/access.py (own_application_vacancy_ids). This guard is the
one place that applies it to every internal page that opens an application or a vacancy, so a
page added later is covered without anyone remembering to ask. The person is told why, and
the attempt is written to the audit log.
"""

import re

from django.shortcuts import render

from .models import AuditLog, PositionPosting, RecruitmentApplication
from .permissions import internal_mfa_is_verified, is_internal_user

# /internal/applications/12/..., /internal/workflow/12/... carry an application's id;
# /internal/vacancies/3/..., /internal/entries/3/... carry a vacancy's id.
_APPLICATION_PAGE = re.compile(r"^/internal/(?:applications|workflow)/(\d+)/")
_VACANCY_PAGE = re.compile(r"^/internal/(?:vacancies|entries)/(\d+)/")


class OwnApplicationGuardMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        return self.get_response(request)

    def process_view(self, request, view_func, view_args, view_kwargs):
        user = getattr(request, "user", None)
        # Only a signed-in staff member who has passed the emailed sign-in code is answered
        # here; everyone else gets the page's usual sign-in or "no access" answer.
        if not is_internal_user(user) or not internal_mfa_is_verified(request):
            return None
        posting_id = self._vacancy_of(request.path_info)
        if posting_id is None:
            return None
        from .services import audit, own_application_message, user_applied_to_vacancy

        if not user_applied_to_vacancy(user, posting_id):
            return None
        posting = PositionPosting.objects.filter(pk=posting_id).first()
        if posting is None:
            return None
        audit.record_system_audit_event(
            actor=user,
            action=AuditLog.Action.OWN_APPLICATION_ACCESS_REFUSED,
            description=(
                f"Refused {user.username} a page of vacancy '{posting.job_code}': an application "
                "for it was sent in with this account's own email address."
            ),
            metadata={
                "entry_id": posting.id,
                "entry_code": posting.job_code,
                "path": request.path_info,
                "method": request.method,
            },
        )
        return render(
            request,
            "own_application.html",
            {"own_application_message": own_application_message(posting)},
            status=403,
        )

    @staticmethod
    def _vacancy_of(path):
        match = _VACANCY_PAGE.match(path)
        if match:
            return int(match.group(1))
        match = _APPLICATION_PAGE.match(path)
        if match:
            return (
                RecruitmentApplication.objects.filter(pk=int(match.group(1)))
                .values_list("position_id", flat=True)
                .first()
            )
        return None

from django.contrib.auth.mixins import UserPassesTestMixin
from django.contrib.auth.views import redirect_to_login
from django.conf import settings
from django.core.exceptions import PermissionDenied

from . import action_permissions
from .models import RecruitmentUser


INTERNAL_MFA_VERIFIED_SESSION_KEY = "internal_mfa_verified"
INTERNAL_MFA_USER_SESSION_KEY = "internal_mfa_user_id"

WORKFLOW_PROCESSOR_ROLES = {
    RecruitmentUser.Role.SECRETARIAT,
    RecruitmentUser.Role.HRM_CHIEF,
    RecruitmentUser.Role.HRMPSB_MEMBER,
    RecruitmentUser.Role.APPOINTING_AUTHORITY,
}
ENTRY_MANAGER_ROLES = {
    RecruitmentUser.Role.SECRETARIAT,
    RecruitmentUser.Role.HRM_CHIEF,
}


def is_internal_user(user):
    return bool(
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "is_internal_user", False)
    )


def has_role(user, *roles):
    return is_internal_user(user) and user.role in set(roles)


def internal_mfa_is_verified(request):
    user = getattr(request, "user", None)
    if not getattr(settings, "INTERNAL_MFA_ENABLED", True):
        return is_internal_user(user)
    return bool(
        is_internal_user(user)
        and request.session.get(INTERNAL_MFA_VERIFIED_SESSION_KEY) is True
        and request.session.get(INTERNAL_MFA_USER_SESSION_KEY) == user.id
    )


class AuthzMixin(UserPassesTestMixin):
    raise_exception = True

    def handle_no_permission(self):
        if not self.request.user.is_authenticated:
            return redirect_to_login(
                self.request.get_full_path(),
                self.get_login_url(),
                self.get_redirect_field_name(),
            )
        if is_internal_user(self.request.user) and not internal_mfa_is_verified(self.request):
            return redirect_to_login(
                self.request.get_full_path(),
                self.get_login_url(),
                self.get_redirect_field_name(),
            )
        raise PermissionDenied


class InternalUserRequiredMixin(AuthzMixin):
    def test_func(self):
        return is_internal_user(self.request.user) and internal_mfa_is_verified(self.request)


class SystemAdministratorRequiredMixin(AuthzMixin):
    def test_func(self):
        return has_role(self.request.user, RecruitmentUser.Role.SYSTEM_ADMIN) and internal_mfa_is_verified(self.request)


class ActionPermissionRequiredMixin(AuthzMixin):
    """The page needs one permission from action_permissions.ACTIONS: the account has it
    through its role, or the System Administrator gave it (client fix, December 2026)."""

    required_action = ""

    def test_func(self):
        return (
            is_internal_user(self.request.user)
            and internal_mfa_is_verified(self.request)
            and action_permissions.allows(self.request.user, self.required_action)
        )


class PositionReferenceManagerRequiredMixin(ActionPermissionRequiredMixin):
    """The HR office (Secretariat, HRM Chief) maintains the official position list; the System
    Administrator keeps access to help them (client request, December 2026). Any of them may
    have it taken away."""

    required_action = "manage_position_references"


class AuditLogReaderRequiredMixin(ActionPermissionRequiredMixin):
    """The System Administrator reads the audit log; the System Administrator may also give
    it to an HRM Chief account (client fix, December 2026)."""

    required_action = "view_audit_log"


class WorkflowProcessorRequiredMixin(AuthzMixin):
    def test_func(self):
        return has_role(self.request.user, *WORKFLOW_PROCESSOR_ROLES) and internal_mfa_is_verified(self.request)


class EntryManagerRequiredMixin(AuthzMixin):
    """The vacancy pages are the HR office's. A page that changes vacancies also names the
    permission it needs (``required_action``), which the System Administrator may take away
    from one account; the list itself stays readable to the office."""

    required_action = ""

    def test_func(self):
        return (
            has_role(self.request.user, *ENTRY_MANAGER_ROLES)
            and internal_mfa_is_verified(self.request)
            and (
                not self.required_action
                or action_permissions.allows(self.request.user, self.required_action)
            )
        )

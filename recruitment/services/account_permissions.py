"""Give or take away one account's permissions (client fix, December 2026).

The actions, their role defaults and the fixed rules are in recruitment/action_permissions.py.
This module holds who may change them (a System Administrator, for someone else's account),
what the account pages show, and the change itself: it needs a reason, and each change is
written to the audit log.
"""

from django.db import transaction
from django.db.models import F

from .. import action_permissions
from ..models import AccountPermission, AuditLog, RecruitmentUser
from . import audit


CHANGE_GIVEN = AccountPermission.Effect.GIVEN
CHANGE_TAKEN_AWAY = AccountPermission.Effect.TAKEN_AWAY
CHANGE_BACK_TO_USUAL = "back_to_usual"

OWN_PERMISSIONS_MESSAGE = (
    "You can't change your own permissions. Another System Administrator must do it."
)
REASON_REQUIRED_MESSAGE = "Write why you are changing these permissions."


def _role_label(role):
    return RecruitmentUser.Role(role).label if role in RecruitmentUser.Role.values else role


def user_can_manage_account_permissions(user, account):
    """A System Administrator changes the permissions of other staff accounts, never their own
    (a second administrator has to, so nobody can raise their own access)."""
    return bool(
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "role", "") == RecruitmentUser.Role.SYSTEM_ADMIN
        and account is not None
        and account.pk != user.pk
        and account.role in RecruitmentUser.internal_roles()
    )


def _recorded_changes(account):
    """{action key: AccountPermission} of the changes that count for the account's role now."""
    return {
        change.action: change
        for change in AccountPermission.objects.select_related("set_by").filter(
            account=account, role=account.role
        )
        if change.action in action_permissions.ACTIONS_BY_KEY
        and action_permissions.can_be_changed_for(account.role, change.action)
    }


def account_permission_rows(account):
    """The permissions page, grouped: every action that can be changed for this account's
    role, whether the role has it, whether this account has it, the change recorded (who,
    when, why), and how many other active accounts of the same role can do it, so the
    administrator sees when taking it away would leave nobody to do the work."""
    action_permissions.forget_cached_permissions(account)
    changes = _recorded_changes(account)
    colleagues = list(
        RecruitmentUser.objects.filter(role=account.role, is_active=True).exclude(pk=account.pk)
    )
    groups = []
    for group in action_permissions.GROUPS:
        rows = [
            {
                "action": action,
                "usual": account.role in action.default_roles,
                "allowed": action_permissions.allows(account, action.key),
                "change": changes.get(action.key),
                "others_allowed": sum(
                    1
                    for colleague in colleagues
                    if action_permissions.allows(colleague, action.key)
                ),
            }
            for action in action_permissions.actions_for_role(account.role)
            if action.group == group.key
        ]
        if rows:
            groups.append({"group": group, "rows": rows})
    return groups


def active_colleague_count(account):
    """How many other active accounts have this account's role. When there are none, the
    permissions page says once that anything taken away waits until someone else can do it,
    instead of on every row."""
    return (
        RecruitmentUser.objects.filter(role=account.role, is_active=True)
        .exclude(pk=account.pk)
        .count()
    )


def account_permission_changes(account):
    """The changes that count for this account now, in list order (the account page's
    summary)."""
    changes = _recorded_changes(account)
    return [
        {"action": action, "change": changes[action.key]}
        for action in action_permissions.ACTIONS
        if action.key in changes
    ]


def accounts_with_permission_changes(account_ids):
    """The ids, among these accounts, of those with a change that counts for their role now."""
    return set(
        AccountPermission.objects.filter(account_id__in=list(account_ids), role=F("account__role"))
        .values_list("account_id", flat=True)
        .distinct()
    )


def _change_description(account, action, change):
    name = account.username
    if change == CHANGE_GIVEN:
        return f"Gave '{name}' the permission “{action.label}”."
    if change == CHANGE_TAKEN_AWAY:
        return f"Took the permission “{action.label}” away from '{name}'."
    return (
        f"Put the permission “{action.label}” back to the usual for '{name}' "
        f"({_role_label(account.role)})."
    )


@transaction.atomic
def save_account_permissions(account, actor, wanted, reason):
    """Apply a System Administrator's choices for one account. ``wanted`` maps action keys to
    whether the account should be able to do it; only the ones that differ from now change.
    Returns the changes made as (action, change) pairs, change being "given", "taken_away" or
    "back_to_usual". Each one is written to the audit log with the reason."""
    if not user_can_manage_account_permissions(actor, account):
        if account is not None and actor is not None and account.pk == getattr(actor, "pk", None):
            raise ValueError(OWN_PERMISSIONS_MESSAGE)
        raise ValueError("Only a System Administrator can change permissions.")
    # Two administrators saving the same account at once take turns.
    locked = RecruitmentUser.objects.select_for_update().get(pk=account.pk)
    existing = {
        change.action: change
        for change in AccountPermission.objects.select_for_update().filter(account=locked)
    }
    action_permissions.forget_cached_permissions(locked)
    planned = []
    for key, want in wanted.items():
        action = action_permissions.ACTIONS_BY_KEY.get(key)
        if action is None or not action_permissions.can_be_changed_for(locked.role, key):
            label = action.label if action else key
            raise ValueError(
                f"“{label}” can't be changed for this account's role "
                f"({_role_label(locked.role)})."
            )
        if bool(want) != action_permissions.allows(locked, key):
            planned.append((action, bool(want)))
    if not planned:
        return []
    reason = (reason or "").strip()
    if not reason:
        raise ValueError(REASON_REQUIRED_MESSAGE)

    made = []
    for action, want in planned:
        change_row = existing.get(action.key)
        if want == (locked.role in action.default_roles):
            if change_row is not None:
                change_row.delete()
            change = CHANGE_BACK_TO_USUAL
        else:
            change = CHANGE_GIVEN if want else CHANGE_TAKEN_AWAY
            if change_row is None:
                change_row = AccountPermission(account=locked, action=action.key)
            change_row.effect = change
            change_row.role = locked.role
            change_row.reason = reason
            change_row.set_by = actor
            change_row.save()
        audit.record_system_audit_event(
            actor=actor,
            action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED,
            description=_change_description(locked, action, change),
            metadata={
                "target_user_id": locked.id,
                "target_username": locked.username,
                "role": locked.role,
                "permission": action.key,
                "permission_label": action.label,
                "change": str(change),
                "now_allowed": want,
                "reason": reason,
            },
        )
        made.append((action, str(change)))
    action_permissions.forget_cached_permissions(locked)
    action_permissions.forget_cached_permissions(account)
    return made


@transaction.atomic
def clear_permission_changes_for_new_role(account, actor, previous_role):
    """A role change puts the account on the new role's usual permissions: changes made for the
    old role no longer fit it. Returns how many were cleared (recorded in the audit log)."""
    cleared = list(
        AccountPermission.objects.filter(account=account).values_list("action", flat=True)
    )
    if not cleared:
        return 0
    AccountPermission.objects.filter(account=account).delete()
    action_permissions.forget_cached_permissions(account)
    count = len(cleared)
    audit.record_system_audit_event(
        actor=actor,
        action=AuditLog.Action.ACCOUNT_PERMISSION_CHANGED,
        description=(
            f"Cleared {count} permission change{'' if count == 1 else 's'} for "
            f"'{account.username}' because their role changed from "
            f"{_role_label(previous_role)} to {_role_label(account.role)}. They now have the "
            f"usual {_role_label(account.role)} permissions."
        ),
        metadata={
            "target_user_id": account.id,
            "target_username": account.username,
            "role": account.role,
            "previous_role": previous_role,
            "change": "cleared_for_role_change",
            "permissions": sorted(cleared),
        },
    )
    return count

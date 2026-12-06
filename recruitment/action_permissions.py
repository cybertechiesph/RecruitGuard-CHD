"""Permissions per account, on top of the roles (client fix, December 2026).

The IT department asked for "permission roles besides the user roles": a way to let one
account do a certain action, or stop it, without changing its role. So:

- ACTIONS lists every action that can be changed for one account, with the roles that have it
  by default. The defaults are exactly what each role could do before this change, so an
  account nobody has touched works as it always did.
- The System Administrator can take an action away from one account, or give one to an
  account whose role may be given it (``givable_roles``). Each change is an AccountPermission
  row with a reason, and is written to the audit log (services/account_permissions.py).
- FIXED_RULES never change: the level routing, the panel's rating, the final choice, and
  account and permission management. The workflow enforces them itself; they are not in
  ACTIONS, so no permission can lift them.

Two questions are asked of this module:

- ``allows(user, key)``: may this account do it? Its role's default, unless the account has
  a change recorded for the role it holds now. Pages and office-wide actions use this.
- ``taken_away(user, key)``: was it taken away from this account? Case work keeps its own
  routing checks (which case is with which office, at which step) and only adds this one, so
  taking an action away narrows what the routing allows and can never open a case to anyone.

A change is recorded for the role the account had at the time; if the role changes, it stops
counting (and the account page clears it).
"""

from collections import namedtuple

from .models import AccountPermission, RecruitmentUser


Role = RecruitmentUser.Role

# fixed_roles: roles that always have the action and can't lose it (the System Administrator
# always reads the audit log, so no administrator can hide the trail from another).
Action = namedtuple(
    "Action",
    "key group label description default_roles givable_roles fixed_roles",
    defaults=(frozenset(),),
)
Group = namedtuple("Group", "key label note")
FixedRule = namedtuple("FixedRule", "title text")

GROUPS = (
    Group("setup", "Vacancies and office settings", ""),
    Group(
        "cases",
        "Application work",
        "Application work follows the level rule: Level 1 applications go to the Secretariat and Level 2 "
        "applications to the HRM Chief. These can be taken away from an account, but not given to "
        "another role.",
    ),
    Group("records", "Records", ""),
)

_OFFICE = frozenset({Role.SECRETARIAT, Role.HRM_CHIEF})

ACTIONS = (
    Action(
        "manage_vacancies",
        "setup",
        "Create and edit vacancies",
        "Create, edit, publish, pause and close vacancies, and set a vacancy's scoring weights.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "cancel_vacancies",
        "setup",
        "Cancel a vacancy",
        "Cancel a published vacancy. This closes every open application in it and emails "
        "the applicants.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "manage_position_references",
        "setup",
        "Edit the position list",
        "Add and update the official position references that vacancies are built from.",
        _OFFICE | {Role.SYSTEM_ADMIN},
        frozenset(),
    ),
    Action(
        "change_office_policy",
        "setup",
        "Change the Office Policy",
        "Change the office-wide rules on the Office Policy page.",
        frozenset({Role.HRM_CHIEF}),
        frozenset({Role.SECRETARIAT}),
    ),
    Action(
        "screen_applications",
        "cases",
        "Screen applications",
        "Check documents, decide who qualifies, return documents for correction, give more "
        "time to correct them, and remove an applicant who missed the deadline.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "run_exams",
        "cases",
        "Run the exam",
        "Schedule the exam and record scores, absences and waivers.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "run_interviews",
        "cases",
        "Run the interview",
        "Schedule interviews, type in the panel's paper rating sheets, record absences, and "
        "rate COS interviews.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "prepare_car",
        "cases",
        "Prepare the CAR",
        "Build, finalize and print the Comparative Assessment Report.",
        frozenset({Role.SECRETARIAT}),
        frozenset(),
    ),
    Action(
        "lend_batches",
        "cases",
        "Lend a batch to the other office",
        "Send a vacancy's batch to the HRM Chief or the Secretariat, and take it back.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "reopen_steps",
        "cases",
        "Reopen a finished step",
        "Unlock a finished step of an application so it can be corrected.",
        frozenset({Role.HRM_CHIEF}),
        frozenset(),
    ),
    Action(
        "record_withdrawals",
        "cases",
        "Record a withdrawal",
        "Record that an applicant has withdrawn their application.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "correct_applicant_contact",
        "cases",
        "Correct an applicant's contact details",
        "Fix an applicant's email address or phone number.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "email_applicants",
        "cases",
        "Email applicants",
        "Send an applicant a reminder, and send a failed email again.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "send_results",
        "cases",
        "Send the results",
        "After the memo is posted, send a vacancy's final results to its applicants.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "track_completion",
        "cases",
        "Track completion and close applications",
        "Record the chosen applicant's requirements, send the checklist email, and close "
        "the application.",
        _OFFICE,
        frozenset(),
    ),
    Action(
        "export_case_records",
        "records",
        "Download an application's records",
        "Download an application's full record package: documents, history and file fingerprints.",
        _OFFICE | {Role.APPOINTING_AUTHORITY},
        frozenset(),
    ),
    Action(
        "view_audit_log",
        "records",
        "See the audit log",
        "Search, print and download the audit log of everything done in the system.",
        frozenset({Role.SYSTEM_ADMIN}),
        frozenset({Role.HRM_CHIEF}),
        frozenset({Role.SYSTEM_ADMIN}),
    ),
)

ACTIONS_BY_KEY = {action.key: action for action in ACTIONS}

FIXED_RULES = (
    FixedRule(
        "Level routing",
        "Level 1 applications go to the Secretariat and Level 2 applications to the HRM Chief. The "
        "Secretariat never handles a Level 2 application unless the HRM Chief gives a special "
        "authorization, which is recorded.",
    ),
    FixedRule(
        "Panel rating",
        "Only the HRMPSB members on a vacancy's panel rate its applicants. The office can "
        "only type in their paper rating sheets.",
    ),
    FixedRule(
        "Final choice",
        "Only the Appointing Authority chooses for Plantilla vacancies, and only they can "
        "return the CAR or take the choice back. The HRM Chief chooses for COS vacancies.",
    ),
    FixedRule(
        "Accounts and permissions",
        "Only the System Administrator manages accounts, permissions, maintenance and the "
        "audit log archives, and every System Administrator always sees the audit log. "
        "Nobody can change their own permissions.",
    ),
)

TAKEN_AWAY_MESSAGE = (
    "Your account isn't allowed to do this. Ask the System Administrator if you need it."
)

_CACHE_ATTRIBUTE = "_account_permission_changes"


def get_action(key):
    """The action with this key. An unknown key is a programming mistake, so it fails loudly."""
    return ACTIONS_BY_KEY[key]


def role_has_by_default(role, key):
    return role in get_action(key).default_roles


def can_be_changed_for(role, key):
    """Whether this action can be changed for an account with this role: taken away (the
    role has it, and not as a fixed rule) or given (the role may be given it)."""
    action = get_action(key)
    if role in action.fixed_roles:
        return False
    return role in action.default_roles or role in action.givable_roles


def actions_for_role(role):
    """The actions that can be changed for an account with this role, in list order."""
    return [action for action in ACTIONS if can_be_changed_for(role, action.key)]


def _changes_for(user):
    """{action key: effect} of the changes recorded for this account's current role. Read once
    per user object (a request has one), so many checks on a page cost one query."""
    role = getattr(user, "role", "")
    cached = getattr(user, _CACHE_ATTRIBUTE, None)
    if cached is not None and cached[0] == role:
        return cached[1]
    pk = getattr(user, "pk", None)
    changes = {}
    if pk is not None and role:
        changes = dict(
            AccountPermission.objects.filter(account_id=pk, role=role).values_list(
                "action", "effect"
            )
        )
    try:
        setattr(user, _CACHE_ATTRIBUTE, (role, changes))
    except AttributeError:
        pass
    return changes


def forget_cached_permissions(user):
    """Drop what was read for this user object, after its permissions were changed."""
    try:
        delattr(user, _CACHE_ATTRIBUTE)
    except AttributeError:
        pass


def change_recorded(user, key):
    """The effect recorded for this account and action ('' when it follows its role)."""
    get_action(key)
    return _changes_for(user).get(key, "")


def allows(user, key):
    """Whether this account may do the action: its role's default, unless the System
    Administrator gave it or took it away for the role it holds now."""
    action = get_action(key)
    role = getattr(user, "role", "")
    if role in action.fixed_roles:
        return True
    effect = _changes_for(user).get(key)
    if effect == AccountPermission.Effect.GIVEN and role in action.givable_roles:
        return True
    if effect == AccountPermission.Effect.TAKEN_AWAY and role in action.default_roles:
        return False
    return role in action.default_roles


def taken_away(user, key):
    """Whether the System Administrator took this action away from this account. Case work
    asks this on top of its routing checks, which keep deciding everything else."""
    action = get_action(key)
    role = getattr(user, "role", "")
    return bool(
        role in action.default_roles
        and role not in action.fixed_roles
        and _changes_for(user).get(key) == AccountPermission.Effect.TAKEN_AWAY
    )


def refuse_if_taken_away(user, key):
    """Stop a save with the plain reason when the action was taken away from this account,
    rather than the routing's "not assigned to you", which would be wrong here."""
    if taken_away(user, key):
        raise ValueError(TAKEN_AWAY_MESSAGE)

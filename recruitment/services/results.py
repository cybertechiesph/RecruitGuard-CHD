"""Results wait for the memo (client fix, December 2026).

HRMU asked that a chosen applicant not be told at once "because they will make the memo first",
and the office decided: "They have to post the memo first before announcing anything." So
recording the final decision no longer emails the result. Every applicant whose result that
decision settles is held: the selected applicant and the ones it closes as not selected,
Plantilla and COS, a failure of search too. A held result is not emailed and is not shown on the
applicant's status page, which keeps saying the final decision is in progress.

The office that handles the vacancy's level (Level 1 the Secretariat, Level 2 the HRM Chief, the
same office that tracks the selected applicant's completion) confirms the memo is posted and
sends every held result of the vacancy at once. A result taken back before it was sent is never
emailed at all.

Only the final decision waits. Earlier messages (exam and interview schedules, returned
documents, not qualified at screening, exam absence, a withdrawal, a cancelled vacancy) still go
out at once.
"""

from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from .. import action_permissions
from ..models import (
    AuditLog,
    Notification,
    PositionPosting,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    ResultRelease,
)
from ..notification_services import (
    create_in_app_notifications,
    queue_non_selected_applicant_notification,
    queue_selected_applicant_notification,
    queue_selection_under_review_notification,
)
from . import access, audit, clock, common, workflow_map


FINAL_RESULT_STATUSES = (
    RecruitmentApplication.Status.APPROVED,
    RecruitmentApplication.Status.REJECTED,
)


def results_sender_role(entry):
    """The office that sends a vacancy's results: the one that owns the vacancy's level."""
    return workflow_map.stage_owner(RecruitmentCase.Stage.COMPLETION, entry.level)


def user_can_send_results(user, entry):
    return bool(
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_active", False)
        and getattr(user, "role", "") == results_sender_role(entry)
        # Client fix (December 2026): may be taken away from one account.
        and not action_permissions.taken_away(user, "send_results")
    )


def hold_result(application):
    """The final decision settled this applicant's result: hold it until the results are sent."""
    application.result_held_at = timezone.now()
    application.result_sent_at = None
    application.result_release = None
    application.save(
        update_fields=["result_held_at", "result_sent_at", "result_release", "updated_at"]
    )


def drop_held_result(application):
    """The held result no longer stands (the decision was taken back) and nobody was told.
    Returns True when a result was being held.

    Reads the database, not the instance: a caller may hold a copy loaded before the results
    were sent (a pick's cached chosen application, say), and that copy would still look held.
    """
    dropped = RecruitmentApplication.objects.filter(
        pk=application.pk, result_held_at__isnull=False
    ).update(result_held_at=None, updated_at=timezone.now())
    application.result_held_at = None
    return bool(dropped)


def tell_applicant_result_taken_back(application, actor):
    """After a decision is taken back, only the applicants who were already told their result
    hear that it is no longer final. A result still being held was never announced, so taking
    it back sends nothing."""
    if drop_held_result(application):
        return None
    return queue_selection_under_review_notification(application, actor=actor)


def held_results_for_entry(entry):
    """The vacancy's held results: the selected applicant first, then the rest by name."""
    applications = list(
        RecruitmentApplication.objects.select_related("case", "position").filter(
            position=entry,
            result_held_at__isnull=False,
            status__in=FINAL_RESULT_STATUSES,
        )
    )
    applications.sort(
        key=lambda application: (
            application.status != RecruitmentApplication.Status.APPROVED,
            (application.applicant_last_name or "").lower(),
            (application.applicant_first_name or "").lower(),
            application.reference_number or "",
        )
    )
    return applications


def vacancies_with_held_results(user):
    """The vacancies with results waiting that this user's office sends, oldest first."""
    role = getattr(user, "role", "")
    levels = [
        level
        for level in PositionPosting.Level.values
        if role and workflow_map.stage_owner(RecruitmentCase.Stage.COMPLETION, level) == role
    ]
    if not levels or action_permissions.taken_away(user, "send_results"):
        return []
    groups = {}
    held = (
        RecruitmentApplication.objects.select_related("position")
        .filter(
            result_held_at__isnull=False,
            status__in=FINAL_RESULT_STATUSES,
            position__level__in=levels,
        )
        # A staff member takes no part in a vacancy they applied for: not even the count of
        # its results.
        .exclude(position_id__in=access.own_application_vacancy_ids(user))
        .order_by("result_held_at", "pk")
    )
    for application in held:
        group = groups.setdefault(
            application.position_id,
            {
                "entry": application.position,
                "selected": 0,
                "not_selected": 0,
                "held_since": application.result_held_at,
            },
        )
        if application.status == RecruitmentApplication.Status.APPROVED:
            group["selected"] += 1
        else:
            group["not_selected"] += 1
    for group in groups.values():
        group["total"] = group["selected"] + group["not_selected"]
    return sorted(groups.values(), key=lambda group: group["held_since"])


def results_page_url(entry):
    return reverse("vacancy-results", kwargs={"pk": entry.pk})


def notify_results_ready(entry):
    """Tell the office that sends this vacancy's results that some are waiting. One unread
    notice per person per vacancy is enough; it stays as their reminder until they send."""
    role = results_sender_role(entry)
    if not role:
        return []
    url = results_page_url(entry)
    already_told = set(
        Notification.objects.filter(
            kind=Notification.Kind.RESULTS_READY,
            related_url=url,
            read_at__isnull=True,
        ).values_list("recipient_id", flat=True)
    )
    recipients = [
        user
        for user in RecruitmentUser.objects.filter(is_active=True, role=role).order_by("pk")
        if user.pk not in already_told and not action_permissions.taken_away(user, "send_results")
    ]
    return create_in_app_notifications(
        recipients,
        kind=Notification.Kind.RESULTS_READY,
        title=f"Results for {entry.title} ({entry.vacancy_label}) are ready to send",
        body=(
            "The final decision is recorded. Post the memo first, then send the results to "
            "the applicants from the vacancy's Results page."
        ),
        related_url=url,
    )


@transaction.atomic
@common.locks_workflow_row("vacancy")
def send_vacancy_results(entry, actor, *, memo_posted_on, memo_reference=""):
    """Send every held result of the vacancy at once, after the memo is posted."""
    if not user_can_send_results(actor, entry):
        action_permissions.refuse_if_taken_away(actor, "send_results")
        role = results_sender_role(entry)
        office = RecruitmentUser.Role(role).label if role else "assigned office"
        raise ValueError(f"Only the {office} sends the results for this vacancy.")
    if memo_posted_on is None:
        raise ValueError("Enter the date the memo was posted.")
    if memo_posted_on > timezone.localdate():
        raise ValueError("The memo date can't be later than today. Post the memo first.")
    held = held_results_for_entry(entry)
    if not held:
        raise ValueError("There are no results waiting to be sent for this vacancy.")
    # The memo announces these results, so it cannot be older than the last of them.
    decided_on = max(clock.local_day(application.result_held_at) for application in held)
    if memo_posted_on < decided_on:
        raise ValueError(
            "The memo can't be dated before the decision it announces "
            f"({clock.plain_day(decided_on)}). Check the date the memo was posted."
        )

    now = timezone.now()
    selected = [
        application for application in held if application.status == RecruitmentApplication.Status.APPROVED
    ]
    release = ResultRelease.objects.create(
        recruitment_entry=entry,
        sent_by=actor,
        memo_posted_on=memo_posted_on,
        memo_reference=(memo_reference or "").strip()[:255],
        selected_count=len(selected),
        not_selected_count=len(held) - len(selected),
    )
    for application in held:
        was_selected = application.status == RecruitmentApplication.Status.APPROVED
        application.result_held_at = None
        application.result_sent_at = now
        application.result_release = release
        application.save(
            update_fields=["result_held_at", "result_sent_at", "result_release", "updated_at"]
        )
        if was_selected:
            queue_selected_applicant_notification(application, actor=actor)
        else:
            queue_non_selected_applicant_notification(application, actor=actor)
        audit.record_audit_event(
            application=application,
            actor=actor,
            action=AuditLog.Action.RESULTS_SENT,
            description=(
                "Result sent to the applicant (selected) after the memo was posted."
                if was_selected
                else "Result sent to the applicant (not selected) after the memo was posted."
            ),
            metadata={
                "result_release_id": release.id,
                "outcome": "selected" if was_selected else "not_selected",
                "memo_posted_on": memo_posted_on.isoformat(),
                "memo_reference": release.memo_reference,
            },
        )
    audit.record_system_audit_event(
        actor=actor,
        action=AuditLog.Action.RESULTS_SENT,
        description=(
            f"Sent the results for {entry.vacancy_label} to {len(held)} applicant"
            f"{'' if len(held) == 1 else 's'} ({release.selected_count} selected, "
            f"{release.not_selected_count} not selected) after the memo was posted."
        ),
        metadata={
            "entry_id": entry.id,
            "entry_code": entry.job_code,
            "result_release_id": release.id,
            "memo_posted_on": memo_posted_on.isoformat(),
            "memo_reference": release.memo_reference,
            "application_ids": [application.id for application in held],
            "selected_application_ids": [application.id for application in selected],
        },
    )
    # The "ready to send" reminders are done with.
    Notification.objects.filter(
        kind=Notification.Kind.RESULTS_READY,
        related_url=results_page_url(entry),
        read_at__isnull=True,
    ).update(read_at=now, updated_at=now)
    return release

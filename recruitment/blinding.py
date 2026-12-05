"""Who sees applicant names.

By default everyone sees applicant names (client request, December 2026: "do not censor any
names"). The HRM Chief can switch names off on the Office Policy page
(`OfficePolicy.hide_applicant_names`). With names off, the blind review recommended at the
thesis defense comes back: staff pages identify an applicant by case number (the Ronel
revision) and the HRMPSB panel by candidate code only (REV-B / RD-5), never by name, email
address or case number.

Pages, dialogs and in-app notices all go through these helpers so a new screen cannot quietly
forget the rule.
"""

from .models import OfficePolicy, RecruitmentUser


def applicant_names_hidden():
    """True when the Office Policy switch "Hide applicant names" is on."""
    return bool(
        OfficePolicy.objects.filter(pk=OfficePolicy.SINGLETON_PK)
        .values_list("hide_applicant_names", flat=True)
        .first()
    )


def is_blind_viewer(user):
    """The HRMPSB panel while names are hidden: candidate codes only."""
    return (
        getattr(user, "role", None) == RecruitmentUser.Role.HRMPSB_MEMBER
        and applicant_names_hidden()
    )


def candidate_label(application):
    return f"Candidate {application.candidate_code_label}"


def identity_for(application, user):
    """The name to show for this applicant to this viewer."""
    if is_blind_viewer(user):
        return candidate_label(application)
    return application.applicant_display_name


def name_for(application, user):
    """The applicant's name to show beside the case number, or "" while names are hidden."""
    if applicant_names_hidden():
        return ""
    return application.applicant_display_name


def shared_label(application):
    """How an applicant is named on what every role shares, like the CAR and the panel's
    notices: the candidate code while names are hidden, otherwise the name."""
    if applicant_names_hidden():
        return candidate_label(application)
    return application.applicant_display_name


def case_ref_for(application, user):
    """The case reference to show to this viewer (the candidate code for the blind panel)."""
    if is_blind_viewer(user):
        return candidate_label(application)
    return application.reference_label


def actor_for(entry, user):
    """Who did a case-history entry, as this viewer may see it: the person and their role, or
    the role alone for the blind panel (the actor may be the applicant)."""
    actor = getattr(entry, "actor", None)
    role = getattr(entry, "actor_role", "") or ""
    if is_blind_viewer(user):
        return role
    if actor is None:
        return ""
    return f"{actor} ({role})" if role else str(actor)


def blind_text(text, application):
    """Replace every identifying detail of `application` in free text with its candidate code."""
    if not text or application is None:
        return text
    label = candidate_label(application)
    for value in (
        application.reference_number,
        application.case_number_short and f"Case No. {application.case_number_short}",
        application.applicant_display_name,
        application.applicant_email,
    ):
        if value:
            text = text.replace(value, label)
    return text

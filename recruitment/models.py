import re
import uuid
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import IntegrityError, models, transaction
from django.utils import timezone
from django.utils.translation import gettext_noop
from django.utils.text import slugify

REFERENCE_LEVEL_TO_ROUTING_LEVEL = {
    "FIRST_LEVEL": 1,
    "SECOND_LEVEL": 2,
}

# Vacancy codes describe the thing, not the software: VAC-<branch>-<year>-<seq>.
# Sequence padding is cosmetic — 3 digits normally, growing wider past 999.
ENTRY_CODE_PATTERN = re.compile(
    r"^VAC-(?P<branch>PLT|COS)-(?P<year>\d{4})-(?P<sequence>\d{3,})$"
)
STAGE_SLA_WARNING_THRESHOLD = timedelta(days=5)
STAGE_SLA_OVERDUE_THRESHOLD = timedelta(days=7)
# Completion has its own agreed two-week window (hard-copy requirements), so a case in its
# second week there is on time, not overdue. Keyed by stage value: (warning, overdue).
COMPLETION_SLA_WARNING_THRESHOLD = timedelta(days=10)
COMPLETION_SLA_OVERDUE_THRESHOLD = timedelta(days=14)

# Shown instead of the name once the keeping period ended and the clean-up erased the
# applicant's details (services/retention.py).
ERASED_APPLICANT_LABEL = "Erased applicant"


def build_unique_position_slug(model_class, source_value, *, instance_pk=None):
    base_slug = slugify(source_value or "") or "position-reference"
    slug = base_slug
    suffix = 2
    queryset = model_class.objects.all()
    if instance_pk:
        queryset = queryset.exclude(pk=instance_pk)
    while queryset.filter(position_slug=slug).exists():
        slug = f"{base_slug}-{suffix}"
        suffix += 1
    return slug


class TimestampedModel(models.Model):
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        abstract = True


class RecruitmentUser(AbstractUser):
    class Role(models.TextChoices):
        APPLICANT = "applicant", "Applicant"
        SECRETARIAT = "secretariat", "Secretariat"
        HRM_CHIEF = "hrm_chief", "HRM Chief"
        HRMPSB_MEMBER = "hrmpsb_member", "HRMPSB Member"
        APPOINTING_AUTHORITY = "appointing_authority", "Appointing Authority"
        SYSTEM_ADMIN = "system_admin", "System Administrator"

    role = models.CharField(max_length=40, choices=Role.choices, default=Role.APPLICANT)
    office_name = models.CharField(max_length=255, blank=True)
    employee_id = models.CharField(max_length=50, blank=True)

    @classmethod
    def internal_roles(cls):
        return {
            cls.Role.SECRETARIAT,
            cls.Role.HRM_CHIEF,
            cls.Role.HRMPSB_MEMBER,
            cls.Role.APPOINTING_AUTHORITY,
            cls.Role.SYSTEM_ADMIN,
        }

    def save(self, *args, **kwargs):
        # Internal system administration is handled through the protected app views.
        # Only actual Django superusers should inherit admin-site access.
        self.is_staff = bool(self.is_superuser)
        super().save(*args, **kwargs)

    def get_full_name(self):
        return super().get_full_name().strip() or self.username

    @property
    def is_internal_user(self):
        return self.role in self.internal_roles()

    @property
    def is_workflow_staff(self):
        return self.role in self.internal_roles()

    def __str__(self):
        return self.get_full_name() or self.username


class AccountPermission(TimestampedModel):
    """One account's change to its role's usual permissions for one action (client fix,
    December 2026; the actions are listed in recruitment/action_permissions.py). Given: the
    account may do something its role usually can't. Taken away: it may not do something its
    role usually can. A change counts only while the account keeps the role it was set for."""

    class Effect(models.TextChoices):
        GIVEN = "given", "Given"
        TAKEN_AWAY = "taken_away", "Taken away"

    account = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.CASCADE,
        related_name="permission_changes",
    )
    action = models.CharField(max_length=64)
    effect = models.CharField(max_length=16, choices=Effect.choices)
    role = models.CharField(max_length=40, choices=RecruitmentUser.Role.choices)
    reason = models.TextField()
    set_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="permission_changes_made",
    )

    class Meta:
        ordering = ["account_id", "action"]
        constraints = [
            models.UniqueConstraint(
                fields=["account", "action"],
                name="unique_account_permission_per_action",
            ),
        ]

    def __str__(self):
        return f"{self.account.username}: {self.action} {self.get_effect_display().lower()}"


class InternalMFAChallenge(TimestampedModel):
    user = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.CASCADE,
        related_name="mfa_challenges",
    )
    challenge_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    otp_hash = models.CharField(max_length=128)
    sent_to_email = models.EmailField()
    requested_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(blank=True, null=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    is_used = models.BooleanField(default=False)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True)

    class Meta:
        ordering = ["-requested_at", "-created_at"]
        indexes = [
            models.Index(fields=["user", "challenge_token"]),
            models.Index(fields=["user", "is_used", "expires_at"]),
        ]

    def clean(self):
        errors = {}
        if not self.user_id:
            errors["user"] = "MFA challenge must belong to an internal user."
        elif not self.user.is_internal_user:
            errors["user"] = "MFA challenges are only supported for internal users."
        if not self.sent_to_email:
            errors["sent_to_email"] = "MFA challenge must record the destination email."
        if self.expires_at and self.expires_at <= self.requested_at:
            errors["expires_at"] = "MFA challenge expiry must be after the request time."
        if errors:
            raise ValidationError(errors)

    @property
    def is_expired(self):
        return self.expires_at <= timezone.now()

    @property
    def is_verified(self):
        return bool(self.verified_at and self.is_used)

    def __str__(self):
        return f"MFA challenge for {self.user} at {self.requested_at:%Y-%m-%d %H:%M}"


class InternalLoginAttempt(TimestampedModel):
    username = models.CharField(max_length=150)
    username_normalized = models.CharField(max_length=150)
    ip_address = models.CharField(max_length=45, blank=True)
    user_agent = models.TextField(blank=True)
    failure_count = models.PositiveSmallIntegerField(default=0)
    first_failed_at = models.DateTimeField(default=timezone.now)
    last_failed_at = models.DateTimeField(blank=True, null=True)
    locked_until = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-last_failed_at", "-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["username_normalized", "ip_address"],
                name="unique_internal_login_attempt_key",
            )
        ]
        indexes = [
            models.Index(fields=["username_normalized", "ip_address"]),
            models.Index(fields=["locked_until"]),
        ]

    @property
    def is_locked(self):
        return bool(self.locked_until and self.locked_until > timezone.now())

    def __str__(self):
        return f"{self.username_normalized or self.username} from {self.ip_address or 'unknown'}"


class InternalPasswordHistory(TimestampedModel):
    user = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.CASCADE,
        related_name="password_history",
    )
    password_hash = models.CharField(max_length=128)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"Password history for {self.user} at {self.created_at:%Y-%m-%d %H:%M}"


class InternalEmailChangeRequest(TimestampedModel):
    user = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.CASCADE,
        related_name="email_change_requests",
    )
    requested_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="requested_email_changes",
    )
    old_email = models.EmailField()
    new_email = models.EmailField()
    verification_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    requested_at = models.DateTimeField(default=timezone.now)
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(blank=True, null=True)
    is_used = models.BooleanField(default=False)
    ip_address = models.GenericIPAddressField(blank=True, null=True)
    user_agent = models.TextField(blank=True)

    class Meta:
        ordering = ["-requested_at", "-created_at"]
        indexes = [
            models.Index(fields=["verification_token"]),
            models.Index(fields=["user", "is_used", "expires_at"]),
        ]

    @property
    def is_expired(self):
        return self.expires_at <= timezone.now()

    @property
    def is_verified(self):
        return bool(self.verified_at and self.is_used)

    def clean(self):
        errors = {}
        if self.user_id and not self.user.is_internal_user:
            errors["user"] = "Email change verification is only supported for internal users."
        if self.requested_by_id and not self.requested_by.is_internal_user:
            errors["requested_by"] = "Email change requester must be an internal user."
        if self.old_email and self.new_email and self.old_email.lower() == self.new_email.lower():
            errors["new_email"] = "New email address must be different from the current address."
        if self.expires_at and self.expires_at <= self.requested_at:
            errors["expires_at"] = "Email change expiry must be after the request time."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"Email change for {self.user} to {self.new_email}"


class PositionReference(TimestampedModel):
    class LevelClassification(models.TextChoices):
        FIRST_LEVEL = "FIRST_LEVEL", "First Level"
        SECOND_LEVEL = "SECOND_LEVEL", "Second Level"

    class ReferenceStatus(models.TextChoices):
        VERIFIED_REFERENCE = "VERIFIED_REFERENCE", "Verified Reference"
        NEEDS_REVIEW = "NEEDS_REVIEW", "Needs Review"
        INCOMPLETE_REFERENCE = "INCOMPLETE_REFERENCE", "Incomplete Reference"

    CORE_REFERENCE_FIELDS = (
        "position_title",
        "salary_grade",
        "level_classification",
        "class_id",
        "os_code",
        "occupational_service",
        "occupational_group",
    )

    position_title = models.CharField(max_length=255)
    position_slug = models.SlugField(max_length=255, unique=True, blank=True)
    salary_grade = models.PositiveSmallIntegerField(blank=True, null=True)
    level_classification = models.CharField(
        max_length=20,
        choices=LevelClassification.choices,
        blank=True,
        null=True,
    )
    class_id = models.CharField(max_length=50, blank=True, null=True)
    os_code = models.CharField(max_length=50, blank=True, null=True)
    occupational_service = models.CharField(max_length=255, blank=True, null=True)
    occupational_group = models.CharField(max_length=255, blank=True, null=True)
    reference_status = models.CharField(
        max_length=30,
        choices=ReferenceStatus.choices,
        default=ReferenceStatus.NEEDS_REVIEW,
    )
    is_active = models.BooleanField(default=True)
    notes = models.TextField(blank=True)

    position_code = models.CharField(max_length=30, unique=True, blank=True, null=True)
    agency_item_number = models.CharField(max_length=100, blank=True, null=True)
    office_division_default = models.CharField(max_length=255, blank=True, null=True)
    qs_education = models.TextField(blank=True, null=True)
    qs_training = models.TextField(blank=True, null=True)
    qs_experience = models.TextField(blank=True, null=True)
    qs_eligibility = models.TextField(blank=True, null=True)
    employment_track_applicability = models.CharField(max_length=50, blank=True, null=True)

    class Meta:
        ordering = ["position_title", "salary_grade", "class_id"]

    def __str__(self):
        reference_code = self.class_id or self.position_code or self.position_slug
        return f"{self.position_title} ({reference_code})"

    @property
    def routing_level(self):
        return REFERENCE_LEVEL_TO_ROUTING_LEVEL.get(self.level_classification)

    @property
    def missing_core_fields(self):
        missing = []
        for field_name in self.CORE_REFERENCE_FIELDS:
            value = getattr(self, field_name)
            if value is None or value == "":
                missing.append(field_name)
        return missing

    def derive_reference_status(self, *, has_warning=False):
        if self.missing_core_fields:
            return self.ReferenceStatus.INCOMPLETE_REFERENCE
        if has_warning:
            return self.ReferenceStatus.NEEDS_REVIEW
        return self.ReferenceStatus.VERIFIED_REFERENCE

    def get_selection_warning(self):
        if self.reference_status == self.ReferenceStatus.VERIFIED_REFERENCE:
            return ""
        if self.reference_status == self.ReferenceStatus.INCOMPLETE_REFERENCE:
            missing_labels = [
                self._meta.get_field(field_name).verbose_name.replace("_", " ")
                for field_name in self.missing_core_fields
            ]
            if missing_labels:
                return "Position reference details are incomplete. Missing: " + ", ".join(missing_labels) + "."
            return "Position reference details are incomplete and require manual follow-up."
        return "Position reference details need manual review before this is treated as a fully verified official position."

    @property
    def qualification_summary(self):
        parts = []
        if self.qs_education:
            parts.append(f"Education: {self.qs_education}")
        if self.qs_training:
            parts.append(f"Training: {self.qs_training}")
        if self.qs_experience:
            parts.append(f"Experience: {self.qs_experience}")
        if self.qs_eligibility:
            parts.append(f"Eligibility: {self.qs_eligibility}")
        return "\n".join(parts)

    def clean(self):
        errors = {}
        if self.reference_status == self.ReferenceStatus.VERIFIED_REFERENCE and self.missing_core_fields:
            errors["reference_status"] = "Verified references must include complete official position details."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.position_slug:
            self.position_slug = build_unique_position_slug(
                type(self),
                self.position_title,
                instance_pk=self.pk,
            )
        super().save(*args, **kwargs)


class PositionPosting(TimestampedModel):
    class Branch(models.TextChoices):
        PLANTILLA = "plantilla", "Plantilla"
        COS = "cos", "COS"

    class Level(models.IntegerChoices):
        LEVEL_1 = 1, "Level 1"
        LEVEL_2 = 2, "Level 2"

    class IntakeMode(models.TextChoices):
        FIXED_PERIOD = "fixed_period", "Fixed Period"
        # COS has two modes (Chief review C1, decided 2026-11-02): one batch with a closing
        # date, or an open pool hired from round by round. The office's own word for the
        # latter was "pooling"; the old separate POOLING mode (one batch, no closing date)
        # stranded every later batch and was merged into CONTINUOUS (migration 0092).
        OPENING_BASED = "opening_based", "One Batch"
        CONTINUOUS = "continuous", "Open Pool"

    class EntryStatus(models.TextChoices):
        DRAFT = "draft", "Draft"
        ACTIVE = "active", "Active"
        SUSPENDED = "suspended", "Suspended"
        CLOSED = "closed", "Closed"
        # SL-11: "the office cancelled this vacancy" is not the same fact as "applications
        # are temporarily paused" or "the intake period ended". Suspended lets the
        # recruitment keep running underneath; Closed unlocks the ordinary pooled
        # evaluation and eventual selection. Neither can express a cancellation, so staff
        # had to misuse one of them and the applicants got no honest disposition.
        CANCELLED = "cancelled", "Cancelled"

    ENTRY_CODE_BRANCH_SEGMENTS = {
        Branch.PLANTILLA: "PLT",
        Branch.COS: "COS",
    }
    ENTRY_CODE_FORMAT_LABEL = "VAC-[BRANCH]-[YEAR]-[3 digit sequence]"
    ENTRY_CODE_GENERATION_RETRIES = 5
    PLANTILLA_PUBLICATION_PERIOD_DAYS = 14
    LIVE_METADATA_LOCKED_FIELDS = {
        "position_reference": (
            "position_reference_id",
            "Position reference cannot be changed once the vacancy has received applications.",
        ),
        "branch": (
            "branch",
            "Position type cannot be changed once the vacancy has received applications.",
        ),
        "intake_mode": (
            "intake_mode",
            "How the vacancy takes applications cannot be changed once it has received "
            "applications.",
        ),
        "publication_date": (
            "publication_date",
            "Publication date cannot be changed once the vacancy has received applications.",
        ),
        "opening_date": (
            "opening_date",
            "Opening date cannot be changed once the vacancy has received applications.",
        ),
    }

    position_reference = models.ForeignKey(
        PositionReference,
        on_delete=models.PROTECT,
        related_name="recruitment_entries",
        blank=True,
        null=True,
    )
    job_code = models.CharField(max_length=30, unique=True, blank=True)
    item_number = models.CharField(max_length=100, blank=True)
    title = models.CharField(max_length=255, blank=True)
    branch = models.CharField(max_length=20, choices=Branch.choices)
    level = models.PositiveSmallIntegerField(choices=Level.choices)
    unit = models.CharField(max_length=255, blank=True)
    description = models.TextField(blank=True)
    requirements = models.TextField(blank=True)
    qualification_reference = models.TextField(blank=True)
    intake_mode = models.CharField(
        max_length=30,
        choices=IntakeMode.choices,
        default=IntakeMode.FIXED_PERIOD,
    )
    positions_to_fill = models.PositiveSmallIntegerField(
        default=1,
        help_text="Number of people this COS vacancy is meant to hire.",
    )
    # 4a: the end-user members who join the standing core panel for this vacancy only.
    panel_end_users = models.ManyToManyField(
        "RecruitmentUser",
        blank=True,
        related_name="panel_vacancies",
        limit_choices_to={"role": "hrmpsb_member"},
    )
    status = models.CharField(
        max_length=20,
        choices=EntryStatus.choices,
        default=EntryStatus.DRAFT,
    )
    publication_date = models.DateField(blank=True, null=True)
    opening_date = models.DateField(default=timezone.localdate)
    closing_date = models.DateField(blank=True, null=True)
    # REV-A: set when a published posting's closing date is moved later.
    # Surfaces the "Deadline extended" label on public pages — extensions are
    # transparent, never silent.
    deadline_extended = models.BooleanField(default=False)
    is_active = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        "RecruitmentUser",
        on_delete=models.PROTECT,
        related_name="created_recruitment_entries",
        blank=True,
        null=True,
    )
    updated_by = models.ForeignKey(
        "RecruitmentUser",
        on_delete=models.PROTECT,
        related_name="updated_recruitment_entries",
        blank=True,
        null=True,
    )

    # A plantilla item can be filled once: only one open (draft, active or suspended)
    # posting may carry a given item number. Closed and cancelled postings keep theirs.
    OPEN_ITEM_STATUSES = ("draft", "active", "suspended")

    class Meta:
        ordering = ["title"]
        verbose_name = "Recruitment Entry"
        verbose_name_plural = "Recruitment Entries"
        constraints = [
            models.UniqueConstraint(
                fields=["item_number"],
                condition=(
                    models.Q(branch="plantilla")
                    & ~models.Q(item_number="")
                    & models.Q(status__in=("draft", "active", "suspended"))
                ),
                name="one_open_posting_per_plantilla_item",
            ),
        ]

    @property
    def official_office_label(self):
        if self.position_reference_id:
            if self.position_reference.office_division_default:
                return self.position_reference.office_division_default
            if self.position_reference.occupational_service:
                return self.position_reference.occupational_service
        return self.unit

    @property
    def salary_grade_display(self):
        reference = getattr(self, "position_reference", None)
        salary_grade = getattr(reference, "salary_grade", None)
        return f"SG {salary_grade}" if salary_grade else ""

    @classmethod
    def publication_period_days(cls):
        """WF-07: env-configurable via settings.PLANTILLA_PUBLICATION_PERIOD_DAYS;
        the class attribute stays as the fallback default. Read at call time so
        override_settings works in tests."""
        return getattr(
            settings,
            "PLANTILLA_PUBLICATION_PERIOD_DAYS",
            cls.PLANTILLA_PUBLICATION_PERIOD_DAYS,
        )

    @classmethod
    def calculate_plantilla_closing_date(cls, start_date):
        if not start_date:
            return None
        return start_date + timedelta(days=cls.publication_period_days() - 1)

    @property
    def close_blocked_until(self):
        """WF-07: the future closing date that blocks an early Close, or None when
        closing is allowed (no closing date, or the date has arrived)."""
        if self.closing_date and self.closing_date > timezone.localdate():
            return self.closing_date
        return None

    @property
    def plantilla_publication_start_date(self):
        return self.publication_date or self.opening_date

    @property
    def expected_plantilla_closing_date(self):
        if self.branch != self.Branch.PLANTILLA:
            return None
        return self.calculate_plantilla_closing_date(self.plantilla_publication_start_date)

    def apply_position_reference_metadata(self):
        """Copy the title, level and unit from the position reference. A vacancy that already
        has applications keeps what it was published with: its applications were routed by
        that level, so a later edit to the reference must not move the vacancy under them."""
        if not self.position_reference_id or self.is_live_for_metadata_lock:
            return
        self.title = self.position_reference.position_title
        if self.position_reference.routing_level is not None:
            self.level = self.position_reference.routing_level
        if self.position_reference.office_division_default:
            self.unit = self.position_reference.office_division_default

    @property
    def is_live_for_metadata_lock(self):
        if not self.pk:
            return False
        return self.applications.filter(
            models.Q(submitted_at__isnull=False) | models.Q(case__isnull=False)
        ).exists()

    def _stored(self, field_name):
        """The value this vacancy has in the database now; None before it is first saved."""
        if not self.pk:
            return None
        return type(self).objects.filter(pk=self.pk).values_list(field_name, flat=True).first()

    def get_live_metadata_lock_errors(self, *, update_fields=None):
        if not self.pk or not self.is_live_for_metadata_lock:
            return {}

        original = (
            type(self)
            .objects.only(
                "position_reference_id",
                "branch",
                "intake_mode",
                "publication_date",
                "opening_date",
            )
            .get(pk=self.pk)
        )
        normalized_update_fields = None
        if update_fields is not None:
            normalized_update_fields = set(update_fields)

        errors = {}
        for field_name, (attribute_name, message) in self.LIVE_METADATA_LOCKED_FIELDS.items():
            if (
                normalized_update_fields is not None
                and field_name not in normalized_update_fields
                and attribute_name not in normalized_update_fields
            ):
                continue
            if getattr(self, attribute_name) != getattr(original, attribute_name):
                errors[field_name] = [message]
        return errors

    @property
    def vacancy_number(self):
        """The number alone, as people read it: "COS-2026-001". The stored value still begins
        with VAC- (a key the code has used since the first version), but nothing people read
        shows it: in December 2026 the office found "VAC" as hard to read at first glance as
        "CASE". The type stays in the number because Plantilla and COS each count from 001.
        Stored data (audit metadata, the audit archive) keeps the full value."""
        return (self.job_code or "").removeprefix("VAC-")

    @property
    def vacancy_label(self):
        """This vacancy's number as people read it: "Vacancy No. COS-2026-001" ("" before the
        vacancy is first saved)."""
        number = self.vacancy_number
        return f"Vacancy No. {number}" if number else ""

    @property
    def entry_code_year(self):
        source_date = self.publication_date or self.opening_date
        if source_date:
            return source_date.year
        return timezone.localdate().year

    @property
    def entry_code_branch_segment(self):
        return self.ENTRY_CODE_BRANCH_SEGMENTS.get(self.branch, "")

    @property
    def expected_entry_code_prefix(self):
        branch_segment = self.entry_code_branch_segment
        if not branch_segment:
            return ""
        return f"VAC-{branch_segment}-{self.entry_code_year:04d}-"

    def build_next_entry_code(self):
        prefix = self.expected_entry_code_prefix
        if not prefix:
            raise ValidationError({"branch": "Choose the position type before the vacancy number can be generated."})

        queryset = type(self).objects.select_for_update().filter(job_code__startswith=prefix)
        if self.pk:
            queryset = queryset.exclude(pk=self.pk)

        highest_sequence = 0
        for existing_code in queryset.values_list("job_code", flat=True):
            if not existing_code:
                continue
            match = ENTRY_CODE_PATTERN.fullmatch(existing_code)
            if not match or not existing_code.startswith(prefix):
                continue
            highest_sequence = max(highest_sequence, int(match.group("sequence")))
        return f"{prefix}{highest_sequence + 1:03d}"

    def clean(self):
        errors = {}
        live_metadata_lock_errors = self.get_live_metadata_lock_errors()
        for field_name, messages in live_metadata_lock_errors.items():
            errors.setdefault(field_name, []).extend(messages)

        if not self.position_reference_id:
            errors["position_reference"] = "Position reference is required."
        else:
            retired = not self.position_reference.is_active
            if retired and self.position_reference_id != self._stored("position_reference_id"):
                # Only a newly chosen reference must be active: a vacancy keeps the reference
                # it was created with after that reference is retired.
                errors["position_reference"] = "Inactive position references cannot be used for vacancies."
            elif (
                retired
                and self.status == self.EntryStatus.ACTIVE
                and self._stored("status") == self.EntryStatus.DRAFT
            ):
                # A draft that was never published is still a new vacancy.
                errors["position_reference"] = (
                    "The position reference of this vacancy has been retired. Choose an active "
                    "one before the vacancy goes Active."
                )
            elif self.position_reference.routing_level is None:
                errors["position_reference"] = (
                    "The selected position reference is missing the level classification needed for assignment."
                )
        if self.closing_date and self.closing_date < self.opening_date:
            errors["closing_date"] = "Closing date cannot be earlier than opening date."
        if (
            self.status == self.EntryStatus.DRAFT
            and self.is_live_for_metadata_lock
            and self._stored("status") != self.EntryStatus.DRAFT
        ):
            errors["status"] = (
                "This vacancy already has applications, so it can't go back to Draft. "
                "Suspend or close it instead."
            )

        self.item_number = (self.item_number or "").strip()

        if self.branch == self.Branch.PLANTILLA:
            # The plantilla item number is the official identifier a handler supplies on
            # the recruitment entry form, where it is required. It is intentionally not
            # required at the model level so programmatic postings (e.g. demo seeding)
            # can be created without fabricating an official-looking number.
            if self.intake_mode != self.IntakeMode.FIXED_PERIOD:
                errors["intake_mode"] = "Plantilla vacancies must use a fixed application period."
            if not self.closing_date:
                errors["closing_date"] = "Plantilla vacancies need a closing date."
            # The 14-day window is a suggested default (auto-filled on the form when
            # the closing date is left blank), not a hard cap. Any closing date on or
            # after the opening date is accepted.
        elif self.branch == self.Branch.COS:
            self.item_number = ""
            if self.intake_mode == self.IntakeMode.FIXED_PERIOD:
                errors["intake_mode"] = "COS vacancies are either one batch or an open pool."
            if self.intake_mode == self.IntakeMode.CONTINUOUS and self.closing_date:
                errors["closing_date"] = "An open pool has no closing date; close the vacancy when the office stops hiring from it."
            if self.intake_mode == self.IntakeMode.OPENING_BASED and not self.closing_date:
                errors["closing_date"] = "A one-batch COS vacancy needs a closing date, so its batch has a clear end."

        if self.branch != self.Branch.COS:
            self.positions_to_fill = 1

        if self.status == self.EntryStatus.CLOSED and not self.closing_date:
            self.closing_date = timezone.localdate()

        if self.job_code:
            self.job_code = self.job_code.strip().upper()
            code_match = ENTRY_CODE_PATTERN.fullmatch(self.job_code)
            if not code_match:
                errors["job_code"] = (
                    f"The saved vacancy number must match the format {self.ENTRY_CODE_FORMAT_LABEL}."
                )
            else:
                expected_branch_segment = self.entry_code_branch_segment
                expected_year_segment = f"{self.entry_code_year:04d}"
                if expected_branch_segment and code_match.group("branch") != expected_branch_segment:
                    errors["job_code"] = "The type part of the vacancy number must match the selected position type."
                elif code_match.group("year") != expected_year_segment:
                    errors["job_code"] = (
                        "The year in the vacancy number must match the publication date, the opening date, or this year."
                    )
        elif self.pk:
            errors["job_code"] = "A vacancy number is required once the vacancy is saved."

        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        live_metadata_lock_errors = self.get_live_metadata_lock_errors(
            update_fields=kwargs.get("update_fields"),
        )
        if live_metadata_lock_errors:
            raise ValidationError(live_metadata_lock_errors)

        if self.position_reference_id:
            self.apply_position_reference_metadata()
        self.is_active = self.status == self.EntryStatus.ACTIVE

        if self.job_code:
            super().save(*args, **kwargs)
            return

        update_fields = kwargs.get("update_fields")
        if update_fields is not None:
            updated_fields = set(update_fields)
            updated_fields.add("job_code")
            kwargs["update_fields"] = list(updated_fields)

        last_error = None
        for _ in range(self.ENTRY_CODE_GENERATION_RETRIES):
            try:
                with transaction.atomic():
                    self.job_code = self.build_next_entry_code()
                    super().save(*args, **kwargs)
                return
            except IntegrityError as exc:
                self.job_code = ""
                last_error = exc

        if last_error is not None:
            raise last_error

    @property
    def is_open_for_intake(self):
        if self.status != self.EntryStatus.ACTIVE:
            return False
        if self.opening_date and self.opening_date > timezone.localdate():
            return False
        if self.branch == self.Branch.PLANTILLA:
            return bool(self.closing_date and self.closing_date >= timezone.localdate())
        if self.intake_mode == self.IntakeMode.OPENING_BASED and self.closing_date:
            return self.closing_date >= timezone.localdate()
        return True

    # Translated where displayed ({% translate label %}); gettext_noop marks them for extraction.
    QUALIFICATION_LABELS = (
        gettext_noop("Education"),
        gettext_noop("Training"),
        gettext_noop("Experience"),
        gettext_noop("Eligibility"),
    )

    @property
    def qualification_items(self):
        """[(label, text)] of the qualification standards, for the applicant's self-check.
        From the position reference's QS fields when filled in; otherwise parsed from the
        vacancy's "Education: ... Training: ... Experience: ... Eligibility: ..." text. Empty
        when neither gives at least two labelled standards (the page then shows plain text)."""
        reference = self.position_reference
        if reference is not None:
            items = [
                (label, (getattr(reference, f"qs_{label.lower()}") or "").strip())
                for label in self.QUALIFICATION_LABELS
            ]
            items = [(label, text) for label, text in items if text]
            if len(items) >= 2:
                return items
        return self._qualification_items_from_entry_text()

    @property
    def qualification_reference_is_checklist(self):
        """True when the checklist above was built from this vacancy's own qualification
        text (so the page doesn't print that text a second time)."""
        reference = self.position_reference
        reference_items = [
            label for label in self.QUALIFICATION_LABELS
            if reference is not None and (getattr(reference, f"qs_{label.lower()}") or "").strip()
        ]
        return len(reference_items) < 2 and bool(self._qualification_items_from_entry_text())

    @classmethod
    def parse_qualification_text(cls, source):
        """[(label, text)] for every "Education: …" style line in a vacancy's QS text."""
        pattern = re.compile(r"\b(" + "|".join(cls.QUALIFICATION_LABELS) + r")\s*:", re.IGNORECASE)
        source = source or ""
        matches = list(pattern.finditer(source))
        items = []
        for index, match in enumerate(matches):
            end = matches[index + 1].start() if index + 1 < len(matches) else len(source)
            text = source[match.end():end].strip().rstrip(";").strip()
            if text:
                items.append((match.group(1).capitalize(), text))
        return items

    def _qualification_items_from_entry_text(self):
        items = self.parse_qualification_text(self.qualification_reference)
        return items if len(items) >= 2 else []

    # F10 (office decision 2026-11-02): a Plantilla vacancy goes Active only with these on file.
    REQUIRED_QUALIFICATION_LABELS = ("Education", "Training", "Experience")

    @classmethod
    def missing_qualification_standards_for(cls, reference, text):
        """The required QS labels found neither on the position reference nor in the vacancy's
        own QS text."""
        from_text = {label for label, _ in cls.parse_qualification_text(text)}
        missing = []
        for label in cls.REQUIRED_QUALIFICATION_LABELS:
            on_reference = reference is not None and (getattr(reference, f"qs_{label.lower()}") or "").strip()
            if not on_reference and label not in from_text:
                missing.append(label)
        return missing

    @property
    def missing_qualification_standards(self):
        return self.missing_qualification_standards_for(
            self.position_reference, self.qualification_reference
        )

    @property
    def intake_closes_at(self):
        """The moment applications stop, when a closing date governs intake: the end of the
        closing date (11:59 PM) in the portal's time zone (Asia/Manila). None otherwise."""
        governs = self.branch == self.Branch.PLANTILLA or self.intake_mode == self.IntakeMode.OPENING_BASED
        if not (governs and self.closing_date):
            return None
        end_of_day = datetime.combine(self.closing_date, time(23, 59))
        return timezone.make_aware(end_of_day, timezone.get_current_timezone())

    @property
    def intake_closes_today(self):
        closes_at = self.intake_closes_at
        return bool(closes_at and self.closing_date == timezone.localdate())

    @property
    def intake_deadline_has_passed(self):
        return bool(self.closing_date and self.closing_date < timezone.localdate())

    @property
    def applicant_pool_is_finalized(self):
        if self.status == self.EntryStatus.CLOSED:
            return True
        if self.branch == self.Branch.PLANTILLA:
            return self.intake_deadline_has_passed
        if self.intake_mode == self.IntakeMode.OPENING_BASED and self.closing_date:
            return self.intake_deadline_has_passed
        return False

    @property
    def engagement_type(self):
        return self.branch

    @property
    def assessment_weights_or_default(self):
        """The vacancy's assessment weights, or an unsaved defaults instance when no row
        exists yet (a COS vacancy, which does not use weights, or a Plantilla vacancy created
        before per-vacancy weights existed). Reading never persists a row, so the defaults
        match the former global config (exam 60/40, CAR 40/20/40)."""
        try:
            return self.assessment_weights
        except VacancyAssessmentWeights.DoesNotExist:
            return VacancyAssessmentWeights(recruitment_entry=self)

    def __str__(self):
        return f"{self.title} ({self.vacancy_label})"


class PositionDocumentRequirement(TimestampedModel):
    """Per-vacancy selection of which applicant documents apply and whether each is required.

    The document catalog (titles/help text/conditional flags) stays in
    ``recruitment.requirements``; a row here just selects a catalog code for a posting and
    marks it required or optional. A posting with no rows falls back to its branch catalog.
    """

    posting = models.ForeignKey(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="document_requirements",
    )
    document_code = models.CharField(max_length=50)
    is_required = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["posting", "document_code"],
                name="unique_document_requirement_per_posting",
            )
        ]

    def _assert_not_locked(self):
        if self.posting_id and self.posting.is_live_for_metadata_lock:
            raise ValidationError(
                "A live application checklist cannot add, remove, or strengthen documents. "
                "Use the vacancy checklist editor only to relax an existing requirement."
            )

    def save(self, *args, **kwargs):
        self._assert_not_locked()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        self._assert_not_locked()
        return super().delete(*args, **kwargs)

    def __str__(self):
        return f"{self.posting.vacancy_label}: {self.document_code}"


class RecruitmentApplication(TimestampedModel):
    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        SECRETARIAT_REVIEW = "secretariat_review", "Secretariat Review"
        HRM_CHIEF_REVIEW = "hrm_chief_review", "HRM Chief Review"
        HRMPSB_REVIEW = "hrmpsb_review", "HRMPSB Review"
        APPOINTING_AUTHORITY_REVIEW = "appointing_authority_review", "Appointing Authority Review"
        RETURNED_TO_APPLICANT = "returned_to_applicant", "Returned to Applicant"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        WITHDRAWN = "withdrawn", "Withdrawn"
        # SL-11: the vacancy was cancelled, so this application ended without any
        # judgement of the candidate. Keeping it distinct from Rejected is the whole point.
        VACANCY_CANCELLED = "vacancy_cancelled", "Vacancy Cancelled"

    class PerformanceRatingApplicability(models.TextChoices):
        APPLICABLE = "applicable", "I have a performance rating for the last rating period"
        NOT_APPLICABLE = "not_applicable", "I do not have an applicable performance rating"

    public_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    # Case number (CASE-<year>-<seq>): the everyday internal + printed label.
    # Safe to display anywhere — it is a label, not a credential.
    reference_number = models.CharField(
        max_length=30,
        unique=True,
        editable=False,
        blank=True,
        null=True,
    )
    # Tracking code (TRK-XXXX-XXXX): the applicant's private credential for
    # Track Application. Never rendered on internal surfaces.
    tracking_code = models.CharField(
        max_length=13,
        unique=True,
        editable=False,
        blank=True,
        null=True,
    )
    # Candidate code (C-NN): per-vacancy blinding alias for HRMPSB evaluation
    # surfaces. Assigned in randomized order when the case enters HRMPSB
    # review, so it carries no application-order metadata.
    candidate_code = models.CharField(max_length=10, blank=True, default="")
    applicant = models.ForeignKey("RecruitmentUser", on_delete=models.CASCADE, related_name="applications")
    position = models.ForeignKey(PositionPosting, on_delete=models.PROTECT, related_name="applications")
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    status = models.CharField(max_length=40, choices=Status.choices, default=Status.DRAFT)
    current_handler_role = models.CharField(
        max_length=40,
        choices=RecruitmentUser.Role.choices,
        blank=True,
    )
    applicant_first_name = models.CharField(max_length=150, blank=True)
    applicant_last_name = models.CharField(max_length=150, blank=True)
    applicant_email = models.EmailField(blank=True)
    applicant_phone = models.CharField(max_length=50, blank=True)
    # Blank only on a Plantilla draft whose applicant hasn't answered yet (step-by-step intake);
    # Submit requires an answer.
    performance_rating_applicability = models.CharField(
        max_length=20,
        choices=PerformanceRatingApplicability.choices,
        default=PerformanceRatingApplicability.APPLICABLE,
        blank=True,
    )
    checklist_privacy_consent = models.BooleanField(default=False)
    # When the applicant agreed to the privacy notice (the first page after "Apply").
    privacy_consent_at = models.DateTimeField(null=True, blank=True)
    checklist_documents_complete = models.BooleanField(default=False)
    checklist_information_certified = models.BooleanField(default=False)
    cover_letter = models.TextField(blank=True)
    qualification_summary = models.TextField()
    otp_hash = models.CharField(max_length=128, blank=True)
    otp_requested_at = models.DateTimeField(blank=True, null=True)
    otp_expires_at = models.DateTimeField(blank=True, null=True)
    otp_verified_at = models.DateTimeField(blank=True, null=True)
    # When the "your application isn't submitted yet" email went out (send_draft_reminders),
    # so a draft is reminded at most once.
    draft_reminder_sent_at = models.DateTimeField(blank=True, null=True)
    # The portal language the applicant used ("en" or "fil"); applicant emails are sent in it.
    preferred_language = models.CharField(max_length=8, blank=True, default="")
    # The applicant asked (from Track Application) to withdraw. Staff still record the
    # withdrawal itself, so the case, batches and schedules are handled by the office.
    withdrawal_requested_at = models.DateTimeField(blank=True, null=True)
    withdrawal_request_reason = models.TextField(blank=True)
    otp_attempt_count = models.PositiveSmallIntegerField(default=0)
    submission_hash = models.CharField(max_length=64, blank=True)
    submitted_at = models.DateTimeField(blank=True, null=True)
    closed_at = models.DateTimeField(blank=True, null=True)
    # Results wait for the memo (client decision, December 2026: "They have to post the memo
    # first before announcing anything"). When the final decision settles this applicant's
    # result, it is held: no result email and no result on the status page until the office
    # sends the vacancy's results (services/results.py). Blank on older records, which were
    # emailed at once.
    result_held_at = models.DateTimeField(blank=True, null=True)
    result_sent_at = models.DateTimeField(blank=True, null=True)
    result_release = models.ForeignKey(
        "ResultRelease",
        on_delete=models.SET_NULL,
        related_name="applications",
        blank=True,
        null=True,
    )
    # The keeping period ended (client decision, December 2026: three years after the
    # application closed, settings.RECORD_RETENTION_YEARS). The daily clean-up
    # (services/retention.py) then erased the applicant's personal details and files; only a
    # short record without the name is left.
    personal_data_erased_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-updated_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["applicant", "position"],
                condition=~models.Q(
                    status__in=["withdrawn", "vacancy_cancelled"]
                ),
                name="unique_active_application_per_applicant_position",
            ),
            models.UniqueConstraint(
                fields=["position", "candidate_code"],
                condition=~models.Q(candidate_code=""),
                name="uniq_position_candidate_code",
            ),
        ]

    def save(self, *args, **kwargs):
        self.branch = self.position.branch
        self.level = self.position.level
        super().save(*args, **kwargs)

    @property
    def is_editable_by_applicant(self):
        return self.status in {self.Status.DRAFT, self.Status.RETURNED_TO_APPLICANT}

    @property
    def result_is_held(self):
        """The final result is recorded but the applicant has not been told yet."""
        return bool(self.result_held_at) and self.status in {
            self.Status.APPROVED,
            self.Status.REJECTED,
        }

    @property
    def personal_data_erased(self):
        return self.personal_data_erased_at is not None

    @property
    def applicant_display_name(self):
        if self.personal_data_erased_at is not None:
            # The account may still carry the name while a newer application needs it.
            return ERASED_APPLICANT_LABEL
        full_name = " ".join(
            value for value in [self.applicant_first_name, self.applicant_last_name] if value
        ).strip()
        return full_name or str(self.applicant)

    @property
    def checklist_complete(self):
        return all(
            [
                self.checklist_privacy_consent,
                self.checklist_documents_complete,
                self.checklist_information_certified,
            ]
        )

    @property
    def performance_rating_not_applicable(self):
        return (
            self.performance_rating_applicability
            == self.PerformanceRatingApplicability.NOT_APPLICABLE
        )

    @property
    def otp_is_currently_valid(self):
        return bool(
            self.otp_verified_at
            and self.otp_expires_at
            and self.otp_expires_at >= timezone.now()
        )

    @property
    def reference_label(self):
        """This application's number as people read it: "Application No. 2026-0147"."""
        if not self.reference_number:
            return "Generated after final submission"
        return f"Application No. {self.case_number_short}"

    @property
    def case_number_short(self):
        """The number alone: "2026-0147". The stored value still begins with CASE- (a key
        the code has used since the first version, like the model names), but nothing people
        read shows it: the office asked in December 2026 that the portal say "application",
        never "case". Stored data (audit metadata, the audit archive) keeps the full value."""
        if not self.reference_number:
            return ""
        return self.reference_number.removeprefix("CASE-")

    @property
    def export_name(self):
        """Name of this application's export folder and ZIP file."""
        if not self.reference_number:
            return f"application-{self.pk}"
        return f"Application-{self.case_number_short}"

    @property
    def candidate_code_label(self):
        return self.candidate_code or "Unassigned"

    @property
    def active_secretariat_override(self):
        return self.overrides.filter(
            is_active=True,
            target_role=RecruitmentUser.Role.SECRETARIAT,
        ).first()

    def __str__(self):
        if not self.reference_number:
            return f"Draft Application #{self.pk or 'new'}"
        return self.reference_label


class RecruitmentCase(TimestampedModel):
    class Stage(models.TextChoices):
        SECRETARIAT_REVIEW = "secretariat_review", "Secretariat Review"
        HRM_CHIEF_REVIEW = "hrm_chief_review", "HRM Chief Review"
        HRMPSB_REVIEW = "hrmpsb_review", "HRMPSB Review"
        APPOINTING_AUTHORITY_REVIEW = "appointing_authority_review", "Appointing Authority Review"
        COMPLETION = "completion", "Completion Tracking"
        CLOSED = "closed", "Closed"

    class CaseStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        AWAITING_RESUBMISSION = "awaiting_resubmission", "Awaiting Resubmission"
        APPROVED = "approved", "Approved"
        REJECTED = "rejected", "Rejected"
        # SL-10: an applicant who steps out of the competition has not been rejected, and
        # the record must not say they were. RecruitmentApplication.Status already had
        # WITHDRAWN with no case state to pair it with, so nothing could ever write it.
        WITHDRAWN = "withdrawn", "Withdrawn"
        # SL-11: the office cancelled the vacancy. Terminal, and explicitly not a merit
        # outcome — the candidate was never assessed against anyone.
        VACANCY_CANCELLED = "vacancy_cancelled", "Vacancy Cancelled"

    application = models.OneToOneField(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="case",
    )
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    current_stage = models.CharField(max_length=40, choices=Stage.choices)
    stage_entered_at = models.DateTimeField(default=timezone.now)
    current_handler_role = models.CharField(
        max_length=40,
        choices=RecruitmentUser.Role.choices,
        blank=True,
    )
    case_status = models.CharField(
        max_length=40,
        choices=CaseStatus.choices,
        default=CaseStatus.ACTIVE,
    )
    is_stage_locked = models.BooleanField(default=False)
    locked_stage = models.CharField(max_length=40, choices=Stage.choices, blank=True)
    closed_at = models.DateTimeField(blank=True, null=True)
    reopened_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-updated_at"]
        # F13: every queue, batch and overdue query filters on these.
        indexes = [
            models.Index(fields=["current_stage", "case_status"], name="case_stage_status_idx"),
            models.Index(fields=["stage_entered_at"], name="case_stage_entered_idx"),
        ]

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        super().save(*args, **kwargs)

    @property
    def timeline_entries(self):
        return self.application.audit_logs.order_by("created_at")

    @property
    def time_in_current_stage(self):
        return timezone.now() - self.stage_entered_at

    @property
    def stage_sla_elapsed(self):
        if not self.stage_entered_at:
            return timedelta(0)
        if self.current_stage == self.Stage.CLOSED:
            return timedelta(0)
        if self.case_status == self.CaseStatus.AWAITING_RESUBMISSION:
            pause_started_at = self.updated_at or timezone.now()
            return max(pause_started_at - self.stage_entered_at, timedelta(0))
        return max(self.time_in_current_stage, timedelta(0))

    @property
    def stage_sla_thresholds(self):
        """(warning, overdue) for the stage the case is in."""
        if self.current_stage == self.Stage.COMPLETION:
            return COMPLETION_SLA_WARNING_THRESHOLD, COMPLETION_SLA_OVERDUE_THRESHOLD
        return STAGE_SLA_WARNING_THRESHOLD, STAGE_SLA_OVERDUE_THRESHOLD

    @property
    def stage_sla_state(self):
        if self.current_stage == self.Stage.CLOSED:
            return "ok"
        if self.case_status == self.CaseStatus.AWAITING_RESUBMISSION:
            return "paused"
        elapsed = self.stage_sla_elapsed
        warning, overdue = self.stage_sla_thresholds
        if elapsed >= overdue:
            return "overdue"
        if elapsed >= warning:
            return "warning"
        return "ok"

    @property
    def stage_sla_context(self):
        elapsed = self.stage_sla_elapsed
        state = self.stage_sla_state
        return {
            "state": state,
            "elapsed": elapsed,
            "elapsed_days": elapsed.days,
            "is_paused": state == "paused",
            "is_overdue": state == "overdue",
            "is_warning": state == "warning",
            "warning_days": self.stage_sla_thresholds[0].days,
            "overdue_days": self.stage_sla_thresholds[1].days,
        }

    def __str__(self):
        return f"Processing record of {self.application.reference_label}"


class WorkflowOverride(TimestampedModel):
    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="overrides",
    )
    granted_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="workflow_overrides",
    )
    target_role = models.CharField(max_length=40, choices=RecruitmentUser.Role.choices)
    reason = models.TextField()
    is_active = models.BooleanField(default=True)
    used_at = models.DateTimeField(blank=True, null=True)
    revoked_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if self.target_role != RecruitmentUser.Role.SECRETARIAT:
            raise ValidationError("Only Secretariat special authorization is supported.")
        if self.application.level != PositionPosting.Level.LEVEL_2:
            raise ValidationError("Special authorization is only required for Level 2 applications.")

    def mark_used(self):
        self.is_active = False
        self.used_at = timezone.now()
        self.save(update_fields=["is_active", "used_at", "updated_at"])

    def revoke(self):
        self.is_active = False
        self.revoked_at = timezone.now()
        self.save(update_fields=["is_active", "revoked_at", "updated_at"])

    def __str__(self):
        return f"Special authorization for {self.application.reference_label}"


class RoutingHistory(TimestampedModel):
    class RouteType(models.TextChoices):
        INITIAL = "initial", "Initial Routing"
        FORWARD = "forward", "Forward Routing"
        OVERRIDE = "override", "Override Routing"
        REOPEN = "reopen", "Reopen Routing"
        CLOSE = "close", "Application Closure"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="routing_history",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="routing_history",
        blank=True,
        null=True,
    )
    actor = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="routing_history_actions",
        blank=True,
        null=True,
    )
    actor_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    route_type = models.CharField(max_length=20, choices=RouteType.choices)
    from_handler_role = models.CharField(
        max_length=40,
        choices=RecruitmentUser.Role.choices,
        blank=True,
    )
    to_handler_role = models.CharField(
        max_length=40,
        choices=RecruitmentUser.Role.choices,
        blank=True,
    )
    from_status = models.CharField(
        max_length=40,
        choices=RecruitmentApplication.Status.choices,
        blank=True,
    )
    to_status = models.CharField(
        max_length=40,
        choices=RecruitmentApplication.Status.choices,
        blank=True,
    )
    from_stage = models.CharField(
        max_length=40,
        choices=RecruitmentCase.Stage.choices,
        blank=True,
    )
    to_stage = models.CharField(
        max_length=40,
        choices=RecruitmentCase.Stage.choices,
        blank=True,
    )
    description = models.TextField()
    notes = models.TextField(blank=True)
    is_override = models.BooleanField(default=False)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        target = self.to_handler_role or "closed"
        return f"{self.application.reference_label} -> {target}"


class ScreeningRecord(TimestampedModel):
    class CompletenessStatus(models.TextChoices):
        COMPLETE = "complete", "Complete"
        INCOMPLETE = "incomplete", "Incomplete"

    class QualificationOutcome(models.TextChoices):
        QUALIFIED = "qualified", "Qualified"
        NOT_QUALIFIED = "not_qualified", "Not Qualified"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="screening_records",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="screening_records",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    reviewed_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="screening_records",
    )
    reviewed_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    completeness_status = models.CharField(
        max_length=20,
        choices=CompletenessStatus.choices,
    )
    completeness_notes = models.TextField(blank=True)
    qualification_outcome = models.CharField(
        max_length=30,
        choices=QualificationOutcome.choices,
    )
    education_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    training_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    experience_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    document_review_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    screening_notes = models.TextField(blank=True)
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_screening_records",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)
    # Set when the reviewer requests document resubmission (flagged docs). The case stays
    # visible as "awaiting resubmission" until the applicant re-uploads or the deadline passes.
    resubmission_requested_at = models.DateTimeField(blank=True, null=True)
    resubmission_deadline = models.DateField(blank=True, null=True)
    # When the "your corrected documents are due soon" email went out for this deadline.
    resubmission_reminder_sent_at = models.DateTimeField(blank=True, null=True)
    # RD-6: set when a whole-application return is resubmitted and this finalized
    # record is reopened for re-verification over the edited documents. Cleared is
    # the normal state; a set value with is_finalized False means "re-verify".
    reopened_for_resubmission_at = models.DateTimeField(blank=True, null=True)
    # SL-12: which correction pass these values belong to. 1 is the original decision;
    # every reopen archives the current values as a StageRecordVersion and increments this,
    # so "corrected twice" is visible on the record itself and not only in the trail.
    correction_version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["review_stage", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application", "review_stage"],
                name="unique_screening_record_per_application_stage",
            )
        ]

    def clean(self):
        errors = {}
        if self.review_stage not in {
            RecruitmentCase.Stage.SECRETARIAT_REVIEW,
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW,
        }:
            errors["review_stage"] = (
                "Screening records are only supported for Secretariat and HRM Chief review stages."
            )
        if self.reviewed_by.role not in {
            RecruitmentUser.Role.SECRETARIAT,
            RecruitmentUser.Role.HRM_CHIEF,
        }:
            errors["reviewed_by"] = "Only Secretariat or HRM Chief may record screening details."
        score_fields = {
            "education_score": self.education_score,
            "training_score": self.training_score,
            "experience_score": self.experience_score,
            "document_review_score": self.document_review_score,
        }
        for field_name, value in score_fields.items():
            if value is not None and (value < 0 or value > 100):
                errors[field_name] = "Assessment scores must be between 0 and 100."
        component_values = [
            self.education_score,
            self.training_score,
            self.experience_score,
        ]
        if any(value is not None for value in component_values) and not all(
            value is not None for value in component_values
        ):
            errors["document_review_score"] = (
                "Record education, training, and experience scores together, or use only the official document review score."
            )
        # RD-1: completeness is derived from the document review, not answered by
        # a reviewer, so the old "observations required when incomplete" rule is
        # gone. The Qualified-needs-complete-documents rule is enforced against
        # the document rows themselves (ScreeningReviewForm / save_screening_review),
        # since completeness_status is now an output of those rows.
        if (
            self.qualification_outcome == self.QualificationOutcome.NOT_QUALIFIED
            and not (self.screening_notes or "").strip()
        ):
            errors["screening_notes"] = "Record screening notes for not-qualified applicants."
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = "Finalized screening records must record the finalizing user."
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = "Draft screening records cannot include finalization details."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        self.level = self.application.level
        self.reviewed_by_role = self.reviewed_by.role
        self.apply_policy_score_outputs()
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.is_finalized

    @property
    def resubmission_is_overdue(self):
        return bool(
            self.resubmission_deadline
            and self.resubmission_deadline < timezone.localdate()
        )

    @property
    def document_review_component_weights(self):
        if self.level == PositionPosting.Level.LEVEL_2:
            return {
                "education": Decimal("0.30"),
                "training": Decimal("0.30"),
                "experience": Decimal("0.40"),
            }
        return {
            "education": Decimal("0.40"),
            "training": Decimal("0.30"),
            "experience": Decimal("0.30"),
        }

    @property
    def document_review_weight_display(self):
        if self.level == PositionPosting.Level.LEVEL_2:
            return "Education 30%, training 30%, experience 40%."
        return "Education 40%, training 30%, experience 30%."

    def calculate_policy_document_review_score(self):
        if not all(
            value is not None
            for value in (self.education_score, self.training_score, self.experience_score)
        ):
            return None
        weights = self.document_review_component_weights
        score = (
            (self.education_score * weights["education"])
            + (self.training_score * weights["training"])
            + (self.experience_score * weights["experience"])
        )
        return score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

    def apply_policy_score_outputs(self):
        calculated_score = self.calculate_policy_document_review_score()
        if calculated_score is not None:
            self.document_review_score = calculated_score

    # RD-1: completeness is computed from the document review, never asked. A
    # required row that is still unreviewed, flagged for resubmission, or not
    # submitted blocks completeness; Complied and Not Applicable do not.
    COMPLETENESS_BLOCKING_DOCUMENT_STATUSES = (
        "not_reviewed",
        "return_for_resubmission",
        "not_submitted",
    )

    @staticmethod
    def derive_completeness_status(document_reviews):
        """Completeness for a set of document-review rows.

        ``document_reviews`` accepts either ScreeningDocumentReview instances or
        the plain dicts the screening services pass around (keys: is_required,
        status).
        """
        blocking = ScreeningRecord.COMPLETENESS_BLOCKING_DOCUMENT_STATUSES
        for review in document_reviews:
            if isinstance(review, dict):
                is_required = review.get("is_required")
                status = review.get("status")
            else:
                is_required = review.is_required
                status = review.status
            if is_required and status in blocking:
                return ScreeningRecord.CompletenessStatus.INCOMPLETE
        return ScreeningRecord.CompletenessStatus.COMPLETE

    def __str__(self):
        return f"{self.application.reference_label} {self.review_stage}"


class ScreeningDocumentReview(TimestampedModel):
    class ReviewStatus(models.TextChoices):
        NOT_REVIEWED = "not_reviewed", "Not Reviewed"
        COMPLIED = "complied", "Complied"
        RETURN_FOR_RESUBMISSION = "return_for_resubmission", "Return for Resubmission"
        # System-applied only (never reviewer-selectable): a required row with
        # no uploaded file. Documents are "not submitted"; people are absent.
        NOT_SUBMITTED = "not_submitted", "Not Submitted"
        NOT_APPLICABLE = "not_applicable", "Not Applicable"

    screening_record = models.ForeignKey(
        ScreeningRecord,
        on_delete=models.CASCADE,
        related_name="document_reviews",
    )
    evidence_item = models.ForeignKey(
        "EvidenceVaultItem",
        on_delete=models.SET_NULL,
        related_name="screening_document_reviews",
        blank=True,
        null=True,
    )
    document_key = models.CharField(max_length=150)
    requirement_title = models.CharField(max_length=255)
    requirement_label = models.CharField(max_length=40, blank=True)
    status = models.CharField(
        max_length=30,
        choices=ReviewStatus.choices,
        default=ReviewStatus.NOT_REVIEWED,
    )
    remarks = models.TextField(blank=True)
    is_required = models.BooleanField(default=True)
    is_not_applicable = models.BooleanField(default=False)
    display_order = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["display_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["screening_record", "document_key"],
                name="unique_screening_document_review_per_record",
            )
        ]
        indexes = [
            models.Index(fields=["document_key", "status"]),
            models.Index(fields=["status", "is_required"]),
        ]

    def clean(self):
        errors = {}
        if not (self.document_key or "").strip():
            errors["document_key"] = "Document review rows must record the requirement code."
        if not (self.requirement_title or "").strip():
            errors["requirement_title"] = "Document review rows must record the requirement title."
        if self.is_not_applicable and self.status != self.ReviewStatus.NOT_APPLICABLE:
            errors["status"] = "Not-applicable requirements must use the Not Applicable status."
        if not self.evidence_item_id and self.status == self.ReviewStatus.COMPLIED:
            errors["status"] = "A document cannot be marked Complied without an uploaded file."
        if (
            self.status == self.ReviewStatus.RETURN_FOR_RESUBMISSION
            and not (self.remarks or "").strip()
        ):
            errors["remarks"] = "Record what the applicant needs to correct or resubmit."
        parent = self.screening_record
        if parent and parent.is_finalized and self.pk:
            original = type(self).objects.filter(pk=self.pk).first()
            if original and (
                original.status != self.status
                or original.evidence_item_id != self.evidence_item_id
                or original.requirement_title != self.requirement_title
                or original.remarks != self.remarks
            ):
                errors["status"] = "Document review rows cannot be changed after screening is finalized."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.document_key = (self.document_key or "").strip()
        self.requirement_title = (self.requirement_title or "").strip()
        self.requirement_label = (self.requirement_label or "").strip()
        self.remarks = (self.remarks or "").strip()
        super().save(*args, **kwargs)

    @property
    def is_blocking_completeness(self):
        return self.is_required and self.status in {
            self.ReviewStatus.NOT_REVIEWED,
            self.ReviewStatus.RETURN_FOR_RESUBMISSION,
            self.ReviewStatus.NOT_SUBMITTED,
        }

    def __str__(self):
        return f"{self.screening_record} - {self.requirement_title}: {self.get_status_display()}"


def format_weight_percentage(value):
    """Render a stored weight as a clean percentage label: 60.00 -> "60",
    62.50 -> "62.5". Keeps the UI free of trailing-zero noise."""
    try:
        normalized = Decimal(value or 0).normalize()
    except (InvalidOperation, TypeError):
        return "0"
    # normalize() can yield exponent form (e.g. 6E+1); expand it back out.
    return f"{normalized:f}"


class VacancyAssessmentWeights(TimestampedModel):
    """Per-vacancy assessment weights — the per-vacancy replacement for the former global
    ``AssessmentWeightConfig`` singleton.

    Each Plantilla vacancy carries its own exam General/Technical split (used to compute the
    exam overall) and its CAR ETE/Exam/Interview split (used to compute the CAR overall).
    Defaults match the office's standard forms (exam 60/40, CAR 40/20/40). Weights are editable
    until scoring starts for the vacancy, then locked so finalized scores cannot shift under
    them. COS vacancies do not use weights (a single unweighted end-user exam score, and no
    CAR), so no row is created for them; reads fall back to the defaults via
    ``PositionPosting.assessment_weights_or_default``.
    """

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        LOCKED = "locked", "Locked"

    DEFAULT_EXAM_GENERAL_WEIGHT = Decimal("60.00")
    DEFAULT_EXAM_TECHNICAL_WEIGHT = Decimal("40.00")
    DEFAULT_ETE_WEIGHT = Decimal("40.00")
    DEFAULT_EXAM_WEIGHT = Decimal("20.00")
    DEFAULT_INTERVIEW_WEIGHT = Decimal("40.00")

    recruitment_entry = models.OneToOneField(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="assessment_weights",
    )
    exam_general_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=DEFAULT_EXAM_GENERAL_WEIGHT,
    )
    exam_technical_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=DEFAULT_EXAM_TECHNICAL_WEIGHT,
    )
    ete_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=DEFAULT_ETE_WEIGHT,
    )
    exam_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=DEFAULT_EXAM_WEIGHT,
    )
    interview_weight = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        default=DEFAULT_INTERVIEW_WEIGHT,
    )
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    locked_at = models.DateTimeField(blank=True, null=True)
    updated_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.SET_NULL,
        related_name="+",
        blank=True,
        null=True,
    )

    class Meta:
        verbose_name = "Vacancy assessment weights"
        verbose_name_plural = "Vacancy assessment weights"

    def clean(self):
        errors = {}
        all_fields = (
            "exam_general_weight",
            "exam_technical_weight",
            "ete_weight",
            "exam_weight",
            "interview_weight",
        )
        for field in all_fields:
            value = getattr(self, field)
            if value is None or value < 0 or value > 100:
                errors[field] = "Enter a percentage between 0 and 100."
        if not any(f in errors for f in ("exam_general_weight", "exam_technical_weight")):
            if self.exam_general_weight + self.exam_technical_weight != Decimal("100"):
                errors["exam_general_weight"] = (
                    "General Ability and Technical weights must add up to 100%."
                )
        if not any(f in errors for f in ("ete_weight", "exam_weight", "interview_weight")):
            if self.ete_weight + self.exam_weight + self.interview_weight != Decimal("100"):
                errors["ete_weight"] = (
                    "ETE, Examination, and Interview weights must add up to 100%."
                )
        if errors:
            raise ValidationError(errors)

    @property
    def is_locked(self):
        return self.status == self.Status.LOCKED

    @property
    def is_editable(self):
        return self.status != self.Status.LOCKED

    @property
    def exam_general_fraction(self):
        return (self.exam_general_weight or Decimal("0")) / Decimal("100")

    @property
    def exam_technical_fraction(self):
        return (self.exam_technical_weight or Decimal("0")) / Decimal("100")

    @property
    def ete_fraction(self):
        return (self.ete_weight or Decimal("0")) / Decimal("100")

    @property
    def exam_component_fraction(self):
        return (self.exam_weight or Decimal("0")) / Decimal("100")

    @property
    def interview_fraction(self):
        return (self.interview_weight or Decimal("0")) / Decimal("100")

    @property
    def car_split_display(self):
        """The CAR split as one printable label, e.g. "ETE 40% / Examination 20% /
        Interview 40%". SL-00: the split is per-vacancy, so every CAR surface has to
        state the split it was actually computed against rather than assume 40/20/40."""
        return (
            f"ETE {format_weight_percentage(self.ete_weight)}% / "
            f"Examination {format_weight_percentage(self.exam_weight)}% / "
            f"Interview {format_weight_percentage(self.interview_weight)}%"
        )

    @property
    def uses_office_default_car_split(self):
        """True when the CAR split still matches the office's standard 40/20/40. A
        vacancy that deviates is legitimate but must be visibly identified on the CAR."""
        return (
            self.ete_weight == self.DEFAULT_ETE_WEIGHT
            and self.exam_weight == self.DEFAULT_EXAM_WEIGHT
            and self.interview_weight == self.DEFAULT_INTERVIEW_WEIGHT
        )

    def __str__(self):
        return f"Assessment weights for {self.recruitment_entry.vacancy_label}"


class OfficePolicy(TimestampedModel):
    """The office-owned choices that intentionally vary without changing workflow law."""

    SINGLETON_PK = 1

    class InterviewAbsenceDecisionOwner(models.TextChoices):
        SUPPORT_OFFICE = "support_office", "The office that owns the level (Secretariat or HRM Chief)"
        PANEL = "panel", "The HRMPSB panel"

    class RescindCutoff(models.TextChoices):
        CASE_CLOSED = "case_closed", "Blocked once the application is closed"
        CONTRACT_RECORDED = (
            "contract_recorded",
            "Blocked once a contract/appointment reference is recorded",
        )
        NEVER = "never", "Never blocked"

    class UnreadableFormHandling(models.TextChoices):
        REFUSE = "refuse", "Refuse it: the applicant must send a clearer file"
        ACCEPT_AND_MARK = "accept_and_mark", "Accept it and mark it for the reviewer"

    allow_extension_after_exam_scheduled = models.BooleanField(
        default=False,
        help_text=(
            "Allow a published vacancy's closing date to move later after an examination "
            "has been scheduled."
        ),
    )
    allow_resubmission_deadline_extension = models.BooleanField(
        default=True,
        help_text=(
            "Allow the reviewing office to give an applicant more time to send corrected documents."
        ),
    )
    interview_absence_decided_by = models.CharField(
        max_length=30,
        choices=InterviewAbsenceDecisionOwner.choices,
        default=InterviewAbsenceDecisionOwner.SUPPORT_OFFICE,
        help_text=(
            "Choose whether the office that owns the level or the HRMPSB panel records the letter "
            "and decides a Plantilla interview absence."
        ),
    )
    withdrawal_recorded_by_owning_office = models.BooleanField(
        default=True,
        help_text=(
            "Allow the vacancy's owning office to record an applicant withdrawal before "
            "completion, even when another role currently owns the stage."
        ),
    )
    rescind_cutoff = models.CharField(
        max_length=30,
        choices=RescindCutoff.choices,
        default=RescindCutoff.CONTRACT_RECORDED,
        help_text=(
            "Choose when an appointment or contract decision becomes too late to take back here."
        ),
    )
    cos_positions_multi_slot_allowed = models.BooleanField(
        default=False,
        help_text=(
            "Allow a single-batch COS vacancy to fill more than one position in its one "
            "selection round."
        ),
    )
    require_reason_for_suspend_close = models.BooleanField(
        default=True,
        help_text=(
            "Require the user to record a reason before suspending or closing a vacancy."
        ),
    )
    # Off by default (client request, December 2026: "do not censor any names"). On brings
    # back the blind review recommended at the thesis defense (REV-B and the case-number
    # rule): staff pages identify applicants by case number and the HRMPSB panel by
    # candidate code.
    hide_applicant_names = models.BooleanField(
        default=False,
        help_text=(
            "On: staff pages show application numbers instead of applicant names, and the HRMPSB panel "
            "sees candidate codes (like C-01). Off: everyone sees applicant names."
        ),
    )
    # Form check (December 2026, docs/form-check-plan.md): what happens to a Personal Data
    # Sheet or Work Experience Sheet the text reader cannot read. The old form and a file
    # that is plainly another document are refused whatever is chosen here.
    unreadable_form_handling = models.CharField(
        max_length=30,
        choices=UnreadableFormHandling.choices,
        default=UnreadableFormHandling.REFUSE,
        help_text=(
            "For a Personal Data Sheet or Work Experience Sheet the system cannot read, such "
            "as a blurry or dark photo. The old 2017 form and files that are clearly another "
            "document are always refused."
        ),
    )
    # 4a (decided 2026-11-02): the HRMPSB's standing members (chair, vice chair, HR) sit on
    # every vacancy's panel; end-user members are added per vacancy. Empty, together with a
    # vacancy that has no end users, means every active HRMPSB member is the panel.
    core_panel_members = models.ManyToManyField(
        "RecruitmentUser",
        blank=True,
        related_name="core_panel_policies",
        limit_choices_to={"role": "hrmpsb_member"},
        help_text="The HRMPSB members who sit on every vacancy's panel.",
    )

    class Meta:
        verbose_name = "Office policy"
        verbose_name_plural = "Office policy"

    def clean(self):
        if self.pk not in (None, self.SINGLETON_PK):
            raise ValidationError("Only one Office Policy record may exist.")
        if type(self).objects.exclude(pk=self.pk).exists():
            raise ValidationError("Only one Office Policy record may exist.")

    def save(self, *args, **kwargs):
        self.pk = self.SINGLETON_PK
        self.full_clean()
        super().save(*args, **kwargs)

    def __str__(self):
        return "Office Policy"


class ExamRecord(TimestampedModel):
    class ExamType(models.TextChoices):
        TECHNICAL_PRACTICAL = "technical_practical", "Examination (General and Technical)"
        END_USER_ASSESSMENT = "end_user_assessment", "End-user Examination"

    class ExamStatus(models.TextChoices):
        COMPLETED = "completed", "Completed"
        WAIVED = "waived", "Waived"
        ABSENT = "absent", "Absent"

    class AdministeredBy(models.TextChoices):
        HRMS = "hrms", "Human Resource Management Unit"
        END_USER = "end_user", "End-user"

    class ComponentResult(models.TextChoices):
        RECORDED = "recorded", "Recorded for evaluation"
        NOT_APPLICABLE = "not_applicable", "Not applicable"

    class OverallResult(models.TextChoices):
        FOR_EVALUATION = "for_evaluation", "For evaluation"
        INCOMPLETE = "incomplete", "Incomplete"
        WAIVED = "waived", "Waived"
        ABSENT = "absent", "Absent"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="exam_records",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="exam_records",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    recorded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_exam_records",
    )
    recorded_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    exam_type = models.CharField(max_length=40, choices=ExamType.choices)
    exam_status = models.CharField(
        max_length=20,
        choices=ExamStatus.choices,
    )
    exam_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    exam_result = models.CharField(
        max_length=40,
        choices=OverallResult.choices,
        blank=True,
    )
    technical_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    technical_result = models.CharField(
        max_length=40,
        choices=ComponentResult.choices,
        blank=True,
    )
    general_score = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        blank=True,
        null=True,
    )
    general_result = models.CharField(
        max_length=40,
        choices=ComponentResult.choices,
        blank=True,
    )
    exam_date = models.DateField(blank=True, null=True)
    administered_by = models.CharField(
        max_length=40,
        choices=AdministeredBy.choices,
        blank=True,
    )
    valid_from = models.DateField(blank=True, null=True)
    valid_until = models.DateField(blank=True, null=True)
    exam_notes = models.TextField(blank=True)
    evidence_item = models.ForeignKey(
        "EvidenceVaultItem",
        on_delete=models.SET_NULL,
        related_name="exam_records",
        blank=True,
        null=True,
    )
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_exam_records",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)
    # SL-12: see ScreeningRecord.correction_version.
    correction_version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["review_stage", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application", "review_stage"],
                name="unique_exam_record_per_application_stage",
            ),
            models.CheckConstraint(
                condition=models.Q(exam_score__isnull=True) | models.Q(exam_score__gte=0, exam_score__lte=100),
                name="exam_score_0_100",
            ),
            models.CheckConstraint(
                condition=models.Q(technical_score__isnull=True) | models.Q(technical_score__gte=0, technical_score__lte=100),
                name="exam_technical_score_0_100",
            ),
            models.CheckConstraint(
                condition=models.Q(general_score__isnull=True) | models.Q(general_score__gte=0, general_score__lte=100),
                name="exam_general_score_0_100",
            ),
        ]

    def clean(self):
        errors = {}
        if self.review_stage not in {
            RecruitmentCase.Stage.SECRETARIAT_REVIEW,
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW,
        }:
            errors["review_stage"] = (
                "Examination records are only supported for Secretariat and HRM Chief review stages."
            )
        if self.recorded_by.role not in {
            RecruitmentUser.Role.SECRETARIAT,
            RecruitmentUser.Role.HRM_CHIEF,
        }:
            errors["recorded_by"] = "Only Secretariat or HRM Chief may record examination details."
        if self.valid_from and self.valid_until and self.valid_until < self.valid_from:
            errors["valid_until"] = "The \"valid until\" date cannot be earlier than the \"valid from\" date."
        if self.evidence_item_id:
            evidence_matches_context = (
                (
                    self.evidence_item.artifact_scope == EvidenceVaultItem.OwnerScope.APPLICATION
                    and self.evidence_item.application_id == self.application_id
                )
                or (
                    self.evidence_item.artifact_scope == EvidenceVaultItem.OwnerScope.CASE
                    and self.evidence_item.recruitment_case_id == self.recruitment_case_id
                )
                or (
                    self.evidence_item.artifact_scope == EvidenceVaultItem.OwnerScope.ENTRY
                    and self.evidence_item.recruitment_entry_id == self.application.position_id
                )
            )
            if not evidence_matches_context:
                errors["evidence_item"] = (
                    "Exam evidence must belong to the same application or vacancy."
                )
            if self.evidence_item.stage != self.review_stage:
                errors["evidence_item"] = "Exam evidence must match the examination review stage."
        score_fields = {
            "exam_score": self.exam_score,
            "technical_score": self.technical_score,
            "general_score": self.general_score,
        }
        for field_name, value in score_fields.items():
            if value is not None and (value < 0 or value > 100):
                errors[field_name] = "Exam scores must be between 0 and 100."
        if self.exam_status == self.ExamStatus.COMPLETED:
            if not self.exam_date:
                errors["exam_date"] = "Provide the date the examination was administered."
            if not self.administered_by:
                errors["administered_by"] = "Record who administered the examination."
            for field_name in self.required_score_fields:
                if score_fields[field_name] is None:
                    errors[field_name] = "Record this policy-required examination score."
            if not self.required_score_fields and not any(value is not None for value in score_fields.values()):
                errors["exam_score"] = "Record at least one examination score for completed examinations."
        else:
            scored_fields = [
                field_name
                for field_name, value in score_fields.items()
                if value is not None
            ]
            for field_name in scored_fields:
                errors[field_name] = "Waived or absent exams must not store numeric scores."
            if self.valid_from or self.valid_until:
                errors["valid_from"] = "Only a completed exam can have valid-from and valid-until dates."
            if not self.exam_notes:
                errors["exam_notes"] = "Explain why the exam was waived or missed."
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = "Finalized examination records must record the finalizing user."
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = "Draft examination records cannot include finalization details."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        self.level = self.application.level
        self.recorded_by_role = self.recorded_by.role
        self.apply_policy_outputs()
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.is_finalized

    @property
    def required_score_fields(self):
        # RD-2: both exam types score General Ability + Technical (COS scores the
        # same way Plantilla does; the composition weights carry the difference).
        if self.exam_type in {
            self.ExamType.TECHNICAL_PRACTICAL,
            self.ExamType.END_USER_ASSESSMENT,
        }:
            return ("technical_score", "general_score")
        return ()

    @property
    def technical_component_label(self):
        return "Technical"

    @property
    def general_component_label(self):
        return "General Ability"

    def _resolve_assessment_weights(self):
        """Resolve the per-vacancy exam weights from this record's vacancy, falling back to
        the model defaults (60/40) when there is no linked application yet (e.g. a transient
        record built only to compute a score)."""
        posting = getattr(self.application, "position", None) if self.application_id else None
        if posting is not None:
            return posting.assessment_weights_or_default
        return VacancyAssessmentWeights()

    @property
    def component_weight_display(self):
        weights = self._resolve_assessment_weights()
        return (
            "Overall is computed automatically: "
            f"General Ability {format_weight_percentage(weights.exam_general_weight)}% + "
            f"Technical {format_weight_percentage(weights.exam_technical_weight)}%."
        )

    def calculate_policy_score(self):
        # RD-2: every exam type combines General Ability + Technical using the
        # vacancy's weights (default 60/40). COS scores the same way Plantilla
        # does — a client decision to score COS differently is a weights change,
        # not a code change.
        if (
            self.exam_type
            in {self.ExamType.TECHNICAL_PRACTICAL, self.ExamType.END_USER_ASSESSMENT}
            and self.technical_score is not None
            and self.general_score is not None
        ):
            weights = self._resolve_assessment_weights()
            score = (
                (self.technical_score * weights.exam_technical_fraction)
                + (self.general_score * weights.exam_general_fraction)
            )
            return score.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        return self.exam_score

    def apply_policy_outputs(self):
        if self.exam_status == self.ExamStatus.WAIVED:
            self.exam_score = None
            self.technical_score = None
            self.general_score = None
            self.technical_result = ""
            self.general_result = ""
            self.exam_result = self.OverallResult.WAIVED
            return
        if self.exam_status == self.ExamStatus.ABSENT:
            self.exam_score = None
            self.technical_score = None
            self.general_score = None
            self.technical_result = ""
            self.general_result = ""
            self.exam_result = self.OverallResult.ABSENT
            return
        if self.exam_status != self.ExamStatus.COMPLETED:
            return

        self.technical_result = (
            self.ComponentResult.RECORDED
            if self.technical_score is not None
            else self.ComponentResult.NOT_APPLICABLE
        )
        self.general_result = (
            self.ComponentResult.RECORDED
            if self.general_score is not None
            else self.ComponentResult.NOT_APPLICABLE
        )
        # The overall score is always computed from the components using the
        # per-vacancy General/Technical weights (VacancyAssessmentWeights). It is
        # never entered or overwritten by hand, so the CAR can trust it as the
        # authoritative value.
        self.exam_score = self.calculate_policy_score()
        has_required_scores = all(
            getattr(self, field_name) is not None
            for field_name in self.required_score_fields
        )
        self.exam_result = (
            self.OverallResult.FOR_EVALUATION
            if has_required_scores
            else self.OverallResult.INCOMPLETE
        )

    @property
    def effective_score(self):
        if self.exam_score is not None:
            return self.exam_score
        return self.calculate_policy_score()

    @property
    def component_summary(self):
        parts = []
        if self.technical_score is not None or self.technical_result:
            label = self.technical_component_label
            if self.technical_score is not None:
                label = f"{label}: {self.technical_score}"
            if self.technical_result:
                label = f"{label} ({self.get_technical_result_display()})"
            parts.append(label)
        if self.general_score is not None or self.general_result:
            label = self.general_component_label
            if self.general_score is not None:
                label = f"{label}: {self.general_score}"
            if self.general_result:
                label = f"{label} ({self.get_general_result_display()})"
            parts.append(label)
        return "; ".join(parts)

    def __str__(self):
        return f"{self.application.reference_label} {self.review_stage} examination"


class ExamSchedule(TimestampedModel):
    """Applicant-facing exam invitation (date / venue) that must be issued before
    examination results can be recorded. Mirrors InterviewSession: one schedule per
    application + review stage, owned by the current Secretariat/HRM Chief handler.
    Saving a schedule notifies the applicant; this is the "passed screening, here is
    your exam" touchpoint that previously lived entirely outside the system.
    """

    class NoticeDelivery(models.TextChoices):
        SYSTEM_EMAIL = "system_email", "Emailed to applicant"
        PRINTED_NOTICE = "printed_notice", "Hand-delivered printed notice"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="exam_schedules",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="exam_schedules",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="exam_schedules",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    scheduled_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="scheduled_exam_schedules",
    )
    scheduled_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    scheduled_for = models.DateTimeField()
    venue = models.CharField(max_length=255)
    instructions = models.TextField(blank=True)
    notice_delivery = models.CharField(
        max_length=20,
        choices=NoticeDelivery.choices,
        default=NoticeDelivery.SYSTEM_EMAIL,
    )
    applicant_notified_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["review_stage", "scheduled_for", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application", "review_stage"],
                name="unique_exam_schedule_per_application_stage",
            )
        ]

    def clean(self):
        errors = {}
        if not self.recruitment_case_id:
            errors["recruitment_case"] = "Exam schedules must be linked to an application."
        elif self.application_id and self.recruitment_case.application_id != self.application_id:
            errors["recruitment_case"] = (
                "Exam schedules must stay linked to their own application."
            )
        if not self.recruitment_entry_id:
            errors["recruitment_entry"] = "Exam schedules must reference the vacancy of the application."
        elif self.application_id and self.recruitment_entry_id != self.application.position_id:
            errors["recruitment_entry"] = (
                "Exam schedules must stay linked to the vacancy of the same application."
            )
        if self.review_stage not in {
            RecruitmentCase.Stage.SECRETARIAT_REVIEW,
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW,
        }:
            errors["review_stage"] = (
                "Exam scheduling is only supported during the Secretariat or HRM Chief review stages."
            )
        if self.scheduled_by.role not in {
            RecruitmentUser.Role.SECRETARIAT,
            RecruitmentUser.Role.HRM_CHIEF,
        }:
            errors["scheduled_by"] = (
                "Only the Secretariat or HRM Chief may schedule the examination."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        self.level = self.application.level
        self.recruitment_entry = self.application.position
        self.scheduled_by_role = self.scheduled_by.role
        super().save(*args, **kwargs)

    @property
    def applicant_was_notified(self):
        return self.applicant_notified_at is not None

    def __str__(self):
        return f"{self.application.reference_label} {self.review_stage} exam schedule"


class AttendanceOutcome(models.TextChoices):
    """SL-06 — whether a candidate sat a scheduled assessment. Mirrors the exam's existing
    Completed/Absent vocabulary so both sides of the process say the same thing."""

    ATTENDED = "attended", "Attended"
    ABSENT = "absent", "Absent"


class InterviewSession(TimestampedModel):
    AttendanceOutcome = AttendanceOutcome

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="interview_sessions",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="interview_sessions",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="interview_sessions",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    scheduled_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="scheduled_interview_sessions",
    )
    scheduled_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    scheduled_for = models.DateTimeField()
    location = models.CharField(max_length=255)
    session_notes = models.TextField(blank=True)
    # RD-9: stamped when the applicant interview notice is sent — the applicant
    # status page shows only schedules the office actually announced (parity
    # with ExamSchedule.applicant_notified_at).
    applicant_notified_at = models.DateTimeField(blank=True, null=True)
    # SL-06: whether the candidate actually sat this interview. An absence is an outcome in
    # its own right — it must never be encoded as a rating of zero, and a session recorded
    # as ABSENT finalizes with no ratings at all rather than blocking the whole pool.
    attendance_outcome = models.CharField(
        max_length=20,
        choices=AttendanceOutcome.choices,
        default=AttendanceOutcome.ATTENDED,
    )
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_interview_sessions",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)
    # SL-12: see ScreeningRecord.correction_version.
    correction_version = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ["review_stage", "scheduled_for", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application", "review_stage"],
                name="unique_interview_session_per_application_stage",
            )
        ]

    def clean(self):
        errors = {}
        expected_roles = {
            RecruitmentCase.Stage.SECRETARIAT_REVIEW: RecruitmentUser.Role.SECRETARIAT,
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW: RecruitmentUser.Role.HRM_CHIEF,
        }
        plantilla_hrmpsb_session_roles = {
            PositionPosting.Level.LEVEL_1: {RecruitmentUser.Role.SECRETARIAT},
            PositionPosting.Level.LEVEL_2: {RecruitmentUser.Role.HRM_CHIEF},
        }
        if not self.recruitment_case_id:
            errors["recruitment_case"] = "Interview sessions must be linked to an application."
        elif self.application_id and self.recruitment_case.application_id != self.application_id:
            errors["recruitment_case"] = (
                "Interview sessions must stay linked to their own application."
            )
        if not self.recruitment_entry_id:
            errors["recruitment_entry"] = "Interview sessions must reference the vacancy of the application."
        elif self.application_id and self.recruitment_entry_id != self.application.position_id:
            errors["recruitment_entry"] = (
                "Interview sessions must stay linked to the vacancy of the same application."
            )
        if self.review_stage not in expected_roles:
            if self.review_stage != RecruitmentCase.Stage.HRMPSB_REVIEW:
                errors["review_stage"] = (
                    "Interview sessions are only supported during Secretariat, HRM Chief, or HRMPSB review stages."
                )
        elif self.scheduled_by.role != expected_roles[self.review_stage]:
            errors["scheduled_by"] = (
                "Only the authorized current-stage handler may schedule or update the interview session."
            )
        if self.branch == PositionPosting.Branch.COS and self.review_stage == RecruitmentCase.Stage.HRMPSB_REVIEW:
            errors["review_stage"] = "COS interview sessions cannot be scheduled during an HRMPSB review stage."
        if self.branch == PositionPosting.Branch.PLANTILLA and self.review_stage == RecruitmentCase.Stage.HRMPSB_REVIEW:
            allowed_roles = plantilla_hrmpsb_session_roles.get(self.level, set())
            if self.scheduled_by.role not in allowed_roles:
                errors["scheduled_by"] = (
                    "Plantilla HRMPSB interviews are scheduled by the office that owns the level (the Secretariat for Level 1, the HRM Chief for Level 2)."
                )
            if self.finalized_by_id and self.finalized_by.role not in allowed_roles:
                errors["finalized_by"] = (
                    "Plantilla HRMPSB interviews are finalized by the office that owns the level (the Secretariat for Level 1, the HRM Chief for Level 2)."
                )
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = "Finalized interview sessions must record the finalizing user."
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = "Draft interview sessions cannot include finalization details."
        # SL-06: an absence is not a score. A session marked Absent must carry no ratings at
        # all, so no fabricated number can reach the CAR or the deliberation.
        if (
            self.pk
            and self.attendance_outcome == AttendanceOutcome.ABSENT
            and (self.ratings.exists() or self.fallback_ratings.exists())
        ):
            errors["attendance_outcome"] = (
                "An interview marked Absent cannot hold ratings — remove them first."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        self.level = self.application.level
        self.recruitment_entry = self.application.position
        self.scheduled_by_role = self.scheduled_by.role
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.is_finalized

    @property
    def candidate_was_absent(self):
        return self.attendance_outcome == AttendanceOutcome.ABSENT

    def __str__(self):
        return f"{self.application.reference_label} {self.review_stage} interview"


class InterviewRating(TimestampedModel):
    interview_session = models.ForeignKey(
        InterviewSession,
        on_delete=models.CASCADE,
        related_name="ratings",
    )
    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="interview_ratings",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="interview_ratings",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    rated_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="interview_ratings",
    )
    rated_by_role = models.CharField(max_length=40, blank=True)
    encoded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="encoded_interview_ratings",
        blank=True,
        null=True,
    )
    encoded_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    rating_score = models.DecimalField(max_digits=5, decimal_places=2)
    rating_notes = models.TextField(blank=True)
    justification = models.TextField(blank=True)

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["interview_session", "rated_by"],
                name="unique_interview_rating_per_session_evaluator",
            ),
            # F13: the last line of defence for a score typed outside 0-100.
            models.CheckConstraint(
                condition=models.Q(rating_score__isnull=True) | models.Q(rating_score__gte=0, rating_score__lte=100),
                name="interview_rating_score_0_100",
            ),
        ]

    def clean(self):
        errors = {}
        allowed_roles = {
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW: RecruitmentUser.Role.HRM_CHIEF,
            RecruitmentCase.Stage.HRMPSB_REVIEW: RecruitmentUser.Role.HRMPSB_MEMBER,
        }
        plantilla_support_roles = {
            PositionPosting.Level.LEVEL_1: {RecruitmentUser.Role.SECRETARIAT},
            PositionPosting.Level.LEVEL_2: {RecruitmentUser.Role.HRM_CHIEF},
        }
        if self.interview_session_id and self.interview_session.is_finalized:
            errors["interview_session"] = "Finalized interview sessions cannot accept additional rating changes."
        if self.application_id and self.interview_session_id and self.interview_session.application_id != self.application_id:
            errors["application"] = "Interview ratings must stay linked to the same application as the interview session."
        if self.recruitment_case_id and self.interview_session_id and self.interview_session.recruitment_case_id != self.recruitment_case_id:
            errors["recruitment_case"] = "Interview ratings must stay linked to the same application as the interview session."
        if self.interview_session_id and self.review_stage != self.interview_session.review_stage:
            errors["review_stage"] = "Interview ratings must use the same review step as the interview session."
        if self.review_stage not in allowed_roles:
            errors["review_stage"] = "Direct interview ratings are only supported during HRM Chief or HRMPSB review stages."
        elif self.rated_by.role != allowed_roles[self.review_stage]:
            errors["rated_by"] = "Only the authorized evaluator for the current stage may record an interview rating."
        if self.encoded_by_id:
            if self.review_stage == RecruitmentCase.Stage.HRMPSB_REVIEW and self.branch == PositionPosting.Branch.PLANTILLA:
                allowed_encoder_roles = {
                    RecruitmentUser.Role.HRMPSB_MEMBER,
                    *plantilla_support_roles.get(self.level, set()),
                }
                if self.encoded_by.role not in allowed_encoder_roles:
                    errors["encoded_by"] = (
                        "Only the HRMPSB member who rated, or the office that owns the level, may type in this Plantilla rating."
                    )
            elif self.encoded_by.role != self.rated_by.role:
                errors["encoded_by"] = "The encoder must match the authorized evaluator for this review stage."
        else:
            errors["encoded_by"] = "Interview ratings must record who encoded the rating."
        try:
            score = Decimal(str(self.rating_score))
        except (InvalidOperation, TypeError):
            score = None
        if score is None or score < 0 or score > 100:
            errors["rating_score"] = "Interview ratings must be between 0 and 100."
        if (
            score is not None
            and (score < Decimal("75") or score > Decimal("98"))
            and not self.justification
        ):
            errors["justification"] = (
                "Give a reason when the interview rating is below 75 or above 98."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.application = self.interview_session.application
        self.recruitment_case = self.interview_session.recruitment_case
        self.review_stage = self.interview_session.review_stage
        self.branch = self.interview_session.branch
        self.level = self.interview_session.level
        self.rated_by_role = self.rated_by.role
        if not self.encoded_by_id:
            self.encoded_by = self.rated_by
        self.encoded_by_role = self.encoded_by.role
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.application.reference_label} rating by {self.rated_by}"


class AttendanceException(TimestampedModel):
    """SL-06 — a candidate did not sit a scheduled examination or interview.

    A no-show genuinely happens, and it is not a score of zero. Before this existed the
    only ways forward were to invent a number (which then fed selection) or, on the exam
    side, to have the system close the case automatically the moment Absent was recorded.
    Neither matches the office, which already tells every applicant in writing that they may
    submit a **letter of intent to reschedule** before the scheduled date. So Absent now
    parks here: the absence is recorded with no number attached, the applicant's letter can
    be filed against it as evidence, and the office decides — reschedule, or terminal. Who
    decided, when, and why are all on the record.

    A waived examination is not an absence: it is already an office decision, so it stays
    immediately terminal and never creates one of these."""

    class Stage(models.TextChoices):
        EXAMINATION = "examination", "Examination"
        INTERVIEW = "interview", "Interview"

    class Outcome(models.TextChoices):
        PENDING = "pending", "Awaiting the office's decision"
        RESCHEDULED = "rescheduled", "Rescheduled"
        TERMINAL = "terminal", "Did not proceed"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="attendance_exceptions",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="attendance_exceptions",
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    assessment_stage = models.CharField(max_length=20, choices=Stage.choices)
    outcome = models.CharField(
        max_length=20, choices=Outcome.choices, default=Outcome.PENDING
    )
    recorded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_attendance_exceptions",
    )
    recorded_by_role = models.CharField(max_length=40, blank=True)
    absence_notes = models.TextField(blank=True)
    letter_of_intent = models.ForeignKey(
        "EvidenceVaultItem",
        on_delete=models.PROTECT,
        related_name="attendance_exceptions",
        blank=True,
        null=True,
    )
    letter_received_at = models.DateTimeField(blank=True, null=True)
    letter_notes = models.TextField(blank=True)
    decided_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="decided_attendance_exceptions",
        blank=True,
        null=True,
    )
    decided_by_role = models.CharField(max_length=40, blank=True)
    decided_at = models.DateTimeField(blank=True, null=True)
    decision_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One open absence per case per assessment stage — a candidate cannot be
            # awaiting two decisions about the same missed sitting.
            models.UniqueConstraint(
                fields=["recruitment_case", "assessment_stage"],
                condition=models.Q(outcome="pending"),
                name="one_pending_attendance_exception_per_case_stage",
            ),
        ]

    def clean(self):
        errors = {}
        if self.outcome != self.Outcome.PENDING:
            if not self.decided_by_id:
                errors["decided_by"] = "A resolved absence must record who decided it."
            if not (self.decision_reason or "").strip():
                errors["decision_reason"] = "Record why this outcome was chosen."
        elif self.decided_by_id or self.decided_at:
            errors["decided_at"] = "A pending absence cannot carry decision details."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.recorded_by_id:
            self.recorded_by_role = self.recorded_by.role
        if self.decided_by_id:
            self.decided_by_role = self.decided_by.role
        else:
            self.decided_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_pending(self):
        return self.outcome == self.Outcome.PENDING

    @property
    def has_letter_of_intent(self):
        return self.letter_of_intent_id is not None

    def __str__(self):
        return (
            f"{self.application.reference_label} {self.get_assessment_stage_display()} "
            f"absence ({self.get_outcome_display()})"
        )


class InterviewFallbackRating(TimestampedModel):
    """SL-03/SL-07 — one HRMPSB member's paper rating, encoded by the support office.

    A board that rated on paper still rated: each sheet belongs to a named member and
    carries a number. Storing only the scan made three versions of one sheet look like
    three panel members and left the interview average blank, so a candidate could be
    ranked and recommended with no score behind 40% of the CAR. This row is the encoded
    equivalent of an ``InterviewRating`` — same rater identity, same numeric result, same
    0-100 and justification rules — with the retained scan attached as evidence."""

    interview_session = models.ForeignKey(
        InterviewSession,
        on_delete=models.CASCADE,
        related_name="fallback_ratings",
    )
    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="interview_fallback_ratings",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="interview_fallback_ratings",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    rated_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="fallback_interview_ratings",
    )
    rated_by_role = models.CharField(max_length=40, blank=True)
    encoded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="encoded_fallback_interview_ratings",
    )
    encoded_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    rating_score = models.DecimalField(max_digits=5, decimal_places=2)
    rating_notes = models.TextField(blank=True)
    justification = models.TextField(blank=True)
    remarks = models.TextField(blank=True)
    evidence_item = models.ForeignKey(
        "EvidenceVaultItem",
        on_delete=models.PROTECT,
        related_name="interview_fallback_ratings",
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["interview_session", "rated_by"],
                name="unique_fallback_rating_per_session_rater",
            ),
            models.CheckConstraint(
                condition=models.Q(rating_score__isnull=True) | models.Q(rating_score__gte=0, rating_score__lte=100),
                name="fallback_rating_score_0_100",
            ),
        ]

    def clean(self):
        errors = {}
        allowed_roles = {
            RecruitmentCase.Stage.HRM_CHIEF_REVIEW: RecruitmentUser.Role.HRM_CHIEF,
            RecruitmentCase.Stage.HRMPSB_REVIEW: RecruitmentUser.Role.HRMPSB_MEMBER,
        }
        if self.interview_session_id and self.interview_session.is_finalized:
            errors["interview_session"] = (
                "Finalized interview sessions cannot accept additional rating changes."
            )
        if self.review_stage not in allowed_roles:
            errors["review_stage"] = (
                "Paper rating sheets are only supported during HRM Chief or HRMPSB "
                "review stages."
            )
        elif self.rated_by.role != allowed_roles[self.review_stage]:
            errors["rated_by"] = (
                "A paper rating sheet must name the panel member who signed it."
            )
        # The same member cannot rate twice through two doors: one digital rating and one
        # paper sheet would count as two raters toward the quorum.
        if (
            self.interview_session_id
            and self.rated_by_id
            and InterviewRating.objects.filter(
                interview_session_id=self.interview_session_id,
                rated_by_id=self.rated_by_id,
            ).exists()
        ):
            errors["rated_by"] = (
                "This member already recorded a rating for this interview online."
            )
        try:
            score = Decimal(str(self.rating_score))
        except (InvalidOperation, TypeError):
            score = None
        if score is None or score < 0 or score > 100:
            errors["rating_score"] = "Interview ratings must be between 0 and 100."
        if (
            score is not None
            and (score < Decimal("75") or score > Decimal("98"))
            and not self.justification
        ):
            errors["justification"] = (
                "Give a reason when the interview rating is below 75 or above 98."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.application = self.interview_session.application
        self.recruitment_case = self.interview_session.recruitment_case
        self.review_stage = self.interview_session.review_stage
        self.branch = self.interview_session.branch
        self.level = self.interview_session.level
        self.rated_by_role = self.rated_by.role
        self.encoded_by_role = self.encoded_by.role
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.application.reference_label} paper rating by {self.rated_by}"


class CompetencyRatingTemplate(TimestampedModel):
    """Per-vacancy interview rating sheet the Secretariat composes at the interview
    stage. Holds the scale and the competencies (Core / Organizational / Technical)
    that the HRMPSB members then score online; results normalize to the 0-100 the CAR
    consumes."""

    class Status(models.TextChoices):
        DRAFT = "draft", "Draft"
        PUBLISHED = "published", "Published"
        LOCKED = "locked", "Locked"

    recruitment_entry = models.OneToOneField(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="competency_rating_template",
    )
    created_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="created_competency_rating_templates",
    )
    created_by_role = models.CharField(max_length=40, blank=True)
    scale_min = models.PositiveSmallIntegerField(default=1)
    scale_max = models.PositiveSmallIntegerField(default=4)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.DRAFT)
    instructions = models.TextField(blank=True)
    published_at = models.DateTimeField(blank=True, null=True)
    locked_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        errors = {}
        if self.created_by_id and self.created_by.role not in {
            RecruitmentUser.Role.SECRETARIAT,
            RecruitmentUser.Role.HRM_CHIEF,
        }:
            errors["created_by"] = (
                "Only the Secretariat or HRM Chief may compose the interview rating sheet."
            )
        if self.scale_min < 0:
            errors["scale_min"] = "The scale minimum cannot be negative."
        if self.scale_max <= self.scale_min:
            errors["scale_max"] = "The scale maximum must be greater than the minimum."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.created_by_id:
            self.created_by_role = self.created_by.role
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.status == self.Status.LOCKED

    @property
    def is_editable(self):
        return self.status != self.Status.LOCKED

    @property
    def scale_points(self):
        return list(range(self.scale_min, self.scale_max + 1))

    def __str__(self):
        return f"Interview rating sheet for {self.recruitment_entry.vacancy_label}"


class CompetencyDefinition(TimestampedModel):
    class Group(models.TextChoices):
        CORE = "core", "Core"
        ORGANIZATIONAL = "organizational", "Organizational"
        TECHNICAL = "technical", "Technical"

    template = models.ForeignKey(
        CompetencyRatingTemplate,
        on_delete=models.CASCADE,
        related_name="competencies",
    )
    group = models.CharField(max_length=20, choices=Group.choices)
    name = models.CharField(max_length=255)
    description = models.TextField(blank=True)
    weight = models.DecimalField(max_digits=5, decimal_places=2, default=Decimal("1.00"))
    order = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def clean(self):
        errors = {}
        if not (self.name or "").strip():
            errors["name"] = "Give the competency a name."
        if self.weight is None or self.weight <= 0:
            errors["weight"] = "Competency weight must be greater than zero."
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.get_group_display()}: {self.name}"


class CompetencyScore(TimestampedModel):
    """One HRMPSB rater's raw score for a single competency on the published rating
    sheet. The rater's overall ``InterviewRating.rating_score`` is *computed* from
    these (weighted, normalized to 0-100) — it is never hand-entered."""

    interview_rating = models.ForeignKey(
        InterviewRating,
        on_delete=models.CASCADE,
        related_name="competency_scores",
    )
    competency = models.ForeignKey(
        CompetencyDefinition,
        on_delete=models.CASCADE,
        related_name="scores",
    )
    # Up to two decimals, like 3.25 (HRMU request, December 2026); the range is the
    # sheet's scale, normally 1 to 4.
    score = models.DecimalField(max_digits=4, decimal_places=2)

    class Meta:
        ordering = ["competency__order", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["interview_rating", "competency"],
                name="unique_competency_score_per_rating",
            )
        ]

    def clean(self):
        errors = {}
        template = self.competency.template if self.competency_id else None
        if template is not None and self.score is not None:
            if self.score < template.scale_min or self.score > template.scale_max:
                errors["score"] = (
                    f"Score must be between {template.scale_min} and {template.scale_max}."
                )
        if errors:
            raise ValidationError(errors)

    def __str__(self):
        return f"{self.competency.name}: {self.score}"


class StageRecordVersion(TimestampedModel):
    """SL-12 — the finalized state of a stage record, kept before it is reopened for correction.

    Reopening a case used to unlock the envelope and nothing else: the screening, exam, or
    interview record that actually terminalized the case stayed finalized, and every write
    service refused it. The case came back as active workload its handler could neither
    change nor advance.

    Correcting the record in place is now allowed, but never silently. The values as they
    stood at finalization — including the document rows and rater scores that hang off them —
    are copied here first, together with who reopened it and why. Nothing writes this row
    again, so the corrected decision and the one it replaced are both readable, and the file
    shows that a correction happened rather than quietly presenting the second answer as if
    it had always been the first.
    """

    class RecordType(models.TextChoices):
        SCREENING = "screening", "Screening Record"
        EXAM = "exam", "Examination Record"
        INTERVIEW = "interview", "Interview Session"

    class Trigger(models.TextChoices):
        AUTHORIZED_REOPEN = "authorized_reopen", "Authorized Application Reopen"
        APPLICANT_RESUBMISSION = "applicant_resubmission", "Applicant Resubmission"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="stage_record_versions",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="stage_record_versions",
        blank=True,
        null=True,
    )
    record_type = models.CharField(max_length=20, choices=RecordType.choices)
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    # Deliberately a plain id rather than a generic relation: this row must survive
    # unchanged even if the record it describes is later deleted.
    record_id = models.PositiveIntegerField()
    version_number = models.PositiveIntegerField(default=1)
    trigger = models.CharField(
        max_length=30,
        choices=Trigger.choices,
        default=Trigger.AUTHORIZED_REOPEN,
    )
    reopened_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="stage_record_versions",
    )
    reopened_by_role = models.CharField(max_length=40, blank=True)
    reopen_reason = models.TextField(blank=True)
    reopened_at = models.DateTimeField(default=timezone.now)
    snapshot = models.JSONField(default=dict)

    class Meta:
        ordering = ["-reopened_at", "-id"]
        constraints = [
            models.UniqueConstraint(
                fields=["record_type", "record_id", "version_number"],
                name="unique_stage_record_version",
            )
        ]

    def clean(self):
        errors = {}
        if not self.snapshot:
            errors["snapshot"] = "A stage record version must preserve the finalized values."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.reopened_by_id and not self.reopened_by_role:
            self.reopened_by_role = self.reopened_by.role
        super().save(*args, **kwargs)

    @property
    def record_type_label(self):
        return self.RecordType(self.record_type).label

    # The snapshot fields a reviewer actually asks about, in reading order. Storing every
    # field is right for the archive; showing every field would bury the verdict, so the
    # surface is curated. (field, label, choices-enum-or-None)
    SUMMARY_FIELDS = {
        RecordType.SCREENING: (
            ("qualification_outcome", "Qualification", ScreeningRecord.QualificationOutcome),
            ("completeness_status", "Documents", ScreeningRecord.CompletenessStatus),
            ("screening_notes", "Screening notes", None),
            ("completeness_notes", "Document remarks", None),
            ("finalized_at", "Finalized", None),
        ),
        RecordType.EXAM: (
            ("exam_status", "Examination", ExamRecord.ExamStatus),
            ("exam_result", "Result", ExamRecord.OverallResult),
            ("exam_score", "Overall score", None),
            ("general_score", "General", None),
            ("technical_score", "Technical", None),
            ("exam_date", "Examination date", None),
            ("exam_notes", "Notes", None),
            ("finalized_at", "Finalized", None),
        ),
        RecordType.INTERVIEW: (
            ("attendance_outcome", "Attendance", AttendanceOutcome),
            ("scheduled_for", "Scheduled for", None),
            ("location", "Location", None),
            ("session_notes", "Session notes", None),
            ("finalized_at", "Finalized", None),
        ),
    }

    @staticmethod
    def _display_value(raw, choices_enum):
        if raw in (None, ""):
            return ""
        if choices_enum is not None:
            return dict(choices_enum.choices).get(raw, raw)
        # Dates and timestamps are archived as ISO strings; render them the way the rest
        # of the case file does rather than as machine text.
        if isinstance(raw, str) and len(raw) >= 10 and raw[4] == "-" and raw[7] == "-":
            try:
                if len(raw) > 10:
                    parsed = datetime.fromisoformat(raw)
                    return timezone.localtime(parsed).strftime("%b %d, %Y %H:%M")
                return date.fromisoformat(raw).strftime("%b %d, %Y")
            except (ValueError, TypeError):
                return raw
        return raw

    @property
    def summary_rows(self):
        """SL-12: the archived values, ready to render.

        The archive is only half the point — an auditor has to be able to READ the answer
        that was replaced, not just know that one existed. Without this the correction
        trail names a version nobody can open."""
        record = (self.snapshot or {}).get("record") or {}
        rows = []
        for field, label, choices_enum in self.SUMMARY_FIELDS.get(self.record_type, ()):
            value = self._display_value(record.get(field), choices_enum)
            if value not in (None, ""):
                rows.append({"label": label, "value": value})
        return rows

    @property
    def child_rows_label(self):
        if self.record_type == self.RecordType.SCREENING:
            return "Document review at the time"
        if self.record_type == self.RecordType.INTERVIEW:
            return "Panel ratings at the time"
        return ""

    @property
    def child_rows(self):
        """The document verdicts or rater scores the archived decision rested on."""
        snapshot = self.snapshot or {}
        if self.record_type == self.RecordType.SCREENING:
            statuses = dict(ScreeningDocumentReview.ReviewStatus.choices)
            return [
                {
                    "name": row.get("requirement_title") or row.get("document_key") or "",
                    "value": statuses.get(row.get("status"), row.get("status") or ""),
                    "note": row.get("remarks") or "",
                }
                for row in snapshot.get("document_reviews") or []
            ]
        if self.record_type == self.RecordType.INTERVIEW:
            roles = dict(RecruitmentUser.Role.choices)
            return [
                {
                    "name": roles.get(row.get("rated_by_role"), row.get("rated_by_role") or "Rater"),
                    "value": row.get("rating_score") or "",
                    "note": row.get("rating_notes") or "",
                }
                for row in snapshot.get("ratings") or []
            ]
        return []

    def __str__(self):
        return (
            f"{self.record_type_label} v{self.version_number} for "
            f"{self.application.reference_label}"
        )


class DeliberationRecord(TimestampedModel):
    class QuorumStatus(models.TextChoices):
        NOT_RECORDED = "not_recorded", "Not Recorded"
        MET = "met", "Met"
        NOT_MET = "not_met", "Not Met"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="deliberation_records",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="deliberation_records",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="deliberation_records",
        blank=True,
        null=True,
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    recorded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_deliberation_records",
    )
    recorded_by_role = models.CharField(max_length=40, blank=True)
    comparative_assessment_report = models.ForeignKey(
        "ComparativeAssessmentReport",
        on_delete=models.PROTECT,
        related_name="deliberation_records",
        blank=True,
        null=True,
    )
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    deliberated_at = models.DateTimeField(default=timezone.now)
    deliberation_minutes = models.TextField()
    recommendation = models.TextField(blank=True)
    decision_support_summary = models.TextField()
    quorum_status = models.CharField(
        max_length=20,
        choices=QuorumStatus.choices,
        default=QuorumStatus.NOT_RECORDED,
    )
    attendance_notes = models.TextField(blank=True)
    ranking_position = models.PositiveIntegerField(blank=True, null=True)
    ranking_notes = models.TextField(blank=True)
    consolidated_snapshot = models.JSONField(default=dict, blank=True)
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_deliberation_records",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["review_stage", "deliberated_at", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["application", "review_stage"],
                name="unique_deliberation_record_per_application_stage",
            )
        ]

    def clean(self):
        errors = {}
        expected_roles = {
            PositionPosting.Branch.COS: (
                RecruitmentCase.Stage.HRM_CHIEF_REVIEW,
                RecruitmentUser.Role.HRM_CHIEF,
            ),
            PositionPosting.Branch.PLANTILLA: (
                RecruitmentCase.Stage.HRMPSB_REVIEW,
                RecruitmentUser.Role.HRMPSB_MEMBER,
            ),
        }
        expected_stage, expected_role = expected_roles.get(self.branch, ("", ""))
        if not self.recruitment_case_id:
            errors["recruitment_case"] = "Deliberation records must be linked to an application."
        elif self.application_id and self.recruitment_case.application_id != self.application_id:
            errors["recruitment_case"] = (
                "Deliberation records must stay linked to their own application."
            )
        if not self.recruitment_entry_id:
            errors["recruitment_entry"] = "Deliberation records must reference the vacancy of the application."
        elif self.application_id and self.recruitment_entry_id != self.application.position_id:
            errors["recruitment_entry"] = (
                "Deliberation records must stay linked to the vacancy of the same application."
            )
        if expected_stage and self.review_stage != expected_stage:
            errors["review_stage"] = (
                "Deliberation is only supported during the HRM Chief review stage for COS or "
                "the HRMPSB review stage for Plantilla."
            )
        if expected_role and self.recorded_by.role != expected_role:
            errors["recorded_by"] = "Only the authorized decision-support handler may record deliberation minutes."
        if self.branch == PositionPosting.Branch.PLANTILLA and self.comparative_assessment_report_id:
            if self.comparative_assessment_report.recruitment_entry_id != self.recruitment_entry_id:
                errors["comparative_assessment_report"] = (
                    "HRMPSB deliberation must reference the CAR draft for the same vacancy."
                )
            elif self.comparative_assessment_report.is_finalized:
                errors["comparative_assessment_report"] = (
                    "HRMPSB deliberation must reference a CAR draft, not a finalized CAR."
                )
        if self.branch == PositionPosting.Branch.PLANTILLA and self.is_finalized:
            if not self.comparative_assessment_report_id:
                errors["comparative_assessment_report"] = (
                    "Finalize the HRMPSB recommendation only after a CAR draft has been prepared."
                )
            if not self.recommendation:
                errors["recommendation"] = "Record the HRMPSB recommendation before finalizing."
            if self.quorum_status != self.QuorumStatus.MET:
                errors["quorum_status"] = "Record a met quorum before finalizing the HRMPSB recommendation."
            if not self.attendance_notes:
                errors["attendance_notes"] = "Record HRMPSB attendance before finalizing."
        if self.ranking_position is not None and self.ranking_position < 1:
            errors["ranking_position"] = "Ranking position must be a positive whole number."
        if self.is_finalized and not self.consolidated_snapshot:
            errors["consolidated_snapshot"] = "Finalized deliberation records must preserve the consolidated source snapshot."
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = "Finalized deliberation records must record the finalizing user."
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = "Draft deliberation records cannot include finalization details."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.application.branch
        self.level = self.application.level
        self.recruitment_entry = self.application.position
        self.recorded_by_role = self.recorded_by.role
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.is_finalized

    def __str__(self):
        return f"{self.application.reference_label} {self.review_stage} deliberation"


class CosSelectionRound(TimestampedModel):
    """SL-02 — one need-based COS selection cycle.

    A continuous ("open pool") COS vacancy accumulates candidates: people apply, are
    screened, and the waiting ones are examined and interviewed together. When the office
    actually needs to hire, it opens a
    *round*: the then-eligible candidates are snapshotted as its members, the round may
    fill ``slot_count`` positions, and resolving it touches only that snapshot. Candidates
    the round did not pick stay in the pool for the next one — the client's own practice
    ("tine-take namin for pooling para matawagan sila kapag may nag-open na slot"), and the
    reason one permanent pick must not be allowed to decide people who applied later.

    One-batch COS vacancies get exactly one round, and the candidates it does not pick are
    closed as not selected, as before. An open pool may also get its round implicitly with
    the pick (one slot), so the common case stays one click.
    """

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Resolved"
        CLOSED_SHORT = "closed_short", "Closed short"

    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="cos_selection_rounds",
    )
    round_number = models.PositiveIntegerField(default=1)
    slot_count = models.PositiveSmallIntegerField(default=1)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.OPEN)
    opened_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="opened_cos_selection_rounds",
    )
    opened_by_role = models.CharField(max_length=40, blank=True)
    resolved_at = models.DateTimeField(blank=True, null=True)
    resolved_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="resolved_cos_selection_rounds",
        blank=True,
        null=True,
    )
    closed_short_reason = models.TextField(blank=True)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["recruitment_entry_id", "-round_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["recruitment_entry", "round_number"],
                name="unique_cos_selection_round_per_entry",
            ),
            models.UniqueConstraint(
                fields=["recruitment_entry"],
                condition=models.Q(status="open"),
                name="one_open_cos_selection_round_per_entry",
            ),
        ]

    def clean(self):
        if self.recruitment_entry.branch != PositionPosting.Branch.COS:
            raise ValidationError(
                {"recruitment_entry": "COS selection rounds are only for COS vacancies."}
            )
        if not self.slot_count:
            raise ValidationError({"slot_count": "A round must be able to fill at least one slot."})

    def save(self, *args, **kwargs):
        if self.opened_by_id:
            self.opened_by_role = self.opened_by.role
        super().save(*args, **kwargs)

    @property
    def is_open(self):
        return self.status == self.Status.OPEN

    @property
    def is_resolved(self):
        return self.status == self.Status.RESOLVED

    @property
    def label(self):
        return f"Round {self.round_number}"

    def __str__(self):
        return f"{self.recruitment_entry.vacancy_label} COS selection round {self.round_number}"


class CosSelectionRoundMember(TimestampedModel):
    """SL-02 — the frozen membership of one COS selection round.

    Snapshotted when the round opens, so the population a pick resolves is a recorded fact
    rather than a query re-run later against a moving pool. ``snapshot`` keeps the scores
    the candidate carried at that moment, for the record."""

    selection_round = models.ForeignKey(
        CosSelectionRound,
        on_delete=models.CASCADE,
        related_name="members",
    )
    recruitment_case = models.ForeignKey(
        "RecruitmentCase",
        on_delete=models.PROTECT,
        related_name="cos_selection_round_memberships",
    )
    snapshot = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["selection_round_id", "recruitment_case_id"]
        constraints = [
            models.UniqueConstraint(
                fields=["selection_round", "recruitment_case"],
                name="unique_cos_round_member",
            ),
        ]

    def __str__(self):
        return f"{self.selection_round} member {self.recruitment_case_id}"


class CosVacancyDeliberation(TimestampedModel):
    """The COS decision: the deliberation pick for one selection round (spec §6.3). The
    end-user + HRMO deliberate off-system and the HRM Chief records the chosen applicant +
    notes here. Replaces the per-application DeliberationRecord for the COS branch.

    SL-01: finalizing the pick IS the COS selection — the chosen applicant is recorded as
    selected there and then.
    SL-02: the pick belongs to a ``CosSelectionRound`` rather than to the vacancy as a
    whole, so a continuous vacancy can hire more than once and each pick resolves only the
    candidates its own round snapshotted. A round with several slots carries one pick row
    per slot."""

    selection_round = models.ForeignKey(
        CosSelectionRound,
        on_delete=models.CASCADE,
        related_name="picks",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="cos_vacancy_deliberations",
    )
    chosen_case = models.ForeignKey(
        "RecruitmentCase",
        on_delete=models.PROTECT,
        related_name="chosen_in_cos_vacancy_deliberations",
    )
    notes = models.TextField(blank=True)
    recorded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_cos_vacancy_deliberations",
    )
    recorded_by_role = models.CharField(max_length=40, blank=True)
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_cos_vacancy_deliberations",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)
    # SL-14 (COS): SL-01 made the finalized pick the COS selection itself, so voiding one
    # needs the same additive correction model FinalSelection has on the Plantilla side.
    # The pick is never edited back to a draft or deleted — un-finalizing would erase who
    # decided and when (and clean() forbids it outright), so a rescission is a separate
    # flag layered on top, and the replacement is a new pick pointing back through
    # ``supersedes``.
    is_rescinded = models.BooleanField(default=False)
    rescinded_at = models.DateTimeField(blank=True, null=True)
    rescinded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="rescinded_cos_vacancy_deliberations",
        blank=True,
        null=True,
    )
    rescinded_by_role = models.CharField(max_length=40, blank=True)
    rescind_reason = models.TextField(blank=True)
    rescind_reference = models.CharField(max_length=255, blank=True)
    supersedes = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="superseded_by",
        blank=True,
        null=True,
    )

    def clean(self):
        errors = {}
        if self.recruitment_entry.branch != PositionPosting.Branch.COS:
            errors["recruitment_entry"] = "COS deliberation picks are only for COS vacancies."
        if (
            self.chosen_case_id
            and self.recruitment_entry_id
            and self.chosen_case.application.position_id != self.recruitment_entry_id
        ):
            errors["chosen_case"] = "The chosen applicant must be one of this vacancy's candidates."
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = "Finalized COS deliberation picks must record the finalizing user."
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = "Draft COS deliberation picks cannot include finalization details."
        if (
            self.selection_round_id
            and self.recruitment_entry_id
            and self.selection_round.recruitment_entry_id != self.recruitment_entry_id
        ):
            errors["selection_round"] = "The selection round must belong to the same vacancy."
        # SL-14 (COS): a rescission must say who voided it and why, and there must be a
        # recorded selection to void in the first place.
        if self.is_rescinded:
            if not self.is_finalized:
                errors["is_rescinded"] = (
                    "Only a finalized COS deliberation pick can be taken back."
                )
            if not self.rescinded_by_id:
                errors["rescinded_by"] = "Record who took back this COS deliberation pick."
            if not (self.rescind_reason or "").strip():
                errors["rescind_reason"] = "Record why this COS deliberation pick was taken back."
        elif self.rescinded_by_id or self.rescinded_at or self.rescind_reason:
            errors["is_rescinded"] = (
                "Take-back details belong only on a COS deliberation pick that was taken back."
            )
        if errors:
            raise ValidationError(errors)

    class Meta:
        ordering = ["recruitment_entry_id", "-created_at"]
        constraints = [
            # SL-02: one pick per candidate per round. A multi-slot round holds several
            # picks; it can never hold the same candidate twice.
            # SL-14 (COS): scoped to live picks, so a rescinded pick does not bar the same
            # candidate from being picked again in that round — a rescission recorded by
            # mistake has to be correctable, and re-picking the same person is the ordinary
            # way to correct one.
            models.UniqueConstraint(
                fields=["selection_round", "chosen_case"],
                condition=models.Q(is_rescinded=False),
                name="unique_cos_pick_per_round_case",
            ),
        ]

    def save(self, *args, **kwargs):
        if self.recorded_by_id:
            self.recorded_by_role = self.recorded_by.role
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        if self.rescinded_by_id:
            self.rescinded_by_role = self.rescinded_by.role
        elif not self.is_rescinded:
            self.rescinded_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_effective(self):
        """SL-14 (COS): a pick that currently decides the vacancy — finalized and not voided."""
        return self.is_finalized and not self.is_rescinded

    @property
    def is_locked(self):
        # SL-14 (COS): a rescinded pick is no longer authoritative, so it no longer locks
        # anything — the round it belonged to is open again.
        return self.is_finalized and not self.is_rescinded

    def __str__(self):
        state = " (rescinded)" if self.is_rescinded else ""
        return f"{self.recruitment_entry.vacancy_label} COS deliberation pick{state}"


class ApplicationETERating(TimestampedModel):
    """The Secretariat's manual Education/Training/Experience rating for a candidate,
    entered at the CAR stage. Stored per application so it survives CAR draft
    regenerations; the CAR's ETE component uses it when present.

    WF-05: three scored components (0–100 each) with a required one-line basis per
    component. ``rating`` stays the computed weighted sum (branch composition — see
    services.ETE_COMPONENT_WEIGHTS_BY_BRANCH) so the existing CAR read path keeps
    working for old records that only carry the single number."""

    application = models.OneToOneField(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="ete_rating",
    )
    rating = models.DecimalField(max_digits=6, decimal_places=2)
    education_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    training_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    experience_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    education_basis = models.CharField(max_length=255, blank=True)
    training_basis = models.CharField(max_length=255, blank=True)
    experience_basis = models.CharField(max_length=255, blank=True)
    # SL-08A: the QS and the candidate's screened credentials as they stood when this
    # rating was given, so the basis of a past judgement cannot be rewritten by a later
    # QS edit or document resubmission.
    source_facts_snapshot = models.JSONField(default=dict, blank=True)
    recorded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_ete_ratings",
    )
    recorded_by_role = models.CharField(max_length=40, blank=True)

    def clean(self):
        errors = {}
        if self.rating is None or self.rating < 0 or self.rating > 100:
            errors["rating"] = "ETE rating must be between 0 and 100."
        for field_name in ("education_score", "training_score", "experience_score"):
            value = getattr(self, field_name)
            if value is not None and (value < 0 or value > 100):
                errors[field_name] = "ETE component scores must be between 0 and 100."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.recorded_by_id:
            self.recorded_by_role = self.recorded_by.role
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.application.reference_label} ETE {self.rating}"


class ComparativeAssessmentReport(TimestampedModel):
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.CASCADE,
        related_name="comparative_assessment_reports",
    )
    review_stage = models.CharField(max_length=40, choices=RecruitmentCase.Stage.choices)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    generated_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="generated_comparative_assessment_reports",
    )
    generated_by_role = models.CharField(max_length=40, blank=True)
    summary_notes = models.TextField(blank=True)
    quorum_met = models.BooleanField(blank=True, null=True)
    members_present = models.PositiveSmallIntegerField(blank=True, null=True)
    deliberated_on = models.DateField(blank=True, null=True)
    # The HRMPSB board's recommended applicant, recorded on its behalf at CAR finalize
    # (the board deliberates off-system; the secretariat encodes the pick — spec §5.4).
    recommended_case = models.ForeignKey(
        "RecruitmentCase",
        on_delete=models.PROTECT,
        related_name="recommended_in_comparative_assessment_reports",
        blank=True,
        null=True,
    )
    recommends_none = models.BooleanField(default=False)
    recommendation_notes = models.TextField(blank=True)
    consolidated_snapshot = models.JSONField(default=dict, blank=True)
    version_number = models.PositiveIntegerField(default=1)
    evidence_item = models.ForeignKey(
        "EvidenceVaultItem",
        on_delete=models.SET_NULL,
        related_name="comparative_assessment_reports",
        blank=True,
        null=True,
    )
    is_finalized = models.BooleanField(default=False)
    finalized_at = models.DateTimeField(blank=True, null=True)
    finalized_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="finalized_comparative_assessment_reports",
        blank=True,
        null=True,
    )
    finalized_by_role = models.CharField(max_length=40, blank=True)
    is_returned = models.BooleanField(default=False)
    returned_at = models.DateTimeField(blank=True, null=True)
    returned_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="returned_comparative_assessment_reports",
        blank=True,
        null=True,
    )
    returned_by_role = models.CharField(max_length=40, blank=True)
    return_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["review_stage", "-version_number", "-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["recruitment_entry", "review_stage", "version_number"],
                name="unique_car_version_per_entry_stage",
            ),
            models.UniqueConstraint(
                fields=["recruitment_entry", "review_stage"],
                condition=models.Q(is_finalized=True, is_returned=False),
                name="unique_active_finalized_car_per_entry_stage",
            ),
        ]

    @property
    def official_version(self):
        """The version people talk about: 1 for the first finalized CAR of this vacancy and
        stage, 2 after a return and re-finalize. Each "Update draft" also stores a record (and
        its PDF, for the audit trail), so the raw version_number climbs with every draft."""
        if not self.is_finalized:
            return None
        return ComparativeAssessmentReport.objects.filter(
            recruitment_entry_id=self.recruitment_entry_id,
            review_stage=self.review_stage,
            is_finalized=True,
            pk__lte=self.pk,
        ).count()

    def clean(self):
        errors = {}
        # Keep in sync with services.PLANTILLA_CAR_PREPARATION_ROLES_BY_LEVEL.
        # WF-04 (client decision): the Secretariat prepares the CAR for both levels.
        preparation_roles_by_level = {
            PositionPosting.Level.LEVEL_1: {RecruitmentUser.Role.SECRETARIAT},
            PositionPosting.Level.LEVEL_2: {RecruitmentUser.Role.SECRETARIAT},
        }
        allowed_preparation_roles = preparation_roles_by_level.get(
            self.recruitment_entry.level,
            set(),
        )
        if self.recruitment_entry.branch != PositionPosting.Branch.PLANTILLA:
            errors["recruitment_entry"] = (
                "Comparative Assessment Reports are only supported for Plantilla vacancies."
            )
        if self.review_stage != RecruitmentCase.Stage.HRMPSB_REVIEW:
            errors["review_stage"] = (
                "Comparative Assessment Reports are only supported during the HRMPSB review stage."
            )
        if self.generated_by.role not in allowed_preparation_roles:
            errors["generated_by"] = (
                "Only the Secretariat may prepare or update a Comparative Assessment Report."
            )
        if self.version_number < 1:
            errors["version_number"] = "CAR version number must be a positive whole number."
        if self.is_finalized and not self.evidence_item_id:
            errors["evidence_item"] = (
                "Finalized Comparative Assessment Reports must link to the generated PDF file."
            )
        if self.is_finalized and self.recruitment_entry_id:
            finalized_queryset = type(self).objects.filter(
                recruitment_entry_id=self.recruitment_entry_id,
                review_stage=self.review_stage,
                is_finalized=True,
                is_returned=False,
            )
            if self.pk:
                finalized_queryset = finalized_queryset.exclude(pk=self.pk)
            if finalized_queryset.exists():
                errors["is_finalized"] = "Only one finalized CAR is allowed per vacancy."
        if self.evidence_item_id:
            if self.evidence_item.artifact_scope != EvidenceVaultItem.OwnerScope.ENTRY:
                errors["evidence_item"] = (
                    "Comparative Assessment Reports must link to an entry-owned secured file."
                )
            elif self.evidence_item.recruitment_entry_id != self.recruitment_entry_id:
                errors["evidence_item"] = (
                    "The generated CAR file must stay linked to the same vacancy as the report."
                )
        # WF-02: 3–5 members present is the quorum fact. The historical quorum_met field
        # remains for old CAR rows, but new reports derive quorum from this count.
        if self.is_finalized and (
            self.members_present is None or not (3 <= self.members_present <= 5)
        ):
            errors["members_present"] = "Record how many HRMPSB members were present (3–5)."
        if self.is_finalized and not self.deliberated_on:
            # The nullable migration deliberately cannot invent a deliberation date for
            # historical finalized CARs. Keep those existing rows operable (notably for an
            # AA return), while every newly finalized CAR must carry the fact.
            existing_without_date = bool(
                self.pk
                and type(self).objects.filter(
                    pk=self.pk,
                    deliberated_on__isnull=True,
                ).exists()
            )
            if not existing_without_date:
                errors["deliberated_on"] = (
                    "Record the deliberation date before finalizing the CAR."
                )
        if self.recommends_none and self.recommended_case_id:
            errors["recommended_case"] = (
                "A CAR that recommends no candidate cannot also name a recommended applicant."
            )
        if (
            self.is_finalized
            and self.recommends_none
            and not (self.recommendation_notes or "").strip()
        ):
            errors["recommendation_notes"] = (
                "Explain why the board recommends no candidate before finalizing the CAR."
            )
        elif self.is_finalized and not self.recommends_none and not self.recommended_case_id:
            errors["recommended_case"] = (
                "Record the HRMPSB board's recommendation before finalizing the CAR."
            )
        elif (
            self.recommended_case_id
            and self.recruitment_entry_id
            and self.recommended_case.application.position_id != self.recruitment_entry_id
        ):
            errors["recommended_case"] = (
                "The recommended applicant must be one of this vacancy's candidates."
            )
        if self.is_finalized and not self.finalized_by_id:
            errors["finalized_by"] = (
                "Finalized Comparative Assessment Reports must record the finalizing user."
            )
        elif self.is_finalized and self.finalized_by.role not in allowed_preparation_roles:
            errors["finalized_by"] = (
                "Only the Secretariat may finalize a Comparative Assessment Report."
            )
        if not self.is_finalized and (self.finalized_by_id or self.finalized_at):
            errors["finalized_at"] = (
                "Draft Comparative Assessment Reports cannot include finalization details."
            )
        if self.is_returned:
            if not self.is_finalized:
                errors["is_returned"] = "Only finalized Comparative Assessment Reports can be returned."
            if not self.returned_by_id:
                errors["returned_by"] = "Returned CAR records must identify the Appointing Authority."
            elif self.returned_by.role != RecruitmentUser.Role.APPOINTING_AUTHORITY:
                errors["returned_by"] = "Only the Appointing Authority may return a finalized CAR."
            if not self.returned_at:
                errors["returned_at"] = "Returned CAR records must preserve the return timestamp."
            if not (self.return_reason or "").strip():
                errors["return_reason"] = "Record the reason for returning the CAR."
        elif self.returned_by_id or self.returned_at or self.return_reason:
            errors["is_returned"] = "Return details require the CAR to be marked returned."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.branch = self.recruitment_entry.branch
        self.generated_by_role = self.generated_by.role
        if self.finalized_by_id:
            self.finalized_by_role = self.finalized_by.role
        elif not self.is_finalized:
            self.finalized_by_role = ""
        if self.returned_by_id:
            self.returned_by_role = self.returned_by.role
        elif not self.is_returned:
            self.returned_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_locked(self):
        return self.is_finalized

    @property
    def assessment_weights_for_display(self):
        """Return the split preserved with this report.

        CAR versions created before SL2-19 did not carry numeric weights, so
        those historical rows retain the former behaviour and fall back to the
        vacancy's current split.
        """
        snapshot = (self.consolidated_snapshot or {}).get("assessment_weights")
        if isinstance(snapshot, dict):
            try:
                return VacancyAssessmentWeights(
                    recruitment_entry=self.recruitment_entry,
                    ete_weight=Decimal(str(snapshot["ete"])),
                    exam_weight=Decimal(str(snapshot["exam"])),
                    interview_weight=Decimal(str(snapshot["interview"])),
                    exam_general_weight=Decimal(str(snapshot["exam_general"])),
                    exam_technical_weight=Decimal(str(snapshot["exam_technical"])),
                )
            except (InvalidOperation, KeyError, TypeError, ValueError):
                pass
        live_weights = VacancyAssessmentWeights.objects.filter(
            recruitment_entry_id=self.recruitment_entry_id
        ).first()
        if live_weights is not None:
            return live_weights
        return VacancyAssessmentWeights(recruitment_entry=self.recruitment_entry)

    def __str__(self):
        return f"{self.recruitment_entry.vacancy_label} {self.review_stage} CAR v{self.version_number}"


class ComparativeAssessmentReportItem(TimestampedModel):
    report = models.ForeignKey(
        ComparativeAssessmentReport,
        on_delete=models.CASCADE,
        related_name="items",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="comparative_assessment_report_items",
    )
    deliberation_record = models.ForeignKey(
        DeliberationRecord,
        on_delete=models.PROTECT,
        related_name="comparative_assessment_report_items",
        blank=True,
        null=True,
    )
    # SL-03: an unscored candidate carries no rank. Nullable so a draft can hold a row
    # that is still waiting for its ETE rating without the row pretending to be ranked.
    rank_order = models.PositiveIntegerField(blank=True, null=True)
    qualification_outcome = models.CharField(max_length=40, blank=True)
    document_review_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    ete_rating = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    exam_status = models.CharField(max_length=20, blank=True)
    exam_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    interview_average_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    assessment_score = models.DecimalField(max_digits=6, decimal_places=2, blank=True, null=True)
    preliminary_rank_order = models.PositiveIntegerField(blank=True, null=True)
    recommendation = models.TextField(blank=True)
    decision_support_summary = models.TextField(blank=True)
    ranking_notes = models.TextField(blank=True)

    class Meta:
        ordering = ["rank_order", "created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["report", "recruitment_case"],
                name="unique_car_item_per_report_case",
            ),
            # SL-08: no unique constraint on rank_order. Under competition ranking equal
            # assessment scores share a rank (1, 2, 2, 4), so two rows legitimately carry
            # the same ordinal. Forcing uniqueness is what made an arbitrary case number
            # the tie-breaker.
        ]

    def clean(self):
        errors = {}
        if (
            self.report_id
            and self.recruitment_case_id
            and self.recruitment_case.application.position_id != self.report.recruitment_entry_id
        ):
            errors["recruitment_case"] = (
                "CAR items must stay linked to an application from the same vacancy as the report."
            )
        if (
            self.deliberation_record_id
            and self.recruitment_case_id
            and self.deliberation_record.recruitment_case_id != self.recruitment_case_id
        ):
            errors["deliberation_record"] = (
                "CAR items must stay linked to the same application as the deliberation record."
            )
        if self.rank_order is not None and self.rank_order < 1:
            errors["rank_order"] = "CAR rank order must be a positive whole number."
        if self.preliminary_rank_order is not None and self.preliminary_rank_order < 1:
            errors["preliminary_rank_order"] = "Preliminary rank must be a positive whole number."
        score_fields = {
            "document_review_score": self.document_review_score,
            "exam_score": self.exam_score,
            "interview_average_score": self.interview_average_score,
            "assessment_score": self.assessment_score,
        }
        for field_name, value in score_fields.items():
            if value is not None and (value < 0 or value > 100):
                errors[field_name] = "CAR assessment scores must be between 0 and 100."
        # SL-03: a rank is a claim about merit, so it needs a score behind it, and a
        # finalized report must carry every component of the formula for every row.
        if self.rank_order is not None and self.assessment_score is None:
            errors["rank_order"] = (
                "A candidate with no computed assessment score cannot be ranked."
            )
        if self.report_id and self.report.is_finalized:
            missing = [
                label
                for value, label in (
                    (self.ete_rating or self.document_review_score, "ETE"),
                    (self.exam_score, "examination"),
                    (self.interview_average_score, "interview"),
                    (self.assessment_score, "overall score"),
                )
                if value is None
            ]
            if missing:
                errors["assessment_score"] = (
                    "A finalized CAR row must carry every component of the formula. "
                    f"Missing: {', '.join(missing)}."
                )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.recruitment_case_id and self.deliberation_record_id:
            self.recruitment_case = self.deliberation_record.recruitment_case
        super().save(*args, **kwargs)

    @property
    def application(self):
        return self.recruitment_case.application

    @property
    def shares_rank(self):
        """SL-08: whether another candidate holds this same rank — i.e. their totals are
        equal. Surfaced so a shared ordinal reads as the tie it is instead of looking like
        a duplicate."""
        if self.rank_order is None:
            return False
        return (
            type(self)
            .objects.filter(report_id=self.report_id, rank_order=self.rank_order)
            .exclude(pk=self.pk)
            .exists()
        )

    def __str__(self):
        return f"{self.report} #{self.rank_order}"


class FinalSelection(TimestampedModel):
    """The Appointing Authority's recorded selection for a Plantilla vacancy.

    December 2026 (HRMU): the Appointing Authority may select anyone who applied for the
    vacancy, with no exception, and writes the reason whenever the pick is not the board's
    recommendation. A ranked pick points at its CAR row (``selected_item``); a pick who is
    not ranked on the CAR has no row to point at, so ``selected_item`` is empty and
    ``selected_prior_state`` keeps where that application stood, for taking the selection
    back. "Deep selection" (a tick box for a pick outside the top five) is gone: the two
    old columns stay for the records made before, and ``deep_selection_justification`` now
    holds the written reason for any pick.

    SL-14: strongly controlled, but not immutable-with-no-way-back. A clerical mis-click,
    or the selected person withdrawing before appointment, still needs a correction model —
    "immutable with no superseding record" turns a mistake into the official truth. A
    selection can therefore be *rescinded*: the original row is never edited or deleted,
    and the replacement decision is a new row that links back to what it supersedes."""

    comparative_assessment_report = models.ForeignKey(
        ComparativeAssessmentReport,
        on_delete=models.PROTECT,
        related_name="final_selections",
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="final_selections",
    )
    selected_item = models.ForeignKey(
        ComparativeAssessmentReportItem,
        on_delete=models.PROTECT,
        related_name="final_selections",
        blank=True,
        null=True,
    )
    selected_application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.PROTECT,
        related_name="final_selections_as_selected",
    )
    selected_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.PROTECT,
        related_name="final_selections_as_selected",
    )
    decided_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_final_selections",
    )
    decided_by_role = models.CharField(max_length=40, blank=True)
    is_deep_selection = models.BooleanField(default=False)
    deep_selection_justification = models.TextField(blank=True)
    decision_notes = models.TextField()
    car_snapshot = models.JSONField(default=dict, blank=True)
    # Where an applicant who is not ranked on the CAR stood before being selected.
    selected_prior_state = models.JSONField(default=dict, blank=True)
    decided_at = models.DateTimeField(default=timezone.now)
    # SL-14: rescission. The original values are never touched — only these fields are set,
    # and the replacement decision is a separate row pointing back through ``supersedes``.
    is_rescinded = models.BooleanField(default=False)
    rescinded_at = models.DateTimeField(blank=True, null=True)
    rescinded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="rescinded_final_selections",
        blank=True,
        null=True,
    )
    rescinded_by_role = models.CharField(max_length=40, blank=True)
    rescind_reason = models.TextField(blank=True)
    rescind_reference = models.CharField(max_length=255, blank=True)
    supersedes = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="superseded_by",
        blank=True,
        null=True,
    )

    class Meta:
        ordering = ["-decided_at", "-created_at"]
        constraints = [
            # SL-14: exactly one *currently effective* selection per vacancy. Rescinded
            # rows stay in place as history, which is the whole point of the mechanism.
            models.UniqueConstraint(
                fields=["recruitment_entry"],
                condition=models.Q(is_rescinded=False),
                name="unique_final_selection_per_entry",
            )
        ]

    def clean(self):
        errors = {}
        if self.recruitment_entry_id and self.recruitment_entry.branch != PositionPosting.Branch.PLANTILLA:
            errors["recruitment_entry"] = "Final selection from CAR is only supported for Plantilla vacancies."
        if self.comparative_assessment_report_id:
            if self.comparative_assessment_report.recruitment_entry_id != self.recruitment_entry_id:
                errors["comparative_assessment_report"] = (
                    "Final selection must use the finalized CAR for the same vacancy."
                )
            if not self.comparative_assessment_report.is_finalized:
                errors["comparative_assessment_report"] = "Final selection requires a finalized CAR."
            if self.comparative_assessment_report.is_returned:
                errors["comparative_assessment_report"] = (
                    "Returned CAR records must be reassessed before final selection."
                )
        if self.selected_item_id:
            if (
                self.comparative_assessment_report_id
                and self.selected_item.report_id != self.comparative_assessment_report_id
            ):
                errors["selected_item"] = "Selected applicant must come from the finalized CAR."
            if (
                self.selected_application_id
                and self.selected_item.recruitment_case.application_id != self.selected_application_id
            ):
                errors["selected_application"] = "Selected application must match the selected CAR item."
            if self.selected_case_id and self.selected_item.recruitment_case_id != self.selected_case_id:
                errors["selected_case"] = "Selected application must match the selected CAR item."
        else:
            # A pick who is not ranked on the CAR: any applicant of this vacancy.
            if not self.selected_case_id or not self.selected_application_id:
                errors["selected_case"] = "Choose the applicant to appoint."
            else:
                if self.selected_case.application_id != self.selected_application_id:
                    errors["selected_case"] = "The selected application and its record do not match."
                if self.selected_application.position_id != self.recruitment_entry_id:
                    errors["selected_application"] = (
                        "The selected applicant must have applied for this vacancy."
                    )
                if not (self.deep_selection_justification or "").strip():
                    errors["deep_selection_justification"] = (
                        "This applicant is not ranked on the CAR. Write the reason for the selection."
                    )
        picked_case_id = (
            self.selected_item.recruitment_case_id if self.selected_item_id else self.selected_case_id
        )
        # WF-03: selecting against the board's recommendation (falling back to rank #1 when
        # no recommendation was recorded) requires a written justification for the record.
        if picked_case_id and self.comparative_assessment_report_id:
            report = self.comparative_assessment_report
            recommended_case_id = report.recommended_case_id
            # SL-08: with no recorded recommendation the fallback is the top computed rank,
            # which a tie can share. Picking any member of that band is not a deviation.
            recommended_case_ids = set()
            if not report.recommends_none:
                recommended_case_ids = (
                    {recommended_case_id}
                    if recommended_case_id
                    else set(
                        report.items.filter(rank_order=1)
                        .values_list("recruitment_case_id", flat=True)
                    )
                )
            # SL2-09: a recommendation that has since left the competition does not make
            # every remaining selection a deviation. Filter it out without promoting the
            # next stored rank; the finalized CAR remains unchanged.
            recommended_case_ids -= set(
                report.items.filter(
                    recruitment_case_id__in=recommended_case_ids,
                    recruitment_case__application__status__in={
                        RecruitmentApplication.Status.WITHDRAWN,
                        RecruitmentApplication.Status.VACANCY_CANCELLED,
                    },
                ).values_list("recruitment_case_id", flat=True)
            )
            if (
                (
                    report.recommends_none
                    or (
                        recommended_case_ids
                        and picked_case_id not in recommended_case_ids
                    )
                )
                and not (self.deep_selection_justification or "").strip()
            ):
                errors.setdefault(
                    "deep_selection_justification",
                    "This selection differs from the board's recorded recommendation. "
                    "Record the reason for the official record.",
                )
        if self.decided_by_id and self.decided_by.role != RecruitmentUser.Role.APPOINTING_AUTHORITY:
            errors["decided_by"] = "Only the Appointing Authority may record the final CAR selection."
        if not (self.decision_notes or "").strip():
            errors["decision_notes"] = "Decision notes are required."
        if not self.car_snapshot:
            errors["car_snapshot"] = "Final selection must preserve the CAR snapshot."
        # SL-14: a rescission must carry its own reason and actor. Rescinding without a
        # stated reason would be the same one-way door in the opposite direction.
        if self.is_rescinded:
            if not self.rescinded_by_id:
                errors["rescinded_by"] = "A selection that was taken back must record who took it back."
            if not (self.rescind_reason or "").strip():
                errors["rescind_reason"] = "Record why this selection is being taken back."
        elif self.rescinded_by_id or self.rescinded_at or self.rescind_reason:
            errors["is_rescinded"] = (
                "Take-back details require the selection to be marked as taken back."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.selected_item_id:
            self.selected_application = self.selected_item.application
            self.selected_case = self.selected_item.recruitment_case
        if self.comparative_assessment_report_id:
            self.recruitment_entry = self.comparative_assessment_report.recruitment_entry
        if self.decided_by_id:
            self.decided_by_role = self.decided_by.role
        if self.rescinded_by_id:
            self.rescinded_by_role = self.rescinded_by.role
        elif not self.is_rescinded:
            self.rescinded_by_role = ""
        super().save(*args, **kwargs)

    @property
    def is_effective(self):
        return not self.is_rescinded

    def __str__(self):
        state = " (rescinded)" if self.is_rescinded else ""
        return (
            f"{self.recruitment_entry.vacancy_label} selected "
            f"{self.selected_application.reference_label}{state}"
        )


class FinalDecision(TimestampedModel):
    class Outcome(models.TextChoices):
        SELECTED = "selected", "Selected"
        NOT_SELECTED = "not_selected", "Not Selected"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="final_decisions",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="final_decisions",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="final_decisions",
    )
    review_stage = models.CharField(
        max_length=40,
        choices=RecruitmentCase.Stage.choices,
        default=RecruitmentCase.Stage.APPOINTING_AUTHORITY_REVIEW,
    )
    decided_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="recorded_final_decisions",
    )
    decided_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    decision_outcome = models.CharField(max_length=20, choices=Outcome.choices)
    decision_notes = models.TextField()
    submission_packet_snapshot = models.JSONField(default=dict, blank=True)
    decided_at = models.DateTimeField(default=timezone.now)
    # SL-14 (COS): a COS selection leaves TWO records — the deliberation pick and this
    # decision row — so marking only the pick would leave this one still asserting
    # "Selected". That is not merely a display problem: reopen_recruitment_case reads SELECTED
    # rows here to decide whether a vacancy is decided and who won, so an unmarked row
    # keeps a rescinded winner reopenable and blocks the siblings who genuinely lost.
    # The row is never edited or deleted; it is marked, exactly like the pick.
    is_rescinded = models.BooleanField(default=False)
    rescinded_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-decided_at", "-created_at"]

    def _expected_review_stage_and_decider_role(self):
        branch = self.application.branch if self.application_id else self.branch
        if branch == PositionPosting.Branch.COS:
            return RecruitmentCase.Stage.HRM_CHIEF_REVIEW, RecruitmentUser.Role.HRM_CHIEF
        return RecruitmentCase.Stage.APPOINTING_AUTHORITY_REVIEW, RecruitmentUser.Role.APPOINTING_AUTHORITY

    def clean(self):
        errors = {}
        expected_stage, expected_role = self._expected_review_stage_and_decider_role()
        if self.review_stage != expected_stage:
            expected_stage_label = RecruitmentCase.Stage(expected_stage).label
            errors["review_stage"] = (
                f"Final decisions are only supported during the {expected_stage_label} stage."
            )
        if not self.recruitment_case_id:
            errors["recruitment_case"] = "Final decisions must be linked to the application."
        elif self.application_id and self.recruitment_case.application_id != self.application_id:
            errors["recruitment_case"] = (
                "Final decisions must stay linked to their own application."
            )
        if not self.recruitment_entry_id:
            errors["recruitment_entry"] = (
                "Final decisions must reference the vacancy of the same application."
            )
        elif self.application_id and self.recruitment_entry_id != self.application.position_id:
            errors["recruitment_entry"] = (
                "Final decisions must stay linked to the vacancy of the same application."
            )
        if self.decided_by.role != expected_role:
            expected_role_label = RecruitmentUser.Role(expected_role).label
            errors["decided_by"] = f"Only the {expected_role_label} may record this final decision."
        if not self.submission_packet_snapshot:
            errors["submission_packet_snapshot"] = (
                "Final decisions must preserve the submission packet snapshot."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        self.recruitment_case = getattr(self.application, "case", None)
        self.recruitment_entry = self.application.position
        self.branch = self.application.branch
        self.level = self.application.level
        self.review_stage, _ = self._expected_review_stage_and_decider_role()
        self.decided_by_role = self.decided_by.role
        super().save(*args, **kwargs)

    @property
    def is_selected(self):
        return self.decision_outcome == self.Outcome.SELECTED

    def __str__(self):
        return f"{self.application.reference_label} {self.get_decision_outcome_display()}"


class NotificationLog(TimestampedModel):
    class NotificationType(models.TextChoices):
        SUBMISSION_ACKNOWLEDGMENT = "submission_acknowledgment", "Application received"
        SELECTED_APPLICANT = "selected_applicant", "Selection result"
        NON_SELECTED_APPLICANT = "non_selected_applicant", "Not-selected result"
        # SL-10: a withdrawal is the applicant's own act. Confirming it with the
        # non-selected template would tell them they were turned down.
        WITHDRAWAL_ACKNOWLEDGEMENT = (
            "withdrawal_acknowledgement",
            "Withdrawal confirmed",
        )
        # A withdrawn application was opened again by the office (December 2026).
        APPLICATION_REOPENED = "application_reopened", "Application opened again"
        # SL-11: the vacancy was cancelled — a neutral notice, not a rejection.
        VACANCY_CANCELLED = "vacancy_cancelled", "Vacancy cancelled"
        SELECTION_UNDER_REVIEW = (
            "selection_under_review",
            "Selection under review",
        )
        APPLICANT_CONTACT_UPDATED = (
            "applicant_contact_updated",
            "Contact details corrected",
        )
        DOCUMENT_RESUBMISSION_REQUEST = (
            "document_resubmission_request",
            "Documents returned",
        )
        # Round E: the applicant's proof in the inbox that corrected documents arrived.
        DOCUMENT_RESUBMISSION_RECEIVED = (
            "document_resubmission_received",
            "Corrected documents received",
        )
        INTERVIEW_SESSION_SCHEDULED = (
            "interview_session_scheduled",
            "Interview notice to the panel",
        )
        EXAM_INVITATION = "exam_invitation", "Exam invitation"
        APPLICANT_INTERVIEW_NOTICE = (
            "applicant_interview_notice",
            "Interview notice",
        )
        REQUIREMENT_CHECKLIST = "requirement_checklist", "Requirement checklist"
        REMINDER = "reminder", "Reminder"

    class DeliveryChannel(models.TextChoices):
        EMAIL = "email", "Email"

    class DeliveryStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        SENT = "sent", "Sent"
        FAILED = "failed", "Failed"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="notifications",
        blank=True,
        null=True,
    )
    triggered_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="triggered_notifications",
        blank=True,
        null=True,
    )
    triggered_by_role = models.CharField(max_length=40, blank=True)
    notification_type = models.CharField(
        max_length=40,
        choices=NotificationType.choices,
    )
    delivery_channel = models.CharField(
        max_length=20,
        choices=DeliveryChannel.choices,
        default=DeliveryChannel.EMAIL,
    )
    delivery_status = models.CharField(
        max_length=20,
        choices=DeliveryStatus.choices,
        default=DeliveryStatus.PENDING,
    )
    related_status = models.CharField(
        max_length=40,
        choices=RecruitmentApplication.Status.choices,
        blank=True,
    )
    recipient_name = models.CharField(max_length=255, blank=True)
    recipient_email = models.EmailField()
    subject = models.CharField(max_length=255)
    body = models.TextField()
    sent_at = models.DateTimeField(blank=True, null=True)
    failure_details = models.TextField(blank=True)
    metadata = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        if self.triggered_by_id:
            self.triggered_by_role = self.triggered_by.role
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.get_notification_type_display()} to {self.recipient_email}"


class Notification(TimestampedModel):
    class Kind(models.TextChoices):
        CASE_ASSIGNED = "case_assigned", "Application assigned to you"
        CASE_RETURNED = "case_returned", "Application returned to you"
        SCREENING_FINALIZED = "screening_finalized", "Screening finalized"
        RESUBMISSION_RECEIVED = "resubmission_received", "Resubmission received"
        WITHDRAWAL_REQUESTED = "withdrawal_requested", "Applicant asked to withdraw"
        INTERVIEW_SCHEDULED = "interview_scheduled", "Interview session scheduled"
        INTERVIEW_FINALIZED = "interview_finalized", "Interview session finalized"
        # RD-9: exam finalize previously advanced the pool silently in-app.
        EXAM_FINALIZED = "exam_finalized", "Exam finalized"
        # HRMPSB review P2-5: the panel's cases leave its queue when the CAR is finalized.
        CAR_FINALIZED = "car_finalized", "CAR finalized"
        # AA review P2-4: the board is told the outcome of the vacancy it ranked.
        VACANCY_DECIDED = "vacancy_decided", "Vacancy decided"
        # Client fix, December 2026: the final results wait for the memo; the office that
        # sends them is told they are waiting.
        RESULTS_READY = "results_ready", "Results ready to send"
        DEADLINE_APPROACHING = "deadline_approaching", "Deadline approaching"
        # RD-9: an applicant email failed to send — the handler must know, or the
        # office believes the applicant was told when they never were.
        NOTIFICATION_FAILED = "notification_failed", "Applicant email failed to send"

    recipient = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.CASCADE,
        related_name="notifications",
    )
    kind = models.CharField(max_length=40, choices=Kind.choices)
    title = models.CharField(max_length=200)
    body = models.CharField(max_length=400, blank=True)
    related_url = models.CharField(max_length=400, blank=True)
    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="in_app_notifications",
        blank=True,
        null=True,
    )
    read_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(
                fields=["recipient", "read_at", "created_at"],
                name="notif_rec_read_created_idx",
            ),
        ]

    def __str__(self):
        return f"{self.get_kind_display()} for {self.recipient}"


class ResultRelease(TimestampedModel):
    """The office sent a vacancy's held results to the applicants, after posting the memo
    (client decision, December 2026). One row per send; the applications it told point to it."""

    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="result_releases",
    )
    sent_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="result_releases",
    )
    sent_by_role = models.CharField(max_length=40, blank=True)
    memo_posted_on = models.DateField()
    memo_reference = models.CharField(max_length=255, blank=True)
    selected_count = models.PositiveSmallIntegerField(default=0)
    not_selected_count = models.PositiveSmallIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]

    def save(self, *args, **kwargs):
        self.sent_by_role = self.sent_by.role
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Results sent for {self.recruitment_entry.vacancy_label} on {self.created_at:%Y-%m-%d}"


class CompletionRecord(TimestampedModel):
    application = models.OneToOneField(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="completion_record",
    )
    recruitment_case = models.OneToOneField(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="completion_record",
    )
    tracked_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="completion_records",
    )
    tracked_by_role = models.CharField(max_length=40, blank=True)
    branch = models.CharField(max_length=20, choices=PositionPosting.Branch.choices)
    level = models.PositiveSmallIntegerField(choices=PositionPosting.Level.choices)
    completion_reference = models.CharField(max_length=255, blank=True)
    completion_date = models.DateField(blank=True, null=True)
    deadline = models.DateField(blank=True, null=True)
    announcement_reference = models.CharField(max_length=255, blank=True)
    announcement_date = models.DateField(blank=True, null=True)
    remarks = models.TextField(blank=True)
    is_voided = models.BooleanField(default=False)
    voided_at = models.DateTimeField(blank=True, null=True)
    void_reason = models.TextField(blank=True)

    class Meta:
        ordering = ["-updated_at"]

    def clean(self):
        errors = {}
        if (
            self.application_id
            and self.recruitment_case_id
            and self.recruitment_case.application_id != self.application_id
        ):
            errors["recruitment_case"] = "Completion tracking must point to its own application."
        if self.tracked_by.role not in {
            RecruitmentUser.Role.SECRETARIAT,
            RecruitmentUser.Role.HRM_CHIEF,
        }:
            errors["tracked_by"] = "Only Secretariat or HRM Chief may manage completion tracking."
        if self.announcement_date and not self.announcement_reference:
            errors["announcement_reference"] = "Provide an announcement reference when setting an announcement date."
        if self.branch == PositionPosting.Branch.COS and (
            self.announcement_reference or self.announcement_date
        ):
            errors["announcement_reference"] = (
                "Announcement tracking is only supported for Plantilla completion handling."
            )
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if self.recruitment_case_id and not self.application_id:
            self.application = self.recruitment_case.application
        if self.application_id and not self.recruitment_case_id and hasattr(self.application, "case"):
            self.recruitment_case = self.application.case
        self.branch = self.application.branch
        self.level = self.application.level
        self.tracked_by_role = self.tracked_by.role
        super().save(*args, **kwargs)

    @property
    def completion_label(self):
        if self.branch == PositionPosting.Branch.PLANTILLA:
            return "Appointment"
        return "Contract"

    @property
    def has_pending_requirements(self):
        return self.requirements.filter(
            status=CompletionRequirement.RequirementStatus.PENDING
        ).exists()

    @property
    def requirements_ready_for_closure(self):
        return self.requirements.exists() and not self.has_pending_requirements

    @property
    def is_overdue(self):
        """RD-8: the tracked deadline has passed with requirements still pending.
        Surfacing only — what happens on a missed deadline is an office-policy
        question and deliberately not automated. SL-13 keeps it that way: the system
        never forfeits a candidate by timer."""
        return bool(
            self.deadline
            and self.deadline < timezone.localdate()
            and self.has_pending_requirements
        )

    @property
    def days_overdue(self):
        """SL-13: how far past the deadline this record is, so lateness can be stated
        loudly rather than inferred from two dates."""
        if not self.deadline:
            return 0
        elapsed = (timezone.localdate() - self.deadline).days
        return elapsed if elapsed > 0 else 0

    @property
    def deadline_is_historical(self):
        """SL-13: the deadline has passed. An elapsed deadline is evidence of lateness,
        not invalid data — it must stay submittable unchanged."""
        return bool(self.deadline and self.deadline < timezone.localdate())

    @property
    def has_been_extended(self):
        return self.deadline_changes.exists()

    @property
    def has_completion_reference_for_closure(self):
        return bool((self.completion_reference or "").strip())

    @property
    def has_completion_date_for_closure(self):
        return bool(self.completion_date)

    @property
    def ready_for_closure(self):
        return (
            not self.is_voided
            and self.requirements_ready_for_closure
            and self.has_completion_reference_for_closure
            and self.has_completion_date_for_closure
        )

    @property
    def closure_blockers(self):
        blockers = []
        if self.is_voided:
            return [
                "This completion record no longer applies because the selection was taken"
                " back. Record fresh completion tracking after a new selection."
            ]
        completion_label = self.completion_label.lower()
        if not self.requirements.exists():
            blockers.append("Add at least one completion requirement item before closing the application.")
        elif self.has_pending_requirements:
            blockers.append(
                "All completion requirements must be marked completed or not applicable before closing the application."
            )
        if not self.has_completion_reference_for_closure:
            blockers.append(f"Record the {completion_label} reference before closing the application.")
        if not self.has_completion_date_for_closure:
            blockers.append(f"Record the {completion_label} date before closing the application.")
        return blockers

    @property
    def completed_requirement_count(self):
        return self.requirements.exclude(
            status=CompletionRequirement.RequirementStatus.PENDING
        ).count()

    @property
    def total_requirement_count(self):
        return self.requirements.count()

    @property
    def pending_requirement_count(self):
        return self.requirements.filter(
            status=CompletionRequirement.RequirementStatus.PENDING
        ).count()

    def __str__(self):
        return f"{self.completion_label} completion for {self.application.reference_label}"


class CompletionDeadlineChange(TimestampedModel):
    """SL-13 — the immutable trail of completion-deadline extensions.

    Moving a deadline is a deliberate act with consequences for the record, so it is kept
    as its own row rather than folded into the completion record's current value: old date,
    new date, who moved it, when, and why. The original deadline therefore survives every
    later edit, which is what makes "this was completed late" provable."""

    completion_record = models.ForeignKey(
        CompletionRecord,
        on_delete=models.CASCADE,
        related_name="deadline_changes",
    )
    previous_deadline = models.DateField(blank=True, null=True)
    new_deadline = models.DateField(blank=True, null=True)
    changed_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="completion_deadline_changes",
    )
    changed_by_role = models.CharField(max_length=40, blank=True)
    reason = models.TextField()

    class Meta:
        ordering = ["-created_at"]

    def clean(self):
        if not (self.reason or "").strip():
            raise ValidationError({"reason": "Record why the deadline is being changed."})

    def save(self, *args, **kwargs):
        if self.changed_by_id:
            self.changed_by_role = self.changed_by.role
        super().save(*args, **kwargs)

    @property
    def is_extension(self):
        return bool(
            self.previous_deadline
            and self.new_deadline
            and self.new_deadline > self.previous_deadline
        )

    def __str__(self):
        return (
            f"{self.completion_record} deadline "
            f"{self.previous_deadline} -> {self.new_deadline}"
        )


class CompletionRequirement(TimestampedModel):
    class RequirementStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        COMPLETED = "completed", "Completed"
        NOT_APPLICABLE = "not_applicable", "Not Applicable"

    completion_record = models.ForeignKey(
        CompletionRecord,
        on_delete=models.CASCADE,
        related_name="requirements",
    )
    item_label = models.CharField(max_length=255)
    status = models.CharField(
        max_length=20,
        choices=RequirementStatus.choices,
        default=RequirementStatus.PENDING,
    )
    notes = models.TextField(blank=True)
    display_order = models.PositiveSmallIntegerField(default=0)
    # SL-13: when the item was actually satisfied. Recorded so a late-but-valid submission
    # can be marked complete against the ORIGINAL deadline — the previous shape forced
    # staff to move the deadline forward, erasing the evidence that it was late.
    completed_on = models.DateField(blank=True, null=True)

    class Meta:
        ordering = ["display_order", "created_at"]

    def clean(self):
        if not self.item_label.strip():
            raise ValidationError({"item_label": "Requirement item label is required."})

    def save(self, *args, **kwargs):
        self.item_label = self.item_label.strip()
        # Stamp the completion date the first time the item is marked complete, and clear
        # it if the item goes back to pending, so the date always means what it says.
        if self.status == self.RequirementStatus.COMPLETED and not self.completed_on:
            self.completed_on = timezone.localdate()
        elif self.status == self.RequirementStatus.PENDING:
            self.completed_on = None
        super().save(*args, **kwargs)

    @property
    def was_completed_late(self):
        """SL-13: satisfied after the deadline that was in force. Derived, so it survives
        any later extension of the deadline."""
        deadline = self.completion_record.deadline
        return bool(
            self.completed_on
            and deadline
            and self.completed_on > deadline
        )

    def __str__(self):
        return f"{self.item_label} ({self.get_status_display()})"


# Media types that are safe to serve with Content-Disposition: inline. Only
# static images and PDFs are allowed so an uploaded file cannot execute active
# content (HTML/SVG/scripts) in the RecruitGuard origin. Everything else stays
# download-only.
INLINE_VIEWABLE_CONTENT_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/gif",
        "image/webp",
        "application/pdf",
    }
)


class EvidenceVaultItem(TimestampedModel):
    class OwnerScope(models.TextChoices):
        APPLICATION = "application", "Application"
        CASE = "case", "Application (office files)"
        ENTRY = "entry", "Vacancy"

    class Stage(models.TextChoices):
        APPLICANT_INTAKE = "applicant_intake", "Applicant Intake"
        SECRETARIAT_REVIEW = RecruitmentCase.Stage.SECRETARIAT_REVIEW, "Secretariat Review"
        HRM_CHIEF_REVIEW = RecruitmentCase.Stage.HRM_CHIEF_REVIEW, "HRM Chief Review"
        HRMPSB_REVIEW = RecruitmentCase.Stage.HRMPSB_REVIEW, "HRMPSB Review"
        APPOINTING_AUTHORITY_REVIEW = (
            RecruitmentCase.Stage.APPOINTING_AUTHORITY_REVIEW,
            "Appointing Authority Review",
        )
        COMPLETION = RecruitmentCase.Stage.COMPLETION, "Completion Tracking"
        CLOSED = RecruitmentCase.Stage.CLOSED, "Closed"

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="evidence_items",
        blank=True,
        null=True,
    )
    recruitment_case = models.ForeignKey(
        RecruitmentCase,
        on_delete=models.CASCADE,
        related_name="evidence_items",
        blank=True,
        null=True,
    )
    recruitment_entry = models.ForeignKey(
        PositionPosting,
        on_delete=models.PROTECT,
        related_name="evidence_items",
        blank=True,
        null=True,
    )
    artifact_scope = models.CharField(
        max_length=20,
        choices=OwnerScope.choices,
        default=OwnerScope.APPLICATION,
    )
    artifact_type = models.CharField(max_length=80, blank=True, default="supporting_document")
    uploaded_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="uploaded_evidence",
    )
    uploaded_by_role = models.CharField(max_length=40, blank=True, default="")
    stage = models.CharField(
        max_length=40,
        choices=Stage.choices,
        default=Stage.APPLICANT_INTAKE,
    )
    label = models.CharField(max_length=150)
    document_key = models.CharField(max_length=150, db_index=True, editable=False, default="")
    version_family = models.UUIDField(default=uuid.uuid4, editable=False, db_index=True)
    version_number = models.PositiveIntegerField(default=1)
    previous_version = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        related_name="next_versions",
        blank=True,
        null=True,
    )
    is_current_version = models.BooleanField(default=True)
    is_archived = models.BooleanField(default=False)
    archive_tag = models.CharField(max_length=255, blank=True)
    archived_at = models.DateTimeField(blank=True, null=True)
    archived_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="archived_evidence",
        blank=True,
        null=True,
    )
    archived_by_role = models.CharField(max_length=40, blank=True, default="")
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=255, blank=True)
    size_bytes = models.PositiveIntegerField()
    digest_algorithm = models.CharField(max_length=20, default="sha256")
    sha256_digest = models.CharField(max_length=64)
    nonce = models.BinaryField()
    ciphertext = models.BinaryField()

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["version_family", "version_number"],
                name="unique_evidence_version_per_family",
            ),
            models.CheckConstraint(
                name="evidence_owner_matches_scope",
                condition=(
                    (
                        models.Q(artifact_scope="application")
                        & models.Q(application__isnull=False)
                        & models.Q(recruitment_case__isnull=True)
                        & models.Q(recruitment_entry__isnull=True)
                    )
                    | (
                        models.Q(artifact_scope="case")
                        & models.Q(application__isnull=True)
                        & models.Q(recruitment_case__isnull=False)
                        & models.Q(recruitment_entry__isnull=True)
                    )
                    | (
                        models.Q(artifact_scope="entry")
                        & models.Q(application__isnull=True)
                        & models.Q(recruitment_case__isnull=True)
                        & models.Q(recruitment_entry__isnull=False)
                    )
                ),
            ),
        ]
        indexes = [
            models.Index(fields=["artifact_scope", "application", "stage", "document_key"]),
            models.Index(fields=["artifact_scope", "recruitment_case", "stage", "document_key"]),
            models.Index(fields=["artifact_scope", "recruitment_entry", "stage", "document_key"]),
            models.Index(fields=["is_archived", "stage"]),
        ]

    @staticmethod
    def build_document_key(label):
        normalized = slugify(label or "")
        return normalized[:150] or f"artifact-{uuid.uuid4().hex[:12]}"

    def owner_signature(self):
        if self.artifact_scope == self.OwnerScope.APPLICATION:
            return self.artifact_scope, self.application_id
        if self.artifact_scope == self.OwnerScope.CASE:
            return self.artifact_scope, self.recruitment_case_id
        return self.artifact_scope, self.recruitment_entry_id

    def clean(self):
        errors = {}
        owner_count = sum(
            bool(owner_id)
            for owner_id in [self.application_id, self.recruitment_case_id, self.recruitment_entry_id]
        )
        if owner_count != 1:
            errors["artifact_scope"] = (
                "Saved files must belong to exactly one owner: an application or a vacancy."
            )
        if self.artifact_scope == self.OwnerScope.APPLICATION and not self.application_id:
            errors["application"] = "Application files must point to an application."
        if self.artifact_scope == self.OwnerScope.CASE and not self.recruitment_case_id:
            errors["recruitment_case"] = "Application files must point to an application."
        if self.artifact_scope == self.OwnerScope.ENTRY and not self.recruitment_entry_id:
            errors["recruitment_entry"] = "Vacancy files must point to a vacancy."
        if self.is_archived and not self.archive_tag.strip():
            errors["archive_tag"] = "Provide an archive label when marking a file as archived."
        if self.previous_version_id:
            if self.previous_version.owner_signature() != self.owner_signature():
                errors["previous_version"] = "Version history must stay within the same file owner scope."
            if self.previous_version.document_key != self.document_key:
                errors["document_key"] = "Version history must stay within the same document key."
            if self.previous_version.artifact_scope != self.artifact_scope:
                errors["artifact_scope"] = "Version history must stay within the same file scope."
            if self.previous_version.version_family != self.version_family:
                errors["version_family"] = "Version history must stay within the same version family."
            if self.previous_version.version_number >= self.version_number:
                errors["version_number"] = "Version number must increase from the previous evidence version."
        if errors:
            raise ValidationError(errors)

    def save(self, *args, **kwargs):
        if not self.document_key:
            self.document_key = self.build_document_key(self.label)
        if self.uploaded_by_id:
            self.uploaded_by_role = self.uploaded_by.role
        if not self.artifact_type:
            self.artifact_type = "supporting_document"
        if self.archived_by_id:
            self.archived_by_role = self.archived_by.role
        elif not self.is_archived:
            self.archived_by_role = ""
        super().save(*args, **kwargs)

    @property
    def version_label(self):
        return f"v{self.version_number}"

    @property
    def is_content_removed(self):
        """The file itself is gone (a clean-up removed it); only this record of it is kept.
        An empty upload still has an encrypted body, so it does not count."""
        return self.size_bytes == 0 and not bytes(self.ciphertext or b"")

    @property
    def owning_application(self):
        if self.application_id:
            return self.application
        if self.recruitment_case_id:
            return self.recruitment_case.application
        return None

    @property
    def owning_case(self):
        return self.recruitment_case

    @property
    def owning_recruitment_entry(self):
        if self.recruitment_entry_id:
            return self.recruitment_entry
        if self.application_id:
            return self.application.position
        if self.recruitment_case_id:
            return self.recruitment_case.application.position
        return None

    @property
    def is_inline_viewable(self):
        """Whether this file may be served with Content-Disposition: inline.

        Only the safe allowlist of static media types (images and PDF) may be
        viewed inline; everything else is download-only so an uploaded file
        cannot execute active content in the RecruitGuard origin.
        """
        normalized = (self.content_type or "").split(";", 1)[0].strip().lower()
        return normalized in INLINE_VIEWABLE_CONTENT_TYPES

    def __str__(self):
        owner = self.owning_application
        if owner is not None:
            owner_label = str(owner)
        else:
            entry = self.owning_recruitment_entry
            owner_label = entry.vacancy_label if entry is not None else f"artifact-{self.pk or 'new'}"
        return f"{owner_label} - {self.label} ({self.version_label})"


class ApplicantDocumentPart(TimestampedModel):
    """One page / file an applicant added to a document requirement before submitting.

    A requirement can take several parts (a 4-page PDS photographed page by page, six
    training certificates). The applicant-facing document that reviewers see is still a
    single EvidenceVaultItem per requirement: one part is stored as-is (so an e-signed PDF
    keeps its signature), several parts are combined into one PDF. Parts are staging data
    for drafts only — they are encrypted like evidence and deleted once the application is
    submitted, so the submitted record lives solely in the Evidence Vault.
    """

    application = models.ForeignKey(
        "RecruitmentApplication",
        on_delete=models.CASCADE,
        related_name="document_parts",
    )
    document_key = models.CharField(max_length=100)
    sort_order = models.PositiveIntegerField(default=0)
    original_filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=255)
    size_bytes = models.PositiveIntegerField()
    sha256_digest = models.CharField(max_length=64)
    nonce = models.BinaryField()
    ciphertext = models.BinaryField()
    # What the form check found in this file, for the PDS and the Work Experience Sheet
    # (recruitment/form_gate.py): {"pages": [...], "page_count": n}. Empty for other
    # documents and for files added before the check existed. Never the words read.
    form_check = models.JSONField(default=dict, blank=True)
    # What the name check read in this file (recruitment/name_gate.py). These are the
    # document's own words, so they are encrypted like the file and go when it goes. Empty
    # for a file added before the check existed.
    name_reading_nonce = models.BinaryField(blank=True, null=True)
    name_reading = models.BinaryField(blank=True, null=True)

    class Meta:
        ordering = ["document_key", "sort_order", "created_at", "pk"]
        indexes = [models.Index(fields=["application", "document_key"])]

    def __str__(self):
        return f"{self.document_key} part {self.sort_order} ({self.original_filename})"


class DocumentFormCheck(TimestampedModel):
    """What the form check found for one applicant document that has an official template
    (the Personal Data Sheet or the Work Experience Sheet), kept when the application or a
    corrected document is sent. The reviewer sees it at screening, and a document reused in
    a later application keeps it. Only the answer is stored, never the words read."""

    class Answer(models.TextChoices):
        RECOGNISED = "recognised", "Recognised"
        YEAR_NOT_CONFIRMED = "year_not_confirmed", "Recognised, version not confirmed"
        NOT_CHECKED = "not_checked", "Not checked: the server has no text reader"
        ACCEPTED_UNREAD = "accepted_unread", "Accepted without a check: could not be read"

    evidence = models.OneToOneField(
        "EvidenceVaultItem",
        on_delete=models.CASCADE,
        related_name="form_check",
    )
    form = models.CharField(max_length=100)
    answer = models.CharField(max_length=30, choices=Answer.choices)
    revision_year = models.CharField(max_length=4, blank=True)
    pages_seen = models.JSONField(default=list, blank=True)
    page_count = models.PositiveIntegerField(default=0)
    read_from = models.CharField(max_length=30, blank=True)
    # Page-by-page findings (title seen, form number seen, year, page number), so a reused
    # document does not have to be read again.
    pages = models.JSONField(default=list, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.form}: {self.get_answer_display()}"


class DocumentNameCheck(TimestampedModel):
    """Whether the applicant's own name was read on a document they sent, kept when the
    application or a corrected document is sent (recruitment/name_gate.py). The reviewer
    sees it at screening. Only the answer is stored, never the words read."""

    class Answer(models.TextChoices):
        SEEN = "seen", "Name read on the file"
        NOT_IN_TYPED_FILE = "not_in_typed_file", "Typed file, and the name is not in it"
        NOT_SEEN = "not_seen", "Name not read on the file"
        CANT_READ = "cant_read", "File could not be read"
        NOT_CHECKED = "not_checked", "Not checked"

    evidence = models.OneToOneField(
        "EvidenceVaultItem",
        on_delete=models.CASCADE,
        related_name="name_check",
    )
    answer = models.CharField(max_length=30, choices=Answer.choices)
    # The applicant was shown this document in the "make sure these are yours" list before
    # sending the application, and ticked that it is theirs.
    confirmed_by_applicant = models.BooleanField(default=False)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.evidence.document_key}: {self.get_answer_display()}"


class ApplicantEmailCode(TimestampedModel):
    """One-time code for "My applications": proves the visitor owns an email address before
    listing every application made with it. Only a hash of the code is stored."""

    email = models.EmailField(unique=True)
    code_hash = models.CharField(max_length=128, blank=True)
    expires_at = models.DateTimeField(blank=True, null=True)
    requested_at = models.DateTimeField(blank=True, null=True)
    attempt_count = models.PositiveSmallIntegerField(default=0)

    def __str__(self):
        return f"My applications code for {self.email}"


class AuditLog(TimestampedModel):
    class Action(models.TextChoices):
        INTERNAL_LOGIN = "internal_login", "Internal Login"
        INTERNAL_LOGIN_FAILED = "internal_login_failed", "Internal Login Failed"
        INTERNAL_LOGIN_LOCKED = "internal_login_locked", "Internal Login Locked"
        INTERNAL_LOGIN_ALERT_SENT = "internal_login_alert_sent", "Internal Login Alert Sent"
        INTERNAL_LOGIN_ALERT_FAILED = "internal_login_alert_failed", "Internal Login Alert Failed"
        INTERNAL_LOGOUT = "internal_logout", "Internal Logout"
        INTERNAL_MFA_SENT = "internal_mfa_sent", "Internal MFA Sent"
        INTERNAL_MFA_RESENT = "internal_mfa_resent", "Internal MFA Resent"
        INTERNAL_MFA_VERIFIED = "internal_mfa_verified", "Internal MFA Verified"
        INTERNAL_MFA_FAILED = "internal_mfa_failed", "Internal MFA Failed"
        INTERNAL_MFA_EXPIRED = "internal_mfa_expired", "Internal MFA Expired"
        INTERNAL_MFA_LOCKED = "internal_mfa_locked", "Internal MFA Locked"
        PASSWORD_CHANGED = "password_changed", "Password Changed"
        PASSWORD_RESET_REQUESTED = "password_reset_requested", "Password Reset Requested"
        PASSWORD_RESET_COMPLETED = "password_reset_completed", "Password Reset Completed"
        INTERNAL_ACCOUNT_CREATED = "internal_account_created", "Internal Account Created"
        INTERNAL_ACCOUNT_UPDATED = "internal_account_updated", "Internal Account Updated"
        INTERNAL_EMAIL_CHANGE_REQUESTED = "internal_email_change_requested", "Internal Email Change Requested"
        INTERNAL_EMAIL_CHANGE_VERIFIED = "internal_email_change_verified", "Internal Email Change Verified"
        INTERNAL_EMAIL_CHANGE_FAILED = "internal_email_change_failed", "Internal Email Change Failed"
        INTERNAL_ACCOUNT_ACTIVATED = "internal_account_activated", "Internal Account Activated"
        INTERNAL_ACCOUNT_DEACTIVATED = "internal_account_deactivated", "Internal Account Deactivated"
        INTERNAL_ROLE_CHANGED = "internal_role_changed", "Internal Role Changed"
        # Round F1: help an internal user sign in, from the account page.
        PASSWORD_RESET_SENT_BY_ADMIN = "password_reset_sent_by_admin", "Password Reset Sent by Admin"
        INTERNAL_ACCOUNT_UNLOCKED = "internal_account_unlocked", "Internal Account Unlocked"
        ASSESSMENT_WEIGHTS_UPDATED = "assessment_weights_updated", "Assessment Weights Updated"
        ASSESSMENT_WEIGHTS_UNLOCKED = "assessment_weights_unlocked", "Assessment Weights Unlocked"
        OFFICE_POLICY_UPDATED = "office_policy_updated", "Office Policy Updated"
        POSITION_CREATED = "position_created", "Position Created"
        POSITION_UPDATED = "position_updated", "Position Updated"
        RECRUITMENT_ENTRY_CREATED = "recruitment_entry_created", "Vacancy Created"
        RECRUITMENT_ENTRY_UPDATED = "recruitment_entry_updated", "Vacancy Updated"
        RECRUITMENT_ENTRY_STATUS_CHANGED = "recruitment_entry_status_changed", "Vacancy Status Changed"
        RECRUITMENT_ENTRY_DEADLINE_CHANGED = "recruitment_entry_deadline_changed", "Vacancy Deadline Changed"
        APPLICATION_CREATED = "application_created", "Application Created"
        APPLICATION_UPDATED = "application_updated", "Application Updated"
        APPLICANT_CONTACT_UPDATED = (
            "applicant_contact_updated",
            "Applicant Contact Updated",
        )
        APPLICATION_OTP_SENT = "application_otp_sent", "Application OTP Sent"
        APPLICATION_DRAFT_REMINDER_SENT = (
            "application_draft_reminder_sent",
            "Unsubmitted Draft Reminder Sent",
        )
        RESUBMISSION_REMINDER_SENT = "resubmission_reminder_sent", "Resubmission Reminder Sent"
        APPLICATION_WITHDRAWAL_REQUESTED = (
            "application_withdrawal_requested",
            "Applicant Asked to Withdraw",
        )
        APPLICATION_OTP_FAILED = "application_otp_failed", "Application OTP Failed"
        APPLICATION_OTP_LOCKED = "application_otp_locked", "Application OTP Locked"
        APPLICATION_OTP_VERIFIED = "application_otp_verified", "Application OTP Verified"
        APPLICATION_SUBMITTED = "application_submitted", "Application Submitted"
        CASE_CREATED = "case_created", "Processing Started"
        CASE_REOPENED = "case_reopened", "Application Reopened"
        STAGE_RECORD_REOPENED = "stage_record_reopened", "Stage Record Reopened for Correction"
        ROUTED = "routed", "Application Routed"
        SCREENING_RECORDED = "screening_recorded", "Screening Recorded"
        SCREENING_FINALIZED = "screening_finalized", "Screening Finalized"
        SCREENING_REOPENED = "screening_reopened", "Screening Reopened"
        EXAM_SCHEDULED = "exam_scheduled", "Exam Scheduled"
        EXAM_RECORDED = "exam_recorded", "Exam Recorded"
        EXAM_FINALIZED = "exam_finalized", "Exam Finalized"
        INTERVIEW_SCHEDULED = "interview_scheduled", "Interview Scheduled"
        INTERVIEW_FINALIZED = "interview_finalized", "Interview Finalized"
        INTERVIEW_RATING_RECORDED = "interview_rating_recorded", "Interview Rating Recorded"
        INTERVIEW_FALLBACK_UPLOADED = "interview_fallback_uploaded", "Paper Rating Sheet Added"
        # Error-proofing (December 2026): ratings saved for a candidate who did not attend.
        INTERVIEW_RATINGS_REMOVED = "interview_ratings_removed", "Interview Ratings Removed"
        DELIBERATION_RECORDED = "deliberation_recorded", "Deliberation Recorded"
        DELIBERATION_FINALIZED = "deliberation_finalized", "Deliberation Finalized"
        COS_SELECTION_ROUND_OPENED = "cos_selection_round_opened", "COS Selection Round Opened"
        COS_SELECTION_ROUND_RESOLVED = "cos_selection_round_resolved", "COS Selection Round Resolved"
        COS_SELECTION_ROUND_CLOSED_SHORT = (
            "cos_selection_round_closed_short",
            "COS Selection Round Closed Short",
        )
        ATTENDANCE_ABSENCE_RECORDED = "attendance_absence_recorded", "Absence Recorded"
        ATTENDANCE_LETTER_RECEIVED = "attendance_letter_received", "Letter of Intent Received"
        ATTENDANCE_ABSENCE_RESOLVED = "attendance_absence_resolved", "Absence Resolved"
        CAR_GENERATED = "car_generated", "Comparative Assessment Report Generated"
        CAR_FINALIZED = "car_finalized", "Comparative Assessment Report Finalized"
        CAR_RETURNED = "car_returned", "Comparative Assessment Report Returned"
        DECISION_RECORDED = "decision_recorded", "Decision Recorded"
        NO_APPOINTMENT_RECORDED = "no_appointment_recorded", "No Appointment Recorded"
        APPLICANT_DISQUALIFIED = "applicant_disqualified", "Applicant Disqualified"
        APPLICATION_WITHDRAWN = "application_withdrawn", "Application Withdrawn"
        RECRUITMENT_ENTRY_CANCELLED = "recruitment_entry_cancelled", "Vacancy Cancelled"
        COMPLETION_DEADLINE_CHANGED = "completion_deadline_changed", "Completion Deadline Changed"
        FINAL_SELECTION_RESCINDED = "final_selection_rescinded", "Selection Taken Back"
        RESULTS_SENT = "results_sent", "Results Sent to Applicants"
        ACCOUNT_PERMISSION_CHANGED = "account_permission_changed", "Account Permission Changed"
        APPLICANT_DETAILS_ERASED = "applicant_details_erased", "Applicant Details Erased"
        OLD_RECORDS_CLEANED = "old_records_cleaned", "Old Records Cleaned Up"
        COMPLETION_RECORDED = "completion_recorded", "Completion Recorded"
        CASE_CLOSED = "case_closed", "Application Closed"
        NOTIFICATION_SENT = "notification_sent", "Notification Sent"
        NOTIFICATION_FAILED = "notification_failed", "Notification Failed"
        NOTIFICATION_RESENT = "notification_resent", "Notification Resent"
        OVERRIDE_GRANTED = "override_granted", "Override Granted"
        OVERRIDE_USED = "override_used", "Override Used"
        EVIDENCE_UPLOADED = "evidence_uploaded", "Evidence Uploaded"
        DOCUMENT_UPLOAD_REFUSED = "document_upload_refused", "Upload Refused by the Form Check"
        APPLICANT_CONFIRMED_FILES = "applicant_confirmed_files", "Applicant Confirmed the Files Are Theirs"
        EVIDENCE_DOWNLOADED = "evidence_downloaded", "Evidence Downloaded"
        EVIDENCE_ARCHIVED = "evidence_archived", "Evidence Archived"
        EVIDENCE_RESTORED = "evidence_restored", "Evidence Restored"
        EVIDENCE_ACCESS_DENIED = "evidence_access_denied", "Evidence Access Denied"
        OWN_APPLICATION_ACCESS_REFUSED = (
            "own_application_access_refused",
            "Own Application Access Refused",
        )
        PROTECTED_RECORD_VIEWED = "protected_record_viewed", "Protected Record Viewed"
        EVIDENCE_VAULT_VIEWED = "evidence_vault_viewed", "Evidence Vault Viewed"
        AUDIT_LOG_VIEWED = "audit_log_viewed", "Audit Log Viewed"
        AUDIT_LOG_ARCHIVED = "audit_log_archived", "Audit Log Archived"
        AUDIT_ARCHIVE_DOWNLOADED = "audit_archive_downloaded", "Audit Archive Downloaded"
        EXPORT_GENERATED = "export_generated", "Export Generated"
        EXPORT_DENIED = "export_denied", "Export Denied"

    SENSITIVE_ACTIONS = {
        Action.CASE_REOPENED,
        # SL-12: overwriting a finalized evaluation, even legitimately.
        Action.STAGE_RECORD_REOPENED,
        # SL-11/SL-14: unwinding a published vacancy or a recorded appointment.
        Action.RECRUITMENT_ENTRY_CANCELLED,
        Action.FINAL_SELECTION_RESCINDED,
        Action.APPLICANT_DISQUALIFIED,
        Action.EXPORT_GENERATED,
        Action.EXPORT_DENIED,
        Action.EVIDENCE_DOWNLOADED,
        Action.EVIDENCE_ACCESS_DENIED,
        Action.OWN_APPLICATION_ACCESS_REFUSED,
        Action.APPLICATION_OTP_FAILED,
        Action.APPLICATION_OTP_LOCKED,
        Action.INTERNAL_EMAIL_CHANGE_FAILED,
        Action.INTERNAL_LOGIN_FAILED,
        Action.INTERNAL_LOGIN_LOCKED,
        Action.INTERNAL_LOGIN_ALERT_FAILED,
        Action.INTERNAL_MFA_FAILED,
        Action.INTERNAL_MFA_LOCKED,
        Action.OVERRIDE_GRANTED,
        Action.OVERRIDE_USED,
        Action.PROTECTED_RECORD_VIEWED,
        Action.EVIDENCE_VAULT_VIEWED,
        Action.AUDIT_LOG_VIEWED,
        Action.AUDIT_LOG_ARCHIVED,
        Action.AUDIT_ARCHIVE_DOWNLOADED,
    }

    application = models.ForeignKey(
        RecruitmentApplication,
        on_delete=models.CASCADE,
        related_name="audit_logs",
        blank=True,
        null=True,
    )
    actor = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="audit_logs",
        blank=True,
        null=True,
    )
    actor_role = models.CharField(max_length=40, blank=True)
    case_reference = models.CharField(max_length=30, blank=True)
    workflow_stage = models.CharField(max_length=40, blank=True)
    action = models.CharField(max_length=50, choices=Action.choices)
    description = models.TextField()
    metadata = models.JSONField(default=dict, blank=True)
    is_sensitive_access = models.BooleanField(default=False)
    # REV-F: hashed tag of the browser session that produced this entry. Every
    # entry stamped with the same tag belongs to the same sign-in, which is
    # what the audit "session view" groups on. Never the raw session key.
    session_tag = models.CharField(max_length=32, blank=True, default="", db_index=True)

    class Meta:
        ordering = ["-created_at"]

    def _infer_workflow_stage(self):
        metadata = self.metadata if isinstance(self.metadata, dict) else {}
        for key in ("to_stage", "case_stage", "review_stage", "stage"):
            value = metadata.get(key)
            if value:
                return value
        if self.application_id:
            case = getattr(self.application, "case", None)
            if case and case.current_stage:
                return case.current_stage
            return self.application.status
        return ""

    def save(self, *args, **kwargs):
        if self.actor_id and not self.actor_role:
            self.actor_role = self.actor.role
        if self.application_id and not self.case_reference:
            self.case_reference = self.application.reference_number or ""
        if not self.workflow_stage:
            self.workflow_stage = self._infer_workflow_stage()
        if self.action in self.SENSITIVE_ACTIONS:
            self.is_sensitive_access = True
        super().save(*args, **kwargs)

    @property
    def application_no(self):
        """The application number as people read it ("2026-0147"); the stored value keeps
        its CASE- prefix (see RecruitmentApplication.case_number_short)."""
        return (self.case_reference or "").removeprefix("CASE-")

    def __str__(self):
        return f"{self.get_action_display()} @ {self.created_at:%Y-%m-%d %H:%M}"


class AuditLogArchive(TimestampedModel):
    """REV-D archival (Option B): aged audit entries exported to an encrypted
    CSV held here — the Secured Files "system archive" category, the one
    secured category the system administrator can download — verified, and
    only then deleted from the live table. The archival act itself is written
    back to the audit log, so a cleanup can never be invisible."""

    cutoff_date = models.DateField()
    range_start = models.DateTimeField()
    range_end = models.DateTimeField()
    entry_count = models.PositiveIntegerField()
    file_name = models.CharField(max_length=150)
    file_size = models.PositiveIntegerField()
    sha256_digest = models.CharField(max_length=64)
    nonce = models.BinaryField()
    ciphertext = models.BinaryField()
    created_by = models.ForeignKey(
        RecruitmentUser,
        on_delete=models.PROTECT,
        related_name="audit_archives",
    )
    created_by_role = models.CharField(max_length=40, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Audit archive {self.file_name} ({self.entry_count} entries)"


# Human-readable labels for each audit action, as shown to reviewers in the
# audit log and evidence views. This is the single source of truth for the
# friendly wording (e.g. "Secured Files Viewed" rather than the stored
# ``evidence_vault_viewed`` code); the template tag renders from it and the
# audit search resolves through it so a search matches what the reviewer sees.
AUDIT_ACTION_DISPLAY_LABELS = {
    AuditLog.Action.INTERNAL_LOGIN: "User Signed In",
    AuditLog.Action.INTERNAL_LOGOUT: "User Signed Out",
    AuditLog.Action.PASSWORD_CHANGED: "Password Changed",
    AuditLog.Action.INTERNAL_ACCOUNT_CREATED: "Internal Account Created",
    AuditLog.Action.INTERNAL_ACCOUNT_UPDATED: "Internal Account Updated",
    AuditLog.Action.INTERNAL_ACCOUNT_ACTIVATED: "Internal Account Activated",
    AuditLog.Action.INTERNAL_ACCOUNT_DEACTIVATED: "Internal Account Deactivated",
    AuditLog.Action.INTERNAL_ROLE_CHANGED: "Internal Role Changed",
    AuditLog.Action.PASSWORD_RESET_SENT_BY_ADMIN: "Password Reset Email Sent",
    AuditLog.Action.INTERNAL_ACCOUNT_UNLOCKED: "Account Unlocked",
    AuditLog.Action.OFFICE_POLICY_UPDATED: "Office Policy Updated",
    AuditLog.Action.POSITION_CREATED: "Position Reference Added",
    AuditLog.Action.POSITION_UPDATED: "Position Reference Updated",
    AuditLog.Action.RECRUITMENT_ENTRY_CREATED: "Vacancy Created",
    AuditLog.Action.RECRUITMENT_ENTRY_UPDATED: "Vacancy Updated",
    AuditLog.Action.RECRUITMENT_ENTRY_STATUS_CHANGED: "Vacancy Status Changed",
    AuditLog.Action.APPLICATION_CREATED: "Application Created",
    AuditLog.Action.APPLICATION_UPDATED: "Application Updated",
    AuditLog.Action.APPLICANT_CONTACT_UPDATED: "Applicant Contact Updated",
    AuditLog.Action.APPLICATION_OTP_SENT: "Verification Code Sent",
    AuditLog.Action.APPLICATION_DRAFT_REMINDER_SENT: "Unsubmitted Draft Reminder Sent",
    AuditLog.Action.RESUBMISSION_REMINDER_SENT: "Resubmission Reminder Sent",
    AuditLog.Action.APPLICATION_WITHDRAWAL_REQUESTED: "Applicant Asked to Withdraw",
    AuditLog.Action.APPLICATION_OTP_VERIFIED: "Email Verified",
    AuditLog.Action.APPLICATION_SUBMITTED: "Application Submitted",
    AuditLog.Action.CASE_CREATED: "Processing Started",
    AuditLog.Action.CASE_REOPENED: "Application Reopened",
    AuditLog.Action.ROUTED: "Application Assigned",
    AuditLog.Action.SCREENING_RECORDED: "Screening Saved",
    AuditLog.Action.SCREENING_FINALIZED: "Screening Finalized",
    AuditLog.Action.SCREENING_REOPENED: "Screening Reopened for Re-verification",
    AuditLog.Action.EXAM_RECORDED: "Exam Saved",
    AuditLog.Action.EXAM_FINALIZED: "Exam Finalized",
    AuditLog.Action.INTERVIEW_SCHEDULED: "Interview Scheduled",
    AuditLog.Action.INTERVIEW_FINALIZED: "Interview Finalized",
    AuditLog.Action.INTERVIEW_RATING_RECORDED: "Interview Rating Saved",
    AuditLog.Action.INTERVIEW_FALLBACK_UPLOADED: "Interview Rating File Uploaded",
    AuditLog.Action.INTERVIEW_RATINGS_REMOVED: "Interview Ratings Removed",
    AuditLog.Action.DELIBERATION_RECORDED: "Deliberation Saved",
    AuditLog.Action.DELIBERATION_FINALIZED: "Deliberation Finalized",
    AuditLog.Action.COS_SELECTION_ROUND_OPENED: "COS Selection Round Opened",
    AuditLog.Action.COS_SELECTION_ROUND_RESOLVED: "COS Selection Round Resolved",
    AuditLog.Action.COS_SELECTION_ROUND_CLOSED_SHORT: "COS Selection Round Closed Short",
    AuditLog.Action.CAR_GENERATED: "Comparative Assessment Report Created",
    AuditLog.Action.CAR_FINALIZED: "Comparative Assessment Report Finalized",
    AuditLog.Action.DECISION_RECORDED: "Decision Saved",
    AuditLog.Action.NO_APPOINTMENT_RECORDED: "No Appointment Recorded",
    AuditLog.Action.RESULTS_SENT: "Results Sent to Applicants",
    AuditLog.Action.ACCOUNT_PERMISSION_CHANGED: "Permission Changed",
    AuditLog.Action.APPLICANT_DETAILS_ERASED: "Applicant Details Erased",
    AuditLog.Action.OLD_RECORDS_CLEANED: "Old Records Cleaned Up",
    AuditLog.Action.COMPLETION_RECORDED: "Completion Saved",
    AuditLog.Action.CASE_CLOSED: "Application Closed",
    AuditLog.Action.NOTIFICATION_SENT: "Notification Sent",
    AuditLog.Action.NOTIFICATION_FAILED: "Notification Failed",
    AuditLog.Action.NOTIFICATION_RESENT: "Notification Resent",
    AuditLog.Action.OVERRIDE_GRANTED: "Special Authorization Recorded",
    AuditLog.Action.OVERRIDE_USED: "Special Authorization Used",
    AuditLog.Action.EVIDENCE_UPLOADED: "File Uploaded",
    AuditLog.Action.DOCUMENT_UPLOAD_REFUSED: "Upload Refused by the Form Check",
    AuditLog.Action.APPLICANT_CONFIRMED_FILES: "Applicant Confirmed the Files Are Theirs",
    AuditLog.Action.EVIDENCE_DOWNLOADED: "File Downloaded",
    AuditLog.Action.EVIDENCE_ARCHIVED: "File Archived",
    AuditLog.Action.EVIDENCE_RESTORED: "File Restored",
    AuditLog.Action.PROTECTED_RECORD_VIEWED: "Protected Record Viewed",
    AuditLog.Action.EVIDENCE_VAULT_VIEWED: "Secured Files Viewed",
    AuditLog.Action.AUDIT_LOG_VIEWED: "Audit Log Viewed",
    AuditLog.Action.AUDIT_LOG_ARCHIVED: "Audit Log Archived",
    AuditLog.Action.AUDIT_ARCHIVE_DOWNLOADED: "Audit Archive Downloaded",
    AuditLog.Action.EXPORT_GENERATED: "Export Created",
}


def audit_action_label(action):
    """Friendly, reviewer-facing label for a stored audit ``action`` code."""
    if not action:
        return "Record Updated"
    return AUDIT_ACTION_DISPLAY_LABELS.get(action, str(action).replace("_", " ").title())


# REV-F: an auditor thinks in categories, not in ~70 internal event names.
# Every action maps to exactly one plain-language category; the filter
# dropdown and the summary strip both read from this map.
AUDIT_ACTION_CATEGORIES = {
    "security": {
        "label": "Sign-ins & security",
        "actions": [
            AuditLog.Action.INTERNAL_LOGIN,
            AuditLog.Action.INTERNAL_LOGIN_FAILED,
            AuditLog.Action.INTERNAL_LOGIN_LOCKED,
            AuditLog.Action.INTERNAL_LOGIN_ALERT_SENT,
            AuditLog.Action.INTERNAL_LOGIN_ALERT_FAILED,
            AuditLog.Action.INTERNAL_LOGOUT,
            AuditLog.Action.INTERNAL_MFA_SENT,
            AuditLog.Action.INTERNAL_MFA_RESENT,
            AuditLog.Action.INTERNAL_MFA_VERIFIED,
            AuditLog.Action.INTERNAL_MFA_FAILED,
            AuditLog.Action.INTERNAL_MFA_EXPIRED,
            AuditLog.Action.INTERNAL_MFA_LOCKED,
            AuditLog.Action.PASSWORD_CHANGED,
            AuditLog.Action.PASSWORD_RESET_REQUESTED,
            AuditLog.Action.PASSWORD_RESET_COMPLETED,
            AuditLog.Action.APPLICATION_OTP_SENT,
            AuditLog.Action.APPLICATION_OTP_FAILED,
            AuditLog.Action.APPLICATION_OTP_LOCKED,
            AuditLog.Action.APPLICATION_OTP_VERIFIED,
            AuditLog.Action.OVERRIDE_GRANTED,
            AuditLog.Action.OVERRIDE_USED,
            AuditLog.Action.PROTECTED_RECORD_VIEWED,
            AuditLog.Action.EVIDENCE_VAULT_VIEWED,
            AuditLog.Action.EVIDENCE_ACCESS_DENIED,
            AuditLog.Action.OWN_APPLICATION_ACCESS_REFUSED,
            AuditLog.Action.AUDIT_LOG_VIEWED,
        ],
    },
    "application": {
        "label": "Application activity",
        "actions": [
            AuditLog.Action.APPLICATION_CREATED,
            AuditLog.Action.APPLICATION_DRAFT_REMINDER_SENT,
            AuditLog.Action.RESUBMISSION_REMINDER_SENT,
            AuditLog.Action.APPLICATION_WITHDRAWAL_REQUESTED,
            AuditLog.Action.APPLICATION_UPDATED,
            AuditLog.Action.APPLICATION_SUBMITTED,
            AuditLog.Action.CASE_CREATED,
            AuditLog.Action.CASE_REOPENED,
            AuditLog.Action.STAGE_RECORD_REOPENED,
            AuditLog.Action.ROUTED,
            AuditLog.Action.SCREENING_RECORDED,
            AuditLog.Action.SCREENING_FINALIZED,
            AuditLog.Action.SCREENING_REOPENED,
            AuditLog.Action.EXAM_SCHEDULED,
            AuditLog.Action.EXAM_RECORDED,
            AuditLog.Action.EXAM_FINALIZED,
            AuditLog.Action.INTERVIEW_SCHEDULED,
            AuditLog.Action.INTERVIEW_FINALIZED,
            AuditLog.Action.INTERVIEW_RATING_RECORDED,
            AuditLog.Action.INTERVIEW_FALLBACK_UPLOADED,
            AuditLog.Action.INTERVIEW_RATINGS_REMOVED,
            AuditLog.Action.DELIBERATION_RECORDED,
            AuditLog.Action.DELIBERATION_FINALIZED,
            AuditLog.Action.COS_SELECTION_ROUND_OPENED,
            AuditLog.Action.COS_SELECTION_ROUND_RESOLVED,
            AuditLog.Action.COS_SELECTION_ROUND_CLOSED_SHORT,
            AuditLog.Action.ATTENDANCE_ABSENCE_RECORDED,
            AuditLog.Action.ATTENDANCE_LETTER_RECEIVED,
            AuditLog.Action.ATTENDANCE_ABSENCE_RESOLVED,
            AuditLog.Action.CAR_GENERATED,
            AuditLog.Action.CAR_FINALIZED,
            AuditLog.Action.CAR_RETURNED,
            AuditLog.Action.DECISION_RECORDED,
            AuditLog.Action.NO_APPOINTMENT_RECORDED,
            AuditLog.Action.APPLICANT_DISQUALIFIED,
            AuditLog.Action.APPLICATION_WITHDRAWN,
            AuditLog.Action.RECRUITMENT_ENTRY_CANCELLED,
            AuditLog.Action.COMPLETION_RECORDED,
            AuditLog.Action.COMPLETION_DEADLINE_CHANGED,
            AuditLog.Action.FINAL_SELECTION_RESCINDED,
            AuditLog.Action.RESULTS_SENT,
            AuditLog.Action.CASE_CLOSED,
        ],
    },
    "files": {
        "label": "Documents & files",
        "actions": [
            AuditLog.Action.EVIDENCE_UPLOADED,
            AuditLog.Action.DOCUMENT_UPLOAD_REFUSED,
            AuditLog.Action.APPLICANT_CONFIRMED_FILES,
            AuditLog.Action.EVIDENCE_DOWNLOADED,
            AuditLog.Action.EVIDENCE_ARCHIVED,
            AuditLog.Action.EVIDENCE_RESTORED,
        ],
    },
    "emails": {
        "label": "Emails",
        "actions": [
            AuditLog.Action.NOTIFICATION_SENT,
            AuditLog.Action.NOTIFICATION_FAILED,
            AuditLog.Action.NOTIFICATION_RESENT,
        ],
    },
    "accounts": {
        "label": "Accounts & configuration",
        "actions": [
            AuditLog.Action.INTERNAL_ACCOUNT_CREATED,
            AuditLog.Action.INTERNAL_ACCOUNT_UPDATED,
            AuditLog.Action.INTERNAL_EMAIL_CHANGE_REQUESTED,
            AuditLog.Action.INTERNAL_EMAIL_CHANGE_VERIFIED,
            AuditLog.Action.INTERNAL_EMAIL_CHANGE_FAILED,
            AuditLog.Action.INTERNAL_ACCOUNT_ACTIVATED,
            AuditLog.Action.INTERNAL_ACCOUNT_DEACTIVATED,
            AuditLog.Action.INTERNAL_ROLE_CHANGED,
            AuditLog.Action.ACCOUNT_PERMISSION_CHANGED,
            AuditLog.Action.PASSWORD_RESET_SENT_BY_ADMIN,
            AuditLog.Action.INTERNAL_ACCOUNT_UNLOCKED,
            AuditLog.Action.ASSESSMENT_WEIGHTS_UPDATED,
            AuditLog.Action.ASSESSMENT_WEIGHTS_UNLOCKED,
            AuditLog.Action.OFFICE_POLICY_UPDATED,
            AuditLog.Action.POSITION_CREATED,
            AuditLog.Action.POSITION_UPDATED,
            AuditLog.Action.RECRUITMENT_ENTRY_CREATED,
            AuditLog.Action.RECRUITMENT_ENTRY_UPDATED,
            AuditLog.Action.RECRUITMENT_ENTRY_STATUS_CHANGED,
            AuditLog.Action.RECRUITMENT_ENTRY_DEADLINE_CHANGED,
            AuditLog.Action.APPLICANT_CONTACT_UPDATED,
        ],
    },
    "exports": {
        "label": "Exports, archives & clean-up",
        "actions": [
            AuditLog.Action.EXPORT_GENERATED,
            AuditLog.Action.EXPORT_DENIED,
            AuditLog.Action.AUDIT_LOG_ARCHIVED,
            AuditLog.Action.AUDIT_ARCHIVE_DOWNLOADED,
            AuditLog.Action.APPLICANT_DETAILS_ERASED,
            AuditLog.Action.OLD_RECORDS_CLEANED,
        ],
    },
}

AUDIT_CATEGORY_BY_ACTION = {
    action: key
    for key, group in AUDIT_ACTION_CATEGORIES.items()
    for action in group["actions"]
}


def audit_actions_for_category(category_key):
    group = AUDIT_ACTION_CATEGORIES.get(category_key)
    return list(group["actions"]) if group else []


def audit_action_codes_matching(query):
    """Action codes whose reviewer-facing label or code contains ``query``.

    The audit search box matches on the wording a reviewer actually sees.
    Friendly labels such as "Secured Files Viewed" live only in the display
    map above, so a search for "secure" resolves through here — the stored
    ``action`` code (``evidence_vault_viewed``) and the record ``description``
    never contain that word.
    """
    needle = (query or "").strip().lower()
    if not needle:
        return []
    matches = []
    for value, model_label in AuditLog.Action.choices:
        haystack = " ".join(
            (str(value), str(model_label), audit_action_label(value))
        ).lower()
        if needle in haystack:
            matches.append(value)
    return matches

import re
import unicodedata
from datetime import timedelta
from decimal import Decimal

from django import forms
from django.conf import settings
from django.contrib.auth.forms import (
    AuthenticationForm,
    PasswordChangeForm,
    PasswordResetForm,
    SetPasswordForm,
)
from django.contrib.auth import password_validation
from django.contrib.auth.hashers import check_password
from django.forms import BaseInlineFormSet, inlineformset_factory
from django.forms.models import ModelChoiceIteratorValue, construct_instance
from django.utils.html import format_html
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from . import action_permissions, form_gate, name_gate
from .captcha import (
    captcha_uses_recaptcha,
    captcha_uses_turnstile,
    get_or_create_captcha_challenge,
    validate_captcha_answer,
)
from .models import (
    AUDIT_ACTION_CATEGORIES,
    AttendanceException,
    AuditLog,
    ComparativeAssessmentReport,
    ComparativeAssessmentReportItem,
    CompetencyDefinition,
    CompetencyRatingTemplate,
    CompletionRecord,
    CompletionRequirement,
    DeliberationRecord,
    ExamRecord,
    ExamSchedule,
    EvidenceVaultItem,
    FinalDecision,
    format_weight_percentage,
    InterviewRating,
    InterviewSession,
    InternalPasswordHistory,
    OfficePolicy,
    PositionReference,
    PositionPosting,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    ScreeningDocumentReview,
    ScreeningRecord,
    VacancyAssessmentWeights,
)
from .requirements import (
    APPLICANT_DOCUMENT_REQUIREMENTS_BY_BRANCH,
    MIN_REQUIRED_DOCUMENT_CODES,
    PLANTILLA_APPLICANT_DOCUMENT_REQUIREMENTS,
    get_applicant_document_requirements,
)
from .services import (
    FINAL_SELECTION_OUT_OF_CONTENTION_STATUSES,
    PENDING_RESUBMISSION_SCREENING_FINALIZE_MESSAGE,
    REAPPLICATION_ELIGIBLE_TERMINAL_STATUSES,
    compute_competency_rating_score,
    get_available_actions,
    get_case_handoff_options,
    get_current_applicant_document_map,
    final_selection_needs_reason,
    unranked_applicants_open_to_selection,
    get_office_policy,
    PANEL_QUORUM,
    check_exam_validity_window,
    far_ahead,
    far_ahead_message,
    long_ago,
    long_ago_message,
    local_day,
    plain_day,
)
from .upload_validation import validate_applicant_document_upload
from .applicant_contact import (
    APPLICANT_MOBILE_ERROR_MESSAGE,
    normalize_philippine_mobile_number,
)


APPLICANT_NAME_ALLOWED_PATTERN = r"^(?=.*[^\W\d_])(?:[^\W\d_]|[ .'-])+$"
APPLICANT_NAME_ERROR_MESSAGE = _("Please enter your name using letters only.")
APPLICANT_QUALIFICATION_SUMMARY_MAX_LENGTH = 1000
APPLICANT_QUALIFICATION_SUMMARY_LENGTH_ERROR_MESSAGE = _(
    "Please shorten this to 1,000 characters or less."
)
APPLICANT_NAME_MAX_LENGTH = 80
APPLICANT_NAME_LENGTH_ERROR_MESSAGE = _(
    "Please shorten this to 80 characters or less."
)
APPLICANT_COVER_LETTER_MAX_LENGTH = 1500
APPLICANT_COVER_LETTER_LENGTH_ERROR_MESSAGE = _(
    "Please shorten this to 1,500 characters or less."
)

_APPLICANT_NAME_ALLOWED_RE = re.compile(APPLICANT_NAME_ALLOWED_PATTERN, re.UNICODE)
class BootstrapFormMixin:
    def _apply_bootstrap(self):
        for field in self.fields.values():
            css_class = field.widget.attrs.get("class", "")
            if isinstance(field.widget, forms.HiddenInput):
                continue
            if isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs["class"] = f"{css_class} form-check-input".strip()
            elif isinstance(field.widget, (forms.Select, forms.SelectMultiple)):
                field.widget.attrs["class"] = f"{css_class} form-select".strip()
            else:
                field.widget.attrs["class"] = f"{css_class} form-control".strip()

    def _apply_fixed_choice_display(self, field_name, fixed_attr, label_attr):
        options = [
            (str(value), str(label))
            for value, label in self.fields[field_name].choices
            if value not in ("", None)
        ]
        is_fixed = len(options) == 1
        setattr(self, fixed_attr, is_fixed)
        setattr(self, label_attr, "")
        if not is_fixed:
            return

        value, label = options[0]
        setattr(self, label_attr, label)
        self.fields[field_name].widget = forms.HiddenInput(
            attrs={"data-fixed-label": label}
        )

        instance = getattr(self, "instance", None)
        current_value = self.initial.get(field_name) or (
            getattr(instance, field_name, "") if instance is not None else ""
        )
        self.fields[field_name].initial = current_value or value
        if not self.is_bound and not current_value:
            self.initial[field_name] = value


class VacancyNumberInput(forms.TextInput):
    """The vacancy's number in its read-only box, printed the way every page prints it
    ("COS-2026-001"). The field is disabled, so what is saved never comes from this box."""

    def format_value(self, value):
        return (super().format_value(value) or "").removeprefix("VAC-") or None


class TurnstileWidget(forms.Widget):
    def render(self, name, value, attrs=None, renderer=None):
        attrs = attrs or {}
        widget_id = attrs.get("id", f"id_{name}")
        site_key = getattr(settings, "TURNSTILE_SITE_KEY", "")
        if not site_key:
            return format_html(
                '<div id="{}" class="alert alert-warning mb-0">'
                "Cloudflare Turnstile is enabled but TURNSTILE_SITE_KEY is not configured."
                "</div>",
                widget_id,
            )
        return format_html(
            '<script>window.rgCaptchaSuccess=function(){{'
            'document.querySelectorAll("[data-captcha-server-error],'
            '[data-captcha-error-summary]").forEach(function(element){{'
            'element.remove();}});}};</script>'
            '<script src="https://challenges.cloudflare.com/turnstile/v0/api.js" '
            "async defer></script>"
            '<div id="{}" class="cf-turnstile" data-sitekey="{}" '
            'data-action="turnstile-spin-v1" '
            'data-callback="rgCaptchaSuccess"></div>',
            widget_id,
            site_key,
        )

    def value_from_datadict(self, data, files, name):
        return data.get("cf-turnstile-response") or data.get(name)


class RecaptchaWidget(forms.Widget):
    def render(self, name, value, attrs=None, renderer=None):
        attrs = attrs or {}
        widget_id = attrs.get("id", f"id_{name}")
        site_key = getattr(settings, "RECAPTCHA_SITE_KEY", "")
        if not site_key:
            return format_html(
                '<div id="{}" class="alert alert-warning mb-0">'
                "Google reCAPTCHA is enabled but RECAPTCHA_SITE_KEY is not configured."
                "</div>",
                widget_id,
            )
        return format_html(
            '<script>window.rgCaptchaSuccess=function(){{'
            'document.querySelectorAll("[data-captcha-server-error],'
            '[data-captcha-error-summary]").forEach(function(element){{'
            'element.remove();}});}};</script>'
            '<script src="https://www.google.com/recaptcha/api.js" async defer></script>'
            '<div id="{}" class="g-recaptcha" data-sitekey="{}" '
            'data-callback="rgCaptchaSuccess"></div>',
            widget_id,
            site_key,
        )

    def value_from_datadict(self, data, files, name):
        return data.get("g-recaptcha-response") or data.get(name)


class CaptchaFormMixin:
    captcha_scope = "default"
    captcha_error_message = _("Complete the security check correctly.")

    def _make_captcha_field(self):
        if captcha_uses_recaptcha():
            return forms.CharField(
                label=_("Security check"),
                max_length=4096,
                required=True,
                widget=RecaptchaWidget,
                help_text=_("Google reCAPTCHA protects this form from automated abuse."),
                error_messages={"required": self.captcha_error_message},
            )
        if captcha_uses_turnstile():
            return forms.CharField(
                label=_("Security check"),
                max_length=4096,
                required=True,
                widget=TurnstileWidget,
                help_text=_("Cloudflare Turnstile protects this form from automated abuse."),
                error_messages={"required": self.captcha_error_message},
            )
        return forms.CharField(
            label=_("Security check"),
            max_length=10,
            required=True,
            help_text=_("Answer this question before continuing."),
            error_messages={"required": self.captcha_error_message},
        )

    def __init__(self, *args, request=None, **kwargs):
        if request is None and args and hasattr(args[0], "session"):
            request = args[0]
        self.captcha_request = request
        super().__init__(*args, **kwargs)
        if not getattr(settings, "CAPTCHA_ENABLED", True):
            self.fields.pop("captcha_answer", None)
            return
        if "captcha_answer" not in self.fields:
            self.fields["captcha_answer"] = self._make_captcha_field()
        if captcha_uses_turnstile() or captcha_uses_recaptcha():
            self.fields["captcha_answer"].label = _("Security check")
            return
        challenge = get_or_create_captcha_challenge(request, self.captcha_scope)
        field = self.fields["captcha_answer"]
        field.label = _("Security check: %(question)s") % {"question": challenge}
        field.widget.attrs.update(
            {
                "autocomplete": "off",
                "inputmode": "numeric",
                "pattern": "[0-9]*",
            }
        )

    def clean_captcha_answer(self):
        answer = self.cleaned_data.get("captcha_answer", "")
        if not validate_captcha_answer(
            self.captcha_request,
            self.captcha_scope,
            answer,
        ):
            raise forms.ValidationError(self.captcha_error_message)
        return answer


class DeferredModelValidationMixin:
    """
    Workflow record forms collect only user-editable fields.
    Actor, review stage, linked case/entry, and generated snapshots are attached
    later in the service layer before the model is fully validated and saved.
    """

    def _post_clean(self):
        opts = self._meta
        self.instance = construct_instance(self, self.instance, opts.fields, opts.exclude)


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    widget = MultipleFileInput

    def clean(self, data, initial=None):
        cleaned_files = []
        file_list = data if isinstance(data, (list, tuple)) else [data]
        for item in file_list:
            if item:
                cleaned_files.append(super().clean(item, initial))
        if self.required and not cleaned_files:
            raise forms.ValidationError(_("Add at least one file."))
        return cleaned_files


class PositionReferenceSelect(forms.Select):
    def create_option(self, name, value, label, selected, index, subindex=None, attrs=None):
        option = super().create_option(name, value, label, selected, index, subindex=subindex, attrs=attrs)
        instance = value.instance if isinstance(value, ModelChoiceIteratorValue) else None
        if instance is not None:
            option["attrs"].update(
                {
                    "data-position-title": instance.position_title or "",
                    "data-salary-grade": instance.salary_grade or "",
                    "data-level-classification": instance.get_level_classification_display()
                    if instance.level_classification
                    else "",
                    "data-class-id": instance.class_id or "",
                    "data-os-code": instance.os_code or "",
                    "data-occupational-service": instance.occupational_service or "",
                    "data-occupational-group": instance.occupational_group or "",
                    "data-reference-status": instance.reference_status or "",
                    "data-reference-status-label": instance.get_reference_status_display(),
                    "data-reference-warning": instance.get_selection_warning(),
                    "data-is-active": "true" if instance.is_active else "false",
                }
            )
        return option


def internal_role_choices():
    return [
        choice
        for choice in RecruitmentUser.Role.choices
        if choice[0] != RecruitmentUser.Role.APPLICANT
    ]


def _apply_password_strength_widget(field):
    css_class = field.widget.attrs.get("class", "")
    field.widget.attrs.update(
        {
            "class": f"{css_class} rg-password-strength-input".strip(),
            "data-password-strength": "true",
            "autocomplete": field.widget.attrs.get("autocomplete", "new-password"),
        }
    )


def password_reuses_internal_history(user, raw_password):
    if not user or not raw_password:
        return False
    if user.password and user.check_password(raw_password):
        return True
    return any(
        check_password(raw_password, history.password_hash)
        for history in user.password_history.all()[: settings.PASSWORD_HISTORY_LIMIT]
    )


NEW_PASSWORD_HELP = (
    "At least 8 characters. Not only numbers, not a common password, "
    "not close to your name or email, and not one you used here recently."
)


class PasswordReuseValidationMixin:
    reuse_error_message = (
        "Use a password that has not been used recently for this internal account."
    )

    def _apply_password_strength_fields(self):
        # The strength meter belongs on the box where the new password is chosen, not on
        # the box that only repeats it.
        for field_name in ("password1", "new_password1"):
            if field_name in self.fields:
                _apply_password_strength_widget(self.fields[field_name])
                self.fields[field_name].help_text = NEW_PASSWORD_HELP
        for field_name in ("password2", "new_password2"):
            if field_name in self.fields:
                self.fields[field_name].label = "Type the new password again"
                self.fields[field_name].help_text = ""

    def clean(self):
        cleaned_data = super().clean()
        password = cleaned_data.get("new_password2")
        if password and password_reuses_internal_history(self.user, password):
            self.add_error("new_password2", self.reuse_error_message)
        return cleaned_data


class InternalAuthenticationForm(CaptchaFormMixin, BootstrapFormMixin, AuthenticationForm):
    captcha_scope = "internal_login"
    username = forms.CharField(widget=forms.TextInput(attrs={"autofocus": True}))
    password = forms.CharField(strip=False, widget=forms.PasswordInput())

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def confirm_login_allowed(self, user):
        super().confirm_login_allowed(user)
        if not user.is_internal_user:
            raise forms.ValidationError(
                "This sign-in page is restricted to internal users.",
                code="non_internal_user",
            )


class InternalPasswordChangeForm(PasswordReuseValidationMixin, BootstrapFormMixin, PasswordChangeForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()
        self._apply_password_strength_fields()


class InternalSetPasswordForm(PasswordReuseValidationMixin, BootstrapFormMixin, SetPasswordForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()
        self._apply_password_strength_fields()


class InternalPasswordResetForm(CaptchaFormMixin, BootstrapFormMixin, PasswordResetForm):
    captcha_scope = "internal_password_reset"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def get_users(self, email):
        users = RecruitmentUser.objects.filter(
            email__iexact=email,
            is_active=True,
            role__in=RecruitmentUser.internal_roles(),
        )
        return (user for user in users if user.has_usable_password())


class InternalMFAOTPForm(BootstrapFormMixin, forms.Form):
    otp = forms.CharField(
        max_length=6,
        min_length=6,
        label="Verification Code",
        widget=forms.TextInput(attrs={
            "autofocus": True,
            "inputmode": "numeric",
            "autocomplete": "one-time-code",
            "pattern": "[0-9]{6}",
            "maxlength": "6",
        }),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_otp(self):
        otp = self.cleaned_data["otp"].strip()
        if not otp.isdigit():
            raise forms.ValidationError("Enter the 6-digit verification code sent to your email address.")
        return otp


# Round F1: what each role can do, shown on the account form's role cards.
INTERNAL_ROLE_DESCRIPTIONS = {
    RecruitmentUser.Role.SECRETARIAT: "Runs Level 1 recruitment: screening, exams, interviews and completion.",
    RecruitmentUser.Role.HRM_CHIEF: "Runs Level 2 recruitment and COS selection; sets the Office Policy.",
    RecruitmentUser.Role.HRMPSB_MEMBER: "Rates candidates on the selection board panel.",
    RecruitmentUser.Role.APPOINTING_AUTHORITY: "Records the final selection from the board's report.",
    RecruitmentUser.Role.SYSTEM_ADMIN: "Manages staff accounts and reviews the audit log. No access to applications.",
}

INTERNAL_USERNAME_HELP = "Letters, numbers and @ . + - _ only. Used to sign in."
INTERNAL_ACTIVE_HELP = "Inactive accounts cannot sign in. Deactivate instead of deleting."
TEMPORARY_PASSWORD_HELP = "At least 8 characters, not a common word, not only numbers."


class _InternalAccountFieldsMixin:
    """Shared by the create and edit forms: role cards, portal-voice help, one email per
    internal account, usernames unique regardless of case."""

    def _setup_account_fields(self):
        self.fields["role"].choices = internal_role_choices()
        self.fields["role"].widget = forms.RadioSelect(choices=internal_role_choices())
        self.fields["email"].required = True
        self.fields["email"].label = "Email"
        self.fields["username"].help_text = INTERNAL_USERNAME_HELP
        self.fields["employee_id"].label = "Employee ID"
        self.fields["office_name"].label = "Office"
        if "is_active" in self.fields:
            self.fields["is_active"].help_text = INTERNAL_ACTIVE_HELP

    def role_cards(self):
        current = str(self["role"].value() or "")
        return [
            {
                "value": value,
                "label": label,
                "description": INTERNAL_ROLE_DESCRIPTIONS.get(value, ""),
                "checked": value == current,
                "id": f"id_role_{index}",
            }
            for index, (value, label) in enumerate(internal_role_choices())
        ]

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        queryset = RecruitmentUser.objects.filter(
            email__iexact=email,
            role__in=RecruitmentUser.internal_roles(),
        )
        if self.instance and self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise forms.ValidationError("This email address is already assigned to an internal account.")
        return email

    def clean_username(self):
        username = (self.cleaned_data.get("username") or "").strip()
        queryset = RecruitmentUser.objects.filter(username__iexact=username)
        if self.instance and self.instance.pk:
            queryset = queryset.exclude(pk=self.instance.pk)
        if queryset.exists():
            raise forms.ValidationError("A user with that username already exists.")
        return username


class InternalUserCreateForm(_InternalAccountFieldsMixin, BootstrapFormMixin, forms.ModelForm):
    """Round F1 (D1): the account is created without a password and the person is emailed a
    link to set their own. A temporary password is the fallback for staff whose email is not
    working yet."""

    PASSWORD_MODE_INVITE = "invite"
    PASSWORD_MODE_TEMPORARY = "temporary"

    password_mode = forms.ChoiceField(
        required=False,
        choices=[
            (PASSWORD_MODE_INVITE, "Email them a link to set their own password"),
            (PASSWORD_MODE_TEMPORARY, "Set a temporary password now"),
        ],
        widget=forms.RadioSelect,
        initial=PASSWORD_MODE_INVITE,
        label="Password",
    )
    password1 = forms.CharField(
        required=False,
        label="Temporary password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
        help_text=TEMPORARY_PASSWORD_HELP,
    )
    password2 = forms.CharField(
        required=False,
        label="Repeat the temporary password",
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "new-password"}),
    )

    class Meta:
        model = RecruitmentUser
        fields = (
            "first_name",
            "last_name",
            "email",
            "username",
            "role",
            "office_name",
            "employee_id",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_account_fields()
        # A new account needs a name for its invitation and the audit trail.
        self.fields["first_name"].required = True
        self.fields["last_name"].required = True
        self._apply_bootstrap()
        _apply_password_strength_widget(self.fields["password1"])
        _apply_password_strength_widget(self.fields["password2"])

    @property
    def chosen_password_mode(self):
        data = getattr(self, "cleaned_data", {})
        mode = data.get("password_mode")
        if mode in {self.PASSWORD_MODE_INVITE, self.PASSWORD_MODE_TEMPORARY}:
            return mode
        # A form posted without the choice but with a password is the temporary path.
        return self.PASSWORD_MODE_TEMPORARY if data.get("password1") else self.PASSWORD_MODE_INVITE

    def clean(self):
        cleaned = super().clean()
        if self.chosen_password_mode != self.PASSWORD_MODE_TEMPORARY:
            return cleaned
        password1 = cleaned.get("password1") or ""
        password2 = cleaned.get("password2") or ""
        if not password1:
            self.add_error("password1", "Enter a temporary password, or choose to email a link instead.")
            return cleaned
        if password1 != password2:
            self.add_error("password2", "The two passwords do not match.")
            return cleaned
        probe = RecruitmentUser(
            username=cleaned.get("username") or "",
            email=cleaned.get("email") or "",
            first_name=cleaned.get("first_name") or "",
            last_name=cleaned.get("last_name") or "",
        )
        try:
            password_validation.validate_password(password1, user=probe)
        except forms.ValidationError as exc:
            self.add_error("password1", exc)
        return cleaned

    def save(self, commit=True):
        user = super().save(commit=False)
        user.is_active = True
        if self.chosen_password_mode == self.PASSWORD_MODE_TEMPORARY:
            user.set_password(self.cleaned_data["password1"])
        else:
            user.set_unusable_password()
        if commit:
            user.save()
        return user


class InternalUserUpdateForm(_InternalAccountFieldsMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = RecruitmentUser
        fields = (
            "first_name",
            "last_name",
            "email",
            "username",
            "role",
            "office_name",
            "employee_id",
            "is_active",
        )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._setup_account_fields()
        self._apply_bootstrap()


class AccountPermissionsForm(BootstrapFormMixin, forms.Form):
    """Client fix (December 2026): the System Administrator's choices for one account's
    permissions. One tick box per action that can be changed for the account's role
    (recruitment/action_permissions.py), ticked when the account can do it now, plus the
    reason, which every change needs."""

    reason = forms.CharField(
        label="Why are you changing these?",
        required=False,
        max_length=500,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text="Needed when you change anything. It is saved with the change and in the audit log.",
    )

    def __init__(self, *args, account, **kwargs):
        super().__init__(*args, **kwargs)
        self.account = account
        self.permission_keys = []
        for action in action_permissions.actions_for_role(account.role):
            self.fields[self.field_name(action.key)] = forms.BooleanField(
                required=False,
                label=action.label,
                initial=action_permissions.allows(account, action.key),
            )
            self.permission_keys.append(action.key)
        self._apply_bootstrap()

    @staticmethod
    def field_name(key):
        return f"allow_{key}"

    def wanted(self):
        """{action key: should the account be able to do it}, from the ticks."""
        return {
            key: bool(self.cleaned_data.get(self.field_name(key)))
            for key in self.permission_keys
        }

    def clean(self):
        cleaned_data = super().clean()
        changed = [name for name in self.changed_data if name.startswith("allow_")]
        if changed and not (cleaned_data.get("reason") or "").strip():
            self.add_error("reason", "Write why you are changing these permissions.")
        return cleaned_data


class PositionReferenceForm(BootstrapFormMixin, forms.ModelForm):
    """Round F3: add or edit a position reference (docs/admin-area-rebuild-plan.md 4.7).
    The completeness status is derived on save, not chosen here."""

    class Meta:
        model = PositionReference
        fields = (
            "position_title",
            "salary_grade",
            "level_classification",
            "occupational_service",
            "occupational_group",
            "class_id",
            "os_code",
            "office_division_default",
            "qs_education",
            "qs_training",
            "qs_experience",
            "qs_eligibility",
            "notes",
            "is_active",
        )
        labels = {
            "position_title": "Position title",
            "salary_grade": "Salary grade",
            "level_classification": "Level",
            "occupational_service": "Occupational service",
            "occupational_group": "Occupational group",
            "class_id": "Class ID",
            "os_code": "OS code",
            "office_division_default": "Default office or division",
            "qs_education": "Education",
            "qs_training": "Training",
            "qs_experience": "Experience",
            "qs_eligibility": "Eligibility",
            "notes": "Notes",
            "is_active": "Active",
        }
        help_texts = {
            "salary_grade": "1 to 33.",
            "level_classification": "First Level positions route to the Secretariat, Second Level to the HRM Chief.",
            "qs_education": "As written in the Qualification Standards.",
            "is_active": "Retired references stay on the vacancies that use them but are no longer offered for new ones.",
        }
        widgets = {
            "qs_education": forms.Textarea(attrs={"rows": 2}),
            "qs_training": forms.Textarea(attrs={"rows": 2}),
            "qs_experience": forms.Textarea(attrs={"rows": 2}),
            "qs_eligibility": forms.Textarea(attrs={"rows": 2}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["position_title"].required = True
        self.fields["salary_grade"].required = True
        self.fields["level_classification"].required = True
        self.fields["level_classification"].choices = [("", "Choose a level"), *PositionReference.LevelClassification.choices]
        if not self.instance.pk:
            self.fields["is_active"].initial = True
        self._apply_bootstrap()

    def clean_salary_grade(self):
        grade = self.cleaned_data.get("salary_grade")
        if grade is not None and not 1 <= grade <= 33:
            raise forms.ValidationError("Salary grades run from 1 to 33.")
        return grade

    def clean_position_title(self):
        return " ".join((self.cleaned_data.get("position_title") or "").split())

    def clean(self):
        cleaned = super().clean()
        # The status is worked out again on save. Without this, the model's "a verified
        # reference must be complete" check runs against the stored status and reports on a
        # field this form does not have, which Django turns into a crash.
        self.instance.reference_status = PositionReference.ReferenceStatus.INCOMPLETE_REFERENCE
        title = cleaned.get("position_title")
        grade = cleaned.get("salary_grade")
        if title and grade:
            duplicates = PositionReference.objects.filter(
                position_title__iexact=title, salary_grade=grade, is_active=True
            )
            if self.instance.pk:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists() and cleaned.get("is_active", True):
                self.add_error(
                    "position_title",
                    "An active reference with this title and salary grade already exists.",
                )
        return cleaned


class ApplicantIdentityCleaningMixin:
    """Name / e-mail / mobile / qualification-summary cleaning shared by every applicant
    form, so the start form and the application page accept and normalise exactly the same
    input."""

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()

    def _clean_applicant_name(self, field_name):
        value = unicodedata.normalize("NFC", self.cleaned_data[field_name])
        value = re.sub(r"\s+", " ", value.strip())
        if not value and not self.fields[field_name].required:
            return ""
        if not _APPLICANT_NAME_ALLOWED_RE.fullmatch(value):
            raise forms.ValidationError(APPLICANT_NAME_ERROR_MESSAGE)
        return value

    def clean_first_name(self):
        return self._clean_applicant_name("first_name")

    def clean_last_name(self):
        return self._clean_applicant_name("last_name")

    def clean_phone(self):
        if not self.cleaned_data["phone"].strip() and not self.fields["phone"].required:
            return ""
        try:
            return normalize_philippine_mobile_number(self.cleaned_data["phone"])
        except ValueError as exc:
            raise forms.ValidationError(APPLICANT_MOBILE_ERROR_MESSAGE) from exc

    def clean_qualification_summary(self):
        value = self.cleaned_data["qualification_summary"].strip()
        if len(value) > APPLICANT_QUALIFICATION_SUMMARY_MAX_LENGTH:
            raise forms.ValidationError(
                APPLICANT_QUALIFICATION_SUMMARY_LENGTH_ERROR_MESSAGE
            )
        return value

    REQUIRED_MESSAGES = {
        "first_name": _("Enter your first name."),
        "last_name": _("Enter your last name."),
        "email": _("Enter your email address."),
        "phone": _("Enter your mobile number."),
        "qualification_summary": _("Write a short summary of your qualifications."),
        "performance_rating_applicability": _("Choose whether you have a performance rating."),
    }

    def _apply_required_messages(self):
        # Say exactly what is missing instead of a generic "This field is required."
        for name, message in self.REQUIRED_MESSAGES.items():
            if name in self.fields:
                self.fields[name].error_messages["required"] = message

    def _apply_identity_autocomplete(self):
        # Mobile autofill hints for the applicant's own identity fields (WCAG 1.3.5).
        for name, hint in (
            ("first_name", "given-name"),
            ("last_name", "family-name"),
            ("email", "email"),
            ("phone", "tel-national"),
        ):
            if name in self.fields:
                self.fields[name].widget.attrs["autocomplete"] = hint


class ApplicantPrivacyConsentForm(forms.Form):
    """The first page after "Apply" (client request, December 2026: the applicant must see and
    agree to the data privacy notice before anything else). Only the agreement is asked."""

    privacy_consent = forms.BooleanField(
        label=_(
            "I have read the privacy notice, and I agree that DOH–CHD CALABARZON may use the "
            "information I submit for this recruitment."
        ),
        error_messages={"required": _("Tick the box to agree before you continue.")},
    )


class ApplicantStartForm(ApplicantIdentityCleaningMixin, CaptchaFormMixin, BootstrapFormMixin, forms.Form):
    """Your details (after the privacy page): who you are and where to reach you. Submitting it
    sends a verification code; nothing else is asked until the e-mail is verified, so a typo
    is caught before any documents are uploaded and the draft can be resumed from the e-mail."""

    captcha_scope = "applicant_intake"

    first_name = forms.CharField(
        label=_("First name"),
        max_length=APPLICANT_NAME_MAX_LENGTH,
        error_messages={"max_length": APPLICANT_NAME_LENGTH_ERROR_MESSAGE},
    )
    last_name = forms.CharField(
        label=_("Last name"),
        max_length=APPLICANT_NAME_MAX_LENGTH,
        error_messages={"max_length": APPLICANT_NAME_LENGTH_ERROR_MESSAGE},
    )
    email = forms.EmailField(
        label=_("Email address"),
        error_messages={"invalid": _("Enter a valid email address, like juan@example.com.")},
    )
    phone = forms.CharField(max_length=50, label=_("Mobile number"))

    def __init__(self, *args, entry=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.entry = entry
        self._apply_bootstrap()
        self._apply_identity_autocomplete()
        self._apply_required_messages()
        self.fields["phone"].widget.attrs["inputmode"] = "tel"
        self.fields["email"].widget.attrs["inputmode"] = "email"

    def clean(self):
        cleaned_data = super().clean()
        if self.entry and not self.entry.is_open_for_intake:
            raise forms.ValidationError(
                _("This position is no longer accepting applications.")
            )
        email = cleaned_data.get("email")
        if self.entry and email:
            already_submitted = RecruitmentApplication.objects.filter(
                position=self.entry,
                applicant_email__iexact=email,
                submitted_at__isnull=False,
            ).exclude(status__in=REAPPLICATION_ELIGIBLE_TERMINAL_STATUSES).exists()
            if already_submitted:
                self.add_error(
                    "email",
                    _("You have already submitted an application for this position using this email address."),
                )
        return cleaned_data


class ApplicantApplicationForm(ApplicantIdentityCleaningMixin, BootstrapFormMixin, forms.Form):
    """The application page of the redesigned intake (after the e-mail is verified).
    Documents are uploaded separately, one file at a time; this form carries the typed
    answers and, on submit, the applicant's certification."""

    first_name = forms.CharField(
        label=_("First name"),
        max_length=APPLICANT_NAME_MAX_LENGTH,
        error_messages={"max_length": APPLICANT_NAME_LENGTH_ERROR_MESSAGE},
    )
    last_name = forms.CharField(
        label=_("Last name"),
        max_length=APPLICANT_NAME_MAX_LENGTH,
        error_messages={"max_length": APPLICANT_NAME_LENGTH_ERROR_MESSAGE},
    )
    phone = forms.CharField(max_length=50, label=_("Mobile number"))
    qualification_summary = forms.CharField(
        label=_("Summary of your qualifications"),
        widget=forms.Textarea(
            attrs={"rows": 5, "data-char-limit": APPLICANT_QUALIFICATION_SUMMARY_MAX_LENGTH}
        ),
        help_text=_(
            "The education, experience, training and eligibility that best match this position."
        ),
    )
    cover_letter = forms.CharField(
        required=False,
        label=_("Note to the recruitment team"),
        max_length=APPLICANT_COVER_LETTER_MAX_LENGTH,
        error_messages={"max_length": APPLICANT_COVER_LETTER_LENGTH_ERROR_MESSAGE},
        widget=forms.Textarea(attrs={"rows": 3, "data-char-limit": APPLICANT_COVER_LETTER_MAX_LENGTH}),
    )
    # Starts unanswered and is only demanded at Submit (Plantilla), so autosave and
    # "Save and finish later" work before the applicant has decided.
    performance_rating_applicability = forms.ChoiceField(
        choices=[
            (
                RecruitmentApplication.PerformanceRatingApplicability.APPLICABLE,
                _("I have a performance rating for the last rating period"),
            ),
            (
                RecruitmentApplication.PerformanceRatingApplicability.NOT_APPLICABLE,
                _("I do not have an applicable performance rating"),
            ),
        ],
        widget=forms.RadioSelect,
        required=False,
        label=_("Do you have a performance rating for the last rating period?"),
    )
    submission_confirmation = forms.BooleanField(
        required=False,
        label=_(
            "I certify that my information and uploaded documents are true and complete, and I "
            "consent to their use for this recruitment."
        ),
    )

    SUBMIT_ONLY_REQUIRED = ("first_name", "last_name", "phone", "qualification_summary")

    def __init__(self, *args, entry=None, require_confirmation=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.entry = entry
        self.require_confirmation = require_confirmation
        self._apply_bootstrap()
        self._apply_identity_autocomplete()
        self._apply_required_messages()
        self.fields["performance_rating_applicability"].widget.attrs["class"] = "rg-pub-radio-list"
        self.fields["phone"].widget.attrs["inputmode"] = "tel"
        for name in self.SUBMIT_ONLY_REQUIRED:
            self.fields[name].widget.attrs["aria-required"] = "true"
            # Autosave and "Save and finish later" keep whatever is filled in; a blank answer
            # is only refused when the applicant submits.
            self.fields[name].required = require_confirmation

    def clean(self):
        cleaned_data = super().clean()
        if self.entry and self.entry.branch == PositionPosting.Branch.COS:
            cleaned_data["performance_rating_applicability"] = (
                RecruitmentApplication.PerformanceRatingApplicability.NOT_APPLICABLE
            )
        elif self.require_confirmation and not cleaned_data.get("performance_rating_applicability"):
            self.add_error(
                "performance_rating_applicability",
                self.REQUIRED_MESSAGES["performance_rating_applicability"],
            )
        if self.require_confirmation and not cleaned_data.get("submission_confirmation"):
            self.add_error("submission_confirmation", _("Tick this box to submit your application."))
        return cleaned_data


class ApplicantOTPForm(BootstrapFormMixin, forms.Form):
    otp = forms.CharField(
        max_length=6,
        min_length=6,
        label=_("Verification Code"),
        error_messages={
            "required": _("Enter the 6-digit code from your email."),
            "min_length": _("The code is 6 digits."),
            "max_length": _("The code is 6 digits."),
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_otp(self):
        otp = self.cleaned_data["otp"].strip()
        if not otp.isdigit():
            raise forms.ValidationError("Enter the 6-digit verification code sent to your email address.")
        return otp


class MultipleFileInput(forms.ClearableFileInput):
    allow_multiple_selected = True


class MultipleFileField(forms.FileField):
    """A file field that accepts several files at once (cleaned to a list)."""

    def __init__(self, *args, **kwargs):
        kwargs.setdefault("widget", MultipleFileInput())
        super().__init__(*args, **kwargs)

    def clean(self, data, initial=None):
        single_clean = super().clean
        if isinstance(data, (list, tuple)):
            files = [single_clean(item, initial) for item in data if item]
            if not files and self.required:
                raise forms.ValidationError(self.error_messages["required"], code="required")
            return files
        cleaned = single_clean(data, initial)
        return [cleaned] if cleaned else []


class DocumentResubmissionForm(BootstrapFormMixin, forms.Form):
    """Scoped re-upload form for Track Application: one or more files per flagged document
    (several are combined into one PDF, like on the application page).

    ``requirements`` is the list of applicant document-requirement objects the reviewer flagged
    for resubmission; only those slots are exposed (already-accepted documents are untouched).
    """

    def __init__(self, *args, requirements=None, remarks_by_code=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.requirements = list(requirements or [])
        remarks_by_code = remarks_by_code or {}
        self.upload_field_names = []
        for requirement in self.requirements:
            field = MultipleFileField(
                required=True,
                label=requirement.title,
                help_text=_(
                    "Upload a clear, readable PDF, JPG, or PNG. Several pages? Select all of them "
                    "(or several photos) and we combine them into one file."
                ),
                widget=MultipleFileInput(attrs={"accept": ".pdf,.jpg,.jpeg,.png", "multiple": True}),
                error_messages={"required": _("Add a file for this document.")},
            )
            # Surfaced above each slot on the resubmission page so the applicant sees
            # exactly why this document was returned (recognition over recall).
            field.resubmission_remarks = (remarks_by_code.get(requirement.code) or "").strip()
            # Blank official form (e.g. the PDS) for a document the applicant must redo.
            field.requirement_downloads = requirement.downloads
            self.fields[requirement.file_field_name] = field
            self.upload_field_names.append((requirement.code, requirement.file_field_name))
        self._apply_bootstrap()

    def get_uploads(self):
        return {
            code: self.cleaned_data.get(field_name)
            for code, field_name in self.upload_field_names
            if self.cleaned_data.get(field_name)
        }


class ApplicantHubEmailForm(CaptchaFormMixin, BootstrapFormMixin, forms.Form):
    """'My applications': the email to send a sign-in code to."""

    captcha_scope = "applicant_hub"

    email = forms.EmailField(
        label=_("Email address"),
        error_messages={
            "required": _("Enter your email address."),
            "invalid": _("Enter a valid email address, like juan@example.com."),
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()
        self.fields["email"].widget.attrs.update({"autocomplete": "email", "inputmode": "email"})

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class ApplicantStatusLookupForm(CaptchaFormMixin, BootstrapFormMixin, forms.Form):
    captcha_scope = "applicant_status_lookup"

    tracking_code = forms.CharField(
        max_length=20,
        label=_("Tracking Code"),
        error_messages={"required": _("Enter your Tracking Code.")},
    )
    email = forms.EmailField(
        label=_("Applicant email"),
        error_messages={
            "required": _("Enter your email address."),
            "invalid": _("Enter a valid email address, like juan@example.com."),
        },
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_tracking_code(self):
        return self.cleaned_data["tracking_code"].strip().upper()

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class EvidenceUploadForm(BootstrapFormMixin, forms.Form):
    label = forms.CharField(max_length=150)
    file = forms.FileField()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["label"].help_text = (
            "If a file with the same label already exists for this step, the system keeps both versions."
        )
        self._apply_bootstrap()

    def clean_file(self):
        uploaded_file = self.cleaned_data["file"]
        if uploaded_file.size > settings.MAX_EVIDENCE_UPLOAD_BYTES:
            raise forms.ValidationError(
                "The uploaded file is larger than the allowed file size."
            )
        return uploaded_file


class AuditLogSearchForm(BootstrapFormMixin, forms.Form):
    q = forms.CharField(required=False, label="Search")
    # REV-F: auditors think in categories, not in ~70 internal event names.
    category = forms.ChoiceField(
        required=False,
        choices=[],
        label="Category",
    )
    actor_role = forms.ChoiceField(
        required=False,
        choices=[("", "All roles"), *RecruitmentUser.Role.choices],
        label="Role",
    )
    actor = forms.ModelChoiceField(
        required=False,
        queryset=RecruitmentUser.objects.none(),
        label="User",
        empty_label="All users",
    )
    date_from = forms.DateField(
        required=False,
        label="From",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    date_to = forms.DateField(
        required=False,
        label="To",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    sensitive_only = forms.BooleanField(
        required=False,
        label="Sensitive records only",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["q"].help_text = (
            "Search by application number, step, description, or username."
        )
        self.fields["category"].choices = [
            ("", "All categories"),
            *[(key, group["label"]) for key, group in AUDIT_ACTION_CATEGORIES.items()],
        ]
        self.fields["actor"].queryset = (
            RecruitmentUser.objects.exclude(role=RecruitmentUser.Role.APPLICANT)
            .order_by("last_name", "first_name", "username")
        )
        self._apply_bootstrap()

    def clean(self):
        cleaned = super().clean()
        date_from, date_to = cleaned.get("date_from"), cleaned.get("date_to")
        if date_from and date_to and date_from > date_to:
            # The two dates the wrong way round used to give an empty list with no word why.
            self.add_error("date_to", 'This date is before the "From" date.')
        return cleaned


class ClosedCaseFilterForm(BootstrapFormMixin, forms.Form):
    """TI-4: narrows the Closed Cases lookup. Choices for year and vacancy are built from the
    caller's already-scoped closed cases, so the form can only ever narrow that set; a value
    outside it (a guessed vacancy id, a bad date) simply fails that field and is ignored."""

    OUTCOME_CHOICES = (
        ("", "All outcomes"),
        (RecruitmentApplication.Status.APPROVED, "Approved"),
        (RecruitmentApplication.Status.REJECTED, "Not selected / rejected"),
        (RecruitmentApplication.Status.WITHDRAWN, "Withdrawn"),
        (RecruitmentApplication.Status.VACANCY_CANCELLED, "Vacancy cancelled"),
    )
    SORT_NEWEST = "newest"
    SORT_OLDEST = "oldest"
    SORT_CASE = "number"
    SORT_CHOICES = (
        (SORT_NEWEST, "Newest closed first"),
        (SORT_OLDEST, "Oldest closed first"),
        (SORT_CASE, "Application number"),
    )

    outcome = forms.ChoiceField(required=False, choices=OUTCOME_CHOICES, label="Outcome")
    year = forms.ChoiceField(required=False, choices=(), label="Year closed")
    closed_from = forms.DateField(
        required=False,
        label="Closed from",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    closed_to = forms.DateField(
        required=False,
        label="Closed to",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    vacancy = forms.ChoiceField(required=False, choices=(), label="Vacancy")
    sort = forms.ChoiceField(required=False, choices=SORT_CHOICES, label="Sort by")

    def __init__(self, *args, scope, **kwargs):
        super().__init__(*args, **kwargs)
        years = sorted(
            {closed.year for closed in scope.exclude(closed_at=None).values_list("closed_at", flat=True)},
            reverse=True,
        )
        self.fields["year"].choices = [("", "Any year"), *[(str(y), str(y)) for y in years]]
        vacancies = (
            PositionPosting.objects.filter(pk__in=scope.values("position_id"))
            .select_related("position_reference")
            .order_by("-opening_date", "pk")
        )
        self.fields["vacancy"].choices = [
            ("", "All vacancies"),
            *[(str(entry.pk), f"{entry.title} ({entry.vacancy_label})") for entry in vacancies],
        ]
        self._apply_bootstrap()

    def clean(self):
        cleaned_data = super().clean()
        start, end = cleaned_data.get("closed_from"), cleaned_data.get("closed_to")
        if start and end and start > end:
            # Swap rather than reject: the intent ("between these two dates") is clear.
            cleaned_data["closed_from"], cleaned_data["closed_to"] = end, start
        return cleaned_data

    def filter_values(self):
        """The valid filters only. An invalid field is dropped (not a 500, not an empty list)."""
        self.is_valid()
        return {
            name: value
            for name, value in self.cleaned_data.items()
            if name in self.fields and value not in (None, "")
        }


class EvidenceArchiveForm(BootstrapFormMixin, forms.Form):
    ACTION_CHOICES = (
        ("archive", "Archive"),
        ("restore", "Restore"),
    )

    action = forms.ChoiceField(choices=ACTION_CHOICES)
    archive_tag = forms.CharField(
        required=False,
        max_length=255,
        label="Archive Label",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("action") == "archive" and not (cleaned_data.get("archive_tag") or "").strip():
            self.add_error("archive_tag", "Enter an archive label before archiving this file.")
        return cleaned_data


class WorkflowActionForm(BootstrapFormMixin, forms.Form):
    action = forms.ChoiceField()
    remarks = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 4}),
        error_messages={"required": "Add a short reason before you continue."},
    )

    def __init__(self, *args, application, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.action_is_fixed = False
        self.action_fixed_label = ""
        self.fields["action"].choices = get_available_actions(application, user)
        self._apply_fixed_choice_display(
            "action",
            "action_is_fixed",
            "action_fixed_label",
        )
        self._apply_bootstrap()

    def clean_action(self):
        action = self.cleaned_data["action"]
        valid_actions = {value for value, _label in self.fields["action"].choices}
        if action not in valid_actions:
            raise forms.ValidationError(
                "This action is not allowed at the current step."
            )
        return action


class CaseHandoffForm(BootstrapFormMixin, forms.Form):
    target_role = forms.ChoiceField(label="Send To")
    remarks = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, application, user, **kwargs):
        super().__init__(*args, **kwargs)
        self.target_role_is_fixed = False
        self.target_role_fixed_label = ""
        self.fields["target_role"].choices = get_case_handoff_options(application, user)
        self._apply_fixed_choice_display(
            "target_role",
            "target_role_is_fixed",
            "target_role_fixed_label",
        )
        # Plain name of the office that will receive the case.
        if user.role == RecruitmentUser.Role.SECRETARIAT:
            self.target_recipient_label = "HRM Chief"
        elif user.role == RecruitmentUser.Role.HRM_CHIEF:
            self.target_recipient_label = "Secretariat"
        else:
            self.target_recipient_label = "the other office"
        self._apply_bootstrap()

    def clean_target_role(self):
        target_role = self.cleaned_data["target_role"]
        valid_roles = {value for value, _label in self.fields["target_role"].choices}
        if target_role not in valid_roles:
            raise forms.ValidationError("This receiving office is not allowed for this application.")
        return target_role


class WorkflowOverrideForm(BootstrapFormMixin, forms.Form):
    reason = forms.CharField(
        label="Reason for special authorization",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()


class WorkflowReopenForm(BootstrapFormMixin, forms.Form):
    reason = forms.CharField(
        label="Reason for Reopening",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()


class RequirementChecklistNotificationForm(BootstrapFormMixin, forms.Form):
    # RD-8: the checklist items and the deadline come from the completion
    # record (one source of truth) — the send dialog only adds a message.
    additional_message = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["additional_message"].label = "Additional Instructions"
        self._apply_bootstrap()


class ReminderNotificationForm(BootstrapFormMixin, forms.Form):
    reminder_subject = forms.CharField(max_length=255)
    reminder_message = forms.CharField(widget=forms.Textarea(attrs={"rows": 4}))
    deadline = forms.DateField(
        required=False,
        widget=forms.DateInput(attrs={"type": "date"}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["reminder_subject"].label = "Reminder Subject"
        self.fields["reminder_message"].label = "Reminder Message"
        self._apply_bootstrap()

    def clean_deadline(self):
        deadline = self.cleaned_data["deadline"]
        if deadline and deadline < timezone.localdate():
            raise forms.ValidationError("Deadline cannot be earlier than today.")
        if deadline and far_ahead(deadline):
            raise forms.ValidationError(far_ahead_message(deadline))
        return deadline


class ResultReleaseForm(BootstrapFormMixin, forms.Form):
    """Send a vacancy's held results (client fix, December 2026: "They have to post the memo
    first before announcing anything")."""

    memo_posted = forms.BooleanField(
        label="The memo announcing the result has been posted.",
        error_messages={"required": "Post the memo first, then tick this box."},
    )
    memo_posted_on = forms.DateField(
        label="Date the memo was posted",
        widget=forms.DateInput(attrs={"type": "date"}),
        error_messages={"required": "Enter the date the memo was posted."},
    )
    memo_reference = forms.CharField(
        label="Memo number or reference",
        required=False,
        max_length=255,
        help_text="Optional. Kept with the record of who was told and when.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["memo_posted_on"].initial = timezone.localdate()
        self.fields["memo_posted_on"].widget.attrs["max"] = timezone.localdate().isoformat()
        self._apply_bootstrap()

    def clean_memo_posted_on(self):
        posted_on = self.cleaned_data["memo_posted_on"]
        if posted_on and posted_on > timezone.localdate():
            raise forms.ValidationError("The memo date can't be later than today. Post the memo first.")
        return posted_on


class CompletionTrackingForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CompletionRecord
        fields = [
            "completion_reference",
            "completion_date",
            "deadline",
            "announcement_reference",
            "announcement_date",
            "remarks",
        ]
        widgets = {
            "completion_date": forms.DateInput(attrs={"type": "date"}),
            "deadline": forms.DateInput(attrs={"type": "date"}),
            "announcement_date": forms.DateInput(attrs={"type": "date"}),
            "remarks": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, application=None, actor=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.application = application
        if application is not None:
            self.instance.application = application
            if hasattr(application, "case"):
                self.instance.recruitment_case = application.case
            self.instance.branch = application.branch
            self.instance.level = application.level
        if actor is not None:
            self.instance.tracked_by = actor
        branch = getattr(application, "branch", "")
        if branch == PositionPosting.Branch.PLANTILLA:
            self.fields["completion_reference"].label = "Appointment Reference"
            self.fields["completion_date"].label = "Appointment Date"
            self.fields["announcement_reference"].label = "Announcement Reference"
            self.fields["announcement_date"].label = "Announcement Date"
        else:
            self.fields["completion_reference"].label = "Contract Reference"
            self.fields["completion_date"].label = "Contract Date"
            self.fields.pop("announcement_reference")
            self.fields.pop("announcement_date")
        self.fields["deadline"].label = "Completion Deadline"
        self.fields["remarks"].label = "Completion Notes"
        self.fields["completion_reference"].required = False
        self.fields["completion_date"].required = False
        self.fields["deadline"].required = False
        # RD-8: the record's deadline is the one source the checklist email and
        # reminders read, so the client-confirmed two-week default lives here
        # (it used to sit on the email dialog, letting the two dates diverge).
        if not self.instance.pk or not self.instance.deadline:
            # Two weeks from the day the applicant was told the result (client fix, December
            # 2026: results wait for the memo), so the suggested date stays put instead of
            # moving forward each time the page opens. Older cases, told the moment they were
            # selected, count from the day the case reached Completion.
            case = getattr(application, "case", None)
            if application is not None and application.result_is_held:
                start = timezone.localdate()
                self.fields["deadline"].help_text = (
                    "The applicant has not been told the result yet. The two weeks should count "
                    "from the day the results are sent; adjust this date then if needed."
                )
            else:
                if application is not None and application.result_sent_at:
                    start = timezone.localdate(application.result_sent_at)
                    reason = "when the applicant was told the result"
                elif (
                    case is not None
                    and case.current_stage == RecruitmentCase.Stage.COMPLETION
                    and case.stage_entered_at
                ):
                    start = timezone.localdate(case.stage_entered_at)
                    reason = "when the application reached Completion"
                else:
                    start = timezone.localdate()
                    reason = "today"
                self.fields["deadline"].help_text = (
                    f"Suggested: two weeks from {start:%B} {start.day}, {start:%Y}, {reason}. "
                    "Change it if the office set a different window."
                )
            self.fields["deadline"].initial = start + timedelta(days=14)
        self.fields["remarks"].required = False
        # SL-13: moving a deadline is a deliberate act, so it asks for a reason. Required
        # only when the submitted date actually differs from the stored one — resubmitting
        # an unchanged historical deadline is an ordinary edit, not an extension.
        self.fields["deadline_change_reason"].required = False
        self._apply_bootstrap()

    deadline_change_reason = forms.CharField(
        label="Reason for changing the deadline",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
        help_text=(
            "Required only when you change the deadline. Recorded with the old and new "
            "dates, who changed it, and when."
        ),
    )

    @property
    def stored_deadline(self):
        """The deadline as it stands in the database, not as bound to this form."""
        if not self.instance.pk:
            return None
        return (
            type(self.instance)
            .objects.filter(pk=self.instance.pk)
            .values_list("deadline", flat=True)
            .first()
        )

    def clean_deadline(self):
        deadline = self.cleaned_data["deadline"]
        # SL-13: an elapsed deadline is historical evidence of lateness, not invalid data.
        # The old rule rejected it on every later edit, so marking a late-but-valid
        # requirement complete forced staff to move the deadline forward and erase the
        # evidence. The "not earlier than today" rule now applies only to a deadline that
        # is actually being set or changed.
        if deadline and deadline < timezone.localdate() and deadline != self.stored_deadline:
            raise forms.ValidationError(
                "A new completion deadline cannot be earlier than today. An existing "
                "deadline that has already passed can be left as it is."
            )
        if deadline and deadline != self.stored_deadline and far_ahead(deadline):
            raise forms.ValidationError(far_ahead_message(deadline))
        return deadline

    def _check_new_date(self, field_name):
        """A date typed or changed on this page cannot be before the application was sent in,
        nor more than a year from now: both are mistyped years. A date already on record is
        left alone, like a deadline that has passed."""
        value = self.cleaned_data.get(field_name)
        if not value or field_name not in self.changed_data:
            return value
        applied_on = (
            local_day(self.application.submitted_at)
            if self.application is not None and self.application.submitted_at
            else None
        )
        if applied_on and value < applied_on:
            raise forms.ValidationError(
                f"This date can't be before the application was submitted ({plain_day(applied_on)}). "
                "Check the year."
            )
        if far_ahead(value):
            raise forms.ValidationError(far_ahead_message(value))
        return value

    def clean_completion_date(self):
        return self._check_new_date("completion_date")

    def clean_announcement_date(self):
        return self._check_new_date("announcement_date")

    def clean(self):
        cleaned = super().clean()
        stored = self.stored_deadline
        submitted = cleaned.get("deadline")
        if self.instance.pk and submitted != stored:
            if not (cleaned.get("deadline_change_reason") or "").strip():
                self.add_error(
                    "deadline_change_reason",
                    "Record why the completion deadline is being changed.",
                )
        return cleaned


class CompletionRequirementForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CompletionRequirement
        fields = [
            "item_label",
            "status",
            "completed_on",
            "notes",
        ]
        widgets = {
            "completed_on": forms.DateInput(attrs={"type": "date"}),
            "notes": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["item_label"].label = "Requirement Item"
        self.fields["status"].label = "Status"
        self.fields["completed_on"].label = "Received on"
        self.fields["completed_on"].required = False
        self.fields["completed_on"].help_text = (
            "When the hard copy was actually received. Leave blank for today."
        )
        self.fields["notes"].label = "Notes"
        self.fields["notes"].required = False
        self._apply_bootstrap()

    def clean_completed_on(self):
        completed_on = self.cleaned_data.get("completed_on")
        if completed_on and completed_on > timezone.localdate():
            raise forms.ValidationError("The received date cannot be in the future.")
        return completed_on


class BaseCompletionRequirementFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        active_forms = 0
        for form in self.forms:
            if not hasattr(form, "cleaned_data") or not form.cleaned_data:
                continue
            if form.cleaned_data.get("DELETE"):
                continue
            if (form.cleaned_data.get("item_label") or "").strip():
                active_forms += 1
            # A hard copy cannot have been received before the application existed.
            received_on = form.cleaned_data.get("completed_on")
            application = getattr(self.instance, "application", None)
            applied_at = getattr(application, "submitted_at", None)
            if (
                received_on
                and applied_at
                and "completed_on" in form.changed_data
                and received_on < local_day(applied_at)
            ):
                form.add_error(
                    "completed_on",
                    "The received date can't be before the application was submitted "
                    f"({plain_day(applied_at)}). Check the year.",
                )
        if active_forms == 0:
            raise forms.ValidationError("Add at least one completion requirement item.")


CompletionRequirementFormSet = inlineformset_factory(
    CompletionRecord,
    CompletionRequirement,
    form=CompletionRequirementForm,
    formset=BaseCompletionRequirementFormSet,
    extra=3,
    can_delete=True,
)


class CompetencyRatingTemplateForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CompetencyRatingTemplate
        fields = ["scale_max", "instructions"]
        widgets = {
            "scale_max": forms.NumberInput(attrs={"min": "2", "max": "10"}),
            "instructions": forms.Textarea(attrs={"rows": 2}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["scale_max"].label = "Score scale (1 to N)"
        self.fields["scale_max"].help_text = (
            "Each competency is scored from 1 up to this number. Default is 4."
        )
        self.fields["instructions"].label = "Instructions for panel members"
        self.fields["instructions"].required = False
        self._apply_bootstrap()

    def clean_scale_max(self):
        scale_max = self.cleaned_data.get("scale_max")
        if scale_max is None or scale_max < 2:
            raise forms.ValidationError("The score scale must go up to at least 2.")
        if scale_max > 10:
            raise forms.ValidationError("Keep the score scale at 10 points or fewer.")
        return scale_max


class CompetencyDefinitionForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = CompetencyDefinition
        fields = ["group", "name", "weight"]
        widgets = {
            "weight": forms.NumberInput(attrs={"step": "0.01", "min": "0.01"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # All fields optional at the field level so a blank "add" row is simply
        # ignored; the formset validates the rows that actually carry a name.
        self.fields["group"].required = False
        self.fields["group"].choices = [("", "Select group")] + list(
            CompetencyDefinition.Group.choices
        )
        self.fields["group"].label = "Group"
        self.fields["name"].label = "Competency"
        self.fields["name"].required = False
        self.fields["weight"].label = "Weight"
        self.fields["weight"].required = False
        self._apply_bootstrap()


class BaseCompetencyDefinitionFormSet(BaseInlineFormSet):
    def clean(self):
        super().clean()
        active = 0
        seen = set()
        for form in self.forms:
            if not hasattr(form, "cleaned_data") or not form.cleaned_data:
                continue
            if form.cleaned_data.get("DELETE"):
                continue
            name = (form.cleaned_data.get("name") or "").strip()
            if not name:
                continue
            active += 1
            key = " ".join(name.lower().split())
            if key in seen:
                # Rated twice, one competency would count double in the member's score.
                form.add_error("name", f"\"{name}\" is already on the rating sheet.")
            seen.add(key)
            if not form.cleaned_data.get("group"):
                form.add_error("group", "Pick a group for this competency.")
            weight = form.cleaned_data.get("weight")
            if weight is None or weight <= 0:
                form.add_error("weight", "Weight must be greater than zero.")
        if active == 0:
            raise forms.ValidationError("Keep at least one competency on the rating sheet.")


CompetencyDefinitionFormSet = inlineformset_factory(
    CompetencyRatingTemplate,
    CompetencyDefinition,
    form=CompetencyDefinitionForm,
    formset=BaseCompetencyDefinitionFormSet,
    extra=0,
    can_delete=True,
)


class VacancyAssessmentWeightsForm(BootstrapFormMixin, forms.ModelForm):
    """Per-vacancy assessment weights (exam General/Technical split + CAR ETE/Exam/Interview
    split). Edited per Plantilla vacancy until scoring starts, then the row is locked."""

    class Meta:
        model = VacancyAssessmentWeights
        fields = [
            "ete_weight",
            "exam_weight",
            "interview_weight",
            "exam_general_weight",
            "exam_technical_weight",
        ]
        widgets = {
            "ete_weight": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "exam_weight": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "interview_weight": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "exam_general_weight": forms.NumberInput(
                attrs={"step": "0.01", "min": "0", "max": "100"}
            ),
            "exam_technical_weight": forms.NumberInput(
                attrs={"step": "0.01", "min": "0", "max": "100"}
            ),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["ete_weight"].label = "ETE weight (%)"
        self.fields["ete_weight"].help_text = (
            "Share of the overall CAR score from Education, Training, and Experience."
        )
        self.fields["exam_weight"].label = "Examination weight (%)"
        self.fields["exam_weight"].help_text = "Share of the overall CAR score from the exam."
        self.fields["interview_weight"].label = "Interview weight (%)"
        self.fields["interview_weight"].help_text = (
            "Share of the overall CAR score from the interview."
        )
        self.fields["exam_general_weight"].label = "General Ability weight (%)"
        self.fields["exam_general_weight"].help_text = (
            "Share of the exam score that comes from the General Ability component."
        )
        self.fields["exam_technical_weight"].label = "Technical weight (%)"
        self.fields["exam_technical_weight"].help_text = (
            "Share of the exam score that comes from the Technical component."
        )
        self._apply_bootstrap()


class VacancyAssessmentWeightsUnlockForm(BootstrapFormMixin, forms.Form):
    """SL-00: the reason that accompanies reopening a locked weight row for correction.
    The lock is deliberate, so the only way past it is a stated, audited reason."""

    reason = forms.CharField(
        label="Reason for unlocking",
        widget=forms.Textarea(attrs={"rows": 3}),
        max_length=1000,
        help_text=(
            "Explain the correction. It is recorded together with the split the finalized"
            " scores were computed against."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Record why the assessment weights are being unlocked.")
        return reason

    def clean(self):
        cleaned = super().clean()
        ete = cleaned.get("ete_weight")
        exam = cleaned.get("exam_weight")
        interview = cleaned.get("interview_weight")
        if None not in (ete, exam, interview) and ete + exam + interview != Decimal("100"):
            raise forms.ValidationError(
                "The ETE, Examination, and Interview weights must add up to 100%."
            )
        general = cleaned.get("exam_general_weight")
        technical = cleaned.get("exam_technical_weight")
        if general is not None and technical is not None:
            if general + technical != Decimal("100"):
                raise forms.ValidationError(
                    "The General Ability and Technical weights must add up to 100%."
                )
        return cleaned


class OfficePolicyForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = OfficePolicy
        fields = [
            "allow_extension_after_exam_scheduled",
            "allow_resubmission_deadline_extension",
            "interview_absence_decided_by",
            "withdrawal_recorded_by_owning_office",
            "rescind_cutoff",
            "cos_positions_multi_slot_allowed",
            "require_reason_for_suspend_close",
            "hide_applicant_names",
            "unreadable_form_handling",
            "core_panel_members",
        ]
        widgets = {"core_panel_members": forms.CheckboxSelectMultiple}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["core_panel_members"].queryset = RecruitmentUser.objects.filter(
            is_active=True, role=RecruitmentUser.Role.HRMPSB_MEMBER
        ).order_by("last_name", "first_name", "username")
        self.fields["core_panel_members"].required = False
        self.fields["core_panel_members"].label = "Standing HRMPSB panel"
        self.fields["core_panel_members"].help_text = (
            "The chair, vice chair and HR member: they sit on every vacancy's panel. End-user members "
            "are added per vacancy on its rating-sheet page. Leave empty to keep every "
            "HRMPSB member on every panel."
        )
        labels = {
            "allow_extension_after_exam_scheduled": (
                "Allow closing-date extension after the exam is scheduled"
            ),
            "allow_resubmission_deadline_extension": (
                "Resubmission deadline may be extended"
            ),
            "interview_absence_decided_by": "Interview absences are decided by",
            "withdrawal_recorded_by_owning_office": (
                "Owning office may record withdrawals while the other office holds the batch"
            ),
            "rescind_cutoff": "When a selection can no longer be taken back",
            "cos_positions_multi_slot_allowed": (
                "COS vacancies may fill more than one position"
            ),
            "require_reason_for_suspend_close": (
                "Suspend and Close require a reason"
            ),
            "hide_applicant_names": "Hide applicant names",
            "unreadable_form_handling": (
                "When the system can't read a PDS or Work Experience Sheet"
            ),
        }
        for field_name, label in labels.items():
            self.fields[field_name].label = label
        self._apply_bootstrap()

    def clean_core_panel_members(self):
        members = self.cleaned_data.get("core_panel_members")
        chosen = len(members) if members is not None else 0
        if "core_panel_members" in self.changed_data and 0 < chosen < PANEL_QUORUM:
            raise forms.ValidationError(
                f"Choose at least {PANEL_QUORUM} members, or none. An interview needs ratings "
                f"from at least {PANEL_QUORUM} panel members, and the standing panel sits on "
                "every vacancy."
            )
        return members


class ResubmissionDeadlineExtensionForm(BootstrapFormMixin, forms.Form):
    new_deadline = forms.DateField(
        label="New resubmission deadline",
        widget=forms.DateInput(attrs={"type": "date"}),
    )
    reason = forms.CharField(
        label="Reason for extending",
        max_length=1000,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, current_deadline=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.current_deadline = current_deadline
        self.fields["new_deadline"].widget.attrs["min"] = timezone.localdate().isoformat()
        self._apply_bootstrap()

    def clean_new_deadline(self):
        new_deadline = self.cleaned_data["new_deadline"]
        if new_deadline < timezone.localdate():
            raise forms.ValidationError("The new resubmission deadline cannot be in the past.")
        if self.current_deadline and new_deadline <= self.current_deadline:
            raise forms.ValidationError("The new deadline must be later than the current deadline.")
        if far_ahead(new_deadline):
            raise forms.ValidationError(far_ahead_message(new_deadline))
        return new_deadline


class CaseClosureForm(BootstrapFormMixin, forms.Form):
    closure_notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 3}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["closure_notes"].label = "Closure Notes"
        self._apply_bootstrap()


class ScreeningReviewForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    DOCUMENT_STATUS_PREFIX = "document_status__"
    DOCUMENT_REMARKS_PREFIX = "document_remarks__"
    COMPLETENESS_BLOCKING_DOCUMENT_STATUSES = {
        ScreeningDocumentReview.ReviewStatus.NOT_REVIEWED,
        ScreeningDocumentReview.ReviewStatus.RETURN_FOR_RESUBMISSION,
        ScreeningDocumentReview.ReviewStatus.NOT_SUBMITTED,
    }
    # Reviewers only ever pick between two document outcomes: the uploaded
    # file either complies or goes back to the applicant. The remaining
    # statuses are system-applied, never chosen here: NOT_REVIEWED is the
    # undecided default (rendered as the blank placeholder), and
    # NOT_SUBMITTED / NOT_APPLICABLE auto-fill the fixed rows for missing or
    # not-applicable requirements.
    EDITABLE_DOCUMENT_STATUS_CHOICES = (
        ("", "Select status"),
        (
            ScreeningDocumentReview.ReviewStatus.COMPLIED.value,
            ScreeningDocumentReview.ReviewStatus.COMPLIED.label,
        ),
        (
            ScreeningDocumentReview.ReviewStatus.RETURN_FOR_RESUBMISSION.value,
            ScreeningDocumentReview.ReviewStatus.RETURN_FOR_RESUBMISSION.label,
        ),
    )

    class Meta:
        model = ScreeningRecord
        # RD-1: completeness_status is NOT an input. Intake guarantees every
        # required file is uploaded and step 1 determines each file's validity,
        # so completeness is derived from the document review and shown as a
        # computed banner. The model field still persists (CAR/exports/locked
        # views/audit read it) — see derive_completeness_status.
        # RD-3: the ETE score inputs are gone — screening checks papers, the CAR
        # gives grades. The model fields stay (historical records + the CAR read
        # fallback), but new records never populate them; ApplicationETERating
        # on the CAR screen is the only live source.
        fields = [
            "completeness_notes",
            "qualification_outcome",
            "screening_notes",
        ]
        widgets = {
            "completeness_notes": forms.Textarea(attrs={"rows": 3}),
            "screening_notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        self.application = kwargs.pop("application", None)
        self.draft = kwargs.pop("draft", False)
        self.document_review_fields = []
        self._document_review_field_metadata = []
        # The documents the name check could not confirm: the reviewer looks at these first.
        self.name_check_first = []
        super().__init__(*args, **kwargs)
        self.fields["completeness_notes"].label = "Completeness Observations"
        self.fields["completeness_notes"].required = False
        self.fields["completeness_notes"].help_text = (
            "Optional. Note anything about the submitted documents worth recording."
        )
        self.fields["qualification_outcome"].label = "Qualification Outcome"
        self.fields["screening_notes"].label = "Screening Notes"
        self._build_document_review_fields()
        self._apply_bootstrap()
        for field_meta in self._document_review_field_metadata:
            field = self.fields[field_meta["field_name"]]
            existing_class = field.widget.attrs.get("class", "")
            field.widget.attrs["class"] = f"{existing_class} rg-scr-status-select js-doc-status".strip()
            remarks_field = self.fields[field_meta["remarks_field_name"]]
            existing_remarks_class = remarks_field.widget.attrs.get("class", "")
            remarks_field.widget.attrs["class"] = (
                f"{existing_remarks_class} rg-scr-remarks-field js-doc-remarks"
            ).strip()
        if self.draft:
            # Draft saves persist whatever the reviewer has entered so far; the
            # completeness/qualification requirements are enforced only on finalize.
            for field in self.fields.values():
                field.required = False

    def _existing_document_reviews_by_key(self):
        if not self.instance or not self.instance.pk:
            return {}
        return {
            review.document_key: review
            for review in self.instance.document_reviews.select_related("evidence_item")
        }

    def _document_status_field_name(self, requirement):
        return f"{self.DOCUMENT_STATUS_PREFIX}{requirement.code}"

    def _document_remarks_field_name(self, requirement):
        return f"{self.DOCUMENT_REMARKS_PREFIX}{requirement.code}"

    def _build_document_review_fields(self):
        if self.application is None:
            return

        current_documents = get_current_applicant_document_map(self.application)
        existing_reviews = self._existing_document_reviews_by_key()
        status_labels = dict(ScreeningDocumentReview.ReviewStatus.choices)
        for display_order, requirement in enumerate(
            get_applicant_document_requirements(self.application),
            start=1,
        ):
            evidence = current_documents.get(requirement.code)
            existing_review = existing_reviews.get(requirement.code)
            # The applicant replaced the file this review was about (a resubmission): the
            # earlier verdict and note were for the old file, so the row starts fresh and
            # the old note is shown for reference rather than sitting in the box.
            is_resubmitted = bool(
                evidence is not None
                and existing_review is not None
                and existing_review.evidence_item_id
                and existing_review.evidence_item_id != evidence.pk
            )
            is_not_applicable = (
                requirement.conditional_on_performance_rating
                and self.application.performance_rating_not_applicable
                and evidence is None
            )
            is_required_for_completeness = requirement.is_required or (
                requirement.conditional_on_performance_rating
                and not self.application.performance_rating_not_applicable
            )

            if is_not_applicable:
                initial_status = ScreeningDocumentReview.ReviewStatus.NOT_APPLICABLE
                status_is_fixed = True
            elif evidence is None and is_required_for_completeness:
                initial_status = ScreeningDocumentReview.ReviewStatus.NOT_SUBMITTED
                status_is_fixed = True
            elif evidence is None:
                initial_status = ScreeningDocumentReview.ReviewStatus.NOT_APPLICABLE
                status_is_fixed = True
            elif is_resubmitted:
                initial_status = ScreeningDocumentReview.ReviewStatus.NOT_REVIEWED
                status_is_fixed = False
            elif existing_review is not None:
                initial_status = existing_review.status
                status_is_fixed = False
            else:
                initial_status = ScreeningDocumentReview.ReviewStatus.NOT_REVIEWED
                status_is_fixed = False

            field_name = self._document_status_field_name(requirement)
            remarks_field_name = self._document_remarks_field_name(requirement)
            widget = forms.HiddenInput if status_is_fixed else forms.Select
            # Fixed rows submit their system-applied value through a hidden
            # input, so they keep the full choice set to validate; the editable
            # dropdown is limited to the two reviewer-selectable outcomes.
            status_choices = (
                ScreeningDocumentReview.ReviewStatus.choices
                if status_is_fixed
                else self.EDITABLE_DOCUMENT_STATUS_CHOICES
            )
            self.fields[field_name] = forms.ChoiceField(
                choices=status_choices,
                required=False,
                initial=initial_status,
                widget=widget(
                    attrs={
                        "data-document-key": requirement.code,
                        "data-required": "true" if is_required_for_completeness else "false",
                    }
                ),
            )
            self.fields[remarks_field_name] = forms.CharField(
                required=False,
                initial=(
                    existing_review.remarks
                    if existing_review is not None and not is_resubmitted
                    else ""
                ),
                label=f"Note for {requirement.title}",
                widget=forms.Textarea(
                    attrs={
                        "rows": 2,
                        "data-document-key": requirement.code,
                        "placeholder": "Add review notes or resubmission instructions.",
                    }
                ),
            )
            metadata = {
                "field_name": field_name,
                "remarks_field_name": remarks_field_name,
                "requirement": requirement,
                "evidence": evidence,
                # What the form check found (PDS, Work Experience Sheet); None for the rest.
                "form_check_note": (
                    form_gate.reviewer_note(evidence)
                    if form_gate.is_checked_form(requirement.code)
                    else None
                ),
                # Whether the applicant's own name was read on the file; None when not kept.
                "name_check_note": name_gate.reviewer_note(evidence),
                "is_submitted": evidence is not None,
                "is_not_applicable": is_not_applicable,
                "is_required_for_completeness": is_required_for_completeness,
                "requirement_label": (
                    "Not applicable" if is_not_applicable else requirement.applicant_label
                ),
                "initial_status": initial_status,
                "initial_status_label": status_labels.get(initial_status, initial_status),
                "status_is_fixed": status_is_fixed,
                "display_order": display_order,
                "is_resubmitted": is_resubmitted,
                "earlier_note": existing_review.remarks if is_resubmitted else "",
            }
            if metadata["name_check_note"] and metadata["name_check_note"]["needs_look"]:
                self.name_check_first.append(str(requirement.title))
            self._document_review_field_metadata.append(metadata)
            self.document_review_fields.append(
                {
                    **metadata,
                    "field": self[field_name],
                    "remarks_field": self[remarks_field_name],
                }
            )

    def _collect_document_reviews(self, cleaned_data):
        status_values = {value for value, _label in ScreeningDocumentReview.ReviewStatus.choices}
        document_reviews = []
        for field_meta in self._document_review_field_metadata:
            field_name = field_meta["field_name"]
            remarks_field_name = field_meta["remarks_field_name"]
            status = cleaned_data.get(field_name) or field_meta["initial_status"]
            remarks = (cleaned_data.get(remarks_field_name) or "").strip()
            cleaned_data[remarks_field_name] = remarks
            if field_meta["status_is_fixed"]:
                status = field_meta["initial_status"]
                cleaned_data[field_name] = status
            if status not in status_values:
                self.add_error(field_name, "Select a valid document review status.")
                continue
            if (
                status == ScreeningDocumentReview.ReviewStatus.NOT_APPLICABLE
                and field_meta["is_required_for_completeness"]
                and not field_meta["is_not_applicable"]
            ):
                self.add_error(field_name, "Required documents cannot be marked not applicable.")
            if (
                status == ScreeningDocumentReview.ReviewStatus.COMPLIED
                and field_meta["evidence"] is None
            ):
                self.add_error(field_name, "A missing document cannot be marked Complied.")
            if (
                status == ScreeningDocumentReview.ReviewStatus.RETURN_FOR_RESUBMISSION
                and not remarks
            ):
                self.add_error(
                    remarks_field_name,
                    "Add the instruction the applicant should follow for this resubmission.",
                )
            document_reviews.append(
                {
                    "document_key": field_meta["requirement"].code,
                    "requirement_title": field_meta["requirement"].title,
                    "requirement_label": field_meta["requirement_label"],
                    "status": status,
                    "remarks": remarks,
                    "is_required": field_meta["is_required_for_completeness"],
                    "is_not_applicable": field_meta["is_not_applicable"],
                    "evidence_item": field_meta["evidence"],
                    "display_order": field_meta["display_order"],
                }
            )
        cleaned_data["document_reviews"] = document_reviews
        return document_reviews

    def clean(self):
        cleaned_data = super().clean()
        document_reviews = self._collect_document_reviews(cleaned_data)
        if self.draft:
            # Ranges/formats are validated above; completeness and cross-field
            # consistency are enforced only on finalize, so partial autosaves and
            # manual "Save draft" of an in-progress form are not rejected.
            return cleaned_data
        qualification_outcome = cleaned_data.get("qualification_outcome")
        screening_notes = (cleaned_data.get("screening_notes") or "").strip()
        if (
            self.application is not None
            and hasattr(self.application, "case")
            and self.application.case.case_status
            == RecruitmentCase.CaseStatus.AWAITING_RESUBMISSION
            and qualification_outcome
            != ScreeningRecord.QualificationOutcome.NOT_QUALIFIED
        ):
            self.add_error(
                "qualification_outcome",
                PENDING_RESUBMISSION_SCREENING_FINALIZE_MESSAGE,
            )
        blocking_reviews = [
            review
            for review in document_reviews
            if review["is_required"]
            and review["status"] in self.COMPLETENESS_BLOCKING_DOCUMENT_STATUSES
        ]
        # RD-1 asymmetric gate, enforced server-side (never hidden-buttons only):
        # "Qualified" needs every required document Complied — an applicant is
        # never passed on evidence that has not been validated. "Not Qualified"
        # stays available at any time: a valid document can be a definitive
        # disqualifier, and making someone fix paperwork just to be rejected is
        # pointless.
        if (
            qualification_outcome == ScreeningRecord.QualificationOutcome.QUALIFIED
            and blocking_reviews
        ):
            blocking_labels = "; ".join(
                review["requirement_title"] for review in blocking_reviews
            )
            self.add_error(
                "qualification_outcome",
                "Every required document must be marked Complied before this applicant "
                f"can be marked Qualified. Still waiting: {blocking_labels}. Return the "
                "flagged documents to the applicant, or record Not Qualified with the reason.",
            )
        if (
            qualification_outcome == ScreeningRecord.QualificationOutcome.NOT_QUALIFIED
            and not screening_notes
        ):
            self.add_error(
                "screening_notes",
                "Write why the applicant does not qualify before marking them Not Qualified.",
            )
        return cleaned_data


class ExamRecordForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    SCORE_RANGE_MESSAGE = "Enter a score from 0 to 100."
    SCORE_FIELD_NAMES = ("technical_score", "general_score")

    evidence_file = forms.FileField(
        label="Optional Supporting File",
        required=False,
        help_text="Attach a supporting exam file when available. This is saved with the secured application files.",
    )

    class Meta:
        model = ExamRecord
        fields = [
            "exam_type",
            "exam_status",
            "exam_result",
            "technical_score",
            "technical_result",
            "general_score",
            "general_result",
            "exam_date",
            "administered_by",
            "valid_from",
            "valid_until",
            "exam_notes",
            "evidence_file",
        ]
        widgets = {
            "technical_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "general_score": forms.NumberInput(attrs={"step": "0.01", "min": "0", "max": "100"}),
            "exam_result": forms.HiddenInput(),
            "technical_result": forms.HiddenInput(),
            "general_result": forms.HiddenInput(),
            "exam_date": forms.DateInput(attrs={"type": "date"}),
            "valid_from": forms.DateInput(attrs={"type": "date"}),
            "valid_until": forms.DateInput(attrs={"type": "date"}),
            "exam_notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        self.application = kwargs.pop("application", None)
        self.draft = kwargs.pop("draft", False)
        super().__init__(*args, **kwargs)
        self.component_section_label = "General Ability and Technical Components"
        # Per-vacancy exam weights drive both the help copy and the live overall preview.
        # Defaults (60/40) apply when there is no application or no weights row yet.
        self.exam_general_weight_label = "60"
        self.exam_technical_weight_label = "40"
        # RD-2: every branch scores General + Technical against the vacancy's own
        # weights (COS included — assumption pending client confirmation, which a
        # weights change would satisfy without touching this code).
        if self.application:
            exam_weights = self.application.position.assessment_weights_or_default
            self.exam_general_weight_label = format_weight_percentage(exam_weights.exam_general_weight)
            self.exam_technical_weight_label = format_weight_percentage(exam_weights.exam_technical_weight)
        self.component_weight_display = (
            f"General Ability ({self.exam_general_weight_label}%) and "
            f"Technical ({self.exam_technical_weight_label}%) scores are recorded separately."
        )
        self.exam_type_is_fixed = False
        self.exam_type_fixed_label = ""
        self.administered_by_is_fixed = False
        self.administered_by_fixed_label = ""
        self.fields["exam_type"].label = "Exam Type"
        self.fields["exam_status"].label = "Exam Status"
        self.fields["exam_result"].label = "Overall Result"
        self.fields["technical_score"].label = "Technical Score"
        self.fields["technical_result"].label = "Technical Result"
        self.fields["general_score"].label = "General Ability Score"
        self.fields["general_result"].label = "General Ability Result"
        self.fields["exam_date"].label = "Exam Date"
        self.fields["administered_by"].label = "Administered By"
        self.fields["valid_from"].label = "Valid from"
        self.fields["valid_until"].label = "Valid until"
        self.fields["exam_notes"].label = "Exam notes"
        self.fields["exam_notes"].required = False
        self.fields["exam_result"].required = False
        self.fields["technical_score"].required = False
        self.fields["technical_result"].required = False
        self.fields["general_score"].required = False
        self.fields["general_result"].required = False
        self.fields["exam_date"].required = False
        self.fields["administered_by"].required = False
        self.fields["valid_from"].required = False
        self.fields["valid_until"].required = False
        self.fields["exam_type"].choices = self._exam_type_choices()
        self.fields["administered_by"].choices = self._administered_by_choices()
        for field_name in self.SCORE_FIELD_NAMES:
            self.fields[field_name].widget.attrs.update(
                {
                    "min": "0",
                    "max": "100",
                    "data-score-limit": "true",
                    "data-score-label": self.fields[field_name].label,
                }
            )
        self.fields["exam_type"].help_text = "Set by the recruitment branch and hiring-process rules."
        self.fields["administered_by"].help_text = "Office responsible under the CHD hiring process."
        if self.application:
            self.fields["technical_score"].label = "Technical Score"
            self.fields["general_score"].label = "General Ability Score"
            if self.application.branch == PositionPosting.Branch.COS:
                self.component_section_label = "COS Examination Components"
        self._apply_fixed_choice_display(
            "exam_type",
            "exam_type_is_fixed",
            "exam_type_fixed_label",
        )
        self._apply_fixed_choice_display(
            "administered_by",
            "administered_by_is_fixed",
            "administered_by_fixed_label",
        )
        if self.exam_type_is_fixed:
            self.fields["exam_type"].help_text = (
                "Automatically set from the recruitment branch and hiring-process rules."
            )
        if self.administered_by_is_fixed:
            self.fields["administered_by"].help_text = (
                "Automatically set from the branch-specific hiring-process procedure."
            )
        if self.draft:
            for field in self.fields.values():
                field.required = False
        self._apply_bootstrap()

    def _exam_type_choices(self):
        choices = [("", "Select exam type")]
        if not self.application:
            return choices + list(ExamRecord.ExamType.choices)
        if self.application.branch == PositionPosting.Branch.COS:
            return choices + [
                (
                    ExamRecord.ExamType.END_USER_ASSESSMENT,
                    ExamRecord.ExamType.END_USER_ASSESSMENT.label,
                )
            ]
        return choices + [
            (
                ExamRecord.ExamType.TECHNICAL_PRACTICAL,
                ExamRecord.ExamType.TECHNICAL_PRACTICAL.label,
            )
        ]

    def _administered_by_choices(self):
        choices = [("", "Select administering office")]
        if not self.application:
            return choices + list(ExamRecord.AdministeredBy.choices)
        if self.application.branch == PositionPosting.Branch.COS:
            return choices + [
                (
                    ExamRecord.AdministeredBy.END_USER,
                    ExamRecord.AdministeredBy.END_USER.label,
                ),
            ]
        return choices + [
            (
                ExamRecord.AdministeredBy.HRMS,
                ExamRecord.AdministeredBy.HRMS.label,
            ),
        ]

    def _required_score_fields_for_type(self, exam_type):
        if exam_type == ExamRecord.ExamType.TECHNICAL_PRACTICAL:
            return ("technical_score", "general_score")
        if exam_type == ExamRecord.ExamType.END_USER_ASSESSMENT:
            return ("general_score",)
        return ()

    def clean(self):
        cleaned_data = super().clean()
        for field_name in self.SCORE_FIELD_NAMES:
            value = cleaned_data.get(field_name)
            if value is not None and (value < 0 or value > 100):
                self.add_error(field_name, self.SCORE_RANGE_MESSAGE)
        valid_from = cleaned_data.get("valid_from")
        valid_until = cleaned_data.get("valid_until")
        if valid_from and valid_until and valid_until < valid_from:
            self.add_error("valid_until", "The \"valid until\" date cannot be earlier than the \"valid from\" date.")
        else:
            try:
                check_exam_validity_window(valid_from, valid_until, cleaned_data.get("exam_date"))
            except ValueError as exc:
                self.add_error("valid_until", str(exc))

        exam_status = cleaned_data.get("exam_status")
        score_values = {
            field_name: cleaned_data.get(field_name)
            for field_name in self.SCORE_FIELD_NAMES
        }
        if exam_status == ExamRecord.ExamStatus.COMPLETED:
            if not self.draft and not cleaned_data.get("exam_date"):
                self.add_error("exam_date", "Provide the date the examination was administered.")
            if not self.draft and not cleaned_data.get("administered_by"):
                self.add_error("administered_by", "Select who administered the examination.")
            if not self.draft:
                for field_name in self._required_score_fields_for_type(cleaned_data.get("exam_type")):
                    if score_values[field_name] is None and not self.has_error(field_name):
                        self.add_error(field_name, "Enter this required exam score.")
        elif exam_status in {ExamRecord.ExamStatus.WAIVED, ExamRecord.ExamStatus.ABSENT}:
            # An absent or waived candidate took no exam, so a typed score is refused rather
            # than quietly dropped (client IT request).
            status_label = ExamRecord.ExamStatus(exam_status).label
            for field_name in self.SCORE_FIELD_NAMES:
                if score_values[field_name] is not None and not self.has_error(field_name):
                    self.add_error(
                        field_name,
                        f"This candidate is marked {status_label}, so no score can be given. "
                        "Clear this score, or change the status to Completed.",
                    )
                cleaned_data[field_name] = None
            cleaned_data["valid_from"] = None
            cleaned_data["valid_until"] = None
            if not self.draft and not cleaned_data.get("exam_notes"):
                self.add_error("exam_notes", "Explain why the exam was waived or missed.")
        return cleaned_data

    def clean_evidence_file(self):
        uploaded_file = self.cleaned_data.get("evidence_file")
        if uploaded_file:
            try:
                validate_applicant_document_upload(uploaded_file)
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return uploaded_file


class ExamScheduleForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    scheduled_for = forms.DateTimeField(
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
    )

    class Meta:
        model = ExamSchedule
        fields = [
            "scheduled_for",
            "venue",
            "instructions",
            "notice_delivery",
        ]
        widgets = {
            "instructions": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["scheduled_for"].label = "Exam Schedule"
        # Gray out past dates in the calendar picker (courtesy only — the
        # server-side past-date rule in clean_scheduled_for stays authoritative).
        self.fields["scheduled_for"].widget.attrs["min"] = timezone.localtime().strftime(
            "%Y-%m-%dT00:00"
        )
        self.fields["venue"].label = "Exam Venue"
        self.fields["instructions"].label = "Instructions for the Applicant"
        self.fields["instructions"].required = False
        self.fields["notice_delivery"].label = "How the applicant will be notified"
        self._apply_bootstrap()

    def clean_scheduled_for(self):
        scheduled_for = self.cleaned_data.get("scheduled_for")
        if scheduled_for is None:
            return scheduled_for
        cutoff = timezone.now() - timedelta(minutes=5)
        if scheduled_for >= cutoff:
            if far_ahead(scheduled_for):
                # A mistyped year would send every candidate a notice for the wrong date.
                raise forms.ValidationError(far_ahead_message(scheduled_for))
            return scheduled_for
        if (
            self.instance
            and self.instance.pk
            and self.instance.scheduled_for == scheduled_for
            and self.instance.scheduled_for < cutoff
        ):
            return scheduled_for
        raise forms.ValidationError("The exam can't be scheduled in the past.")


class InterviewSessionForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    scheduled_for = forms.DateTimeField(
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
    )

    class Meta:
        model = InterviewSession
        fields = [
            "scheduled_for",
            "location",
            "session_notes",
        ]
        widgets = {
            "session_notes": forms.Textarea(attrs={"rows": 4}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["scheduled_for"].label = "Interview Schedule"
        # Gray out past dates in the calendar picker (courtesy only — the
        # server-side past-date rule in clean_scheduled_for stays authoritative).
        self.fields["scheduled_for"].widget.attrs["min"] = timezone.localtime().strftime(
            "%Y-%m-%dT00:00"
        )
        self.fields["location"].label = "Where the interview happens"
        self.fields["session_notes"].label = "Session Notes"
        self.fields["session_notes"].required = False
        self._apply_bootstrap()

    def clean_scheduled_for(self):
        scheduled_for = self.cleaned_data.get("scheduled_for")
        if scheduled_for is None:
            return scheduled_for
        cutoff = timezone.now() - timedelta(minutes=5)
        if scheduled_for >= cutoff:
            if far_ahead(scheduled_for):
                # A mistyped year would send every candidate a notice for the wrong date.
                raise forms.ValidationError(far_ahead_message(scheduled_for))
            return scheduled_for
        if (
            self.instance
            and self.instance.pk
            and self.instance.scheduled_for == scheduled_for
            and self.instance.scheduled_for < cutoff
        ):
            return scheduled_for
        raise forms.ValidationError("The interview can't be scheduled in the past.")


class InterviewRatingForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = InterviewRating
        # rating_score is no longer hand-entered — it is computed from the
        # per-competency scores below.
        fields = [
            "rated_by",
            "rating_notes",
            "justification",
        ]
        widgets = {
            "rated_by": forms.Select(),
            "rating_notes": forms.Textarea(attrs={"rows": 3}),
            "justification": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, application=None, actor=None, template=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.application = application
        self.actor = actor
        self.template = template
        self.competencies = list(template.competencies.all()) if template else []
        self.is_support_encoding = self._is_support_encoding()
        self.fields["rated_by"].label = "Actual HRMPSB Rater"
        self.fields["rated_by"].queryset = self._rater_queryset()
        self.fields["rating_notes"].label = "Rating Notes"
        self.fields["justification"].label = "Justification"
        self.fields["rating_notes"].required = False
        self.fields["justification"].required = False
        if self.is_support_encoding:
            self.fields["rated_by"].required = True
            self.fields["rated_by"].help_text = (
                "Select the HRMPSB member who actually gave the paper-based rating."
            )
        else:
            self.fields["rated_by"].required = False
            self.fields["rated_by"].widget = forms.HiddenInput()
            if self.actor is not None:
                self.fields["rated_by"].initial = self.actor.pk
        self._build_competency_fields()
        self._apply_bootstrap()

    @staticmethod
    def score_field_name(competency):
        return f"score_{competency.id}"

    def _build_competency_fields(self):
        existing = {}
        if self.instance and self.instance.pk:
            existing = {
                score.competency_id: score.score
                for score in self.instance.competency_scores.all()
            }
        for competency in self.competencies:
            field = forms.DecimalField(
                label=competency.name,
                min_value=self.template.scale_min,
                max_value=self.template.scale_max,
                max_digits=4,
                decimal_places=2,
                error_messages={
                    "max_decimal_places": "Use up to two decimals, like 3.25.",
                    "invalid": "Enter a number, like 3 or 3.25.",
                },
                widget=forms.NumberInput(
                    attrs={
                        "min": self.template.scale_min,
                        "max": self.template.scale_max,
                        "step": "0.01",
                        "class": "rg-competency-score-input",
                        "data-weight": str(competency.weight),
                    }
                ),
            )
            field.initial = existing.get(competency.id)
            self.fields[self.score_field_name(competency)] = field

    def grouped_competency_fields(self):
        """Yield ``(group_label, [bound_field, ...])`` so the template can render the
        score grid under its Core / Organizational / Technical headings."""
        groups = []
        for group_value, group_label in CompetencyDefinition.Group.choices:
            bound = [
                self[self.score_field_name(competency)]
                for competency in self.competencies
                if competency.group == group_value
            ]
            if bound:
                groups.append((group_label, bound))
        return groups

    def _is_support_encoding(self):
        if self.application is None or self.actor is None:
            return False
        case = getattr(self.application, "case", None)
        return (
            self.application.branch == PositionPosting.Branch.PLANTILLA
            and case is not None
            and case.current_stage == "hrmpsb_review"
            and self.actor.role in {
                RecruitmentUser.Role.SECRETARIAT,
                RecruitmentUser.Role.HRM_CHIEF,
            }
        )

    def _rater_queryset(self):
        queryset = RecruitmentUser.objects.filter(is_active=True).order_by(
            "last_name",
            "first_name",
            "username",
        )
        if self.is_support_encoding:
            return queryset.filter(role=RecruitmentUser.Role.HRMPSB_MEMBER)
        if self.actor is not None:
            return queryset.filter(pk=self.actor.pk)
        return queryset.none()

    def clean_rated_by(self):
        rated_by = self.cleaned_data.get("rated_by")
        if self.is_support_encoding:
            if rated_by is None:
                raise forms.ValidationError("Select the HRMPSB member who gave the paper rating.")
            if rated_by.role != RecruitmentUser.Role.HRMPSB_MEMBER:
                raise forms.ValidationError("The actual rater must be an HRMPSB member.")
            return rated_by
        return self.actor or rated_by

    def clean(self):
        cleaned = super().clean()
        if not self.template:
            return cleaned
        scores = {}
        for competency in self.competencies:
            value = cleaned.get(self.score_field_name(competency))
            if value is None:
                # The per-field DecimalField already flags the missing/out-of-range
                # value; just don't compute a partial score.
                continue
            scores[competency] = value
        cleaned["competency_scores"] = scores
        if len(scores) == len(self.competencies) and self.competencies:
            rating_value = compute_competency_rating_score(self.template, scores)
            cleaned["computed_rating_score"] = rating_value
            justification = (cleaned.get("justification") or "").strip()
            if (
                rating_value < Decimal("75") or rating_value > Decimal("98")
            ) and not justification:
                self.add_error(
                    "justification",
                    "Give a reason when the computed rating is below 75 or above 98.",
                )
        return cleaned


class SimpleInterviewRatingForm(BootstrapFormMixin, forms.Form):
    """COS interview rating: a single end-user / HRMS score (0-100) plus notes,
    instead of the competency rating sheet (spec §6.2). A justification is required
    when the score lands below 75 or above 98 (mirrors the competency path)."""

    rating_score = forms.DecimalField(
        label="Interview Score (0-100)",
        max_digits=5,
        decimal_places=2,
        min_value=0,
        max_value=100,
        widget=forms.NumberInput(attrs={"min": 0, "max": 100, "step": "0.01"}),
    )
    rating_notes = forms.CharField(
        label="Notes",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    justification = forms.CharField(
        label="Justification",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean(self):
        cleaned = super().clean()
        score = cleaned.get("rating_score")
        justification = (cleaned.get("justification") or "").strip()
        if (
            score is not None
            and (score < Decimal("75") or score > Decimal("98"))
            and not justification
        ):
            self.add_error(
                "justification",
                "Give a reason when the interview score is below 75 or above 98.",
            )
        return cleaned


class InterviewAbsenceForm(BootstrapFormMixin, forms.Form):
    """SL-06: record that the candidate did not attend. No score field, deliberately."""

    notes = forms.CharField(
        label="What happened",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Recorded with the absence — no score is written for a no-show.",
    )
    remove_ratings = forms.BooleanField(
        required=False,
        label="Remove the saved ratings",
        help_text=(
            "Ratings were already saved for this candidate. Tick this if they were saved by "
            "mistake: the absence is recorded, the ratings are removed, and the audit log "
            "keeps who rated and what they gave."
        ),
    )

    def __init__(self, *args, saved_ratings=0, **kwargs):
        super().__init__(*args, **kwargs)
        # How many ratings this interview already carries; the tick box shows only then.
        self.saved_ratings = saved_ratings
        self._apply_bootstrap()

    def clean_notes(self):
        notes = (self.cleaned_data.get("notes") or "").strip()
        if not notes:
            raise forms.ValidationError("Record what happened at the scheduled interview.")
        return notes


class CosVacancyDeliberationRescindForm(BootstrapFormMixin, forms.Form):
    """SL-14 (COS): void a recorded COS deliberation pick so the round can be decided again.

    Same shape as the Plantilla rescission form — the pick is preserved untouched and this
    only supplies the reason and any authority reference recorded against it."""

    reason = forms.CharField(
        label="Reason for taking back this pick",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Recorded permanently against the original pick, which stays on file unchanged."
        ),
    )
    reference = forms.CharField(
        label="Supporting authority or reference",
        required=False,
        max_length=255,
        help_text="Optional — e.g. the memorandum or letter authorising the correction.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()


class FinalSelectionRescindForm(BootstrapFormMixin, forms.Form):
    """SL-14: void a recorded selection so the vacancy can be decided again.

    The original record is preserved untouched; this only supplies the reason and any
    authority reference that go on the rescission."""

    reason = forms.CharField(
        label="Reason for taking back this selection",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Recorded permanently against the original selection, which stays on file unchanged."
        ),
    )
    reference = forms.CharField(
        label="Supporting authority or reference",
        required=False,
        max_length=255,
        help_text="Optional — e.g. the memorandum or letter authorising the correction.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Record why this selection is being taken back.")
        return reason


class RecruitmentEntryCancellationForm(BootstrapFormMixin, forms.Form):
    """SL-11: cancelling a published vacancy closes live cases and emails their applicants,
    so it demands a stated reason rather than being another one-click status toggle."""

    reason = forms.CharField(
        label="Reason for cancelling this vacancy",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "Recorded on the vacancy, on every affected application, and in the notice each "
            "applicant receives."
        ),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Record why this vacancy is being cancelled.")
        return reason


class ApplicationWithdrawalForm(BootstrapFormMixin, forms.Form):
    """SL-10: record an applicant's withdrawal, with their request attached as evidence."""

    reason = forms.CharField(
        label="Reason and reference",
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text=(
            "What the applicant asked for and how it reached the office — e.g. the date "
            "and sender of the email."
        ),
    )
    file = forms.FileField(
        label="The applicant's written request",
        required=False,
        help_text="Attach the email or letter. Strongly recommended for the record.",
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError(
                "Record the reason and reference for this withdrawal."
            )
        return reason

    def clean_file(self):
        uploaded_file = self.cleaned_data.get("file")
        if uploaded_file:
            try:
                validate_applicant_document_upload(uploaded_file)
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return uploaded_file


class ApplicantContactUpdateForm(BootstrapFormMixin, forms.Form):
    new_email = forms.EmailField(label="New email address")
    new_phone = forms.CharField(
        label="Phone number",
        required=False,
        help_text="Philippine mobile number; leave blank to clear the number on file.",
    )
    reason = forms.CharField(
        label="Reason for correction",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, application=None, **kwargs):
        super().__init__(*args, **kwargs)
        if application is not None and not self.is_bound:
            self.initial.setdefault("new_email", application.applicant_email)
            self.initial.setdefault("new_phone", application.applicant_phone)
        self._apply_bootstrap()

    def clean_new_email(self):
        return self.cleaned_data["new_email"].strip().lower()

    def clean_new_phone(self):
        value = (self.cleaned_data.get("new_phone") or "").strip()
        if not value:
            return ""
        try:
            return normalize_philippine_mobile_number(value)
        except ValueError as exc:
            raise forms.ValidationError(str(exc)) from exc

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Record why the applicant contact was corrected.")
        return reason


class AttendanceLetterOfIntentForm(BootstrapFormMixin, forms.Form):
    """SL-06: file the applicant's letter of intent against a recorded absence."""

    file = forms.FileField(label="Letter of intent")
    notes = forms.CharField(
        label="Notes",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()

    def clean_file(self):
        uploaded_file = self.cleaned_data.get("file")
        if uploaded_file:
            try:
                validate_applicant_document_upload(uploaded_file)
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return uploaded_file


class AttendanceAbsenceDecisionForm(BootstrapFormMixin, forms.Form):
    """SL-06: the office's decision on a recorded absence — reschedule, or terminal.

    Both need a reason. Nothing here happens on a timer; a terminal outcome is always a
    human decision."""

    outcome = forms.ChoiceField(
        label="Decision",
        choices=(
            (AttendanceException.Outcome.RESCHEDULED, "Reschedule the candidate"),
            (AttendanceException.Outcome.TERMINAL, "The application does not proceed"),
        ),
        widget=forms.RadioSelect,
    )
    reason = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 3}),
    )

    def __init__(self, *args, letter_on_file=True, **kwargs):
        super().__init__(*args, **kwargs)
        if not letter_on_file:
            # Shown on the page only; the rule itself is in resolve_attendance_absence.
            self.fields["outcome"].choices = [
                (
                    value,
                    "Reschedule the candidate (file the letter of intent first)"
                    if value == AttendanceException.Outcome.RESCHEDULED
                    else label,
                )
                for value, label in self.fields["outcome"].choices
            ]
        self._apply_bootstrap()

    def clean_reason(self):
        reason = (self.cleaned_data.get("reason") or "").strip()
        if not reason:
            raise forms.ValidationError("Record why this absence is being decided this way.")
        return reason


class InterviewFallbackUploadForm(BootstrapFormMixin, forms.Form):
    """SL-03: encoding a paper rating sheet asks the same three things the online form
    does — whose rating, what score, and why if it falls outside 75–98 — plus the scan.
    A sheet with no member and no number is a document, not a rating, and the quorum rule
    cannot count it."""

    rated_by = forms.ModelChoiceField(
        label="Panel member who signed the sheet",
        queryset=RecruitmentUser.objects.none(),
        empty_label="— Select the HRMPSB member —",
    )
    rating_score = forms.DecimalField(
        label="Rating from the sheet",
        max_digits=5,
        decimal_places=2,
        min_value=Decimal("0"),
        max_value=Decimal("100"),
    )
    file = forms.FileField(label="Scanned paper rating sheet")
    justification = forms.CharField(
        label="Justification",
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
        help_text="Required when the rating is below 75 or above 98.",
    )
    remarks = forms.CharField(
        label="Notes",
        required=False,
        widget=forms.Textarea(attrs={"rows": 2}),
    )
    replace_existing = forms.BooleanField(
        label="Replace this member's earlier sheet",
        required=False,
        help_text="Only if this member already has a sheet on record and this one replaces it.",
    )

    def __init__(self, *args, panel_members=None, **kwargs):
        super().__init__(*args, **kwargs)
        if panel_members is not None:
            self.fields["rated_by"].queryset = panel_members
        self._apply_bootstrap()

    def clean_file(self):
        uploaded_file = self.cleaned_data.get("file")
        if uploaded_file:
            try:
                validate_applicant_document_upload(uploaded_file)
            except ValueError as exc:
                raise forms.ValidationError(str(exc)) from exc
        return uploaded_file

    def clean(self):
        cleaned = super().clean()
        score = cleaned.get("rating_score")
        justification = (cleaned.get("justification") or "").strip()
        if (
            score is not None
            and (score < Decimal("75") or score > Decimal("98"))
            and not justification
        ):
            self.add_error(
                "justification",
                "Give a reason when the interview rating is below 75 or above 98.",
            )
        return cleaned


class DeliberationRecordForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    deliberated_at = forms.DateTimeField(
        input_formats=["%Y-%m-%dT%H:%M"],
        widget=forms.DateTimeInput(attrs={"type": "datetime-local"}),
    )

    class Meta:
        model = DeliberationRecord
        fields = [
            "deliberated_at",
            "deliberation_minutes",
            "recommendation",
            "decision_support_summary",
            "quorum_status",
            "attendance_notes",
            "ranking_position",
            "ranking_notes",
        ]
        widgets = {
            "deliberation_minutes": forms.Textarea(attrs={"rows": 4}),
            "recommendation": forms.Textarea(attrs={"rows": 3}),
            "decision_support_summary": forms.Textarea(attrs={"rows": 4}),
            "attendance_notes": forms.Textarea(attrs={"rows": 3}),
            "ranking_position": forms.NumberInput(attrs={"min": "1", "step": "1"}),
            "ranking_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        self.application = kwargs.pop("application", None)
        draft = kwargs.pop("draft", False)
        super().__init__(*args, **kwargs)
        self.fields["deliberated_at"].label = "Deliberation Date and Time"
        self.fields["deliberation_minutes"].label = "Deliberation minutes"
        self.fields["recommendation"].label = "HRMPSB Recommendation"
        self.fields["decision_support_summary"].label = "Decision-Support Summary"
        self.fields["quorum_status"].label = "Quorum Status"
        self.fields["attendance_notes"].label = "Attendance Notes"
        self.fields["ranking_position"].label = "Ranking Position"
        self.fields["ranking_notes"].label = "Ranking notes"
        self.fields["ranking_position"].required = False
        self.fields["ranking_notes"].required = False
        self.fields["quorum_status"].required = False
        self.fields["attendance_notes"].required = False
        self.fields["ranking_notes"].help_text = (
            "Record concerns, or the reason, when the HRMPSB rank differs from the "
            "system's preliminary order."
        )
        if draft:
            for field in self.fields.values():
                field.required = False
        self._apply_bootstrap()

    def _is_plantilla_hrmpsb(self):
        if self.application is not None:
            return (
                self.application.branch == PositionPosting.Branch.PLANTILLA
                and getattr(getattr(self.application, "case", None), "current_stage", "")
                == RecruitmentCase.Stage.HRMPSB_REVIEW
            )
        return (
            self.instance
            and self.instance.branch == PositionPosting.Branch.PLANTILLA
            and self.instance.review_stage == RecruitmentCase.Stage.HRMPSB_REVIEW
        )


class ComparativeAssessmentReportForm(DeferredModelValidationMixin, BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = ComparativeAssessmentReport
        fields = [
            "summary_notes",
            "members_present",
            "deliberated_on",
            "recommendation_notes",
        ]
        widgets = {
            "summary_notes": forms.Textarea(attrs={"rows": 4}),
            "members_present": forms.NumberInput(attrs={"min": "3", "max": "5", "step": "1"}),
            "deliberated_on": forms.DateInput(attrs={"type": "date"}),
            "recommendation_notes": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["summary_notes"].label = "CAR Summary Notes"
        self.fields["summary_notes"].required = False
        self.fields["members_present"].label = "HRMPSB members present"
        self.fields["members_present"].required = False
        self.fields["deliberated_on"].label = "Date of deliberation"
        self.fields["deliberated_on"].required = False
        self.fields["recommendation_notes"].label = "Recommendation notes"
        self.fields["recommendation_notes"].required = False
        self._apply_bootstrap()

class CARItemChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, item):
        application = item.application
        reference = application.reference_label
        return f"#{item.rank_order} - {application.applicant_display_name} ({reference})"


class SelectionApplicantChoiceField(forms.ModelChoiceField):
    """One applicant of the vacancy, ranked on the CAR or not."""

    def label_from_instance(self, recruitment_case):
        application = recruitment_case.application
        return f"{application.applicant_display_name} ({application.reference_label})"


class FinalSelectionForm(BootstrapFormMixin, forms.Form):
    """The Appointing Authority's selection for a Plantilla vacancy.

    December 2026 (HRMU): anyone who applied for the vacancy may be selected, with a written
    reason whenever the pick is not the board's recommendation and always for an applicant
    who is not ranked on the CAR. The pick is sent as ``selected_case``; ``selected_item``
    (a ranked CAR row) is the older way to name a ranked pick and still works."""

    selected_case = SelectionApplicantChoiceField(
        queryset=RecruitmentCase.objects.none(),
        required=False,
        empty_label=None,
        widget=forms.RadioSelect,
        error_messages={
            "invalid_choice": "Choose an applicant of this vacancy who can still be selected."
        },
    )
    selected_item = CARItemChoiceField(
        queryset=ComparativeAssessmentReportItem.objects.none(),
        required=False,
        empty_label=None,
        widget=forms.RadioSelect,
    )
    selection_reason = forms.CharField(
        required=False,
        widget=forms.Textarea(attrs={"rows": 3}),
    )
    decision_notes = forms.CharField(widget=forms.Textarea(attrs={"rows": 4}))

    def __init__(self, *args, report=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.report = report
        # The applicants who may be selected though they are not ranked on the CAR.
        self.unranked_case_ids = set()
        if report is not None:
            ranked_items = report.items.select_related(
                "recruitment_case",
                "recruitment_case__application",
            ).exclude(
                recruitment_case__application__status__in=FINAL_SELECTION_OUT_OF_CONTENTION_STATUSES
            ).order_by("rank_order", "created_at")
            self.fields["selected_item"].queryset = ranked_items
            self.unranked_case_ids = {
                application.case.pk
                for application in unranked_applicants_open_to_selection(report)
            }
            self.fields["selected_case"].queryset = (
                RecruitmentCase.objects.select_related("application", "application__position")
                .filter(
                    pk__in=set(ranked_items.values_list("recruitment_case_id", flat=True))
                    | self.unranked_case_ids
                )
                .order_by("application__reference_number", "pk")
            )
        self.fields["selected_case"].label = "Applicant to appoint"
        self.fields["selected_item"].label = "Applicant to appoint"
        self.fields["selection_reason"].label = "Reason for this selection"
        self.fields["decision_notes"].label = "Decision notes"
        self.fields["selection_reason"].help_text = (
            "Required when the applicant you select is not the board's recommendation, and "
            "always for an applicant who is not ranked on the CAR."
        )
        self._apply_bootstrap()

    def clean_selected_item(self):
        selected_item = self.cleaned_data["selected_item"]
        if (
            selected_item is not None
            and self.report is not None
            and selected_item.report_id != self.report.id
        ):
            raise forms.ValidationError("Select an applicant from the finalized CAR.")
        return selected_item

    def clean(self):
        cleaned_data = super().clean()
        if self.errors.get("selected_case") or self.errors.get("selected_item"):
            return cleaned_data
        selected_case = cleaned_data.get("selected_case")
        selected_item = cleaned_data.get("selected_item")
        if selected_case is None and selected_item is None:
            self.add_error("selected_case", "Choose the applicant to appoint.")
            return cleaned_data
        if (
            selected_case is not None
            and selected_item is not None
            and selected_case.pk != selected_item.recruitment_case_id
        ):
            self.add_error(
                "selected_case",
                "The applicant and the CAR row sent with this selection are not the same "
                "person. Choose one applicant.",
            )
            return cleaned_data
        picked_case_id = (
            selected_item.recruitment_case_id if selected_item is not None else selected_case.pk
        )
        # The written reason: always for an applicant who is not ranked on the CAR, and for
        # a ranked one whenever the pick is not the board's recommendation (WF-03). The
        # service and the model enforce the same rule.
        if self.report is not None and not (cleaned_data.get("selection_reason") or "").strip():
            reason_needed = final_selection_needs_reason(
                self.report,
                picked_case_id,
                ranked=picked_case_id not in self.unranked_case_ids,
            )
            if reason_needed:
                self.add_error("selection_reason", reason_needed)
        return cleaned_data


class NoAppointmentForm(BootstrapFormMixin, forms.Form):
    reason = forms.CharField(
        label="Reason",
        widget=forms.Textarea(attrs={"rows": 4}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._apply_bootstrap()


class PositionDocumentRequirementsForm(forms.Form):
    """Per-vacancy checklist: which applicant documents apply and whether each is required.

    Renders one row per branch catalog document. The minimum required documents and any
    posting that is already live cannot add, remove, or strengthen requirements. A live
    posting may still relax an existing required item to optional.
    """

    APPLIES_PREFIX = "doc_applies__"
    LEVEL_PREFIX = "doc_level__"
    LEVEL_CHOICES = [("required", "Required"), ("optional", "Optional")]

    def __init__(self, *args, branch=None, posting=None, locked=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.branch = branch or PositionPosting.Branch.PLANTILLA
        self.posting = posting
        self.locked = locked
        catalog = APPLICANT_DOCUMENT_REQUIREMENTS_BY_BRANCH.get(
            self.branch, PLANTILLA_APPLICANT_DOCUMENT_REQUIREMENTS
        )
        existing = {}
        if posting is not None and posting.pk:
            existing = {row.document_code: row for row in posting.document_requirements.all()}
        has_saved_configuration = bool(existing)
        self.rows = []
        for requirement in catalog:
            code = requirement.code
            forced_min = code in MIN_REQUIRED_DOCUMENT_CODES
            existing_row = existing.get(code)
            if forced_min:
                applies_initial = True
            elif existing:
                applies_initial = existing_row is not None
            else:
                # No saved configuration yet (new entry or legacy posting): offer the full
                # branch standard set, matching the current hardcoded behaviour.
                applies_initial = True
            applies_name = self.APPLIES_PREFIX + code
            self.fields[applies_name] = forms.BooleanField(
                required=False,
                initial=applies_initial,
                disabled=forced_min or locked,
                label=requirement.title,
            )
            row = {
                "requirement": requirement,
                "forced_min": forced_min,
                "is_conditional": requirement.conditional_on_performance_rating,
                "applies_field": self[applies_name],
                "level_field": None,
            }
            if not requirement.conditional_on_performance_rating:
                level_required = (
                    existing_row.is_required if existing_row is not None else requirement.is_required
                )
                level_name = self.LEVEL_PREFIX + code
                level_locked = forced_min or (
                    locked
                    and (
                        (
                            has_saved_configuration
                            and (existing_row is None or not existing_row.is_required)
                        )
                        or (
                            not has_saved_configuration and not requirement.is_required
                        )
                    )
                )
                self.fields[level_name] = forms.ChoiceField(
                    choices=self.LEVEL_CHOICES,
                    required=False,
                    initial="required" if (forced_min or level_required) else "optional",
                    widget=forms.RadioSelect,
                    disabled=level_locked,
                )
                row["level_field"] = self[level_name]
            self.rows.append(row)

    def get_selections(self):
        selections = []
        for row in self.rows:
            code = row["requirement"].code
            applies = row["forced_min"] or bool(self.cleaned_data.get(self.APPLIES_PREFIX + code))
            level_name = self.LEVEL_PREFIX + code
            level_value = self.cleaned_data.get(level_name)
            # Programmatic edit POSTs created before the live-relaxation control existed
            # may omit the newly enabled radio. Treat omission as no change; an actual
            # browser submission carries either "required" or "optional".
            if self.locked and level_name not in self.data and level_name in self.fields:
                level_value = self.fields[level_name].initial
            selections.append(
                {
                    "code": code,
                    "applies": applies,
                    "is_required": level_value == "required",
                }
            )
        return selections


class RecruitmentEntryForm(BootstrapFormMixin, forms.ModelForm):
    class Meta:
        model = PositionPosting
        fields = [
            "position_reference",
            "job_code",
            "item_number",
            "branch",
            "intake_mode",
            "positions_to_fill",
            "status",
            "publication_date",
            "opening_date",
            "closing_date",
            "qualification_reference",
        ]
        widgets = {
            "position_reference": PositionReferenceSelect(),
            "publication_date": forms.DateInput(attrs={"type": "date"}),
            "opening_date": forms.DateInput(attrs={"type": "date"}),
            "closing_date": forms.DateInput(attrs={"type": "date"}),
            "positions_to_fill": forms.NumberInput(attrs={"min": "1", "max": "20"}),
            "qualification_reference": forms.Textarea(attrs={"rows": 3}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["position_reference"].queryset = PositionReference.objects.filter(is_active=True).order_by(
            "position_title",
            "salary_grade",
            "class_id",
        )
        if self.instance.pk and self.instance.position_reference_id:
            self.fields["position_reference"].queryset = (
                self.fields["position_reference"].queryset
                | PositionReference.objects.filter(pk=self.instance.position_reference_id)
            )
        self.fields["position_reference"].empty_label = "Select an official position"
        self.fields["position_reference"].label = "Position Reference"
        self.fields["position_reference"].help_text = (
            "Choose from the official Position Reference list. Official positions are not typed in manually here."
        )
        self.fields["job_code"].label = "Vacancy No."
        self.fields["job_code"].widget = VacancyNumberInput()
        self.fields["job_code"].required = False
        self.fields["job_code"].disabled = True
        self.fields["job_code"].help_text = (
            "Generated automatically for tracking. This cannot be edited."
        )
        self.fields["job_code"].widget.attrs.update(
            {
                "readonly": "readonly",
                "placeholder": "Will be generated automatically after first save",
            }
        )
        self.fields["item_number"].label = "Plantilla Item Number"
        self.fields["item_number"].required = False
        self.fields["item_number"].help_text = (
            "Required for Plantilla — the official plantilla item number for this vacancy. "
            "Leave blank for COS (item numbers apply to Plantilla items only)."
        )
        self.fields["branch"].label = "Position type"
        office_policy = get_office_policy()
        self.cos_positions_multi_slot_allowed = (
            office_policy.cos_positions_multi_slot_allowed
        )
        if self.cos_positions_multi_slot_allowed:
            self.fields["positions_to_fill"].label = "Positions to fill"
            self.fields["positions_to_fill"].min_value = 1
            self.fields["positions_to_fill"].max_value = 20
            self.fields["positions_to_fill"].help_text = (
                "For a single-batch COS posting, enter how many applicants may be selected "
                "in its one selection round."
            )
        else:
            self.fields.pop("positions_to_fill", None)
            self.instance.positions_to_fill = 1
        if self.instance.pk:
            # SL2-01: edits may change vacancy metadata and dates, but lifecycle
            # transitions have one door: the guarded status actions (or the
            # cancellation form, which records a reason and resolves cases).
            self.fields.pop("status", None)
        else:
            self.fields["status"].choices = [
                (
                    PositionPosting.EntryStatus.DRAFT,
                    PositionPosting.EntryStatus.DRAFT.label,
                ),
                (
                    PositionPosting.EntryStatus.ACTIVE,
                    PositionPosting.EntryStatus.ACTIVE.label,
                ),
            ]
        self.fields["publication_date"].help_text = (
            "For Plantilla, this starts the publication period when recorded."
        )
        self.fields["opening_date"].help_text = (
            "Used as the publication start when no separate publication date is recorded."
        )
        self.fields["closing_date"].help_text = (
            "For Plantilla, set the last day applications are accepted. "
            "Leave blank to default to a 14-day publication period."
        )
        # REV-A: gray out past dates in the closing-date picker. Client-side
        # only — the real guard is in clean(). Publication/opening stay
        # flexible (recording an already-started paper publication is
        # legitimate); a soft JS confirmation covers those.
        self.fields["closing_date"].widget.attrs["min"] = timezone.localdate().isoformat()
        self.fields["qualification_reference"].label = "Qualification Standards"
        self.fields["qualification_reference"].help_text = (
            "Required for a Plantilla vacancy before it goes Active. One per line: "
            "Education: … / Training: … / Experience: … / Eligibility: …"
        )
        self.fields["qualification_reference"].widget.attrs.setdefault(
            "placeholder",
            "Education: Bachelor's degree relevant to the job\nTraining: 4 hours of relevant training\n"
            "Experience: 1 year of relevant experience\nEligibility: Career Service (Professional)",
        )
        self.selected_position_reference = self._resolve_selected_position_reference()
        self._apply_bootstrap()

    def _resolve_selected_position_reference(self):
        selected_value = None
        if self.is_bound:
            selected_value = self.data.get(self.add_prefix("position_reference"))
        elif self.instance.pk and self.instance.position_reference_id:
            selected_value = self.instance.position_reference_id
        if not selected_value:
            return None
        try:
            return PositionReference.objects.filter(pk=selected_value).first()
        except (TypeError, ValueError):
            return None

    def _post_clean(self):
        # One problem, one message: when this form has already explained a field, the
        # model's own check of the same rule (or of the value the form just rejected)
        # would only repeat it in different words.
        form_errors = {field: list(errors) for field, errors in self._errors.items()}
        super()._post_clean()
        for field, errors in form_errors.items():
            if field in self._errors and len(self._errors[field]) > len(errors):
                self._errors[field] = self.error_class(errors)

    def clean(self):
        cleaned_data = super().clean()
        position_reference = cleaned_data.get("position_reference")
        branch = cleaned_data.get("branch")
        intake_mode = cleaned_data.get("intake_mode")
        publication_date = cleaned_data.get("publication_date")
        opening_date = cleaned_data.get("opening_date")
        closing_date = cleaned_data.get("closing_date")
        # The page prints the number without its stored VAC- prefix; either way of writing the
        # same number is the same number.
        submitted_job_code = (
            (self.data.get(self.add_prefix("job_code")) or "").strip().upper().removeprefix("VAC-")
        )
        existing_job_code = (self.instance.job_code or "").strip().upper().removeprefix("VAC-")

        if submitted_job_code and submitted_job_code != existing_job_code:
            self.add_error(
                "job_code",
                "The vacancy number is generated automatically and cannot be edited.",
            )

        # Error-proofing (December 2026): a mistyped year on a new or changed date. A vacancy
        # dated 1990 or 2099 was accepted, published, and its code took that year.
        for field_name in ("publication_date", "opening_date", "closing_date"):
            value = cleaned_data.get(field_name)
            if not value or value == self.instance._stored(field_name):
                continue
            if far_ahead(value):
                self.add_error(field_name, far_ahead_message(value))
            elif field_name != "closing_date" and long_ago(value):
                # (A closing date in the past has its own message further down.)
                self.add_error(field_name, long_ago_message(value))
        if publication_date and closing_date and publication_date > closing_date:
            self.add_error(
                "publication_date", "The publication date can't be after the closing date."
            )

        item_number = (cleaned_data.get("item_number") or "").strip()
        if branch == PositionPosting.Branch.PLANTILLA and not item_number:
            self.add_error("item_number", "Enter the plantilla item number for this vacancy.")
        elif branch == PositionPosting.Branch.PLANTILLA:
            clash = (
                PositionPosting.objects.filter(
                    branch=PositionPosting.Branch.PLANTILLA,
                    item_number__iexact=item_number,
                    status__in=PositionPosting.OPEN_ITEM_STATUSES,
                )
                .exclude(pk=self.instance.pk)
                .first()
            )
            if clash:
                self.add_error(
                    "item_number",
                    f"Item {item_number} is already being filled by {clash.vacancy_label} "
                    f"({clash.title}). Close or cancel that vacancy first, or check the item number.",
                )
        elif branch == PositionPosting.Branch.COS:
            cleaned_data["item_number"] = ""

        if not self.cos_positions_multi_slot_allowed:
            self.instance.positions_to_fill = 1
        elif branch != PositionPosting.Branch.COS:
            cleaned_data["positions_to_fill"] = 1
            self.instance.positions_to_fill = 1

        if position_reference is None:
            self.add_error("position_reference", "Select a position reference before creating the vacancy.")
        else:
            if (
                not position_reference.is_active
                and position_reference.pk != self.instance._stored("position_reference_id")
            ):
                # A vacancy keeps the reference it was created with after it is retired.
                self.add_error(
                    "position_reference",
                    "Inactive position references cannot be used for vacancies.",
                )
            elif position_reference.routing_level is None:
                self.add_error(
                    "position_reference",
                    "This position reference is missing the level classification needed for assignment.",
                )
            elif not self.instance.is_live_for_metadata_lock:
                # A vacancy with applications keeps the title and level it was published with.
                self.instance.level = position_reference.routing_level
                self.instance.title = position_reference.position_title

        if branch == PositionPosting.Branch.PLANTILLA and intake_mode != PositionPosting.IntakeMode.FIXED_PERIOD:
            self.add_error("intake_mode", "Plantilla vacancies must use a fixed application period.")

        if (
            branch == PositionPosting.Branch.PLANTILLA
            and cleaned_data.get("status") == PositionPosting.EntryStatus.ACTIVE
        ):
            # F10: screening and 40% of the CAR are judged against these.
            missing = PositionPosting.missing_qualification_standards_for(
                position_reference, cleaned_data.get("qualification_reference")
            )
            if missing:
                self.add_error(
                    "qualification_reference",
                    "Add the Qualification Standards before this vacancy goes Active "
                    f"(missing: {', '.join(missing)}). Write each on its own line, for example "
                    "\"Education: Bachelor's degree\".",
                )

        if branch == PositionPosting.Branch.PLANTILLA and not closing_date:
            # Default to a 14-day publication window when the closing date is left
            # blank. A closing date entered by the user is accepted as-is.
            default_closing_date = PositionPosting.calculate_plantilla_closing_date(
                publication_date or opening_date
            )
            if default_closing_date:
                cleaned_data["closing_date"] = default_closing_date
                self.instance.closing_date = default_closing_date

        if branch == PositionPosting.Branch.COS and intake_mode == PositionPosting.IntakeMode.FIXED_PERIOD:
            self.add_error(
                "intake_mode",
                "COS vacancies are either one batch (with a closing date) or an open pool.",
            )

        if (
            branch == PositionPosting.Branch.COS
            and intake_mode == PositionPosting.IntakeMode.CONTINUOUS
            and closing_date
        ):
            self.add_error(
                "closing_date",
                "An open pool has no closing date. Close the vacancy when the office stops hiring from it.",
            )

        if (
            branch == PositionPosting.Branch.COS
            and intake_mode == PositionPosting.IntakeMode.OPENING_BASED
            and not closing_date
        ):
            self.add_error(
                "closing_date",
                "A one-batch COS vacancy needs a closing date, so its batch has a clear end.",
            )

        # REV-A: a NEW closing-date value cannot be in the past. On create this
        # blocks born-dead postings; on edit it means extensions always land on
        # today or later. An existing (unchanged) past value is legitimate —
        # that's a lapsed deadline waiting to be extended — so only a *changed*
        # value is checked.
        effective_closing_date = cleaned_data.get("closing_date") or closing_date
        if effective_closing_date:
            original_closing_date = None
            if self.instance.pk:
                original_closing_date = (
                    PositionPosting.objects.filter(pk=self.instance.pk)
                    .values_list("closing_date", flat=True)
                    .first()
                )
            if (
                effective_closing_date != original_closing_date
                and effective_closing_date < timezone.localdate()
            ):
                self.add_error(
                    "closing_date",
                    "The closing date cannot be set to a past date. To close a "
                    "posting, set its status to Closed instead.",
                )
            if (
                self.instance.pk
                and effective_closing_date != original_closing_date
                and original_closing_date
                and effective_closing_date > original_closing_date
            ):
                original_status = (
                    PositionPosting.objects.filter(pk=self.instance.pk)
                    .values_list("status", flat=True)
                    .first()
                )
                if (
                    original_status != PositionPosting.EntryStatus.DRAFT
                    and ExamSchedule.objects.filter(
                        recruitment_entry_id=self.instance.pk
                    ).exists()
                    and not get_office_policy().allow_extension_after_exam_scheduled
                ):
                    self.add_error(
                        "closing_date",
                        "The examination for this vacancy has already been scheduled. "
                        "Extending the publication would create a second batch; cancel "
                        "and re-publish instead.",
                    )
            # RD-7: a manual Close is a deliberate stop — extending the deadline
            # must not silently undo it (is_open_for_intake requires ACTIVE, so
            # the public page would show "Deadline extended" while intake stays
            # shut: extended-but-closed, a silent contradiction). Reopen first.
            if (
                self.instance.pk
                and effective_closing_date != original_closing_date
                and PositionPosting.objects.filter(pk=self.instance.pk)
                .values_list("status", flat=True)
                .first()
                == PositionPosting.EntryStatus.CLOSED
            ):
                self.add_error(
                    "closing_date",
                    "This vacancy is closed. Reopen it (set it Active) before "
                    "extending the deadline.",
                )

        return cleaned_data

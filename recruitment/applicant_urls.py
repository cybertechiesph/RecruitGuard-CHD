from django.urls import path

from .portal_views import (
    ApplicantApplicationView,
    ApplicantDocumentPartDeleteView,
    ApplicantDocumentPartPreviewView,
    ApplicantDocumentPartUploadView,
    ApplicantHelpView,
    ApplicantPdsGuideView,
    ApplicantOTPView,
    ApplicantPortalIntakeView,
    ApplicantPortalView,
    ApplicantPrivacyConsentView,
    ApplicantReceiptPdfView,
    ApplicantReceiptView,
    ApplicantResubmissionView,
    ApplicantResubmitPartDeleteView,
    ApplicantResubmitPartPreviewView,
    ApplicantResubmitPartUploadView,
    ApplicantWithdrawalRequestView,
    ApplicantMyApplicationsView,
    ApplicantMyApplicationOpenView,
    ApplicantDocumentReuseView,
    ApplicantStatusLinkView,
    ApplicantStatusLookupView,
    ApplicantVacancyDetailView,
)


urlpatterns = [
    path("", ApplicantPortalView.as_view(), name="applicant-portal"),
    path("status/", ApplicantStatusLookupView.as_view(), name="applicant-status-lookup"),
    path("help/", ApplicantHelpView.as_view(), name="applicant-help"),
    path("help/pds-guide/", ApplicantPdsGuideView.as_view(), name="applicant-pds-guide"),
    path("entries/<int:pk>/", ApplicantVacancyDetailView.as_view(), name="applicant-vacancy-detail"),
    # "Apply" opens the privacy notice first; the details form comes after the agreement.
    path("entries/<int:pk>/apply/", ApplicantPrivacyConsentView.as_view(), name="applicant-intake"),
    path(
        "entries/<int:pk>/apply/details/",
        ApplicantPortalIntakeView.as_view(),
        name="applicant-intake-details",
    ),
    path("<uuid:token>/otp/", ApplicantOTPView.as_view(), name="applicant-otp"),
    path("<uuid:token>/application/", ApplicantApplicationView.as_view(), name="applicant-application"),
    path(
        "<uuid:token>/documents/<slug:code>/reuse/",
        ApplicantDocumentReuseView.as_view(),
        name="applicant-document-reuse",
    ),
    path(
        "<uuid:token>/documents/<slug:code>/",
        ApplicantDocumentPartUploadView.as_view(),
        name="applicant-document-part-upload",
    ),
    path(
        "<uuid:token>/documents/parts/<int:part_id>/delete/",
        ApplicantDocumentPartDeleteView.as_view(),
        name="applicant-document-part-delete",
    ),
    path(
        "<uuid:token>/documents/parts/<int:part_id>/",
        ApplicantDocumentPartPreviewView.as_view(),
        name="applicant-document-part-preview",
    ),
    path("<uuid:token>/receipt/", ApplicantReceiptView.as_view(), name="applicant-receipt"),
    path("<uuid:token>/receipt/download/", ApplicantReceiptPdfView.as_view(), name="applicant-receipt-pdf"),
    path("<uuid:token>/status/", ApplicantStatusLinkView.as_view(), name="applicant-status-link"),
    path("<uuid:token>/resubmit/", ApplicantResubmissionView.as_view(), name="applicant-resubmit"),
    path(
        "<uuid:token>/resubmit/documents/<slug:code>/",
        ApplicantResubmitPartUploadView.as_view(),
        name="applicant-resubmit-part-upload",
    ),
    path(
        "<uuid:token>/resubmit/parts/<int:part_id>/delete/",
        ApplicantResubmitPartDeleteView.as_view(),
        name="applicant-resubmit-part-delete",
    ),
    path(
        "<uuid:token>/resubmit/parts/<int:part_id>/",
        ApplicantResubmitPartPreviewView.as_view(),
        name="applicant-resubmit-part-preview",
    ),
    path("my/", ApplicantMyApplicationsView.as_view(), name="applicant-my-applications"),
    path(
        "my/<uuid:token>/open/",
        ApplicantMyApplicationOpenView.as_view(),
        name="applicant-my-application-open",
    ),
    path(
        "<uuid:token>/withdraw/",
        ApplicantWithdrawalRequestView.as_view(),
        name="applicant-withdrawal-request",
    ),
]

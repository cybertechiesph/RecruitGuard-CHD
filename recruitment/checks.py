"""System checks shown by `python manage.py check --deploy`."""

from django.core.checks import Warning, register


@register(deploy=True)
def form_check_reader_is_installed(app_configs, **kwargs):
    """Without the text reader, a photo or scan of the PDS or the Work Experience Sheet
    cannot be checked and is accepted with the mark "not checked" (recruitment/form_gate.py)."""
    from . import form_check

    if form_check.reader_command():
        return []
    return [
        Warning(
            "Tesseract OCR was not found. Photos and scans of the Personal Data Sheet and the "
            "Work Experience Sheet are accepted without a check; typed PDFs are still checked.",
            hint=(
                "Install it (Ubuntu: sudo apt-get install tesseract-ocr) or set "
                "FORM_CHECK_TESSERACT_CMD. `python manage.py form_check` shows what the portal finds."
            ),
            id="recruitment.W001",
        )
    ]

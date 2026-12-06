"""Made-up copies of the two forms the form check knows (the Personal Data Sheet and the
Work Experience Sheet), for tests. They carry the words printed on the real forms and
nothing else. `label` makes each file different, since the portal refuses the same file twice.
`name` writes a person's name on the first page, for the name check."""

import io

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas

from ..requirements import PDS_CURRENT_REVISION

WARNING_LINE = (
    "WARNING: Any misrepresentation made in the Personal Data Sheet and the Work Experience "
    "Sheet shall cause the filing of administrative/criminal cases against the person concerned."
)
FILLER = "I. PERSONAL INFORMATION  SURNAME  FIRST NAME  MIDDLE NAME  DATE OF BIRTH  PLACE OF BIRTH"


def typed_pdf(pages):
    """A typed PDF: `pages` is a list of pages, each a list of text lines."""
    buffer = io.BytesIO()
    pdf = canvas.Canvas(buffer, pagesize=A4)
    for lines in pages:
        y = 800
        for line in lines:
            pdf.setFont("Helvetica", 9)
            pdf.drawString(40, y, line)
            y -= 16
        pdf.showPage()
    pdf.save()
    return buffer.getvalue()


def pds_footer(page, year=PDS_CURRENT_REVISION):
    return f"CS FORM 212 (Revised {year}), Page {page} of 4"


def _labelled(lines, label, name=""):
    lines = [*lines, f"Name: {name}"] if name else lines
    return [*lines, f"Sample copy: {label}"] if label else lines


def typed_pds(year=PDS_CURRENT_REVISION, pages=(1, 2, 3, 4), label="", name=""):
    built = []
    for page in pages:
        if page == 1:
            lines = ["CS Form No. 212", f"Revised {year}", "PERSONAL DATA SHEET", WARNING_LINE, FILLER]
        else:
            lines = [FILLER, "VI. VOLUNTARY WORK OR INVOLVEMENT IN CIVIC ORGANIZATIONS"]
        built.append([*_labelled(lines, label, name if page == 1 else ""), pds_footer(page, year)])
    return typed_pdf(built)


def typed_wes(label="", name=""):
    return typed_pdf(
        [
            _labelled(
                [
                    "WORK EXPERIENCE SHEET",
                    "Instructions: 1. Include only the work experiences relevant to the position being applied to.",
                    "Duration: 11 February 2011 - present   Position: Nurse II   Name of Office: Rural Health Unit",
                    "(Attachment to CS Form No. 212)",
                ],
                label,
                name,
            )
        ]
    )


def typed_certificate(label=""):
    return typed_pdf(
        [
            _labelled(
                [
                    "CERTIFICATE OF EMPLOYMENT",
                    "This is to certify that Liza Mercado has been employed in this office as Nurse I",
                    "from 3 January 2020 up to the present with a satisfactory performance rating.",
                ],
                label,
            )
        ]
    )

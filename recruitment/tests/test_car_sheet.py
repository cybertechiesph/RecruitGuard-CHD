"""The Comparative Assessment sheet (client request, December 2026): the CAR looks like the
office's Excel template and lists every applicant of the vacancy, not only the ranked
candidates. The same sheet is the printout, the Excel download and the stored PDF."""

import io
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import Client, SimpleTestCase
from django.urls import reverse
from openpyxl import load_workbook
from pypdf import PdfReader

from ..models import (
    AuditLog,
    ExamRecord,
    RecruitmentApplication,
    RecruitmentCase,
    RecruitmentUser,
    ScreeningRecord,
)
from ..services import (
    XLSX_CONTENT_TYPE,
    build_car_pdf,
    build_car_workbook,
    car_sheet_display,
    car_sheet_for_report,
    evidence_vault,
    get_latest_finalized_comparative_assessment_report,
    record_application_withdrawal,
    set_application_ete_rating,
    submit_application,
)
from .base import BaseRecruitmentTestCase

User = get_user_model()


class CarSheetScenario(BaseRecruitmentTestCase):
    """One Plantilla vacancy with two ranked candidates and three applicants who dropped out:
    one failed the qualification standards, one withdrew, one waived the exam."""

    def _applicant(self, first, last):
        username = f"car-sheet-{first.lower()}"
        applicant = User.objects.create_user(
            username=username,
            password="testpass123",
            email=f"{username}@example.com",
            role=RecruitmentUser.Role.APPLICANT,
        )
        application = RecruitmentApplication.objects.create(
            applicant=applicant,
            position=self.level1_position,
            applicant_first_name=first,
            applicant_last_name=last,
            applicant_email=f"{username}@example.com",
            applicant_phone="09170000000",
            checklist_privacy_consent=True,
            checklist_documents_complete=True,
            checklist_information_certified=True,
            qualification_summary="Applicant for the CAR sheet tests.",
            cover_letter="Applying.",
            performance_rating_applicability=(
                RecruitmentApplication.PerformanceRatingApplicability.APPLICABLE
            ),
        )
        self.upload_required_applicant_documents(
            application, applicant, content_prefix=f"car-sheet-{first.lower()}"
        )
        self.verify_application_for_submission(application)
        with self.captureOnCommitCallbacks(execute=True):
            submit_application(application, applicant)
        application.refresh_from_db()
        return application

    def build_vacancy(self, finalize=True):
        self.alma = self._applicant("Alma", "Villanueva")
        self.bianca = self._applicant("Bianca", "Reyes")
        self.carlo = self._applicant("Carlo", "Santos")
        self.dina = self._applicant("Dina", "Cruz")
        self.elena = self._applicant("Elena", "Bautista")

        # The office screens the whole pool before anyone sits the exam.
        record_application_withdrawal(self.dina, self.secretariat, "Applicant emailed to withdraw.")
        for application in (self.alma, self.bianca, self.elena):
            self.finalize_screening_for_current_stage(application, self.secretariat)
        self.finalize_screening_for_current_stage(
            self.carlo,
            self.secretariat,
            qualification_outcome=ScreeningRecord.QualificationOutcome.NOT_QUALIFIED,
        )
        self.finalize_applicant_pool_for_test(self.level1_position)
        for application, exam_score in ((self.alma, "88.50"), (self.bianca, "80.00")):
            application.refresh_from_db()
            self.finalize_exam_for_current_stage(application, self.secretariat, exam_score=exam_score)
        self.elena.refresh_from_db()
        self.finalize_exam_for_current_stage(
            self.elena, self.secretariat, exam_status=ExamRecord.ExamStatus.WAIVED, exam_score=None
        )
        for application in (self.alma, self.bianca, self.carlo, self.dina, self.elena):
            application.refresh_from_db()

        self.finalize_interview_for_current_stage(self.alma, self.hrmpsb, level=3)
        self.finalize_interview_for_current_stage(self.bianca, self.hrmpsb, level=4)
        self.finalize_deliberation_for_current_stage(self.alma, self.hrmpsb)
        set_application_ete_rating(self.alma, self.secretariat, Decimal("90.00"))
        set_application_ete_rating(self.bianca, self.secretariat, Decimal("80.00"))
        if finalize:
            self.alma.refresh_from_db()
            self.bianca.refresh_from_db()
            return self.finalize_car_for_current_stage(
                self.alma, self.hrmpsb, recommended_case=self.bianca.case
            )
        return None


class CarSheetContentTests(CarSheetScenario):
    def test_the_finalized_car_stores_every_applicant(self):
        report = self.build_vacancy()
        sheet = report.consolidated_snapshot["sheet"]

        self.assertEqual(
            [row["name"] for row in sheet["candidates"]],
            ["Reyes, Bianca", "Villanueva, Alma"],
        )
        bianca, alma = sheet["candidates"]
        self.assertEqual((bianca["rank"], alma["rank"]), (1, 2))
        # Bianca: ETE 80 x 40% + exam 80 x 20% + interview 100 x 40% = 32 + 16 + 40.
        self.assertEqual(Decimal(bianca["ete_eps"]), Decimal("32"))
        self.assertEqual(Decimal(bianca["exam_eps"]), Decimal("16"))
        self.assertEqual(Decimal(bianca["interview_eps"]), Decimal("40"))
        self.assertEqual(bianca["overall"], "88.00")
        self.assertEqual(bianca["remarks"], "Recommended by the board")
        # Alma: 90 x 40% + 88.50 x 20% + 75 x 40% = 36 + 17.70 + 30.
        self.assertEqual(alma["overall"], "83.70")
        self.assertEqual(Decimal(alma["exam_general"]), Decimal("88.50"))
        self.assertEqual(Decimal(alma["exam_technical"]), Decimal("88.50"))
        self.assertEqual(alma["remarks"], "")

        # Three panel members rated both candidates; each has a column of their own.
        self.assertEqual(len(sheet["raters"]), 3)
        for row in sheet["candidates"]:
            self.assertEqual(set(row["rater_scores"]), {rater["id"] for rater in sheet["raters"]})
        self.assertEqual(
            {Decimal(score) for score in alma["rater_scores"].values()}, {Decimal("75")}
        )
        self.assertTrue(sheet["interview_dates"])

        self.assertEqual(
            [(row["name"], row["remarks"]) for row in sheet["others"]],
            [
                ("Bautista, Elena", "Waived the examination"),
                ("Cruz, Dina", "Withdrew the application"),
                ("Santos, Carlo", "Did not meet the qualification standards"),
            ],
        )
        for row in sheet["others"]:
            self.assertIsNone(row["rank"])
            self.assertEqual(row["overall"], "")
        self.assertEqual(report.consolidated_snapshot["applicant_count"], 5)

        # The ranked rows are the report's own rows: only they can be chosen.
        self.assertEqual(
            set(report.items.values_list("recruitment_case_id", flat=True)),
            {self.alma.case.id, self.bianca.case.id},
        )

    def test_the_draft_lists_everyone_and_says_what_is_missing(self):
        self.build_vacancy(finalize=False)
        report = self.alma.position.comparative_assessment_reports.filter(is_finalized=False).latest("id")
        sheet = report.consolidated_snapshot["sheet"]
        # The draft was prepared before any ETE rating was typed in.
        for row in sheet["candidates"]:
            self.assertIsNone(row["rank"])
            self.assertIn("Still needs the ETE", row["remarks"])
        self.assertEqual(len(sheet["others"]), 3)

    def test_a_car_saved_before_the_sheet_is_rebuilt_from_its_rows(self):
        report = self.build_vacancy()
        stored = report.consolidated_snapshot.pop("sheet")
        report.save(update_fields=["consolidated_snapshot", "updated_at"])
        rebuilt = car_sheet_for_report(report)
        self.assertEqual(
            [(row["name"], row["rank"], row["overall"], row["remarks"]) for row in rebuilt["candidates"]],
            [(row["name"], row["rank"], row["overall"], row["remarks"]) for row in stored["candidates"]],
        )
        self.assertEqual(
            [(row["name"], row["remarks"]) for row in rebuilt["others"]],
            [(row["name"], row["remarks"]) for row in stored["others"]],
        )

    def test_the_stored_pdf_lists_every_applicant(self):
        report = self.build_vacancy()
        pdf_bytes = evidence_vault._decrypt_evidence_bytes(report.evidence_item)
        text = " ".join(page.extract_text() for page in PdfReader(io.BytesIO(pdf_bytes)).pages)
        for expected in (
            "COMPARATIVE ASSESSMENT",
            "Reyes, Bianca",
            "Villanueva, Alma",
            "Other applicants for this vacancy",
            "Santos, Carlo",
            "Did not meet the qualification standards",
            "Final CAR, version 1",
        ):
            self.assertIn(expected, text)


class CarSheetPagesTests(CarSheetScenario):
    def setUp(self):
        super().setUp()
        self.report = self.build_vacancy()
        self.alma.refresh_from_db()

    def test_the_printout_follows_the_office_template(self):
        client = Client()
        self.force_login_with_mfa(client, self.appointing)
        response = client.get(reverse("comparative-assessment-print", args=[self.alma.pk]))
        self.assertEqual(response.status_code, 200)
        for expected in (
            "COMPARATIVE ASSESSMENT",
            "PROMOTION AND SELECTION BOARD",
            "Qualification Standard:",
            "(Surname, First Name MI)",
            "ETE (40%)",
            "Examination (20%)",
            "Gen. Ability Test 60%",
            "Interview (40%)",
            "OVERALL",
            "Reyes, Bianca",
            "Recommended by the board",
            "Other applicants for this vacancy (not ranked)",
            "Santos, Carlo",
            "Waived the examination",
            "Equivalent Point Score",
            "HRMPSB Chairperson",
            "AD HOC MEMBER/ Medical Officer IV",
            "Date of Interview:",
            "Final CAR, version 1",
        ):
            self.assertContains(response, expected)
        self.assertNotContains(response, "Intrview")
        self.assertNotContains(response, "DRAFT")
        entry = AuditLog.objects.filter(
            application=self.alma, action=AuditLog.Action.EXPORT_GENERATED
        ).latest("pk")
        self.assertEqual(entry.metadata["format"], "print")
        self.assertEqual(entry.metadata["applicant_count"], 5)

    def test_the_excel_download_is_the_office_template_filled_in(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        response = client.get(
            reverse("comparative-assessment-filing-copy", args=[self.alma.position_id]),
            {"format": "xlsx"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        self.assertIn(".xlsx", response["Content-Disposition"])
        workbook = load_workbook(io.BytesIO(response.content))
        sheet = workbook["CAR"]

        self.assertEqual(sheet["B1"].value, "COMPARATIVE ASSESSMENT")
        self.assertEqual(sheet["C5"].value, self.alma.position.title)
        self.assertEqual(sheet["I10"].value, "Interview (40%)")
        self.assertEqual([sheet.cell(row=11, column=col).value for col in range(9, 14)], [1, 2, 3, 4, 5])
        # First ranked candidate, row 12 as in the template.
        self.assertEqual(sheet["A12"].value, 1)
        self.assertEqual(sheet["B12"].value, "Reyes, Bianca")
        self.assertAlmostEqual(float(sheet["C12"].value), 0.80)  # shown as 80.00%
        self.assertEqual(sheet["C12"].number_format, "0.00%")
        self.assertAlmostEqual(float(sheet["D12"].value), 32.0)
        self.assertAlmostEqual(float(sheet["N12"].value), 100.0)
        self.assertAlmostEqual(float(sheet["P12"].value), 88.0)
        self.assertEqual(sheet["Q12"].value, "Recommended by the board")
        self.assertEqual(sheet["B13"].value, "Villanueva, Alma")
        self.assertAlmostEqual(float(sheet["P13"].value), 83.70)
        self.assertEqual(sheet["B14"].value, "Other applicants for this vacancy (not ranked)")
        self.assertEqual(
            [(sheet.cell(row=row, column=2).value, sheet.cell(row=row, column=17).value) for row in (15, 16, 17)],
            [
                ("Bautista, Elena", "Waived the examination"),
                ("Cruz, Dina", "Withdrew the application"),
                ("Santos, Carlo", "Did not meet the qualification standards"),
            ],
        )
        self.assertIsNone(sheet["P17"].value)

        # Values, not formulas, and the footer moved below the longer table.
        for row in sheet.iter_rows():
            for cell in row:
                self.assertFalse(str(cell.value or "").startswith("="), cell.coordinate)
        texts = {
            cell.value for row in sheet.iter_rows() for cell in row if isinstance(cell.value, str)
        }
        self.assertIn("Prepared by:", texts)
        self.assertIn("HRMPSB Chairperson", texts)
        self.assertTrue(any(text.startswith("Date of Interview: ") and len(text) > 20 for text in texts))
        self.assertEqual(sheet.print_area, "'CAR'!$A$1:$Q$" + str(sheet.max_row))
        self.assertEqual(workbook.properties.creator, "DOH–CHD CALABARZON Recruitment Portal")
        self.assertIsNone(workbook.properties.lastModifiedBy)

        entry = AuditLog.objects.filter(action=AuditLog.Action.EXPORT_GENERATED).latest("pk")
        self.assertEqual(entry.metadata["format"], "xlsx")
        self.assertFalse(entry.metadata["blinded"])

    def test_hidden_names_show_codes_on_the_shared_copy_but_not_the_filing_copy(self):
        self.hide_applicant_names()
        client = Client()
        # The CAR is finalized, so the cases are with the Appointing Authority now.
        self.force_login_with_mfa(client, self.appointing)
        response = client.get(reverse("comparative-assessment-print", args=[self.alma.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, f"Candidate {self.bianca.case.application.candidate_code}")
        self.assertNotContains(response, "Reyes, Bianca")
        self.assertNotContains(response, "Santos, Carlo")
        self.assertContains(response, "Applicant (no candidate code)")

        filing = Client()
        self.force_login_with_mfa(filing, self.secretariat)
        response = filing.get(reverse("comparative-assessment-filing-copy", args=[self.alma.position_id]))
        self.assertContains(response, "Reyes, Bianca")
        self.assertContains(response, "Santos, Carlo")

    def test_the_excel_download_needs_the_same_access_as_the_page(self):
        client = Client()
        self.force_login_with_mfa(client, self.hrmpsb)
        response = client.get(
            reverse("comparative-assessment-filing-copy", args=[self.alma.position_id]),
            {"format": "xlsx"},
        )
        self.assertEqual(response.status_code, 403)


class CarWorkbookLayoutTests(SimpleTestCase):
    """The Excel file keeps the template's shape whatever the number of raters and rows."""

    def _sheet(self, raters, candidates):
        rater_list = [{"id": str(index), "name": f"Panel Member {index}"} for index in range(1, raters + 1)]

        def row(index, rank):
            return {
                "case_id": index,
                "name": f"Applicant{index}, Test",
                "candidate_code": f"C-{index:02d}",
                "rank": rank,
                "is_tied": False,
                "ete_rating": "80",
                "ete_eps": "32.00",
                "exam_general": "80",
                "exam_technical": "80",
                "exam_rating": "80.00",
                "exam_eps": "16.0000",
                "rater_scores": {rater["id"]: "75.00" for rater in rater_list},
                "interview_average": "75.00",
                "interview_eps": "30.0000",
                "overall": "78.00" if rank else "",
                "remarks": "" if rank else "Did not proceed",
            }

        return {
            "version": 1,
            "position": {"title": "Nurse II", "job_code": "PLT-TEST", "salary_grade": "15",
                         "level": "First Level", "item_number": "OSEC-1"},
            "qualification_standards": [["Education", "BS Nursing"], ["Eligibility", "RA 1080"],
                                        ["Training", "8 hours"], ["Experience", "1 year"]],
            "qualification_text": "",
            "weights": {"ete": "40.00", "exam": "20.00", "interview": "40.00",
                        "exam_general": "60.00", "exam_technical": "40.00"},
            "raters": rater_list,
            "candidates": [row(index, index) for index in range(1, candidates + 1)],
            "others": [row(100, None)],
            "interview_dates": ["2026-11-20"],
        }

    def _facts(self):
        return {
            "is_finalized": True,
            "version_label": "Final CAR, version 1",
            "prepared_by": "Secretariat Member",
            "deliberated_on": "November 25, 2026",
            "notes": [],
        }

    def test_seven_raters_get_seven_columns_and_the_headings_follow(self):
        display = car_sheet_display(self._sheet(raters=7, candidates=2), named=True)
        workbook = load_workbook(io.BytesIO(build_car_workbook(display, self._facts())))
        sheet = workbook["CAR"]
        self.assertEqual([sheet.cell(row=11, column=col).value for col in range(9, 16)], list(range(1, 8)))
        self.assertEqual(sheet["P11"].value, "AVE")  # was N
        self.assertEqual(sheet["Q11"].value, "EPS")  # was O
        self.assertEqual(sheet["R10"].value, "OVERALL")  # was P
        self.assertEqual(sheet["S10"].value, "Remarks")  # was Q
        merged = {str(cell_range) for cell_range in sheet.merged_cells.ranges}
        self.assertIn("I10:Q10", merged)
        self.assertIn("R10:R11", merged)
        self.assertIn("S10:S11", merged)
        self.assertIn("B1:S1", merged)
        self.assertAlmostEqual(float(sheet["O12"].value), 75.0)  # seventh rater
        self.assertEqual(sheet["B14"].value, "Other applicants for this vacancy (not ranked)")
        self.assertEqual(sheet["S15"].value, "Did not proceed")
        self.assertAlmostEqual(sheet.column_dimensions["S"].width, 53.86, places=1)

    def test_one_candidate_keeps_the_template_rows_blank_but_bordered(self):
        sheet_data = self._sheet(raters=3, candidates=1)
        sheet_data["others"] = []
        display = car_sheet_display(sheet_data, named=True)
        workbook = load_workbook(io.BytesIO(build_car_workbook(display, self._facts())))
        sheet = workbook["CAR"]
        self.assertEqual(sheet["B12"].value, "Applicant1, Test")
        self.assertIsNone(sheet["B13"].value)
        self.assertIsNone(sheet["D13"].value)  # the template's formula is gone
        self.assertEqual(sheet["B13"].border.left.style, "double")
        self.assertEqual(sheet["B15"].value, "Prepared by:")  # footer where the template has it
        self.assertEqual(sheet["B18"].value, "Secretariat Member")
        self.assertEqual(sheet["B19"].value, "Secretariat")
        self.assertEqual(sheet["B33"].value, "Date of Deliberation: November 25, 2026")

    def test_many_candidates_push_the_footer_down(self):
        display = car_sheet_display(self._sheet(raters=5, candidates=12), named=True)
        workbook = load_workbook(io.BytesIO(build_car_workbook(display, self._facts())))
        sheet = workbook["CAR"]
        # 12 candidates + the heading row + 1 other = 14 rows (12..25); footer from row 26.
        self.assertEqual(sheet["B23"].value, "Applicant12, Test")
        self.assertEqual(sheet["B24"].value, "Other applicants for this vacancy (not ranked)")
        self.assertEqual(sheet["B25"].value, "Applicant100, Test")
        self.assertEqual(sheet["B26"].value, "Prepared by:")
        self.assertEqual(sheet.row_dimensions[25].height, 55.5)
        self.assertEqual(sheet.print_title_rows, "$10:$11")

    def test_standards_sit_beside_their_labels_and_the_template_dot_is_gone(self):
        display = car_sheet_display(self._sheet(raters=5, candidates=3), named=True)
        workbook = load_workbook(io.BytesIO(build_car_workbook(display, self._facts())))
        sheet = workbook["CAR"]
        self.assertEqual(sheet["J5"].value, "Education")
        # K stays empty so the 16-point label in J can run into it, as in the template.
        self.assertIsNone(sheet["K5"].value)
        self.assertEqual(sheet["L5"].value, "BS Nursing")
        self.assertEqual(sheet["L8"].value, "1 year")
        self.assertIn("L5:Q5", {str(cell_range) for cell_range in sheet.merged_cells.ranges})
        # The template carries a stray ". " under the legend; the copy must not.
        values = [cell.value for row in sheet.iter_rows() for cell in row]
        self.assertNotIn(". ", values)

    def test_unlabelled_standards_fill_one_block_and_clear_the_other_labels(self):
        sheet_data = self._sheet(raters=5, candidates=3)
        sheet_data["qualification_standards"] = [
            [label, ""] for label in ("Education", "Eligibility", "Training", "Experience")
        ]
        standards_text = "Any four-year degree\nCareer Service (Professional)"
        sheet_data["qualification_text"] = standards_text
        display = car_sheet_display(sheet_data, named=True)
        workbook = load_workbook(io.BytesIO(build_car_workbook(display, self._facts())))
        sheet = workbook["CAR"]
        self.assertEqual(sheet["J5"].value, "Standards")
        self.assertEqual([sheet[f"J{row}"].value for row in (6, 7, 8)], [None, None, None])
        self.assertEqual(sheet["L5"].value, standards_text)
        self.assertIn("L5:Q8", {str(cell_range) for cell_range in sheet.merged_cells.ranges})

    def test_the_secured_files_pdf_follows_the_sheet(self):
        display = car_sheet_display(self._sheet(raters=7, candidates=2), named=True)
        text = "\n".join(
            page.extract_text()
            for page in PdfReader(io.BytesIO(build_car_pdf(display, self._facts(), document_title="CAR"))).pages
        )
        for expected in (
            "COMPARATIVE ASSESSMENT",
            "Applicant1, Test",
            "Other applicants for this vacancy (not ranked)",
            "Did not proceed",
            "OVERALL",
            "Raters:",
            "Panel Member 7",
            "Date of Deliberation: November 25, 2026",
            "Page 1 of",
        ):
            self.assertIn(expected, text)

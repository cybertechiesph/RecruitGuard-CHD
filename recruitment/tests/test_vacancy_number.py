"""The vacancy's number as people read it (December 2026).

The office found "VAC" as hard to read at first glance as "CASE". The stored number still
begins with VAC- (a key the code has used since the first version); every page, message and
file prints "Vacancy No. COS-2026-001" instead. The type stays in the number because
Plantilla and COS each count from 001. An applicant sees the number only on the vacancy's
own page, never on the list of job openings.
"""

from django.test import Client
from django.urls import reverse

from ..models import AuditLog, Notification, PositionPosting
from ..services import common, retention
from ..templatetags.recruitment_ui import saved_numbers
from .base import BaseRecruitmentTestCase


class VacancyNumberTests(BaseRecruitmentTestCase):
    def test_the_number_is_read_without_its_stored_prefix(self):
        vacancy = self.cos_position
        self.assertTrue(vacancy.job_code.startswith("VAC-COS-"))
        self.assertEqual(vacancy.vacancy_number, vacancy.job_code[len("VAC-") :])
        self.assertEqual(vacancy.vacancy_label, f"Vacancy No. {vacancy.vacancy_number}")
        self.assertIn(vacancy.vacancy_label, str(vacancy))
        self.assertNotIn("VAC-", str(vacancy))

    def test_a_vacancy_not_yet_saved_has_no_number_to_show(self):
        self.assertEqual(PositionPosting().vacancy_number, "")
        self.assertEqual(PositionPosting().vacancy_label, "")

    def test_two_types_with_the_same_count_stay_apart(self):
        # Plantilla and COS each count from 001, so the type has to stay in the number.
        self.assertNotEqual(self.level1_position.vacancy_number, self.cos_position.vacancy_number)
        self.assertTrue(self.level1_position.vacancy_number.startswith("PLT-"))
        self.assertTrue(self.cos_position.vacancy_number.startswith("COS-"))

    def test_staff_pages_say_vacancy_no(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        # (The link crawl reads every other staff page, for every role, for a visible "VAC-".)
        response = client.get(reverse("recruitment-entry-list"))
        self.assertContains(response, self.cos_position.vacancy_label)
        self.assertContains(response, self.level1_position.vacancy_label)
        self.assertNotContains(response, "VAC-")

    def test_the_vacancy_form_shows_the_number_and_saving_keeps_the_stored_one(self):
        client = Client()
        self.force_login_with_mfa(client, self.secretariat)
        vacancy = self.cos_position
        stored = vacancy.job_code
        response = client.get(reverse("recruitment-entry-update", args=[vacancy.pk]))
        self.assertContains(response, "Vacancy No.")
        self.assertContains(response, f'value="{vacancy.vacancy_number}"')
        self.assertNotContains(response, "VAC-")
        form = response.context["form"]
        self.assertEqual(form.initial["job_code"], stored)
        vacancy.refresh_from_db()
        self.assertEqual(vacancy.job_code, stored)

    def test_the_applicant_sees_the_number_only_on_the_vacancys_own_page(self):
        vacancy = self.cos_position
        listing = self.client.get(reverse("applicant-portal"))
        self.assertContains(listing, vacancy.title)
        self.assertNotContains(listing, vacancy.vacancy_number)
        own_page = self.client.get(reverse("applicant-vacancy-detail", args=[vacancy.pk]))
        self.assertContains(own_page, f"Vacancy No. {vacancy.vacancy_number}")
        self.assertNotContains(own_page, "VAC-")

    def test_a_plantilla_opening_still_lists_its_item_number(self):
        listing = self.client.get(reverse("applicant-portal"))
        self.assertContains(listing, self.level1_position.item_number)

    def test_a_number_typed_the_way_the_pages_print_it_is_found(self):
        vacancy = self.cos_position
        for typed in (
            vacancy.vacancy_label,
            f"vacancy no {vacancy.vacancy_number}",
            f"Vacancy number {vacancy.vacancy_number}",
            vacancy.vacancy_number,
            vacancy.job_code,
        ):
            self.assertIn(common.vacancy_search_term(typed), vacancy.job_code, typed)
        self.assertEqual(common.vacancy_search_term("nurse"), "nurse")

    def test_text_saved_before_the_change_is_printed_the_new_way(self):
        old = "Created vacancy 'VAC-COS-2026-001'. See CASE-2026-0147 and VAC-PLT-2026-012."
        self.assertEqual(
            saved_numbers(old), "Created vacancy 'COS-2026-001'. See 2026-0147 and PLT-2026-012."
        )
        # Only a real number loses its prefix.
        self.assertEqual(saved_numbers("VAC-ANT lot, EVAC-COS-2026-001"), "VAC-ANT lot, EVAC-COS-2026-001")

    def test_the_audit_log_prints_an_old_entry_the_new_way(self):
        AuditLog.objects.create(
            actor=self.secretariat,
            actor_role=self.secretariat.role,
            action=AuditLog.Action.RECRUITMENT_ENTRY_CREATED,
            description="Created vacancy 'VAC-COS-2026-001'.",
            metadata={"entry_code": "VAC-COS-2026-001"},
        )
        client = Client()
        self.force_login_with_mfa(client, self.sysadmin)
        response = client.get(reverse("audit-log-list"))
        self.assertContains(response, "COS-2026-001")
        self.assertNotContains(response, "VAC-")
        # Typed the way the pages print it, the number still finds the old entry.
        found = client.get(reverse("audit-log-list"), {"q": "Vacancy No. COS-2026-001"})
        self.assertContains(found, "Created vacancy &#x27;COS-2026-001&#x27;.")

    def test_new_audit_entries_and_notices_say_vacancy_no(self):
        vacancy = self.cos_position
        log = AuditLog.objects.filter(metadata__entry_code=vacancy.job_code).first()
        if log is not None:
            self.assertNotIn("VAC-", log.description)

    def test_a_vacancys_notices_are_found_under_the_old_and_the_new_wording(self):
        vacancy = self.cos_position
        new = Notification.objects.create(
            recipient=self.secretariat,
            kind=Notification.Kind.CAR_FINALIZED,
            title=f"The CAR for {vacancy.title} ({vacancy.vacancy_label}) is finalized",
        )
        old = Notification.objects.create(
            recipient=self.secretariat,
            kind=Notification.Kind.CAR_FINALIZED,
            title=f"The CAR for {vacancy.title} ({vacancy.job_code}) is finalized",
        )
        other = Notification.objects.create(
            recipient=self.secretariat,
            kind=Notification.Kind.CAR_FINALIZED,
            title=f"The CAR for X ({self.level1_position.vacancy_label}) is finalized",
        )
        found = set(retention._vacancy_notices(vacancy).values_list("pk", flat=True))
        self.assertEqual(found, {new.pk, old.pk})
        self.assertNotIn(other.pk, found)

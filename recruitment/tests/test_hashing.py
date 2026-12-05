"""Passwords and the emailed six-digit codes are stored as Argon2id hashes (client IT request,
December 2026). SHA-256 stays only where a fixed fingerprint is the point: file integrity."""

from django.contrib.auth.hashers import make_password
from django.core import mail
from django.test import Client

from .. import applicant_hub, one_time_codes
from ..models import (
    ApplicantEmailCode,
    InternalMFAChallenge,
    RecruitmentApplication,
    RecruitmentUser,
)
from .base import BaseRecruitmentTestCase


class PasswordHashingTests(BaseRecruitmentTestCase):
    def test_a_new_password_is_stored_as_argon2id(self):
        user = RecruitmentUser.objects.create_user(
            username="argon.user",
            password="Correct-Horse-29",
            role=RecruitmentUser.Role.SECRETARIAT,
        )
        self.assertTrue(user.password.startswith("argon2$argon2id$"), user.password[:20])
        self.assertTrue(user.check_password("Correct-Horse-29"))
        self.assertFalse(user.check_password("wrong-password"))

    def test_a_password_saved_before_the_switch_still_works_and_is_upgraded(self):
        user = RecruitmentUser.objects.create_user(
            username="legacy.user",
            role=RecruitmentUser.Role.SECRETARIAT,
        )
        user.password = make_password("Old-Password-41", hasher="pbkdf2_sha256")
        user.save(update_fields=["password"])
        self.assertTrue(user.password.startswith("pbkdf2_sha256$"))

        self.assertTrue(user.check_password("Old-Password-41"))
        user.refresh_from_db()
        self.assertTrue(user.password.startswith("argon2$argon2id$"), user.password[:20])


class OneTimeCodeHashingTests(BaseRecruitmentTestCase):
    def test_helper_matches_only_the_right_code(self):
        stored = one_time_codes.hash_code("context|123456|secret")
        self.assertTrue(stored.startswith("$argon2id$"))
        self.assertTrue(one_time_codes.code_matches(stored, "context|123456|secret"))
        self.assertFalse(one_time_codes.code_matches(stored, "context|654321|secret"))
        # Each hash has its own salt, so the same code never hashes the same way twice.
        self.assertNotEqual(stored, one_time_codes.hash_code("context|123456|secret"))

    def test_helper_never_matches_an_empty_or_old_style_value(self):
        self.assertFalse(one_time_codes.code_matches("", "anything"))
        self.assertFalse(one_time_codes.code_matches("a" * 64, "anything"))
        self.assertFalse(one_time_codes.code_matches("$argon2id$broken", "anything"))

    def test_applicant_verification_code_is_stored_as_argon2id(self):
        client = Client()
        self.start_portal_draft(client, self.level1_position, "argon.applicant@example.com")
        application = RecruitmentApplication.objects.get(
            applicant_email="argon.applicant@example.com"
        )
        code = self.extract_otp_from_last_email()
        self.assertTrue(application.otp_hash.startswith("$argon2id$"))
        self.assertNotIn(code, application.otp_hash)

        self.verify_portal_draft(client, application)
        application.refresh_from_db()
        self.assertIsNotNone(application.otp_verified_at)

    def test_staff_sign_in_code_is_stored_as_argon2id(self):
        RecruitmentUser.objects.create_user(
            username="argon.staff",
            password="Staff-Password-73",
            email="argon.staff@example.com",
            role=RecruitmentUser.Role.SECRETARIAT,
        )
        client = Client()
        client.post("/internal/login/", {"username": "argon.staff", "password": "Staff-Password-73"})
        challenge = InternalMFAChallenge.objects.get(user__username="argon.staff")
        code = self.extract_otp_from_last_email()
        self.assertTrue(challenge.otp_hash.startswith("$argon2id$"))
        self.assertNotIn(code, challenge.otp_hash)

    def test_my_applications_code_is_stored_as_argon2id_and_verifies(self):
        application = self.make_application(self.level1_position)
        email = application.applicant_email
        mail.outbox.clear()
        self.assertTrue(applicant_hub.issue_hub_code(email))
        record = ApplicantEmailCode.objects.get(email=email.lower())
        code = self.extract_otp_from_last_email()
        self.assertTrue(record.code_hash.startswith("$argon2id$"))
        self.assertNotIn(code, record.code_hash)

        with self.assertRaises(ValueError):
            applicant_hub.verify_hub_code(email, "000000" if code != "000000" else "111111")
        self.assertEqual(applicant_hub.verify_hub_code(email, code), email.lower())

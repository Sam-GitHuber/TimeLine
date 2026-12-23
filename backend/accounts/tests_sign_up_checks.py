"""Limits on sign-up. See docs/reference/accounts.md § Limits on sign-up."""

import base64
import json
from datetime import timedelta
from io import StringIO
from unittest import mock

from allauth.account.models import EmailAddress
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory, SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.request import Request
from rest_framework.test import APITestCase

from . import bot_check
from .models import DailyTotal, UsedBotCheck
from .tests import LOCMEM_CACHE, PASSWORD, REGISTER_URL, bot_answer
from .throttling import AddressThrottle

User = get_user_model()
CHALLENGE_URL = "/api/auth/registration/challenge/"
RESEND_URL = "/api/auth/resend-verification/"
RESET_URL = "/api/auth/password-reset/"
NEW_ANSWER = object()


def with_daily(**limits):
    return override_settings(
        SIGN_UP_DAILY_LIMITS={**settings.SIGN_UP_DAILY_LIMITS, **limits}
    )


@override_settings(CACHES=LOCMEM_CACHE)
class SignUpBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)

    def sign_up(self, email="new@example.com", answer=NEW_ANSWER, ip="1.2.3.4", **extra):
        data = {
            "email": email,
            "password1": PASSWORD,
            "password2": PASSWORD,
            "first_name": "New",
            "last_name": "Person",
            "accept_terms": True,
            "altcha": bot_answer() if answer is NEW_ANSWER else answer,
            **extra,
        }
        return self.client.post(REGISTER_URL, data, format="json", REMOTE_ADDR=ip)


class BotCheckTests(SignUpBase):
    def assertRefused(self, resp):
        self.assertEqual(resp.status_code, 400, resp.content)
        self.assertIn("not a bot", resp.json()["detail"])
        self.assertFalse(User.objects.filter(email="new@example.com").exists())

    def test_the_page_can_fetch_a_challenge(self):
        resp = self.client.get(CHALLENGE_URL)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(set(resp.json()), {"parameters", "signature"})
        self.assertEqual(resp["Cache-Control"], "no-store")

    def test_a_right_answer_signs_you_up(self):
        self.assertEqual(self.sign_up().status_code, 201)

    def test_anything_else_does_not(self):
        def edited(change):
            payload = json.loads(base64.b64decode(bot_answer()))
            change(payload)
            return base64.b64encode(json.dumps(payload).encode()).decode()

        def easier(p):
            p["challenge"]["parameters"]["keyPrefix"] = "00"

        def no_signature(p):
            del p["challenge"]["signature"]

        def wrong(p):
            p["solution"]["counter"] += 1
            p["solution"]["derivedKey"] = "00" * 32

        for answer in (
            None,
            "",
            5,
            {"a": 1},
            "nonsense",
            "é",
            base64.b64encode(b"[]").decode(),
            base64.b64encode(b'{"challenge": 1, "solution": 2}').decode(),
            "A" * 5000,
            edited(easier),
            edited(no_signature),
            edited(wrong),
        ):
            cache.clear()
            with self.subTest(answer=str(answer)[:40]):
                self.assertRefused(self.sign_up(answer=answer))

    def test_a_body_that_is_not_a_form(self):
        resp = self.client.post(REGISTER_URL, [1], format="json")
        self.assertRefused(resp)

    def test_an_old_answer_is_refused(self):
        with mock.patch.object(bot_check, "LIFETIME", timedelta(seconds=-5)):
            old = bot_answer()
        self.assertRefused(self.sign_up(answer=old))

    def test_an_answer_works_once(self):
        answer = bot_answer()
        self.assertEqual(self.sign_up("a@example.com", answer).status_code, 201)
        self.assertRefused(self.sign_up(answer=answer))
        self.assertEqual(UsedBotCheck.objects.count(), 1)

    def test_a_mistake_in_the_form_does_not_use_it_up(self):
        answer = bot_answer()
        resp = self.sign_up(answer=answer, password2="different")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.sign_up(answer=answer).status_code, 201)

    def test_used_ones_are_forgotten_once_expired(self):
        self.sign_up("a@example.com")
        UsedBotCheck.objects.update(expires_at=timezone.now())
        self.sign_up("b@example.com")
        self.assertEqual(UsedBotCheck.objects.count(), 1)


class DailyLimitTests(SignUpBase):
    def assertFull(self, resp, words="full for today"):
        self.assertEqual(resp.status_code, 429, resp.content)
        self.assertIn(words, resp.json()["detail"])

    def test_sign_ups_stop_at_the_days_limit(self):
        User.objects.create_superuser(email="boss@example.com", password=PASSWORD)
        with with_daily(sign_ups=2):
            self.assertEqual(self.sign_up("a@example.com").status_code, 201)
            self.assertEqual(self.sign_up("b@example.com").status_code, 201)
            self.assertFull(self.sign_up("c@example.com"))
            # An address that's taken gets the same answer.
            self.assertFull(self.sign_up("a@example.com"))
        self.assertFalse(User.objects.filter(email="c@example.com").exists())
        # The maintainer hears about it once.
        alerts = [m for m in mail.outbox if m.to == ["boss@example.com"]]
        self.assertEqual(len(alerts), 1)
        self.assertEqual(len(mail.outbox), 3)

    def test_a_taken_address_counts_like_any_other(self):
        with with_daily(sign_ups=2):
            self.sign_up("a@example.com")
            self.assertEqual(self.sign_up("a@example.com").status_code, 201)
            self.assertFull(self.sign_up("b@example.com"))

    def test_it_starts_again_the_next_day(self):
        with with_daily(sign_ups=1):
            self.sign_up("a@example.com")
            self.assertFull(self.sign_up("b@example.com"))
            DailyTotal.objects.update(day=timezone.now().date() - timedelta(days=1))
            self.assertEqual(self.sign_up("b@example.com").status_code, 201)

    def test_sign_up_emails_stop_but_password_resets_do_not(self):
        User.objects.create_user(email="member@example.com", password=PASSWORD)
        with with_daily(sign_up_emails=1):
            self.sign_up("a@example.com")
            self.assertFull(self.sign_up("b@example.com"))
            for email in ("a@example.com", "nobody@example.com"):
                resp = self.client.post(RESEND_URL, {"email": email})
                self.assertFull(resp, "any more codes today")
            mail.outbox.clear()
            resp = self.client.post(RESET_URL, {"email": "member@example.com"})
            self.assertEqual(resp.status_code, 200)
        self.assertEqual(len(mail.outbox), 1)


class AddressLimitTests(SignUpBase):
    def ident(self, address):
        request = Request(RequestFactory().get("/", REMOTE_ADDR=address))
        return AddressThrottle().get_ident(request)

    def test_one_ipv6_network_is_one_address(self):
        self.assertEqual(
            self.ident("2001:db8:1:2::1"), self.ident("2001:db8:1:2:ffff::9")
        )
        self.assertNotEqual(self.ident("2001:db8:1:2::1"), self.ident("2001:db8:1:3::1"))
        self.assertEqual(self.ident("::ffff:1.2.3.4"), "1.2.3.4")
        self.assertEqual(self.ident("1.2.3.4"), "1.2.3.4")

    def test_a_connection_gets_so_many_sign_ups_a_day(self):
        daily = int(
            settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]["email_day"].split("/")[0]
        )

        def forget_the_last_minute():
            for key in list(cache._cache):
                if "email_day" not in key:
                    cache.delete(key.split(":", 2)[2])

        with with_daily(sign_ups=1000, sign_up_emails=1000):
            for n in range(daily):
                forget_the_last_minute()
                # A mistake in the form isn't a sign-up, so isn't counted.
                self.sign_up(f"{n}@example.com", password2="different")
                self.assertEqual(self.sign_up(f"{n}@example.com").status_code, 201)
            forget_the_last_minute()
            resp = self.sign_up("last@example.com")
            self.assertEqual(resp.status_code, 429)
            self.assertIn("from your connection", resp.json()["detail"])
            # Not anyone else, and not their password resets.
            self.assertEqual(self.sign_up("c@example.com", ip="5.6.7.8").status_code, 201)
            resp = self.client.post(RESET_URL, {"email": "x@y.com"}, REMOTE_ADDR="1.2.3.4")
            self.assertEqual(resp.status_code, 200)


class DeleteUnverifiedAccountsTests(APITestCase):
    def make(self, name, *, days, verified, **fields):
        user = User.objects.create_user(
            email=f"{name}@example.com", password=PASSWORD, **fields
        )
        User.objects.filter(pk=user.pk).update(
            date_joined=timezone.now() - timedelta(days=days)
        )
        if verified is not None:
            EmailAddress.objects.create(
                user=user, email=user.email, verified=verified, primary=True
            )

    def run_it(self, *args):
        out = StringIO()
        call_command("delete_unverified_accounts", *args, stdout=out)
        return out.getvalue()

    def test_only_old_unconfirmed_sign_ups_go(self):
        self.make("old", days=8, verified=False, is_active=False)
        self.make("recent", days=6, verified=False, is_active=False)
        self.make("waiting-for-approval", days=30, verified=True, is_active=False)
        self.make("suspended", days=300, verified=True, is_active=False)
        self.make("member", days=300, verified=True)
        self.make("made-by-hand", days=300, verified=None)
        self.make("staff", days=300, verified=False, is_staff=True)

        self.assertIn("1 unconfirmed accounts would", self.run_it("--dry-run"))
        self.assertEqual(User.objects.count(), 7)
        self.assertIn("Deleted 1", self.run_it())
        self.assertEqual(User.objects.count(), 6)
        self.assertFalse(User.objects.filter(email="old@example.com").exists())


class EmailAllowanceTests(SimpleTestCase):
    def test_sign_up_emails_leave_room_for_password_resets(self):
        self.assertLessEqual(settings.SIGN_UP_DAILY_LIMITS["sign_up_emails"], 70)

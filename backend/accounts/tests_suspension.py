"""Suspending accounts. See docs/reference/accounts.md § Suspension."""

from datetime import timedelta
from io import StringIO

from allauth.account.models import EmailAddress
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.core.management import CommandError, call_command
from django.db import IntegrityError, transaction
from django.test import override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from api.models import DevicePushToken

from .models import ModerationAction
from .suspension import CannotSuspend, reinstate, suspend
from .tests import AUTH_COOKIE, LOCMEM_CACHE, LOGIN_URL, PASSWORD, USER_URL

User = get_user_model()
MOBILE_LOGIN = "/api/auth/mobile/login/"
MOBILE_REFRESH = "/api/auth/mobile/refresh/"


@override_settings(CACHES=LOCMEM_CACHE)
class SuspensionBase(APITestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user = User.objects.create_user(
            email="them@example.com", password=PASSWORD, first_name="Tess"
        )

    def login(self, client=None, *, email="them@example.com", password=PASSWORD, url=LOGIN_URL):
        return (client or self.client).post(
            url, {"email": email, "password": password}, format="json"
        )

    def suspend(self, user=None):
        return suspend(user or self.user, reason="Spam", done_by="Sam")

    def reinstate(self):
        return reinstate(self.user, reason="Mistake", done_by="Sam")


class SuspendTests(SuspensionBase):
    def test_locks_the_account_and_records_it(self):
        user = self.suspend()
        self.assertFalse(user.is_active)
        self.assertIsNotNone(user.suspended_at)
        self.assertEqual(user.suspension_reason, "Spam")
        action = ModerationAction.objects.get()
        self.assertEqual(
            (action.kind, action.user, action.reason, action.done_by),
            ("suspended", user, "Spam", "Sam"),
        )

    def test_signs_them_out_for_good(self):
        web, phone = APIClient(), APIClient()
        self.login(web)
        tokens = self.login(phone, url=MOBILE_LOGIN).json()
        DevicePushToken.objects.create(user=self.user, expo_token="t", platform="ios")
        self.assertEqual(web.get(USER_URL).status_code, 200)

        self.suspend()

        self.assertEqual(web.get(USER_URL).status_code, 401)
        bearer = {"HTTP_AUTHORIZATION": f"Bearer {tokens['access']}"}
        self.assertEqual(phone.get(USER_URL, **bearer).status_code, 401)
        refresh = {"refresh": tokens["refresh"]}
        self.assertEqual(phone.post(MOBILE_REFRESH, refresh).status_code, 401)
        self.assertFalse(DevicePushToken.objects.exists())

        # Letting them back in doesn't let the phone renew its old sign-in.
        self.reinstate()
        self.assertEqual(phone.post(MOBILE_REFRESH, refresh).status_code, 401)

    def test_nothing_else_can_activate_a_suspended_account(self):
        self.suspend()
        with self.assertRaises(IntegrityError), transaction.atomic():
            User.objects.filter(pk=self.user.pk).update(is_active=True)

    def test_refuses_admins_and_doing_it_twice(self):
        boss = User.objects.create_superuser(email="b@example.com", password=PASSWORD)
        with self.assertRaises(CannotSuspend):
            self.suspend(boss)
        with self.assertRaises(CannotSuspend):
            self.reinstate()
        self.suspend()
        with self.assertRaises(CannotSuspend):
            self.suspend()
        self.assertEqual(ModerationAction.objects.count(), 1)

    def test_reinstating_lets_them_log_in(self):
        self.suspend()
        user = self.reinstate()
        self.assertIsNone(user.suspended_at)
        self.assertEqual(user.suspension_reason, "")
        self.assertEqual(self.login().status_code, 200)
        self.assertEqual(ModerationAction.objects.first().kind, "reinstated")

    def test_the_record_outlives_the_account(self):
        self.suspend()
        number = self.user.pk
        User.objects.get(pk=number).delete()
        action = ModerationAction.objects.get()
        self.assertIsNone(action.user)
        self.assertEqual(action.user_number, number)


class LoginTests(SuspensionBase):
    def test_they_are_told_after_the_right_password(self):
        self.suspend()
        for url in (LOGIN_URL, MOBILE_LOGIN):
            resp = self.login(url=url)
            self.assertEqual(resp.status_code, 400)
            message = resp.json()["non_field_errors"][0]
            self.assertIn("suspended", message)
            self.assertIn("@", message)
            self.assertNotIn("Spam", message)
            self.assertNotIn(AUTH_COOKIE, resp.cookies)

    def test_a_wrong_password_says_nothing(self):
        self.suspend()
        wrong = self.login(password="wrong")
        stranger = self.login(email="nobody@example.com")
        self.assertEqual(wrong.status_code, 400)
        self.assertEqual(wrong.json(), stranger.json())

    def test_someone_waiting_for_approval_is_not_told_theyre_suspended(self):
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        self.assertNotIn("suspended", str(self.login().json()))

    def test_nobody_else_is_told(self):
        # What the login library sets aside mustn't carry over to the next person.
        self.suspend()
        self.login()
        resp = self.login(email="nobody@example.com")
        self.assertNotIn("suspended", str(resp.json()))

    def test_a_browser_with_the_old_cookie_can_still_reach_the_login(self):
        self.login()
        self.suspend()
        self.assertIn("suspended", str(self.login().json()))
        other = User.objects.create_user(email="other@example.com", password=PASSWORD)
        self.assertEqual(self.login(email=other.email).status_code, 200)

    def test_resetting_the_password_does_not_let_them_in(self):
        from .models import PasswordResetCode

        self.suspend()
        code = PasswordResetCode.issue(self.user)
        new = "another-Horse-77-battery"
        resp = self.client.post(
            "/api/auth/password-reset/confirm/",
            {
                "email": self.user.email,
                "code": code,
                "new_password1": new,
                "new_password2": new,
            },
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("suspended", str(self.login(password=new).json()))


class CommandTests(SuspensionBase):
    def run_it(self, *args, **options):
        out = StringIO()
        call_command(*args, stdout=out, **options)
        return out.getvalue()

    def test_suspend_and_reinstate(self):
        why = {"reason": "Spam", "by": "Sam"}
        out = self.run_it("suspend_user", "THEM@example.com", **why)
        self.assertIn(f"Suspended Tess (#{self.user.pk}", out)
        with self.assertRaisesMessage(CommandError, "already suspended"):
            self.run_it("suspend_user", str(self.user.pk), **why)
        self.assertIn("can log in", self.run_it("reinstate_user", str(self.user.pk), **why))
        with self.assertRaisesMessage(CommandError, "no account"):
            self.run_it("suspend_user", "nobody@example.com", **why)
        with self.assertRaisesMessage(CommandError, "Give a reason"):
            self.run_it("suspend_user", str(self.user.pk), reason=" ", by="Sam")

    def test_list_shows_where_everyone_stands(self):
        def person(name, *, active=False, verified=True, days=0):
            user = User.objects.create_user(
                email=f"{name}@example.com", password=PASSWORD, is_active=active
            )
            EmailAddress.objects.create(
                user=user, email=user.email, verified=verified, primary=True
            )
            User.objects.filter(pk=user.pk).update(
                date_joined=timezone.now() - timedelta(days=days)
            )

        person("waiting")
        person("unconfirmed", verified=False)
        person("old", days=30)
        self.suspend()

        out = self.run_it("list_recent_signups")
        for line in (
            "waiting@example.com  waiting for approval",
            "unconfirmed@example.com  email not confirmed",
            ": Spam",
            "3 accounts",
        ):
            self.assertIn(line, out)
        self.assertNotIn("old@", out)
        self.assertIn("old@", self.run_it("list_recent_signups", "--inactive"))

    def test_clean_up_leaves_suspended_accounts(self):
        EmailAddress.objects.create(
            user=self.user, email=self.user.email, verified=False, primary=True
        )
        User.objects.filter(pk=self.user.pk).update(
            date_joined=timezone.now() - timedelta(days=30)
        )
        self.suspend()
        self.run_it("delete_unverified_accounts")
        self.assertTrue(User.objects.filter(pk=self.user.pk).exists())


class AdminTests(SuspensionBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(
            User.objects.create_superuser(email="b@example.com", password=PASSWORD)
        )

    def test_approving_skips_suspended_accounts(self):
        self.suspend()
        waiting = User.objects.create_user(
            email="w@example.com", password=PASSWORD, is_active=False
        )
        self.client.post(
            reverse("admin:accounts_user_changelist"),
            {"action": "approve_users", "_selected_action": [self.user.pk, waiting.pk]},
        )
        self.user.refresh_from_db()
        waiting.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertTrue(waiting.is_active)

    def test_whether_they_are_active_is_not_a_box_to_tick(self):
        page = reverse("admin:accounts_user_change", args=[self.user.pk])
        self.assertNotContains(self.client.get(page), 'name="is_active"')
        self.suspend()
        self.assertNotContains(self.client.get(page), 'name="is_active"')
        listing = self.client.get(reverse("admin:accounts_moderationaction_changelist"))
        self.assertContains(listing, "Spam")

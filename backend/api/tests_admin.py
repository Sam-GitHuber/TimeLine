"""The admin's moderation pages. See docs/reference/moderation.md § The admin."""

import re

from django.contrib import admin
from django.contrib.auth.models import Permission
from django.test import Client
from django.urls import reverse

from accounts.models import ModerationAction

from .models import KeptContent, Message, Notification, Post
from .tests import make_image_upload, make_user
from .tests_hiding import User
from .tests_reports import ReportingBase


class AdminPagesTests(ReportingBase):
    def setUp(self):
        super().setUp()
        self.boss = User.objects.create_superuser(
            email="boss@example.com", password="x", first_name="Sam"
        )

    def direct_message(self, text):
        client = self.as_(self.author)
        opened = client.post(
            "/api/conversations/", {"user_id": self.friend.pk}, format="json"
        )
        url = f"/api/conversations/{opened.data['id']}/messages/"
        sent = client.post(url, {"text": text})
        self.assertEqual(sent.status_code, 201, sent.data)
        message = Message.objects.get(pk=sent.data["id"])
        return message.conversation, message

    def page(self, row, what="change"):
        return reverse(
            f"admin:{row._meta.app_label}_{row._meta.model_name}_{what}", args=[row.pk]
        )

    def see(self, row, what="change"):
        self.client.force_authenticate(None)
        self.client.force_login(self.boss)
        resp = self.client.get(self.page(row, what))
        self.assertEqual(resp.status_code, 200)
        return resp

    def press(self, row, button, reason="Breaks the rules", user=None):
        self.client.force_authenticate(None)
        self.client.force_login(user or self.boss)
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(
                self.page(row, "press"), {"button": button, "reason": reason},
                follow=True,
            )

    def names(self, row):
        return [b.name for b in self.see(row).context.get("buttons", [])]

    # Reports

    def test_dealing_with_a_reported_post(self):
        post = self.post_with_photo("Horrid")
        report = self.made(post=post.pk, category="abuse", reason="Look")
        page = self.see(report)
        for text in ("Horrid", "Look", "data:image/jpeg;base64,", "Ada", "Fred"):
            self.assertContains(page, text)
        self.assertNotContains(page, "/media/")

        self.press(report, "hide-post")
        post.refresh_from_db()
        self.assertTrue(post.hidden_at)
        self.assertContains(self.see(report), "data:image/jpeg;base64,")
        self.press(report, "suspend")
        self.author.refresh_from_db()
        self.assertTrue(self.author.suspended_at)
        self.press(report, "close-acted", "Hid it")
        report.refresh_from_db()
        self.assertEqual(
            (report.status, report.closed_by, report.closing_note),
            ("resolved", "Sam", "Hid it"),
        )
        self.assertTrue(
            Notification.objects.filter(recipient=self.friend, report=report).exists()
        )
        self.assertEqual(
            list(ModerationAction.objects.values_list("done_by", flat=True)),
            ["Sam", "Sam"],
        )
        # Closed, but what was done can still be undone.
        self.assertEqual(
            self.names(report), ["restore-post", "keep-post", "reinstate"]
        )
        self.press(report, "restore-post")
        self.press(report, "reinstate")
        post.refresh_from_db()
        self.author.refresh_from_db()
        self.assertEqual(post.text, "Horrid")
        self.assertTrue(self.author.is_active)

    def test_closing_without_acting(self):
        report = self.made(event=self.event.pk)
        self.assertEqual(
            self.names(report), ["suspend", "close-acted", "close-no-action"]
        )
        self.press(report, "close-no-action")
        report.refresh_from_db()
        self.assertEqual(report.status, "dismissed")

    def test_a_reported_person(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude")
        report = self.made(person=self.author.pk)
        self.press(report, "hide-bio")
        self.author.refresh_from_db()
        self.assertEqual(self.author.bio, "")

    def test_a_reported_group_links_to_who_ran_it(self):
        report = self.made(group=self.group.pk)
        self.assertContains(self.see(report), self.page(self.author))
        self.assertEqual(self.names(report), ["close-acted", "close-no-action"])

    def test_open_and_urgent_reports_come_first(self):
        closed = self.made(event=self.event.pk, category="danger")
        self.press(closed, "close-no-action")
        ordinary = self.made(group=self.group.pk, category="fake")
        urgent = self.made(person=self.author.pk, category="child")
        self.client.force_authenticate(None)
        self.client.force_login(self.boss)
        listed = self.client.get(reverse("admin:api_report_changelist"))
        self.assertEqual(
            list(listed.context["cl"].result_list), [urgent, ordinary, closed]
        )

    def test_what_members_write_is_not_run(self):
        report = self.made(person=self.author.pk, reason="<script>x</script>")
        self.assertNotContains(self.see(report), "<script>x")

    # The buttons

    def test_a_reason_is_needed(self):
        post = Post.objects.create(author=self.author, text="Hello")
        self.assertContains(self.press(post, "hide-post", " "), "Give a reason")
        post.refresh_from_db()
        self.assertEqual(post.text, "Hello")

    def test_a_page_left_open_cannot_do_what_no_longer_applies(self):
        report = self.made(person=self.author.pk)
        self.press(report, "suspend")
        self.assertContains(self.press(report, "suspend"), "no longer applies")
        self.assertEqual(ModerationAction.objects.count(), 1)

    def test_a_refusal_is_explained(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude")
        self.press(self.author, "hide-bio")
        User.objects.filter(pk=self.author.pk).update(bio="New")
        self.assertContains(self.press(self.author, "restore-bio"), "set a new one")

    def test_only_superusers_can_press_them(self):
        helper = make_user("helper@example.com")
        User.objects.filter(pk=helper.pk).update(is_staff=True)
        helper.user_permissions.set(Permission.objects.all())
        self.assertEqual(self.press(self.author, "suspend", user=helper).status_code, 403)
        self.press(self.author, "suspend", user=self.friend)
        self.client.force_login(self.boss)
        self.assertEqual(self.client.get(self.page(self.author, "press")).status_code, 405)
        self.author.refresh_from_db()
        self.assertIsNone(self.author.suspended_at)

    def test_another_site_cannot_press_them(self):
        browser = Client(enforce_csrf_checks=True)
        browser.force_login(self.boss)
        body = {"button": "suspend", "reason": "Spam"}
        url = self.page(self.author, "press")
        self.assertEqual(browser.post(url, body).status_code, 403)
        page = browser.get(self.page(self.author))
        form = page.content.decode().split(f'action="{url}"')[1]
        body["csrfmiddlewaretoken"] = re.search(
            r'csrfmiddlewaretoken" value="(\w+)"', form
        )[1]
        self.assertEqual(browser.post(url, body).status_code, 302)
        self.author.refresh_from_db()
        self.assertTrue(self.author.suspended_at)

    def test_an_admin_account_cannot_be_suspended(self):
        self.assertNotIn("suspend", self.names(self.boss))

    def test_keeping_a_copy(self):
        post = Post.objects.create(author=self.author, text="Hello")
        self.press(post, "keep-post")
        kept = KeptContent.objects.get()
        self.assertTrue(kept.keep)
        self.assertContains(self.see(kept), "Hello")
        self.press(kept, "unkeep-post")
        kept.refresh_from_db()
        self.assertFalse(kept.keep)

    # Private messages

    def test_messages_show_only_in_their_report(self):
        _, message = self.direct_message("Secret words")
        report = self.made(message=message.pk)
        self.press(report, "hide-message")
        self.assertContains(self.see(report), "Secret words")
        self.assertNotContains(self.see(KeptContent.objects.get()), "Secret words")

    def test_deleting_someone_does_not_preview_their_messages(self):
        self.direct_message("Secret words")
        self.assertNotContains(self.see(self.author, "delete"), "Secret words")

    def test_deleting_someone_still_works(self):
        self.post_with_photo()
        self.see(self.author, "delete")
        resp = self.client.post(self.page(self.author, "delete"), {"post": "yes"})
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(User.objects.filter(pk=self.author.pk).exists())

    def test_every_page_opens(self):
        self.as_(self.author).patch(
            f"/api/groups/{self.group.pk}/", {"avatar": make_image_upload()}
        )
        self.assertContains(self.see(self.group), "data:image/jpeg;base64,")
        self.see(self.album_photo())
        self.see(Post.objects.create(author=self.author, text="Hello"))
        conversation, _ = self.direct_message("Hi")
        self.see(conversation)
        self.client.force_authenticate(None)
        self.client.force_login(self.boss)
        for model in admin.site._registry:
            url = reverse(
                f"admin:{model._meta.app_label}_{model._meta.model_name}_changelist"
            )
            self.assertEqual(self.client.get(url).status_code, 200, url)

    def test_sign_in_tokens_have_no_page(self):
        tables = {model._meta.db_table for model in admin.site._registry}
        self.assertFalse([t for t in tables if "outstandingtoken" in t or "authtoken" in t])

    def test_the_private_address_is_allowed(self):
        resp = self.client.get("/admin/login/", HTTP_HOST="admin.localhost:8001")
        self.assertEqual(resp.status_code, 200)

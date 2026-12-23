"""Reporting: what can be reported, telling us, and closing reports.

See docs/reference/moderation.md. Reports of posts, comments and messages, and who
may make them, are in ``tests.py``.
"""

from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from accounts.suspension import reinstate, suspend

from . import reports
from .models import (
    Block,
    Event,
    EventPhoto,
    Group,
    GroupMembership,
    KeptContent,
    Message,
    Notification,
    Post,
    PushOutbox,
    Report,
    UsageCounter,
)
from .tests import make_image_upload, make_user
from .tests_hiding import HidingBase
from .views import delete_account

User = get_user_model()
URL = "/api/reports/"


class ReportingBase(HidingBase):
    def setUp(self):
        super().setUp()
        self.stranger = make_user("stranger@example.com", first_name="Sid")
        self.group = Group.objects.create(name="Book club", description="Tuesdays")
        for user, role in ((self.author, "admin"), (self.friend, "member")):
            GroupMembership.objects.create(
                group=self.group, user=user, role=role, status="active"
            )
        self.event = Event.objects.create(
            group=self.group, organiser=self.author, title="Picnic",
            description="Bring cake", location_name="The park",
        )

    def send(self, user=None, **body):
        return self.as_(user or self.friend).post(URL, body, format="json")

    def made(self, user=None, **body):
        resp = self.send(user, **body)
        self.assertEqual(resp.status_code, 201, resp.data)
        return Report.objects.get(pk=resp.data["id"])

    def album_photo(self):
        resp = self.as_(self.author).post(
            f"/api/events/{self.event.pk}/photos/", {"photos": [make_image_upload()]}
        )
        self.assertEqual(resp.status_code, 201, resp.data)
        return EventPhoto.objects.get()

    def run_command(self, *args, **options):
        out = StringIO()
        call_command(*args, stdout=out, **options)
        return out.getvalue()


class WhatCanBeReportedTests(ReportingBase):
    def test_a_person(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude bio")
        report = self.made(person=self.author.pk, category="abuse")
        self.assertEqual(
            (report.kind, report.number, report.reported_user_number),
            ("person", self.author.pk, self.author.pk),
        )
        self.assertIn("Ada", report.reported_text)
        self.assertIn("Rude bio", report.reported_text)

    def test_someone_who_has_blocked_you(self):
        Block.objects.create(blocker=self.author, blocked=self.friend)
        self.made(person=self.author.pk)

    def test_not_yourself(self):
        self.assertEqual(self.send(person=self.friend.pk).status_code, 400)

    def test_an_event(self):
        report = self.made(event=self.event.pk)
        self.assertEqual(report.reported_text, "Picnic\nBring cake\nThe park")
        self.assertEqual(report.reported_user_number, self.author.pk)

    def test_an_event_photo(self):
        photo = self.album_photo()
        report = self.made(event_photo=photo.pk)
        self.assertEqual(
            (report.kind, report.reported_user_number),
            ("event-photo", self.author.pk),
        )
        self.assertEqual(reports.photo_files(report), [photo.image.name])

    def test_a_group(self):
        report = self.made(group=self.group.pk)
        self.assertEqual(report.reported_text, "Book club\nTuesdays")
        self.assertIsNone(report.reported_user_number)

    def test_a_group_you_have_only_been_invited_to(self):
        GroupMembership.objects.create(
            group=self.group, user=self.stranger, status="invited"
        )
        self.made(self.stranger, group=self.group.pk)

    def test_not_what_you_cannot_see(self):
        photo = self.album_photo()
        for body in (
            {"person": self.author.pk},
            {"event": self.event.pk},
            {"event_photo": photo.pk},
            {"group": self.group.pk},
        ):
            with self.subTest(body=body):
                hidden = self.send(self.stranger, **body)
                missing = self.send(self.stranger, **dict.fromkeys(body, 987654))
                self.assertEqual(hidden.status_code, 404)
                self.assertEqual(
                    (missing.status_code, missing.data),
                    (hidden.status_code, hidden.data),
                )
        self.assertFalse(Report.objects.exists())

    def test_one_thing_at_a_time(self):
        for body in ({}, {"person": self.author.pk, "group": self.group.pk}):
            self.assertEqual(self.send(**body).status_code, 400)

    def test_an_unknown_category(self):
        resp = self.send(person=self.author.pk, category="nonsense")
        self.assertEqual(resp.status_code, 400)

    def test_the_answer_does_not_give_back_what_we_copied(self):
        resp = self.send(person=self.author.pk)
        self.assertNotIn("Ada", str(resp.data))


class ReportingAgainTests(ReportingBase):
    def test_more_words_are_added_to_an_open_report(self):
        report = self.made(person=self.author.pk, category="fake", reason="Spam")
        resp = self.send(person=self.author.pk, category="other", reason="More spam")
        self.assertEqual((resp.status_code, resp.data["id"]), (200, report.pk))
        report.refresh_from_db()
        self.assertEqual(report.reason, "Spam\n\nMore spam")
        self.assertEqual(report.category, "fake")

    def test_becoming_urgent_does_not_bring_forward_the_next_ordinary_email(self):
        self.made(person=self.author.pk, category="fake")
        reports.email_new()
        self.send(person=self.author.pk, category="danger")
        reports.email_new()
        self.made(event=self.event.pk, category="fake")
        mail.outbox.clear()
        reports.email_new()
        self.assertEqual(mail.outbox, [])

    def test_becoming_urgent_while_the_email_goes(self):
        report = self.made(person=self.author.pk, category="fake")

        def meanwhile(*args):
            Report.objects.filter(pk=report.pk).update(category="danger")

        with patch("api.reports.send_mail", side_effect=meanwhile):
            reports.email_new()
        reports.email_new()
        self.assertIn("urgent", mail.outbox[0].subject)

    def test_it_can_become_urgent(self):
        report = self.made(person=self.author.pk, category="fake")
        reports.email_new()
        self.send(person=self.author.pk, category="danger")
        report.refresh_from_db()
        self.assertTrue(report.is_urgent)
        mail.outbox.clear()
        reports.email_new()
        self.assertIn("urgent", mail.outbox[0].subject)

    def test_a_closed_report_does_not_stop_a_new_one(self):
        first = self.made(person=self.author.pk)
        reports.close([first.pk], acted=False, note="Fine", done_by="Sam")
        self.assertNotEqual(self.made(person=self.author.pk).pk, first.pk)

    def test_the_limit(self):
        self.made(person=self.author.pk)
        UsageCounter.objects.filter(user=self.friend, kind="reports").update(used=9999)
        # Sending the same one again changes nothing, so it isn't counted.
        self.assertEqual(self.send(person=self.author.pk).status_code, 200)
        resp = self.send(event=self.event.pk)
        self.assertEqual(resp.status_code, 429)
        self.assertIn("email", resp.data["detail"])


class KeepingWhatWasReportedTests(ReportingBase):
    def give_photo(self):
        resp = self.as_(self.author).patch(
            "/api/auth/user/", {"avatar": make_image_upload()}
        )
        self.assertEqual(resp.status_code, 200, resp.data)

    def test_changing_a_reported_profile_photo_keeps_the_old_one(self):
        self.give_photo()
        self.give_photo()
        self.assertFalse(KeptContent.objects.exists())
        report = self.made(person=self.author.pk)
        self.give_photo()
        kept = KeptContent.objects.get()
        self.assertEqual((kept.kind, kept.number), ("profile-photo", self.author.pk))
        self.assertEqual(len(reports.photo_files(report)), 2)

    def test_deleting_a_reported_account_keeps_its_photo(self):
        self.give_photo()
        report = self.made(person=self.author.pk)
        number = self.author.pk
        delete_account(User.objects.get(pk=number))
        self.assertIsNone(KeptContent.objects.get(number=number).user)
        self.assertEqual(len(reports.photo_files(report)), 1)

    def test_a_reported_groups_photo(self):
        url = f"/api/groups/{self.group.pk}/"
        photo = {"avatar": make_image_upload()}
        self.assertEqual(self.as_(self.author).patch(url, photo).status_code, 200)
        report = self.made(group=self.group.pk)
        for change in ({"avatar": make_image_upload()}, {"remove_avatar": "true"}):
            self.assertEqual(self.as_(self.author).patch(url, change).status_code, 200)
        self.assertEqual(len(reports.photo_files(report)), 2)

    def test_deleting_a_reported_group(self):
        url = f"/api/groups/{self.group.pk}/"
        self.as_(self.author).patch(url, {"avatar": make_image_upload()})
        report = self.made(group=self.group.pk)
        self.assertEqual(self.as_(self.author).delete(url).status_code, 204)
        self.assertEqual(len(reports.photo_files(report)), 1)
        shown = self.run_command("show_report", report.pk)
        self.assertIn("Book club", shown)
        self.assertRegex(shown, r"Group admin: +Ada")

    def test_deleting_a_reported_event_photo(self):
        photo = self.album_photo()
        self.made(event_photo=photo.pk)
        self.as_(self.author).delete(f"/api/event-photos/{photo.pk}/")
        self.assertFalse(EventPhoto.objects.exists())
        self.assertEqual(KeptContent.objects.get().number, photo.pk)

    def test_hiding_a_reported_event_photo_makes_one_copy(self):
        photo = self.album_photo()
        self.made(event_photo=photo.pk)
        self.hide("event-photo", photo.pk)
        self.assertEqual(KeptContent.objects.count(), 1)


class EmailTests(ReportingBase):
    def setUp(self):
        super().setUp()
        User.objects.create_superuser("sam@example.com", "a-Long-pass-9182")

    def test_says_which_and_why_but_nothing_private(self):
        report = self.made(
            person=self.author.pk, category="danger", reason="Said a secret"
        )
        reports.email_new()
        email = mail.outbox[0]
        self.assertEqual(email.to, ["sam@example.com"])
        self.assertIn(f"Report {report.pk}: person, a threat or danger", email.body)
        for private in ("secret", "Ada", "Fred", "author@", "friend@"):
            self.assertNotIn(private, email.subject + email.body)

    def test_each_report_is_emailed_once(self):
        self.made(person=self.author.pk)
        reports.email_new()
        reports.email_new()
        self.assertEqual(len(mail.outbox), 1)

    def test_later_ones_wait_and_go_together(self):
        self.made(person=self.author.pk, category="danger")
        reports.email_new()
        event = self.made(event=self.event.pk, category="child")
        group = self.made(group=self.group.pk, category="danger")
        reports.email_new()
        self.assertEqual(len(mail.outbox), 1)
        Report.objects.filter(urgent_emailed_at__isnull=False).update(
            urgent_emailed_at=timezone.now() - timedelta(hours=1, minutes=1)
        )
        reports.email_new()
        self.assertEqual(len(mail.outbox), 2)
        for report in (event, group):
            self.assertIn(f"Report {report.pk}:", mail.outbox[1].body)

    def test_an_ordinary_one_does_not_hold_up_an_urgent_one(self):
        self.made(person=self.author.pk, category="fake")
        reports.email_new()
        self.made(event=self.event.pk, category="child")
        reports.email_new()
        self.assertEqual(len(mail.outbox), 2)

    def test_a_failed_email_is_tried_again(self):
        self.made(person=self.author.pk)
        with patch("api.reports.send_mail", side_effect=OSError("down")):
            with self.assertRaises(OSError):
                reports.email_new()
        reports.email_new()
        self.assertEqual(len(mail.outbox), 1)

    @override_settings(SUPPORT_EMAIL="help@example.com")
    def test_with_no_admin_account_it_goes_to_support(self):
        User.objects.filter(is_superuser=True).delete()
        self.made(person=self.author.pk)
        reports.email_new()
        self.assertEqual(mail.outbox[0].to, ["help@example.com"])


class ClosingTests(ReportingBase):
    def close(self, *numbers, **options):
        return self.run_command(
            "resolve_report", *numbers,
            **{"note": "A private note", "by": "Sam", **options},
        )

    def test_the_reporter_is_told_in_the_app_but_not_by_push(self):
        report = self.made(person=self.author.pk)
        self.close(report.pk, acted=True)
        report.refresh_from_db()
        self.assertEqual((report.status, report.closed_by), ("resolved", "Sam"))
        listed = self.as_(self.friend).get("/api/notifications/").data["results"]
        self.assertEqual(
            listed[0]["text"],
            "We looked into your report about a person and took action.",
        )
        self.assertIsNone(listed[0]["actor"])
        self.assertNotIn("Ada", str(listed))
        self.assertFalse(PushOutbox.objects.exists())
        self.assertFalse(Notification.objects.filter(recipient=self.author).exists())

    def test_no_action_says_what_to_do_if_we_got_it_wrong(self):
        report = self.made(event=self.event.pk)
        self.close(report.pk, no_action=True)
        text = self.as_(self.friend).get("/api/notifications/").data["results"][0][
            "text"
        ]
        self.assertIn("about an event and didn't take action", text)
        self.assertNotIn("private note", text)

    def test_all_or_none(self):
        report = self.made(person=self.author.pk)
        with self.assertRaises(CommandError):
            self.close(report.pk, 987654, acted=True)
        report.refresh_from_db()
        self.assertTrue(report.is_open)
        self.close(report.pk, acted=True)
        with self.assertRaises(CommandError):
            self.close(report.pk, acted=True)
        self.assertEqual(Notification.objects.filter(report=report).count(), 1)

    def test_a_reporter_who_has_gone(self):
        report = self.made(person=self.author.pk)
        delete_account(User.objects.get(pk=self.friend.pk))
        self.close(report.pk, no_action=True)
        self.assertFalse(Notification.objects.filter(report=report).exists())


class ReadingTests(ReportingBase):
    def test_urgent_ones_are_listed_first_and_closed_ones_left_out(self):
        fake = self.made(person=self.author.pk, category="fake")
        child = self.made(event=self.event.pk, category="child")
        closed = self.made(group=self.group.pk)
        reports.close([closed.pk], acted=False, note="Fine", done_by="Sam")
        listed = self.run_command("list_reports")
        self.assertLess(
            listed.index(f"event #{child.number}"),
            listed.index(f"person #{fake.number}"),
        )
        self.assertNotIn("group #", listed)
        self.assertIn("group #", self.run_command("list_reports", all=True))
        self.assertNotIn("Picnic", listed)

    def test_showing_one(self):
        post = Post.objects.create(author=self.author, text="Nasty")
        first = self.made(post=post.pk, category="abuse", reason="It's about me")
        other = self.made(person=self.author.pk)
        suspend(self.author, reason="An earlier thing", done_by="Sam")
        reinstate(self.author, reason="Appeal", done_by="Sam")
        shown = self.run_command("show_report", first.pk)
        for expected in (
            "Nasty", "It's about me", "Fred", "Ada", str(other.pk),
            "An earlier thing", f"hide_content post {post.pk}",
            f"suspend_user {self.author.pk}",
        ):
            self.assertIn(expected, shown)

    def test_their_words_cannot_pass_for_ours_or_act_on_the_terminal(self):
        report = self.made(
            person=self.author.pk, reason="Hi\x1b[2J\rthere\nReport:  9 (closed)"
        )
        shown = self.run_command("show_report", report.pk)
        self.assertNotIn("\x1b", shown)
        self.assertNotIn("\r", shown)
        self.assertIn("\n  | Report:  9 (closed)\n", shown)

    def test_showing_a_group_names_its_admins(self):
        report = self.made(group=self.group.pk)
        self.assertRegex(
            self.run_command("show_report", report.pk), r"Group admin: +Ada"
        )

    def test_a_message_shows_only_that_message(self):
        opened = self.as_(self.author).post(
            "/api/conversations/", {"user_id": self.friend.pk}, format="json"
        )
        url = f"/api/conversations/{opened.data['id']}/messages/"
        for text in ("Reported words", "Other words"):
            self.as_(self.author).post(url, {"text": text})
        message = Message.objects.get(text="Reported words")
        shown = self.run_command(
            "show_report", self.made(message=message.pk).pk
        )
        self.assertIn("Reported words", shown)
        self.assertNotIn("Other words", shown)

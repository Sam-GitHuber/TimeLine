"""Hiding content, keeping copies, and reports outliving what they're about.

See docs/reference/moderation.md.
"""

import shutil
import tempfile
from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from accounts.models import ModerationAction
from accounts.suspension import suspend

from . import hiding
from .locking import lock_row
from .models import (
    Comment,
    Conversation,
    Event,
    EventPhoto,
    Group,
    GroupMembership,
    KeptContent,
    KeptFile,
    Message,
    Notification,
    Post,
    Report,
)
from .tests import (
    MEDIA_AUTH_URL,
    make_connection,
    make_image_upload,
    make_user,
)

User = get_user_model()
WHY = {"reason": "Breaks the rules", "done_by": "Sam"}
FEED = "/api/feed/"
MEDIA_ROOT = tempfile.mkdtemp(prefix="timeline-test-hiding-")


@override_settings(MEDIA_ROOT=MEDIA_ROOT)
class HidingBase(APITestCase):
    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(MEDIA_ROOT, ignore_errors=True)
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.author = make_user("author@example.com", first_name="Ada")
        self.friend = make_user("friend@example.com", first_name="Fred")
        make_connection(self.author, self.friend)

    def as_(self, user):
        # Fetched again, as a real request would.
        self.client.force_authenticate(User.objects.get(pk=user.pk))
        return self.client

    def post_with_photo(self, text="Hello"):
        with self.captureOnCommitCallbacks(execute=True):
            made = self.as_(self.author).post(
                "/api/posts/", {"text": text, "images": [make_image_upload()]}
            )
        self.assertEqual(made.status_code, 201, made.data)
        return Post.objects.get(pk=made.data["id"])

    def hide(self, kind, number, **more):
        with self.captureOnCommitCallbacks(execute=True):
            return hiding.hide(hiding.Kind(kind), number, **{**WHY, **more})

    def restore(self, kind, number):
        with self.captureOnCommitCallbacks(execute=True):
            hiding.restore(hiding.Kind(kind), number, **WHY)

    def report(self, **target):
        resp = self.as_(self.friend).post("/api/reports/", target)
        self.assertEqual(resp.status_code, 201, resp.data)
        return Report.objects.get(pk=resp.data["id"])


class PostTests(HidingBase):
    def test_hidden_from_others_and_explained_to_its_author(self):
        post = self.post_with_photo()
        photo = post.images.get().image.name
        self.hide("post", post.pk)

        client = self.as_(self.friend)
        self.assertEqual(client.get(FEED).data["results"], [])
        self.assertEqual(client.get(f"/api/posts/{post.pk}/").status_code, 404)
        self.assertEqual(client.get(f"/api/posts/{post.pk}/comments/").status_code, 404)
        self.assertEqual(
            client.get(f"/api/users/{self.author.pk}/posts/").data["results"], []
        )

        [mine] = self.as_(self.author).get(FEED).data["results"]
        self.assertIn("We removed this post", mine["text"])
        self.assertIn("@", mine["text"])
        self.assertNotIn("Breaks the rules", mine["text"])
        self.assertEqual(mine["images"], [])
        self.assertFalse(default_storage.exists(photo))

    def test_author_cannot_edit_it_but_can_delete_it(self):
        post = self.post_with_photo()
        self.hide("post", post.pk)
        url = f"/api/posts/{post.pk}/"
        self.assertEqual(self.as_(self.author).patch(url, {"text": "x"}).status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(KeptContent.objects.get().text, "Hello")
        with self.assertRaisesMessage(hiding.CannotHide, "deleted it since"):
            self.restore("post", post.pk)

    def test_restoring_brings_back_the_text_and_photo(self):
        post = self.post_with_photo()
        before = post.images.get()
        self.hide("post", post.pk)
        self.restore("post", post.pk)

        [seen] = self.as_(self.friend).get(FEED).data["results"]
        self.assertEqual(seen["text"], "Hello")
        self.assertEqual(len(seen["images"]), 1)
        after = post.images.get()
        self.assertEqual((after.width, after.size), (before.width, before.size))
        self.assertTrue(default_storage.exists(after.image.name))
        self.assertTrue(default_storage.exists(after.thumbnail.name))
        self.assertFalse(KeptContent.objects.exists())
        self.assertEqual(
            list(ModerationAction.objects.values_list("kind", "about")),
            [("restored", f"post {post.pk}"), ("hidden", f"post {post.pk}")],
        )

    def test_its_notifications_go(self):
        post = self.post_with_photo()
        self.as_(self.friend).post(f"/api/posts/{post.pk}/comments/", {"text": "Hi"})
        self.assertTrue(Notification.objects.exists())
        self.hide("post", post.pk)
        self.assertFalse(Notification.objects.exists())

    def test_cannot_hide_it_twice(self):
        post = self.post_with_photo()
        self.hide("post", post.pk)
        with self.assertRaises(hiding.CannotHide):
            self.hide("post", post.pk)
        with self.assertRaisesMessage(hiding.CannotHide, "There's no post"):
            self.hide("post", 999999)


class CommentTests(HidingBase):
    def setUp(self):
        super().setUp()
        self.post = Post.objects.create(author=self.friend, text="Post")
        self.comment = Comment.objects.create(
            post=self.post, author=self.author, text="Rude"
        )
        self.url = f"/api/posts/{self.post.pk}/comments/"

    def count(self, user):
        return self.as_(user).get(f"/api/posts/{self.post.pk}/").data["comment_count"]

    def test_gone_for_others_and_a_notice_for_its_author(self):
        self.hide("comment", self.comment.pk)
        self.assertEqual(self.as_(self.friend).get(self.url).data, [])
        self.assertEqual(self.count(self.friend), 0)
        [mine] = self.as_(self.author).get(self.url).data
        self.assertIn("We removed this comment", mine["text"])
        self.assertIsNone(mine["deleted_at"])
        self.assertEqual(self.count(self.author), 1)

    def test_replies_stay(self):
        Comment.objects.create(
            post=self.post, author=self.friend, parent=self.comment, text="Reply"
        )
        self.hide("comment", self.comment.pk)
        [seen] = self.as_(self.friend).get(self.url).data
        self.assertEqual(seen["text"], "")
        self.assertIsNotNone(seen["deleted_at"])
        self.assertEqual(seen["replies"][0]["text"], "Reply")

    def test_author_can_dismiss_the_notice(self):
        self.hide("comment", self.comment.pk)
        url = f"/api/comments/{self.comment.pk}/"
        self.assertEqual(self.as_(self.author).patch(url, {"text": "x"}).status_code, 400)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(self.url).data, [])
        self.assertTrue(KeptContent.objects.exists())

    def test_restore(self):
        self.hide("comment", self.comment.pk)
        self.restore("comment", self.comment.pk)
        [seen] = self.as_(self.friend).get(self.url).data
        self.assertEqual((seen["text"], seen["deleted_at"]), ("Rude", None))


class MessageTests(HidingBase):
    def setUp(self):
        super().setUp()
        opened = self.as_(self.author).post(
            "/api/conversations/", {"user_id": self.friend.pk}, format="json"
        )
        self.convo = Conversation.objects.get(pk=opened.data["id"])
        self.url = f"/api/conversations/{self.convo.pk}/messages/"
        sent = self.client.post(
            self.url,
            {
                "text": "Nasty",
                "attachments": [make_image_upload()],
                "attachment_thumbnails": [make_image_upload()],
                "attachment_widths": [10],
                "attachment_heights": [10],
            },
        )
        self.assertEqual(sent.status_code, 201, sent.data)
        self.message = Message.objects.get(pk=sent.data["id"])

    def test_hide_and_restore(self):
        photo = self.message.attachments.get().file.name
        self.hide("message", self.message.pk)

        [seen] = self.as_(self.friend).get(self.url).data["results"]
        self.assertEqual((seen["text"], seen["is_deleted"]), ("", True))
        self.assertEqual(seen["attachments"], [])
        [mine] = self.as_(self.author).get(self.url).data["results"]
        self.assertIn("We removed this message", mine["text"])
        self.assertFalse(mine["is_deleted"])
        [row] = self.client.get("/api/conversations/").data["results"]
        self.assertIn("We removed", row["last_message"]["text"])
        self.assertFalse(default_storage.exists(photo))

        self.restore("message", self.message.pk)
        [seen] = self.as_(self.friend).get(self.url).data["results"]
        self.assertEqual((seen["text"], seen["is_deleted"]), ("Nasty", False))
        self.assertEqual(len(seen["attachments"]), 1)


class ProfileAndAlbumTests(HidingBase):
    def me(self):
        return self.as_(self.author).get("/api/auth/user/").data

    def test_bio(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude")
        self.hide("bio", self.author.pk)
        me = self.me()
        self.assertEqual(me["bio"], "")
        self.assertIn("We removed this bio", me["removed"][0]["text"])
        self.restore("bio", self.author.pk)
        me = self.me()
        self.assertEqual((me["bio"], me["removed"]), ("Rude", []))

    def test_restoring_never_replaces_a_new_bio(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude")
        self.hide("bio", self.author.pk)
        User.objects.filter(pk=self.author.pk).update(bio="Nice")
        with self.assertRaisesMessage(hiding.CannotHide, "a new one"):
            self.restore("bio", self.author.pk)

    def test_profile_photo(self):
        with self.captureOnCommitCallbacks(execute=True):
            self.as_(self.author).patch(
                "/api/auth/user/", {"avatar": make_image_upload()}
            )
        self.author.refresh_from_db()
        old, size = self.author.avatar.name, self.author.avatar_size
        self.hide("profile-photo", self.author.pk)
        self.assertIsNone(self.me()["avatar_url"])
        self.assertFalse(default_storage.exists(old))
        self.restore("profile-photo", self.author.pk)
        self.author.refresh_from_db()
        self.assertTrue(default_storage.exists(self.author.avatar.name))
        self.assertTrue(default_storage.exists(self.author.avatar_thumb.name))
        self.assertEqual(self.author.avatar_size, size)

    def test_event_photo(self):
        group = Group.objects.create(name="G", creator=self.author)
        for user in (self.author, self.friend):
            GroupMembership.objects.create(group=group, user=user, status="active")
        event = Event.objects.create(group=group, organiser=self.friend, title="Party")
        url = f"/api/events/{event.pk}/photos/"
        added = self.as_(self.author).post(url, {"photos": [make_image_upload()]})
        self.assertEqual(added.status_code, 201, added.data)
        photo = EventPhoto.objects.get()
        self.hide("event-photo", photo.pk)
        self.assertEqual(self.as_(self.friend).get(url).data["results"], [])
        self.assertIn("event photo", self.me()["removed"][0]["text"])
        self.restore("event-photo", photo.pk)
        self.assertEqual(len(self.as_(self.friend).get(url).data["results"]), 1)
        back = EventPhoto.objects.get()
        self.assertEqual((back.pk, back.created_at), (photo.pk, photo.created_at))


class KeptFileTests(HidingBase):
    def test_nobody_can_load_a_kept_photo(self):
        client = self.as_(self.author)
        for path in ("/media/kept/a.jpg", "/media/%6Bept/a.jpg", "/media/x/../kept/a.jpg"):
            resp = client.get(MEDIA_AUTH_URL, HTTP_X_FORWARDED_URI=path)
            self.assertEqual(resp.status_code, 403, path)
        ok = client.get(MEDIA_AUTH_URL, HTTP_X_FORWARDED_URI="/media/posts/a.jpg")
        self.assertEqual(ok.status_code, 204)

    def test_old_copies_go_unless_they_are_needed(self):
        posts = [self.post_with_photo(name) for name in ("old", "kept", "reported")]
        self.report(post=posts[2].pk)
        self.hide("post", posts[0].pk)
        self.hide("post", posts[1].pk, keep=True)
        self.hide("post", posts[2].pk)
        self.assertEqual(hiding.delete_old(), 0)
        KeptContent.objects.update(created_at=timezone.now() - timedelta(days=38))
        gone = KeptFile.objects.get(content__number=posts[0].pk).image.name
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(hiding.delete_old(), 1)
        self.assertFalse(default_storage.exists(gone))
        Report.objects.update(status="resolved")
        self.assertEqual(hiding.delete_old(), 1)
        self.assertEqual(KeptContent.objects.get().text, "kept")


class ReportTests(HidingBase):
    def test_deleting_a_reported_post_leaves_a_copy(self):
        post = self.post_with_photo()
        number = post.pk
        report = self.report(post=number)
        self.assertEqual(report.reported_text, "Hello")
        with self.captureOnCommitCallbacks(execute=True):
            self.as_(self.author).delete(f"/api/posts/{number}/")
        report.refresh_from_db()
        self.assertIsNone(report.post)
        self.assertEqual((report.kind, report.number), ("post", number))
        self.assertEqual(report.reported_user_number, self.author.pk)
        self.assertTrue(default_storage.exists(KeptFile.objects.get().image.name))

    def test_nothing_is_kept_without_an_open_report(self):
        post = self.post_with_photo()
        self.report(post=post.pk)
        Report.objects.update(status="dismissed")
        self.as_(self.author).delete(f"/api/posts/{post.pk}/")
        self.assertFalse(KeptContent.objects.exists())

    def test_a_reported_comment_with_replies(self):
        post = Post.objects.create(author=self.friend, text="Post")
        comment = Comment.objects.create(post=post, author=self.author, text="Rude")
        Comment.objects.create(
            post=post, author=self.friend, parent=comment, text="Reply"
        )
        self.report(comment=comment.pk)
        self.as_(self.author).delete(f"/api/comments/{comment.pk}/")
        self.assertEqual(KeptContent.objects.get().text, "Rude")

    def test_deleting_the_account(self):
        reported, hidden, kept = (
            self.post_with_photo(name) for name in ("reported", "hidden", "kept")
        )
        self.report(post=reported.pk)
        self.hide("post", hidden.pk)
        self.hide("post", kept.pk, keep=True)
        number = self.author.pk
        resp = self.as_(self.author).post(
            "/api/account/delete/", {"password": "correct-horse-42-battery"}
        )
        self.assertLess(resp.status_code, 300, resp.data)
        self.assertEqual(
            set(KeptContent.objects.values_list("text", "user", "user_number")),
            {("reported", None, number), ("kept", None, number)},
        )
        self.assertEqual(Report.objects.get().reported_user_number, number)

    def test_the_reporter_deleting_their_account_leaves_the_report(self):
        post = self.post_with_photo()
        self.report(post=post.pk)
        self.friend.delete()
        self.assertIsNone(Report.objects.get().reporter)


class CommandTests(HidingBase):
    def run_it(self, *args):
        out = StringIO()
        call_command(*args, "--reason", "Because", "--by", "Sam", stdout=out)
        return out.getvalue()

    def test_each_one(self):
        number = str(self.post_with_photo().pk)
        self.assertIn("Hidden", self.run_it("hide_content", "post", number))
        self.assertIn("Back", self.run_it("restore_content", "post", number))
        self.assertIn("Keeping", self.run_it("keep_content", "post", number))
        self.as_(self.author).delete(f"/api/posts/{number}/")
        self.assertTrue(KeptContent.objects.get().keep)
        self.run_it("keep_content", "post", number, "--stop")
        self.assertFalse(KeptContent.objects.get().keep)
        with self.assertRaises(CommandError):
            self.run_it("restore_content", "post", number)
        call_command("delete_old_hidden_content", stdout=StringIO())


class SuspendedAdminTests(HidingBase):
    def test_their_group_gets_another_admin(self):
        group = Group.objects.create(name="G", creator=self.author)
        GroupMembership.objects.create(
            group=group, user=self.author, status="active", role="admin"
        )
        away = make_user("away@example.com", is_active=False)
        for user in (away, self.friend):
            GroupMembership.objects.create(group=group, user=user, status="active")
        suspend(self.author, **WHY)
        roles = dict(group.memberships.values_list("user_id", "role"))
        self.assertEqual(roles[self.friend.pk], "admin")
        self.assertEqual(roles[away.pk], "member")




class AtTheSameMomentTests(HidingBase):
    """We act on something while its owner's edit is already under way.

    A refused edit rolls back, and as a test has one connection that takes our
    action with it. So these check that the edit was refused and not saved.
    """

    def during(self, where, act):
        """Run ``act`` just before ``where`` locks the row."""

        def act_then_lock(row):
            act()
            lock_row(row)

        return patch(f"{where}.lock_row", side_effect=act_then_lock)

    def test_post(self):
        post = self.post_with_photo()
        client = self.as_(self.author)
        with self.during("api.views", lambda: self.hide("post", post.pk)):
            resp = client.patch(f"/api/posts/{post.pk}/", {"text": "New"})
        self.assertEqual(resp.status_code, 400)
        post.refresh_from_db()
        self.assertEqual(post.text, "Hello")

    def test_comment(self):
        post = Post.objects.create(author=self.friend, text="Post")
        comment = Comment.objects.create(post=post, author=self.author, text="Rude")
        client = self.as_(self.author)
        with self.during("api.views", lambda: self.hide("comment", comment.pk)):
            resp = client.patch(f"/api/comments/{comment.pk}/", {"text": "New"})
        self.assertEqual(resp.status_code, 400)
        comment.refresh_from_db()
        self.assertEqual(comment.text, "Rude")

    def test_message(self):
        client = self.as_(self.author)
        opened = client.post(
            "/api/conversations/", {"user_id": self.friend.pk}, format="json"
        )
        url = f"/api/conversations/{opened.data['id']}/messages/"
        number = client.post(url, {"text": "Nasty"}).data["id"]
        with self.during("api.views", lambda: self.hide("message", number)):
            resp = client.patch(f"{url}{number}/", {"text": "New"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(Message.objects.get(pk=number).text, "Nasty")

    def test_profile(self):
        User.objects.filter(pk=self.author.pk).update(bio="Rude")
        client = self.as_(self.author)
        with self.during("accounts.serializers", lambda: self.hide("bio", self.author.pk)):
            resp = client.patch("/api/auth/user/", {"first_name": "Ann"})
        self.assertEqual(resp.status_code, 200)
        self.author.refresh_from_db()
        self.assertEqual((self.author.first_name, self.author.bio), ("Ann", ""))

    def test_suspension(self):
        password = "correct-horse-42-battery"
        changes = (
            ("accounts.serializers", "patch", "/api/auth/user/", {"bio": "New"}),
            (
                "accounts.views",
                "post",
                "/api/auth/password/change/",
                {
                    "old_password": password,
                    "new_password1": "another-Horse-77-battery",
                    "new_password2": "another-Horse-77-battery",
                },
            ),
        )
        for number, (where, method, url, body) in enumerate(changes):
            with self.subTest(url=url):
                user = make_user(f"suspended{number}@example.com")
                send = getattr(self.as_(user), method)
                with self.during(where, lambda user=user: suspend(user, **WHY)):
                    self.assertEqual(send(url, body).status_code, 403)
                user.refresh_from_db()
                self.assertEqual(user.bio, "")
                self.assertTrue(user.check_password(password))

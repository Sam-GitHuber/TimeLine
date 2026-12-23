"""Usage limits. See docs/reference/accounts.md § Usage limits."""

import shutil
from collections import namedtuple
from datetime import timedelta
from importlib import import_module
from unittest import mock

from django.apps import apps
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from .limits import storage_used
from .models import (
    Connection,
    Event,
    EventPhoto,
    Group,
    MessageAttachment,
    Post,
    PostImage,
    RejectedRequest,
    UsageCounter,
)
from .tests import (
    make_connection,
    make_found,
    make_group,
    make_image_upload,
    make_user,
)

DiskUsage = namedtuple("DiskUsage", "total used free")


def with_limit(kind, new, established=None):
    """Settings with one limit changed."""
    limit = {
        **settings.USAGE_LIMITS[kind],
        "new": new,
        "established": established or new,
    }
    return override_settings(USAGE_LIMITS={**settings.USAGE_LIMITS, kind: limit})


class LimitsBase(APITestCase):
    def setUp(self):
        self.me = make_user("me@example.com", first_name="Me", last_name="Myself")
        self.ada = make_user("ada@example.com", first_name="Ada", last_name="L")
        self.client.force_authenticate(self.me)

    def post_something(self, photos=0):
        return self.client.post(
            "/api/posts/",
            {
                "text": "Hello",
                "images": [make_image_upload(f"{i}.jpg") for i in range(photos)],
            },
            format="multipart",
        )

    def chat_with_ada(self):
        make_connection(self.me, self.ada)
        convo = self.client.post("/api/conversations/", {"user_id": self.ada.pk})
        return f"/api/conversations/{convo.json()['id']}/messages/"

    def send_photo(self, url):
        return self.client.post(
            url,
            {
                "text": "",
                "attachments": [make_image_upload("a.jpg")],
                "attachment_thumbnails": [make_image_upload("t.jpg")],
                "attachment_widths": [10],
                "attachment_heights": [10],
            },
            format="multipart",
        )

    def make_event(self):
        group = make_group(self.me)
        return Event.objects.create(group=group, organiser=self.me, title="Picnic")

    def assertLimited(self, resp, words="reached the limit"):
        self.assertEqual(resp.status_code, 429, resp.content)
        self.assertIn(words, resp.json()["detail"])
        self.assertGreater(int(resp["Retry-After"]), 0)


class CountedLimitTests(LimitsBase):
    def test_posts(self):
        with with_limit("posts", 2):
            self.assertEqual(self.post_something().status_code, 201)
            self.assertEqual(self.post_something().status_code, 201)
            self.assertLimited(self.post_something(), "limit for posts. Try again in")
        self.assertEqual(Post.objects.count(), 2)

    def test_one_persons_limit_leaves_others_alone(self):
        with with_limit("posts", 1):
            self.post_something()
            self.assertLimited(self.post_something())
            self.client.force_authenticate(self.ada)
            self.assertEqual(self.post_something().status_code, 201)

    def test_deleting_does_not_give_any_back(self):
        with with_limit("posts", 1):
            self.post_something()
            Post.objects.all().delete()
            self.assertLimited(self.post_something())

    def test_it_resets(self):
        with with_limit("posts", 1):
            self.post_something()
            UsageCounter.objects.update(resets_at=timezone.now())
            self.assertEqual(self.post_something().status_code, 201)
            self.assertLimited(self.post_something())

    def test_an_invalid_post_is_not_counted(self):
        with with_limit("posts", 1):
            self.assertEqual(self.client.post("/api/posts/", {}).status_code, 400)
            self.assertEqual(self.post_something().status_code, 201)

    def test_an_account_gets_more_after_its_first_week(self):
        with with_limit("posts", 1, established=2):
            self.post_something()
            self.assertLimited(self.post_something())
            self.me.date_joined = timezone.now() - timedelta(days=8)
            self.me.save()
            self.assertEqual(self.post_something().status_code, 201)
            self.assertLimited(self.post_something())

    def test_comments(self):
        post = Post.objects.create(author=self.me, text="Hi")
        url = f"/api/posts/{post.pk}/comments/"
        with with_limit("comments", 1):
            self.assertEqual(self.client.post(url, {"text": "a"}).status_code, 201)
            self.assertLimited(self.client.post(url, {"text": "b"}))
            # Reading the thread isn't limited.
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_messages(self):
        url = self.chat_with_ada()
        with with_limit("messages", 1):
            self.assertEqual(self.client.post(url, {"text": "a"}).status_code, 201)
            self.assertLimited(self.client.post(url, {"text": "b"}), "in a minute")
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_groups(self):
        with with_limit("groups", 1):
            self.assertEqual(
                self.client.post("/api/groups/", {"name": "A"}).status_code, 201
            )
            self.assertLimited(self.client.post("/api/groups/", {"name": "B"}))
        self.assertEqual(Group.objects.count(), 1)

    def test_photos_are_counted_together_wherever_they_go(self):
        messages = self.chat_with_ada()
        event = self.make_event()
        with with_limit("photos", 6):
            self.assertEqual(self.post_something(photos=2).status_code, 201)
            self.assertEqual(self.send_photo(messages).status_code, 201)
            resp = self.client.post(
                f"/api/events/{event.pk}/photos/",
                {"photos": [make_image_upload("e.jpg")]},
                format="multipart",
            )
            self.assertEqual(resp.status_code, 201)
            resp = self.client.patch(
                "/api/auth/user/", {"avatar": make_image_upload("m.jpg")},
                format="multipart",
            )
            self.assertEqual(resp.status_code, 200)
            # One left, so two are refused but one is fine.
            self.assertLimited(self.post_something(photos=2), "only add 1 more photo for")
            resp = self.client.patch(
                f"/api/groups/{event.group_id}/",
                {"avatar": make_image_upload("g.jpg")},
                format="multipart",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertLimited(self.send_photo(messages), "limit for photos")
            # Words alone still go.
            self.assertEqual(self.post_something().status_code, 201)


class RequestLimitTests(LimitsBase):
    def ask(self, person, as_user=None):
        self.client.force_authenticate(as_user or self.me)
        make_found(as_user or self.me, person)
        return self.client.post(f"/api/users/{person.pk}/connect/")

    def reject(self, requester, requestee):
        self.client.force_authenticate(requestee)
        request = Connection.objects.get(requester=requester, requestee=requestee)
        return self.client.post(f"/api/connection-requests/{request.pk}/reject/")

    def test_requests_a_day(self):
        bob = make_user("bob@example.com")
        with with_limit("requests", 1):
            self.assertEqual(self.ask(self.ada).status_code, 201)
            self.assertLimited(self.ask(bob))
            # Asking again for one already sent is still fine.
            self.assertEqual(self.ask(self.ada).status_code, 200)

    def test_accepting_is_never_limited(self):
        bob = make_user("bob@example.com")
        make_connection(bob, self.me, status=Connection.Status.PENDING)
        with with_limit("requests", 1):
            self.ask(self.ada)
            resp = self.ask(bob)
        self.assertEqual(resp.json()["connection_status"], "connected")

    @override_settings(WAITING_REQUESTS_LIMIT={"new": 1, "established": 1})
    def test_requests_waiting_at_once(self):
        bob = make_user("bob@example.com")
        self.ask(self.ada)
        resp = self.ask(bob)
        self.assertEqual(resp.status_code, 400)
        self.assertIn("waiting for an answer", resp.json()["detail"])
        self.client.delete(f"/api/users/{self.ada.pk}/connect/")
        self.assertEqual(self.ask(bob).status_code, 201)

    def test_someone_turned_down_cannot_ask_again(self):
        self.ask(self.ada)
        self.reject(self.me, self.ada)
        self.assertEqual(self.ask(self.ada).status_code, 403)
        self.assertFalse(Connection.objects.exists())

    def test_removing_a_request_from_the_profile_counts_as_turning_it_down(self):
        self.ask(self.ada)
        self.client.force_authenticate(self.ada)
        self.client.delete(f"/api/users/{self.me.pk}/connect/")
        self.assertEqual(self.ask(self.ada).status_code, 403)

    def test_withdrawing_your_own_request_does_not(self):
        self.ask(self.ada)
        self.client.delete(f"/api/users/{self.ada.pk}/connect/")
        self.assertEqual(self.ask(self.ada).status_code, 201)

    def test_they_can_ask_again_after_a_while(self):
        self.ask(self.ada)
        self.reject(self.me, self.ada)
        RejectedRequest.objects.update(expires_at=timezone.now())
        self.assertEqual(self.ask(self.ada).status_code, 201)

    def test_whoever_said_no_can_still_ask(self):
        self.ask(self.ada)
        self.reject(self.me, self.ada)
        self.assertEqual(self.ask(self.me, as_user=self.ada).status_code, 201)
        # And that clears it both ways.
        self.assertFalse(RejectedRequest.objects.exists())
        self.assertEqual(
            self.ask(self.ada).json()["connection_status"], "connected"
        )


class PhotoStorageTests(LimitsBase):
    def test_every_kind_of_photo_is_added_up(self):
        messages = self.chat_with_ada()
        event = self.make_event()
        self.post_something(photos=2)
        self.send_photo(messages)
        self.client.post(
            f"/api/events/{event.pk}/photos/",
            {"photos": [make_image_upload("e.jpg")]},
            format="multipart",
        )
        self.client.patch(
            f"/api/groups/{event.group_id}/",
            {"avatar": make_image_upload("g.jpg")},
            format="multipart",
        )
        self.client.patch(
            "/api/auth/user/", {"avatar": make_image_upload("m.jpg")},
            format="multipart",
        )
        self.me.refresh_from_db()
        event.group.refresh_from_db()
        files = [self.me.avatar, self.me.avatar_thumb]
        files += [event.group.avatar, event.group.avatar_thumb]
        for photo in [*PostImage.objects.all(), *EventPhoto.objects.all()]:
            files += [photo.image, photo.thumbnail]
        for photo in MessageAttachment.objects.all():
            files += [photo.file, photo.thumbnail]
        self.assertEqual(len(files), 12)
        total = sum(f.size for f in files)
        self.assertEqual(storage_used(self.me), total)
        self.assertEqual(storage_used(self.ada), 0)

        # The migration works the same figures out from the files.
        for model, field in [
            (PostImage, "size"),
            (EventPhoto, "size"),
            (MessageAttachment, "size"),
            (Group, "avatar_size"),
            (type(self.me), "avatar_size"),
        ]:
            model.objects.update(**{field: 0})
        migration = import_module("api.migrations.0041_record_photo_sizes")
        migration.record_sizes(apps, None)
        self.me.refresh_from_db()
        self.assertEqual(storage_used(self.me), total)

        # Deleting gives the space back.
        self.client.patch("/api/auth/user/", {"remove_avatar": True})
        PostImage.objects.all().delete()
        self.me.refresh_from_db()
        self.assertEqual(self.me.avatar_size, 0)
        self.assertLess(storage_used(self.me), total)

    @override_settings(PHOTO_STORAGE_LIMIT={"new": 10, "established": 10})
    def test_photos_are_refused_when_your_space_is_full(self):
        messages = self.chat_with_ada()
        event = self.make_event()
        for resp in (
            self.post_something(photos=1),
            self.send_photo(messages),
            self.client.post(
                f"/api/events/{event.pk}/photos/",
                {"photos": [make_image_upload("e.jpg")]},
                format="multipart",
            ),
            self.client.patch(
                "/api/auth/user/", {"avatar": make_image_upload("m.jpg")},
                format="multipart",
            ),
        ):
            self.assertEqual(resp.status_code, 400)
            self.assertIn("photo space", resp.json()["detail"])
        self.assertFalse(PostImage.objects.exists())
        self.assertEqual(self.post_something().status_code, 201)


@override_settings(MEDIA_DISK_MAX_PERCENT=85)
class FullDiskTests(LimitsBase):
    def test_photos_are_refused_but_words_are_not(self):
        # 86 of the 100 anyone but root can use, though only 82% of the total.
        with mock.patch.object(
            shutil, "disk_usage", return_value=DiskUsage(105, 86, 14)
        ), self.assertLogs("api.limits", "ERROR"):
            resp = self.post_something(photos=1)
            self.assertEqual(self.post_something().status_code, 201)
        self.assertEqual(resp.status_code, 503)
        self.assertIn("Photos can't be added", resp.json()["detail"])

    def test_photos_are_fine_below_it(self):
        with mock.patch.object(
            shutil, "disk_usage", return_value=DiskUsage(105, 84, 16)
        ):
            self.assertEqual(self.post_something(photos=1).status_code, 201)

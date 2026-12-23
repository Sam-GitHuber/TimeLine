"""Finding people: name search, invite links, and the name-only profile.

See docs/reference/connections.md § Finding people.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APITestCase

from .models import (
    Block,
    Connection,
    Conversation,
    GroupMembership,
    Participant,
    ProfileAccess,
)
from .tests import (
    block_url,
    make_connection,
    make_found,
    make_group,
    make_image_upload,
    make_user,
)

User = get_user_model()

SEARCH_URL = "/api/users/search/"
MY_LINK_URL = "/api/invite-link/"


def invite_url(code):
    return f"/api/invites/{code}/"


class FindingPeopleBase(APITestCase):
    def setUp(self):
        # Both endpoints are throttled per user, and pks can repeat across tests.
        cache.clear()
        self.addCleanup(cache.clear)
        self.me = make_user("me@example.com", first_name="Me", last_name="Myself")
        self.ada = make_user(
            "ada@example.com",
            first_name="Ada",
            last_name="Lovelace",
            bio="Private bio",
            invite_code="ada-code",
        )
        self.client.force_authenticate(self.me)

    def search(self, q):
        resp = self.client.get(SEARCH_URL, {"q": q})
        self.assertEqual(resp.status_code, 200)
        return [person["id"] for person in resp.json()["results"]]


class NameOnlyProfileTests(FindingPeopleBase):
    def setUp(self):
        super().setUp()
        self.ada.avatar_thumb = make_image_upload("ada.jpg")
        self.ada.save()
        self.addCleanup(self.ada.avatar_thumb.delete, save=False)

    def assertNameOnly(self, person):
        self.assertEqual(person["display_name"], "Ada Lovelace")
        self.assertEqual(person["bio"], "")
        self.assertIsNone(person["avatar_thumb"])

    def test_someone_you_found_is_a_name_only_everywhere(self):
        found = self.client.get(SEARCH_URL, {"q": "Ada Lovelace"}).json()["results"]
        invited = self.client.get(invite_url("ada-code")).json()
        profile = self.client.get(f"/api/users/{self.ada.pk}/").json()
        self.assertEqual(len(found), 1)
        for person in (*found, invited, profile):
            self.assertNameOnly(person)

    def test_a_pending_request_does_not_reveal_more(self):
        make_connection(self.me, self.ada, Connection.Status.PENDING)
        self.assertNameOnly(self.client.get(f"/api/users/{self.ada.pk}/").json())

    def test_a_connection_sees_photo_and_bio(self):
        make_connection(self.me, self.ada)
        person = self.client.get(f"/api/users/{self.ada.pk}/").json()
        self.assertEqual(person["bio"], "Private bio")
        self.assertIsNotNone(person["avatar_thumb"])

    def test_you_see_your_own(self):
        self.client.force_authenticate(self.ada)
        person = self.client.get(f"/api/users/{self.ada.pk}/").json()
        self.assertEqual(person["bio"], "Private bio")


class PeopleSearchTests(FindingPeopleBase):
    def test_matches_the_full_name_ignoring_case_and_spacing(self):
        self.assertEqual(self.search("  ada   LOVELACE "), [self.ada.pk])

    def test_never_matches_part_of_a_name(self):
        for q in ("", "Ada", "Lovelace", "Ada Love", "da Lovelace", "Ada %", "A_a Lovelace"):
            with self.subTest(q=q):
                self.assertEqual(self.search(q), [])

    def test_a_nul_byte_is_not_a_500(self):
        self.assertEqual(self.search("Ada\x00 Lovelace"), [self.ada.pk])

    def test_leaves_out_people_who_opted_out(self):
        self.client.force_authenticate(self.ada)
        resp = self.client.patch(
            "/api/auth/user/", {"findable_by_name": False}, format="json"
        )
        self.assertEqual(resp.status_code, 200)
        self.client.force_authenticate(self.me)
        self.assertEqual(self.search("Ada Lovelace"), [])

    def test_leaves_out_yourself_and_inactive_accounts(self):
        self.assertEqual(self.search("Me Myself"), [])
        User.objects.filter(pk=self.ada.pk).update(is_active=False)
        self.assertEqual(self.search("Ada Lovelace"), [])

    def test_leaves_out_a_block_in_either_direction(self):
        for blocker, blocked in ((self.me, self.ada), (self.ada, self.me)):
            with self.subTest(blocker=blocker.email):
                block = Block.objects.create(blocker=blocker, blocked=blocked)
                self.assertEqual(self.search("Ada Lovelace"), [])
                block.delete()

    def test_is_capped(self):
        for n in range(12):
            make_user(f"john{n}@example.com", first_name="John", last_name="Smith")
        self.assertEqual(len(self.search("John Smith")), 10)

    def test_is_rate_limited_and_members_only(self):
        for _ in range(20):
            self.search("No Body")
        self.assertEqual(
            self.client.get(SEARCH_URL, {"q": "No Body"}).status_code, 429
        )
        self.client.force_authenticate(None)
        self.assertEqual(self.client.get(SEARCH_URL).status_code, 401)


class PeopleListTests(FindingPeopleBase):
    def listed(self, query=""):
        people = self.client.get(f"/api/users/{query}").json()["results"]
        return [person["id"] for person in people]

    def test_is_not_a_member_directory(self):
        self.client.get(invite_url("ada-code"))
        for query in ("", "?filter=discover", "?filter=connected"):
            with self.subTest(query=query):
                self.assertEqual(self.listed(query), [])

    def test_lists_open_requests_and_connections(self):
        connection = make_connection(self.ada, self.me, Connection.Status.PENDING)
        self.assertEqual(self.listed(), [self.ada.pk])
        self.assertEqual(self.listed("?filter=discover"), [self.ada.pk])
        self.assertEqual(self.listed("?filter=connected"), [])
        connection.status = Connection.Status.ACCEPTED
        connection.save()
        self.assertEqual(self.listed(), [self.ada.pk])
        self.assertEqual(self.listed("?filter=discover"), [])
        self.assertEqual(self.listed("?filter=connected"), [self.ada.pk])


class ProfileAccessTests(FindingPeopleBase):
    """``viewable_people``: an id alone opens nothing; each route does."""

    def status(self, person=None):
        return self.client.get(f"/api/users/{(person or self.ada).pk}/").status_code

    def connect(self, person=None):
        return self.client.post(f"/api/users/{(person or self.ada).pk}/connect/")

    def test_every_endpoint_treats_a_stranger_like_an_unknown_id(self):
        endpoints = [
            ("get", ""),
            ("get", "posts/"),
            ("get", "disconnect-impact/"),
            ("post", "connect/"),
            ("delete", "connect/"),
            ("post", "follow/"),
            ("delete", "follow/"),
            ("post", "block/"),
            ("delete", "block/"),
        ]
        for method, path in endpoints:
            with self.subTest(method=method, path=path):
                call = getattr(self.client, method)
                stranger = call(f"/api/users/{self.ada.pk}/{path}")
                unknown = call(f"/api/users/999999/{path}")
                self.assertEqual(stranger.status_code, 404)
                self.assertEqual(stranger.status_code, unknown.status_code)
                self.assertEqual(stranger.json(), unknown.json())
        self.assertFalse(Connection.objects.exists())
        self.assertFalse(Block.objects.exists())
        self.assertFalse(ProfileAccess.objects.exists())

    def test_you_can_open_your_own(self):
        self.assertEqual(self.status(self.me), 200)

    def test_an_invite_link_lets_you_open_the_profile_and_ask(self):
        self.client.get(invite_url("ada-code"))
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.connect().status_code, 201)

    def test_a_search_result_lets_you_open_the_profile_and_ask(self):
        self.search("Ada Lovelace")
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.connect().status_code, 201)

    def test_finding_someone_is_yours_alone_and_one_way(self):
        self.client.get(invite_url("ada-code"))
        other = make_user("other@example.com")
        self.client.force_authenticate(other)
        self.assertEqual(self.status(), 404)
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.status(self.me), 404)

    def test_finding_someone_runs_out_and_is_deleted(self):
        self.client.get(invite_url("ada-code"))
        ProfileAccess.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.status(), 404)
        self.assertEqual(self.connect().status_code, 404)
        make_user("bea@example.com", invite_code="bea-code")
        self.client.get(invite_url("bea-code"))
        self.assertFalse(ProfileAccess.objects.filter(person=self.ada).exists())

    def test_finding_someone_again_renews_it(self):
        self.client.get(invite_url("ada-code"))
        ProfileAccess.objects.update(expires_at=timezone.now() + timedelta(minutes=1))
        self.client.get(invite_url("ada-code"))
        access = ProfileAccess.objects.get()
        self.assertGreater(access.expires_at, timezone.now() + timedelta(hours=23))

    def test_opening_your_own_link_records_nothing(self):
        self.client.force_authenticate(self.ada)
        self.client.get(invite_url("ada-code"))
        self.assertFalse(ProfileAccess.objects.exists())

    def test_resetting_your_link_shuts_out_whoever_opened_it(self):
        self.client.get(invite_url("ada-code"))
        self.client.force_authenticate(self.ada)
        self.client.post(MY_LINK_URL)
        self.client.force_authenticate(self.me)
        self.assertEqual(self.status(), 404)

    def test_a_request_opens_both_profiles(self):
        make_connection(self.me, self.ada, Connection.Status.PENDING)
        self.assertEqual(self.status(), 200)
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.status(self.me), 200)

    def test_a_shared_group_counts_only_while_you_are_both_in_it(self):
        group = make_group(self.ada)
        theirs = GroupMembership.objects.get(group=group, user=self.ada)
        mine = GroupMembership.objects.create(
            group=group, user=self.me, status=GroupMembership.Status.INVITED
        )
        self.assertEqual(self.status(), 404)
        mine.status = GroupMembership.Status.ACTIVE
        mine.save()
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.connect().status_code, 201)
        Connection.objects.all().delete()
        theirs.delete()
        self.assertEqual(self.status(), 404)

    def test_a_shared_chat_counts_even_while_you_wait_to_join(self):
        # Joining means connecting with everyone in it, so you must reach them.
        chat = Conversation.objects.create(kind=Conversation.Kind.GROUP)
        theirs = Participant.objects.create(
            conversation=chat, user=self.ada, status=Participant.Status.ACTIVE
        )
        Participant.objects.create(
            conversation=chat, user=self.me, status=Participant.Status.PENDING
        )
        self.assertEqual(self.status(), 200)
        self.assertEqual(self.connect().status_code, 201)
        Connection.objects.all().delete()
        theirs.left_at = timezone.now()
        theirs.save()
        self.assertEqual(self.status(), 404)

    def test_an_old_direct_chat_still_leads_to_the_profile(self):
        Conversation.objects.create(user_a=self.ada, user_b=self.me)
        self.assertEqual(self.status(), 200)

    def test_disconnecting_leaves_you_able_to_undo_it_but_not_them(self):
        make_connection(self.me, self.ada)
        self.client.delete(f"/api/users/{self.ada.pk}/connect/")
        self.assertEqual(self.status(), 200)
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.status(self.me), 404)

    def test_nothing_you_do_alone_renews_access(self):
        self.client.get(invite_url("ada-code"))
        soon = timezone.now() + timedelta(minutes=1)
        ProfileAccess.objects.update(expires_at=soon)
        connect = f"/api/users/{self.ada.pk}/connect/"
        for method, url in (
            ("delete", connect),  # nothing to disconnect
            ("post", connect),
            ("delete", connect),  # withdraw the request
            ("post", block_url(self.ada)),
            ("delete", block_url(self.ada)),
        ):
            resp = getattr(self.client, method)(url)
            self.assertIn(resp.status_code, (200, 201))
            self.assertEqual(ProfileAccess.objects.get().expires_at, soon)

    def test_withdrawing_a_request_after_a_reset_leaves_no_way_back(self):
        self.client.get(invite_url("ada-code"))
        self.connect()
        self.client.force_authenticate(self.ada)
        self.client.post(MY_LINK_URL)
        self.client.force_authenticate(self.me)
        self.client.delete(f"/api/users/{self.ada.pk}/connect/")
        self.assertEqual(self.status(), 404)

    def test_blocking_a_connection_by_mistake_can_be_undone(self):
        make_connection(self.me, self.ada)
        self.client.post(block_url(self.ada))
        self.client.delete(block_url(self.ada))
        self.assertEqual(self.connect().status_code, 201)

    def test_their_block_does_not_stop_you_blocking_them(self):
        GroupMembership.objects.create(
            group=make_group(self.ada),
            user=self.me,
            status=GroupMembership.Status.ACTIVE,
        )
        Block.objects.create(blocker=self.ada, blocked=self.me)
        self.assertEqual(self.client.post(block_url(self.ada)).status_code, 200)
        # And yours stands when they lift theirs.
        self.client.force_authenticate(self.ada)
        self.client.delete(block_url(self.me))
        self.assertTrue(
            Block.objects.filter(blocker=self.me, blocked=self.ada).exists()
        )
        self.assertEqual(self.connect(self.me).status_code, 404)

    def test_you_can_block_someone_you_just_turned_down(self):
        request = make_connection(self.ada, self.me, Connection.Status.PENDING)
        self.client.post(f"/api/connection-requests/{request.pk}/reject/")
        self.assertEqual(self.client.post(block_url(self.ada)).status_code, 200)

    def test_a_block_shuts_them_out_but_you_can_still_unblock(self):
        self.client.get(invite_url("ada-code"))
        GroupMembership.objects.create(
            group=make_group(self.ada),
            user=self.me,
            status=GroupMembership.Status.ACTIVE,
        )
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.post(block_url(self.me)).status_code, 200)
        self.assertEqual(self.status(self.me), 200)
        self.client.force_authenticate(self.me)
        self.assertEqual(self.status(), 404)
        self.assertEqual(self.connect().status_code, 404)

        GroupMembership.objects.all().delete()
        self.client.force_authenticate(self.ada)
        self.assertEqual(self.client.delete(block_url(self.me)).status_code, 200)
        # Having found them before the block doesn't come back with the unblock.
        self.client.force_authenticate(self.me)
        self.assertEqual(self.status(), 404)

    def test_a_deactivated_account_can_be_unblocked_but_not_opened(self):
        Block.objects.create(blocker=self.me, blocked=self.ada)
        User.objects.filter(pk=self.ada.pk).update(is_active=False)
        self.assertEqual(self.status(), 404)
        self.assertEqual(self.client.delete(block_url(self.ada)).status_code, 200)
        self.assertFalse(Block.objects.exists())


class BlockedPeopleTests(FindingPeopleBase):
    def test_lists_only_the_people_you_blocked_by_name(self):
        bea = make_user("bea@example.com", first_name="Bea", last_name="Blocker")
        Block.objects.create(blocker=self.me, blocked=self.ada)
        Block.objects.create(blocker=bea, blocked=self.me)
        Block.objects.create(blocker=bea, blocked=self.ada)
        self.assertEqual(
            self.client.get("/api/blocks/").json(),
            {"results": [{"id": self.ada.pk, "display_name": "Ada Lovelace"}]},
        )

    def test_unblocking_takes_them_off(self):
        make_found(self.me, self.ada)
        self.client.post(block_url(self.ada))
        self.assertEqual(len(self.client.get("/api/blocks/").json()["results"]), 1)
        self.client.delete(block_url(self.ada))
        self.assertEqual(self.client.get("/api/blocks/").json(), {"results": []})

    def test_needs_a_login(self):
        self.client.force_authenticate(None)
        self.assertIn(self.client.get("/api/blocks/").status_code, (401, 403))


class InviteLinkTests(FindingPeopleBase):
    def test_your_code_is_created_once_and_kept(self):
        self.assertIsNone(self.me.invite_code)
        first = self.client.get(MY_LINK_URL).json()["code"]
        self.assertGreaterEqual(len(first), 20)
        self.assertEqual(self.client.get(MY_LINK_URL).json()["code"], first)

    def test_reset_kills_the_old_link(self):
        self.client.force_authenticate(self.ada)
        new = self.client.post(MY_LINK_URL).json()["code"]
        self.client.force_authenticate(self.me)
        self.assertEqual(self.client.get(invite_url("ada-code")).status_code, 404)
        self.assertEqual(
            self.client.get(invite_url(new)).json()["id"], self.ada.pk
        )

    def test_opening_a_link_connects_nobody(self):
        person = self.client.get(invite_url("ada-code")).json()
        self.assertEqual(person["connection_status"], "none")
        self.assertFalse(Connection.objects.exists())

    def test_works_for_someone_hidden_from_search(self):
        User.objects.filter(pk=self.ada.pk).update(findable_by_name=False)
        self.assertEqual(self.client.get(invite_url("ada-code")).status_code, 200)

    def test_your_own_link_opens(self):
        self.client.force_authenticate(self.ada)
        self.assertEqual(
            self.client.get(invite_url("ada-code")).json()["id"], self.ada.pk
        )

    def test_unusable_links_are_all_the_same_404(self):
        self.assertEqual(self.client.get(invite_url("nope")).status_code, 404)
        self.assertEqual(self.client.get(invite_url("a%00b")).status_code, 404)
        Block.objects.create(blocker=self.ada, blocked=self.me)
        self.assertEqual(self.client.get(invite_url("ada-code")).status_code, 404)
        Block.objects.all().delete()
        User.objects.filter(pk=self.ada.pk).update(is_active=False)
        self.assertEqual(self.client.get(invite_url("ada-code")).status_code, 404)

    def test_logged_out_visitors_learn_nothing(self):
        self.client.force_authenticate(None)
        for code in ("ada-code", "nope"):
            self.assertEqual(self.client.get(invite_url(code)).status_code, 401)

    def test_the_code_is_not_in_any_profile_payload(self):
        make_connection(self.me, self.ada)
        for url in ("/api/users/", f"/api/users/{self.ada.pk}/", invite_url("ada-code")):
            self.assertNotContains(self.client.get(url), "ada-code")

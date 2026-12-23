import logging
import re
import secrets
from collections import defaultdict
from datetime import timedelta
from urllib.parse import unquote, urlsplit

from django.conf import settings as dj_settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import (
    Case,
    Count,
    Exists,
    F,
    IntegerField,
    OuterRef,
    Q,
    Subquery,
    Value,
    When,
    Window,
)
from django.db.models.functions import Coalesce, Concat, RowNumber
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from rest_framework import generics, status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import (
    MethodNotAllowed,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.pagination import PageNumberPagination
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.permissions import AllowAny, IsAdminUser
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from . import hiding, limits, notifications
from .emoji import (
    MAX_REACTIONS_PER_USER_PER_TARGET,
    InvalidEmoji,
    normalise_emoji,
)
from .ics import event_ics, ics_filename
from .imaging import (
    AVATAR_FIELDS,
    MAX_IMAGES_PER_POST,
    MAX_PHOTOS_PER_EVENT,
    MAX_PHOTOS_PER_UPLOAD,
    POST_IMAGE_MAX_EDGE,
    POST_THUMB_EDGE,
    clear_avatar,
    process_image,
    save_avatar,
)
from .locking import lock_row
from .models import (
    PROFILE_ACCESS_LIFETIME,
    REJECTED_REQUEST_LIFETIME,
    Block,
    Comment,
    Connection,
    Conversation,
    ConversationRead,
    DevicePushToken,
    Event,
    EventCoOrganiser,
    EventPhoto,
    EventReminder,
    EventRSVP,
    Group,
    GroupMembership,
    Message,
    MessageAttachment,
    MessageMention,
    Notification,
    NotificationPreference,
    Participant,
    ParticipantInterval,
    Poll,
    PollOption,
    PollVote,
    Post,
    PostCommentRead,
    PostImage,
    PostNotificationSubscription,
    ProfileAccess,
    Reaction,
    RejectedRequest,
    Report,
)
from .push_preview import PushPreviewAuthentication
from .serializers import (
    CONVERSATION_TITLE_MAX_LENGTH,
    EVERYONE,
    PARENT_UNAVAILABLE,
    AuthorSerializer,
    CommentCreateSerializer,
    CommentEditSerializer,
    CommentSerializer,
    ConnectionRequestSerializer,
    ConversationRenameSerializer,
    ConversationSerializer,
    DevicePushTokenDeleteSerializer,
    DevicePushTokenPreviewSerializer,
    DevicePushTokenSerializer,
    EventWriteSerializer,
    FinaliseSerializer,
    GroupInviteSerializer,
    GroupMemberSerializer,
    GroupSerializer,
    MessageCreateSerializer,
    MessageSerializer,
    NotificationPreferencesSerializer,
    NotificationSerializer,
    PollCreateSerializer,
    PollEditSerializer,
    PostSerializer,
    ReportCreateSerializer,
    RSVPWriteSerializer,
    UserListSerializer,
    build_rsvp_summary,
    event_manager_ids,
    serialize_event,
    serialize_event_photo,
    serialize_poll,
    summarise_reactions,
)

logger = logging.getLogger(__name__)

User = get_user_model()

ACCEPTED = Connection.Status.ACCEPTED
PENDING = Connection.Status.PENDING

# Group membership states/roles (Phase 6).
ACTIVE = GroupMembership.Status.ACTIVE
INVITED = GroupMembership.Status.INVITED
ADMIN = GroupMembership.Role.ADMIN
MEMBER = GroupMembership.Role.MEMBER


def _body(request):
    """``request.data`` as an object, or a 400 (#205).

    A JSON body doesn't have to be an object: ``[]`` and ``"x"`` and ``3`` are
    all valid JSON, and DRF hands them straight through. Every endpoint that
    reads its body by hand then calls ``.get`` on whatever arrived, and a list
    has no ``.get`` — an ``AttributeError``, which is the same unhandled 500 as
    a malformed id, one level up. Endpoints that hand the whole body to a
    serializer don't need this: DRF checks the shape for them ("Invalid data.
    Expected a dictionary").
    """
    data = request.data
    if not hasattr(data, "get"):
        raise ValidationError({"detail": "Expected an object."})
    return data


# How many ids one body field may carry. A guard rail, not a product limit:
# ``filter(id__in=[...])`` becomes one bind parameter per id, and psycopg refuses
# a statement with more than 65535 of them — so an unbounded list is a 500 anyone
# can post. Real callers send a handful. (How many people one invite may name is
# a tighter, product-level cap: ``CHAT_INVITEES_MAX`` below.) Mirrors
# ``MESSAGE_IDS_MAX``, which guards the query-parameter half of the same thing.
BODY_IDS_MAX = 1000

# How many people one group-chat invite may name — on create (``participant_ids``)
# and on add-people (``user_ids``) — #212. Far above any real family chat, and it
# exists for the cost, not the product: every invitee costs a ``can_add_to_group``
# check (its own ``connected_user_ids`` query), and ``promote_participants`` then
# re-derives the active set and re-checks every pending person after each single
# promotion, so the work grows with the *square* of the list. ``BODY_IDS_MAX``
# alone would let one cheap request tie up one of the box's three gunicorn
# workers. Checked on the raw list length, before any query runs.
CHAT_INVITEES_MAX = 50

# What an id may look like when it arrives as a string. ``[0-9]`` rather than
# ``\d``, which matches every Unicode decimal digit. **Bounded at 19 digits** —
# that's a bigint's width, so anything longer is out of range whatever it says,
# and letting it reach ``int()`` unbounded would raise in its own right (Python
# refuses to parse a string of more than 4300 digits) — a 500 for a body this
# function exists to answer with a 400.
_DIGITS = re.compile(r"-?[0-9]{1,19}")


def _int_id(raw, field):
    """One id out of a request body, coerced to an ``int``, or a 400 (#205).

    An id in a JSON body is whatever the client put there. Handed straight to
    the ORM, a non-numeric one raises ``ValueError`` — which DRF has no handler
    for, so it surfaces as a 500 with a stack trace in the log instead of the
    "that isn't an id" the caller should have got. That's the difference between
    a client bug that reads as a client bug and one that reads as the server
    falling over, and anyone can generate it in a loop.

    **Only an int, or a string of ASCII digits.** ``int()`` alone is looser than
    this reads: it takes ``True`` (``int(True) == 1`` — i.e. "user 1"), floats
    (``4.7`` truncating to a *different* row), surrounding whitespace, a leading
    sign, PEP-515 underscores (``"1_0"`` is ten), and non-ASCII decimal digits.
    None of those is an id anyone meant to send, and this function is the single
    definition of what an id is, so the check is the spelling rather than
    whatever ``int()`` will swallow.

    **Range-checked, not merely parsed.** Python ints are unbounded but the
    column is a bigint, so a long enough run of digits parses fine and then
    reaches Postgres as an out-of-range value — a 500 by another route.
    """
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ValidationError({field: "A valid integer is required."})
    if isinstance(raw, str) and not _DIGITS.fullmatch(raw):
        raise ValidationError({field: "A valid integer is required."})
    value = int(raw)
    if not -(2**63) <= value < 2**63:
        raise ValidationError({field: "A valid integer is required."})
    return value


def _int_ids(raw, field):
    """A list of ids out of a request body, or a 400 — :func:`_int_id` for the
    endpoints that take several at once.

    ``filter(id__in=[...])`` raises on the *first* non-numeric element, so a
    list is exactly as capable of producing a 500 as a single value is; and a
    body field that should be a list arriving as a string would otherwise be
    iterated character by character.

    **A missing field is the caller's decision, not this function's**, so
    ``None`` is rejected here like any other non-list. An absent ``ids`` means
    "all" on one endpoint and "none" on another, and a helper that quietly
    picked one for everybody is how a null body field ends up deleting your
    poll vote.
    """
    if not isinstance(raw, list):
        raise ValidationError({field: "Expected a list of ids."})
    if len(raw) > BODY_IDS_MAX:
        raise ValidationError({field: f"At most {BODY_IDS_MAX} ids."})
    return [_int_id(item, field) for item in raw]


def _chat_invitee_ids(raw, field):
    """The invitee list of a group-chat create or add-people body: ``_int_ids``,
    de-duplicated, plus the ``CHAT_INVITEES_MAX`` cap (#212). One helper so the
    two entry points into the same chat can't drift to different limits.
    De-duplicated first because the cap counts *people*: a repeated id costs
    nothing (``id__in`` collapses it) and shouldn't use up the allowance."""
    ids = list(dict.fromkeys(_int_ids(raw, field)))
    if len(ids) > CHAT_INVITEES_MAX:
        raise ValidationError(
            {field: f"You can add at most {CHAT_INVITEES_MAX} people at a time."}
        )
    return ids


def connected_user_ids(user):
    """The set of user ids ``user`` is connected with (accepted, either way).

    A connection is symmetric once accepted, so the row can name ``user`` as
    *either* endpoint — we return the *other* endpoint each time. This single
    "who can I see" set is what the feed, profiles, and the comment tree all key
    off, so those three surfaces can't drift apart.
    """
    pairs = Connection.objects.filter(
        Q(requester=user) | Q(requestee=user), status=ACCEPTED
    ).values_list("requester_id", "requestee_id")
    return {
        requestee if requester == user.id else requester
        for requester, requestee in pairs
    }


def visible_reactor_ids(user):
    """The set of user ids whose reactions (and comments) ``user`` may see —
    themselves plus their connections (Phase 7b).

    This is exactly the comment tree's ``visible_author_ids``: reactions prune to
    the same boundary as comments, so a reaction by someone the viewer isn't
    connected with is never counted and can't leak a stranger. Group membership
    gates *access* to a post; it does not widen this set (you still only see
    reactions from members you're connected with — mirroring group comments).
    """
    return connected_user_ids(user) | {user.id}


class ReactionContextMixin:
    """Adds ``visible_reactor_ids`` to serializer context so ``PostSerializer``
    can build its pruned reaction summary. Mixed into the post-serving views.

    Computed once per request (not per post) and **memoised**, so the whole
    feed's reaction pruning costs one connections query — and the comment-count
    pass (``CommentCountMixin``) reuses the very same set (it's exactly the
    comment tree's visible-author set) rather than firing its own.
    """

    def visible_reactor_ids(self):
        """This viewer's visible-reactor set, computed once per request."""
        if not hasattr(self, "_visible_reactor_ids"):
            self._visible_reactor_ids = visible_reactor_ids(self.request.user)
        return self._visible_reactor_ids

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["visible_reactor_ids"] = self.visible_reactor_ids()
        return context


def is_blocked_between(user, other):
    """True if either of ``user``/``other`` has blocked the other (Phase 5).

    A block in *either* direction cuts the pair off, so this checks both. It's
    the single gate the messaging + connection paths consult, so "blocked means
    blocked" can't be interpreted differently in two places.
    """
    return Block.objects.filter(
        Q(blocker=user, blocked=other) | Q(blocker=other, blocked=user)
    ).exists()


def can_message(user, other):
    """Whether ``user`` may send a message to ``other`` (Phase 5).

    Messaging is connection-gated (no cold DMs from strangers — see the phase
    doc): both accounts active, mutually connected, and neither has blocked the
    other. This is the one place the rule lives; the create-conversation and
    send-message views both defer to it.
    """
    if not other.is_active or not user.is_active:
        return False
    if is_blocked_between(user, other):
        return False
    return other.id in connected_user_ids(user)


def viewable_people(user, include_blockers=False):
    """Everyone whose profile ``user`` may open — **the** rule, in one place.

    You need a reason to know the person: a connection or a request either way,
    an active group or a chat you share, or having found them
    (``ProfileAccess``). Someone who has blocked you is never here; someone *you*
    blocked is, so you can unblock them. ``include_blockers`` is for blocking
    someone back, which their block on you mustn't prevent.

    This decides who you can reach, not what you see: until you're connected,
    ``UserListSerializer`` still gives the name only.
    """
    my_groups = GroupMembership.objects.filter(user=user, status=ACTIVE)
    my_chats = Participant.objects.filter(user=user, left_at__isnull=True)
    found = ProfileAccess.objects.filter(viewer=user, expires_at__gt=timezone.now())
    people = User.objects.filter(
        Q(pk=user.pk)
        | Q(pk__in=Connection.objects.filter(requester=user).values("requestee"))
        | Q(pk__in=Connection.objects.filter(requestee=user).values("requester"))
        | Q(
            pk__in=GroupMembership.objects.filter(
                group__in=my_groups.values("group"), status=ACTIVE
            ).values("user")
        )
        | Q(
            pk__in=Participant.objects.filter(
                conversation__in=my_chats.values("conversation"),
                left_at__isnull=True,
            ).values("user")
        )
        # A 1:1 is defined by its pair, and may predate Participant rows.
        | Q(pk__in=Conversation.objects.filter(user_a=user).values("user_b"))
        | Q(pk__in=Conversation.objects.filter(user_b=user).values("user_a"))
        | Q(pk__in=Block.objects.filter(blocker=user).values("blocked"))
        | Q(pk__in=found.values("person")),
        is_active=True,
    )
    if include_blockers:
        return people
    return people.exclude(pk__in=Block.objects.filter(blocked=user).values("blocker"))


def viewable_person_or_404(user, pk, include_blockers=False):
    """The person at ``/users/<pk>/…``, or a 404 that reads the same whether they
    don't exist or ``user`` just can't open their profile."""
    person = viewable_people(user, include_blockers).filter(pk=pk).first()
    if person is None:
        raise NotFound("This person isn't available.")
    return person


def remember_found(user, person_ids):
    """Let ``user`` open these people's profiles for a while."""
    now = timezone.now()
    ProfileAccess.objects.filter(expires_at__lte=now).delete()
    ProfileAccess.objects.bulk_create(
        [
            ProfileAccess(
                viewer=user,
                person_id=person_id,
                expires_at=now + PROFILE_ACCESS_LIFETIME,
            )
            for person_id in person_ids
            if person_id != user.pk
        ],
        update_conflicts=True,
        unique_fields=["viewer", "person"],
        update_fields=["expires_at"],
    )


def remember_ended(user, other):
    """Before ending what's between them, let ``user`` still open ``other``'s
    profile for a while, to undo it or to go on and block them.

    Only for a connection, or a request ``other`` sent. Both needed ``other`` to
    act. Your own request doesn't count, or sending and withdrawing one would
    renew your access for ever.
    """
    if Connection.objects.filter(
        Q(requester=other, requestee=user)
        | Q(requester=user, requestee=other, status=ACCEPTED)
    ).exists():
        remember_found(user, [other.pk])


def remember_rejected(requester, requestee):
    """``requestee`` said no, so ``requester`` can't ask again for a while."""
    now = timezone.now()
    RejectedRequest.objects.filter(expires_at__lte=now).delete()
    RejectedRequest.objects.update_or_create(
        requester=requester,
        requestee=requestee,
        defaults={"expires_at": now + REJECTED_REQUEST_LIFETIME},
    )


# Group-chat membership states (Phase 6a). Mirrors the ACCEPTED/PENDING and
# ACTIVE/INVITED aliases above so call sites read as state names, not strings.
ACTIVE_P = Participant.Status.ACTIVE
PENDING_P = Participant.Status.PENDING


def active_participant_ids(convo):
    """The user ids currently ``active`` in ``convo`` — the clique that must
    stay fully mutually-connected. Excludes anyone who has left, and anyone
    whose account is deactivated: a disabled account can no longer connect to
    anyone, so counting it toward the clique would strand pending invitees
    forever (they can never satisfy a ``must_connect_with`` that includes a
    deactivated member, which ``must_connect_with`` itself already filters out)."""
    return set(
        convo.participants.filter(
            status=ACTIVE_P, left_at__isnull=True, user__is_active=True
        ).values_list("user_id", flat=True)
    )


def participant_user_ids(convo):
    """Everyone still attached to ``convo`` — active or pending, not left."""
    return set(
        convo.participants.filter(left_at__isnull=True).values_list("user_id", flat=True)
    )


def activate(participant, when):
    """Make a participant active and open a fresh access interval (idempotent).

    Safe to call on an already-active participant with an already-open
    interval — the promotion sweep and reconnection flows both call this
    without first checking current state.
    """
    open_iv = participant.intervals.filter(ended_at__isnull=True).exists()
    if participant.status != ACTIVE_P or participant.left_at is not None:
        participant.status = ACTIVE_P
        participant.left_at = None
        participant.save(update_fields=["status", "left_at"])
    if not open_iv:
        try:
            # Own savepoint so a lost race rolls back just this insert, not the
            # whole request transaction (which ATOMIC_REQUESTS may wrap).
            with transaction.atomic():
                ParticipantInterval.objects.create(
                    participant=participant, started_at=when
                )
        except IntegrityError:
            # The ``exists()`` above is a read-then-write, and two promotion
            # paths can run it at once — ``promote_shared_chats`` from a
            # connection being accepted and ``promote_participants`` from
            # someone leaving. Both can see "no open interval"; the partial
            # unique index means only one insert survives (issue #209).
            #
            # **The earlier start wins**, and that is not a tidiness
            # preference. Callers do not all pass "now":
            # ``_ensure_direct_participants`` deliberately opens at
            # ``convo.created_at`` because opening at "now" would clip a
            # pre-existing 1:1's whole history out of ``visible_messages_for``,
            # while ``promote_participants`` passes "now". Before there was an
            # index, both inserts landed and ``visible_messages_for`` OR'd the
            # spans, so the *wider* window won by accident. With one row
            # surviving, keeping it at the later start would silently narrow
            # what that person may read — so widen it instead, which reproduces
            # the union exactly.
            widened = participant.intervals.filter(
                ended_at__isnull=True, started_at__gt=when
            ).update(started_at=when)
            # Confirmed rather than assumed, because the only other way this
            # insert fails is the participant having been deleted underneath us,
            # and silently treating *that* as success would hand the caller a
            # promise nothing kept. A row we just widened is proof enough.
            if not widened and not participant.intervals.filter(
                ended_at__isnull=True
            ).exists():
                raise


def deactivate(participant, when):
    """Drop a participant to pending and close any open interval.

    Closing the interval here (rather than leaving it to whoever re-promotes
    them) means the "gap" is anchored to the moment they actually dropped out,
    so messages sent in that gap are never visible to them even if they're
    re-promoted much later.
    """
    participant.intervals.filter(ended_at__isnull=True).update(ended_at=when)
    if participant.status != PENDING_P:
        participant.status = PENDING_P
        participant.save(update_fields=["status"])


def promote_participants(convo, when):
    """Promote every pending participant now connected to all current active
    members — one at a time, re-checking after each.

    This is *not* a maximal-clique search: it applies a simple event rule
    (does this pending person now connect to everyone currently active?) and
    re-derives the active set after every single promotion before considering
    the next pending person. That one-at-a-time-with-recheck shape is what
    keeps the invariant (active participants are always a full clique) from
    breaking — without it, two pending people who aren't connected to each
    other could both get admitted in the same pass because each was checked
    against the *pre-promotion* active set.

    **Ordered by ``id`` — invite order — and that matters.** When two pending
    people are each connected to every active member but *not* to each other,
    only one can be promoted; admitting either keeps the clique intact, so the
    rule alone doesn't say which. Without an explicit order that choice fell to
    whatever order Postgres happened to return rows in, making the outcome
    genuinely nondeterministic (it surfaced as an intermittently failing test).
    First-invited-wins is the defensible tie-break, and it's reproducible.
    """
    changed = True
    while changed:
        changed = False
        actives = active_participant_ids(convo)
        pending = convo.participants.filter(
            status=PENDING_P, left_at__isnull=True
        ).order_by("id")
        for p in pending.select_related("user"):
            connected = connected_user_ids(p.user)
            if actives <= connected:  # connected to every active member
                activate(p, when)
                changed = True
                break  # re-derive actives before considering the next one


def _shared_active_chats(u1, u2):
    """Group chats where both ``u1`` and ``u2`` are currently active
    participants — the chats a disconnect/block between them would touch.

    Restricted to ``kind=GROUP`` on purpose: a direct 1:1 also has both people
    as active participants (see ``_ensure_direct_participants`` / the ``0009``
    backfill), but direct threads never use the pending/clique mechanism — their
    composer gate is ``can_message`` and their history must stay readable after
    a disconnect (the Phase 5 rule). Without this filter a disconnect would sweep
    the pair's own DM into ``sever_shared_chats``, dropping the initiator to
    ``pending`` in their own 1:1 — locking them out of their message history
    (``get_queryset`` 403s a non-active viewer) and showing the group
    "connect to join" panel on a direct thread."""
    return Conversation.objects.filter(
        kind=Conversation.Kind.GROUP,
        participants__user=u1, participants__status=ACTIVE_P, participants__left_at__isnull=True
    ).filter(
        participants__user=u2, participants__status=ACTIVE_P, participants__left_at__isnull=True
    ).distinct()


def sever_shared_chats(initiator, other, when):
    """Drop the ``initiator`` to pending in every chat both are active in.

    Only closes the initiator's interval here — it does *not* re-run
    ``promote_participants`` itself. The caller must do that only after the
    ``Connection`` row between initiator and other has actually been deleted:
    if promotion ran first (or the Connection were still intact), the
    initiator would still show up in ``connected_user_ids(initiator)`` as
    connected to ``other`` and would be immediately re-promoted, defeating the
    whole point of severing. Returns the affected conversations so the caller
    can re-settle promotion afterwards (for the other, still-connected
    participants, not the initiator).
    """
    convos = list(_shared_active_chats(initiator, other))
    for convo in convos:
        p = convo.participants.get(user=initiator)
        deactivate(p, when)
    return convos


def promote_shared_chats(u1, u2, when):
    """After u1↔u2 become connected, promote eligible pendings in every chat they
    both belong to."""
    shared = Conversation.objects.filter(
        participants__user=u1, participants__left_at__isnull=True
    ).filter(
        participants__user=u2, participants__left_at__isnull=True
    ).distinct()
    for convo in shared:
        promote_participants(convo, when)


def must_connect_with(convo, user):
    """Active members ``user`` must still connect with to join (drives the
    locked pending panel + the 'connect with X & Y' prompt)."""
    connected = connected_user_ids(user)
    missing_ids = active_participant_ids(convo) - connected - {user.id}
    return list(User.objects.filter(id__in=missing_ids, is_active=True))


def _viewer_participant_status(convo, user):
    """``user``'s membership state in ``convo`` — ``"active"``/``"pending"`` —
    or ``None`` if they aren't in it at all.

    Reads the ``Participant`` row when there is one: every group chat (all
    members get one) and every 1:1 opened since ``_create_direct`` started
    creating them (see ``_ensure_direct_participants``). Falls back to the
    legacy ``user_a``/``user_b`` pair — implicitly ``"active"`` — for a direct
    thread that predates Participant rows, or is built straight off the model
    (as Phase 5's test suite still does), so those keep behaving exactly as
    they did before Phase 6a.
    """
    row = Participant.objects.filter(
        conversation=convo, user=user, left_at__isnull=True
    ).first()
    if row is not None:
        return row.status
    if convo.kind == Conversation.Kind.DIRECT and user.id in (
        convo.user_a_id,
        convo.user_b_id,
    ):
        return ACTIVE_P
    return None


def _messages_for_viewer(convo, user):
    """The messages ``user`` may see in ``convo``: interval-clipped via
    ``visible_messages_for`` when they have a ``Participant`` row, else the
    full thread — a legacy/Participant-less direct conversation (see
    ``_viewer_participant_status``)."""
    if Participant.objects.filter(
        conversation=convo, user=user, left_at__isnull=True
    ).exists():
        return visible_messages_for(convo, user)
    return convo.messages.select_related("sender")


def visible_messages_for(convo, user):
    """Messages ``user`` may see: those whose ``created_at`` falls in one of
    their access intervals. Empty for a pending/never-joined participant —
    dropping to pending and later being re-promoted must never resurrect the
    messages sent while they were out."""
    intervals = ParticipantInterval.objects.filter(
        participant__conversation=convo, participant__user=user
    ).values_list("started_at", "ended_at")
    window = Q(pk__in=[])
    for started_at, ended_at in intervals:
        span = Q(created_at__gte=started_at)
        if ended_at is not None:
            span &= Q(created_at__lt=ended_at)
        window |= span
    return convo.messages.filter(window).select_related("sender")


def _mentionable_user_ids(convo, sender):
    """🔒 Who may be named with ``@`` in ``convo`` (Phase 9b M8).

    The conversation's **active, present** members, minus the sender (naming
    yourself is a no-op the push path would drop anyway). A ``pending`` member is
    excluded deliberately: they can't read a line of the thread yet, so a mention
    would buzz their phone about something the app would then refuse to show
    them.

    **Group chats only, and that's a rule rather than a UI choice.** A mention is
    the one thing that beats ``Participant.muted_at``, so allowing one in a 1:1
    would mean the single person you might mute could defeat that mute on every
    message by attaching your own id — muting a *person* would stop being
    absolute, which is most of what it's for. Neither client offers a picker in a
    direct chat, and what the server accepts must be no wider than that: an
    endpoint that accepts more than any client sends is only ever an attack
    surface. The per-user ``mention`` preference is no answer here either, since
    turning it off to escape one person costs you mentions in every group.

    A direct conversation therefore returns the empty set and any ``mention_ids``
    on it are a 400 — including the legacy Participant-less threads predating
    Phase 6a, which are direct by definition.
    """
    if convo.kind != Conversation.Kind.GROUP:
        return set()
    return set(
        Participant.objects.filter(
            conversation=convo,
            status=ACTIVE_P,
            left_at__isnull=True,
            user__is_active=True,
        )
        .exclude(user=sender)
        .values_list("user_id", flat=True)
    )


def _with_reply_counts(visible):
    """Annotate ``reply_count`` — replies to each message **that this viewer can
    see** (Phase 9b M3).

    Counted over the caller's already-clipped queryset rather than with a plain
    ``Count("thread_messages")``, and that distinction is the whole point of the
    helper. An unclipped count would tell a member who was ``pending`` across a
    gap that three replies landed on a message while they were away — no text,
    but the existence of history they were deliberately clipped out of, which is
    the same leak the 404-not-403 rules elsewhere in this module exist to close.

    A correlated subquery, not a join + ``GROUP BY``: the outer queryset is
    paginated and grouping it would fight the pagination.
    """
    counts = (
        visible.filter(thread_root=OuterRef("pk"))
        .order_by()
        .values("thread_root")
        .annotate(n=Count("pk"))
        .values("n")
    )
    return visible.annotate(
        reply_count=Coalesce(
            Subquery(counts, output_field=IntegerField()), Value(0)
        )
    )


def unread_count_for(convo, user, read_at):
    """How many messages ``user`` hasn't read in ``convo``: those visible to
    them (interval-clipped via ``_messages_for_viewer``), not their own, not
    deleted, and newer than their read marker (all of them if ``read_at`` is
    ``None`` — they've never opened it). The single implementation of the
    unread rule, shared by the per-thread badge (``decorate_conversations``)
    and the nav-badge total (``UnreadMessageCountView``) so the two can't
    drift."""
    qs = (
        _messages_for_viewer(convo, user)
        .filter(deleted_at__isnull=True)
        .exclude(sender=user)
    )
    if read_at is not None:
        qs = qs.filter(created_at__gt=read_at)
    return qs.count()


def group_role(user, group_id):
    """The user's role in a group if they're an **active** member, else None.

    The single source of truth for "am I in this group, and as what" — every
    group view keys off it so member/admin gates can't drift. Returns
    ``"admin"``/``"member"`` or ``None`` (not a member, or only invited).
    """
    return (
        GroupMembership.objects.filter(
            group_id=group_id, user=user, status=ACTIVE
        )
        .values_list("role", flat=True)
        .first()
    )


def is_group_member(user, group_id):
    return group_role(user, group_id) is not None


def is_group_admin(user, group_id):
    return group_role(user, group_id) == ADMIN


def can_add_to_group(inviter, invitee):
    """Whether ``inviter`` may invite ``invitee`` into a group.

    Invitations are connection-gated exactly like messaging: the invitee must be
    one of the inviter's connections, both accounts active, neither blocking the
    other. This keeps the app's "no cold contact from strangers" rule at the
    point of entry — you can only pull in people *you* already have a
    relationship with — and is *literally* the messaging gate (both accounts
    active, mutually connected, neither blocking) so the two entry points to the
    same person can't drift apart.
    """
    return can_message(inviter, invitee)


def chat_display_for(convo):
    """The ``{id, name}`` dict for a group-scoped chat, else ``None`` — the
    ``group`` field the list/detail serializer renders. ``title``/``kind`` come
    straight off the model, so they aren't returned here."""
    if convo.group_id:
        return {"id": convo.group_id, "name": convo.group.name}
    return None


def _chat_label(convo, viewer):
    """A human label for a chat in the disconnect-impact warning: its title, or
    — for an untitled chat — a comma-joined list of the other active members'
    names, so the modal never renders a blank bullet. Mirrors the untitled-group
    fallback ``ConversationRow`` uses on the frontend."""
    if convo.title:
        return convo.title
    names = [
        p.user.display_name
        for p in convo.participants.filter(status=ACTIVE_P, left_at__isnull=True)
        .exclude(user=viewer)
        .select_related("user")
    ]
    return ", ".join(names) if names else "Group chat"


def decorate_conversations(conversations, user):
    """Attach the per-viewer fields the conversation list/detail serializer
    needs.

    For each conversation, sets: ``.my_status`` (your membership state —
    ``"active"``/``"pending"``, via ``_viewer_participant_status``),
    ``.participant_rows`` (active + pending members, not left, with users —
    what ``participants`` renders), ``.must_connect`` (the active members you
    still need to connect with, while pending — else ``[]``),
    ``._group_display`` (via ``chat_display_for``), and — for direct chats only
    — ``.other`` (backward-compatible with Phase 5). Also attaches the latest
    message as ``._last_message`` (or ``None``, one query for the whole page)
    and ``.unread_count`` (messages you didn't send, newer than your read
    marker, not deleted, clipped to your visible interval — a per-conversation
    query each; acceptable at family scale).
    """
    conversations = list(conversations)
    for convo in conversations:
        convo.my_status = _viewer_participant_status(convo, user)
        convo.participant_rows = list(
            convo.participants.filter(left_at__isnull=True)
            .select_related("user")
            .order_by("user__first_name", "user__last_name", "user__email")
        )
        convo.must_connect = (
            must_connect_with(convo, user) if convo.my_status == PENDING_P else []
        )
        convo._group_display = chat_display_for(convo)
        # Whether *you* have muted this thread's push notifications. Read off
        # the rows already fetched above rather than re-querying, and false for
        # a legacy Participant-less direct thread — which has no row to mute.
        convo.muted = any(
            row.user_id == user.id and row.muted_at is not None
            for row in convo.participant_rows
        )
        if convo.kind == Conversation.Kind.DIRECT:
            convo.other = convo.other_participant(user)

    ids = [c.id for c in conversations]
    if not ids:
        return conversations

    # Your read marker per conversation, in one query.
    read_at_by_convo = dict(
        ConversationRead.objects.filter(
            conversation_id__in=ids, user=user
        ).values_list("conversation_id", "last_read_at")
    )

    for convo in conversations:
        # The last-message preview must be drawn from what *this viewer* may
        # see, not the conversation's globally-latest message — otherwise a
        # pending (or since-severed) member, who is interval-clipped out of the
        # thread, would get the text of a message they can't read leaked into
        # their list/detail payload. Empty visible set → no preview.
        visible = _messages_for_viewer(convo, user)
        # Prefetched because the preview has to say "📷 Photo" for a message with
        # no caption (Phase 9b M7). Costs the same one query per conversation as
        # a ``.count()`` in the serializer would, and buys the serializer staying
        # a pure read of rows it was handed — the per-conversation querying all
        # sits in this one loop, where it can be seen and counted.
        convo._last_message = (
            visible.order_by("-created_at", "-id")
            .prefetch_related("attachments")
            .first()
        )
        convo.unread_count = unread_count_for(
            convo, user, read_at_by_convo.get(convo.id)
        )
    return conversations


def attach_read_receipts(convo, viewer):
    """Attach each participant's read state to ``convo.participant_rows``
    (Phase 9b M4), for the conversation **detail** payload only.

    Two timestamps per member, and they are what the clients' ticks are computed
    from — ``last_read_at`` (their ``ConversationRead`` marker, ``None`` if they
    have never opened the thread) and ``active_since`` (the start of their
    *currently open* participation interval).

    🔒 **The setting is symmetric and enforced here, not in the client.** A row's
    receipt is attached only when **both** the viewer and that member have
    ``send_read_receipts`` on, so turning it off means your marker is absent from
    everyone else's payload *and* theirs from yours. The client must never
    *receive* what the setting says it shouldn't have — hiding a tick that was
    rendered from data already on the device would be theatre. Absent, not
    ``None``: see ``ParticipantSerializer`` for why that distinction matters.

    🔒 **Active members only, on both sides.** A ``pending`` viewer gets nothing,
    and a ``pending`` *member* is reported to nobody — they can't read a message
    in this thread, so their marker (which may survive from an earlier active
    spell) isn't ours to hand over. The clients skip pending rows when computing
    ticks anyway; this is the half that doesn't depend on them doing so.

    **Why ``active_since`` and not the raw interval history.** A tick has to mean
    "everyone this message was *for* has read it", and someone added to a group
    yesterday was not in the audience for last week's message — without their
    join time the client would either wait on them forever (a tick that never
    completes) or credit them with reading something they were never shown. The
    open interval's start is the smallest fact that answers that, and it's
    already visible-in-kind: active members are a clique who can all see the
    member list.

    It is deliberately **not** a second copy of ``visible_messages_for``: the
    ticks are a *display* heuristic and nothing about access control leans on
    them. The one place the two diverge is a member who left and came back — the
    client sees only their current interval, so a message from before their gap
    doesn't wait on them. That's unknowable anyway (their read marker moved on
    while they were away) and it errs toward not stalling the tick. The
    authoritative predicate stays where it belongs, in
    ``enqueue_message_pushes`` and ``visible_messages_for``.
    """
    rows = getattr(convo, "participant_rows", None)
    if not rows:
        return convo
    # A ``pending`` viewer is in the waiting room and can't read a single message
    # here, so they get no read state either. It isn't message content, but "who
    # has been active in this thread and when" is still activity in a
    # conversation they haven't been let into — and the locked panel has nothing
    # to render it with anyway.
    if getattr(convo, "my_status", None) != ACTIVE_P:
        return convo
    # Your own switch is checked once, up front: with it off there is nothing to
    # attach to anybody, including yourself.
    if not viewer.send_read_receipts:
        return convo

    # Active members only, and for the same reason a pending *viewer* gets
    # nothing above: someone still in the waiting room can't read a message
    # here, so their read state is not ours to hand out. It can be a real
    # timestamp — a member who dropped back to pending keeps the marker from
    # their last active spell — and while every client ignores a pending row
    # when computing ticks, "the client ignores it" is not the same guarantee as
    # "the server never sent it". This is the one that holds.
    sharing = [
        row for row in rows if row.status == ACTIVE_P and row.user.send_read_receipts
    ]
    if not sharing:
        return convo

    read_at_by_user = dict(
        ConversationRead.objects.filter(
            conversation=convo, user_id__in=[row.user_id for row in sharing]
        ).values_list("user_id", "last_read_at")
    )
    # The open interval per participant — ``ended_at IS NULL`` is what "active
    # right now" means in the interval model, so a member who is between spans
    # simply has no start to report and is left out of the audience.
    open_since = dict(
        ParticipantInterval.objects.filter(
            participant__in=sharing, ended_at__isnull=True
        ).values_list("participant_id", "started_at")
    )
    for row in sharing:
        row._read_receipt = {
            "last_read_at": read_at_by_user.get(row.user_id),
            "active_since": open_since.get(row.id),
        }
    return convo


def visible_posts(user, author=None, connected_ids=None, group=None):
    """The posts ``user`` is allowed to see on a timeline, newest-first.

    Private-by-default, in one place so the feed, a profile, and a group timeline
    can't drift: a post is visible only if ``user`` wrote it or is **connected**
    with its author, and only if that author is still active (a deactivated/banned
    member disappears from feeds too, not just from the people list). Pass
    ``author`` to narrow to a single person's posts (the profile page). Pass
    ``connected_ids`` when the caller already computed the connected set, to avoid
    recomputing it.

    ``group`` picks the timeline, and the connection gate above applies to both:

    - ``None`` (default) — **personal** posts (``group IS NULL``): the home feed
      and profiles. Group posts deliberately never surface here (the home feed
      means "my connections", not "every group I'm in").
    - a group (id or instance) — that group's timeline. Membership is gated by
      the *caller* (see ``GroupPostsView``); this still prunes to the viewer's
      connections, so inside a group you only ever see posts by members you're
      connected with — never a co-member you don't know (a block, which severs
      the connection, hides them here for free too).
    """
    if connected_ids is None:
        connected_ids = connected_user_ids(user)
    qs = (
        Post.objects.filter(
            Q(author=user) | Q(author__in=connected_ids, hidden_at__isnull=True),
            author__is_active=True,
        )
        # select_related("group") so the serializer's group label doesn't fire a
        # query per group post; a post can carry several photos, so prefetch
        # those too rather than one query per post.
        .select_related("author", "group")
        # ``reactions`` too, so the serializer's pruned reaction summary is built
        # from prefetched rows rather than a query per post.
        .prefetch_related("images", "reactions")
    )
    qs = qs.filter(group__isnull=True) if group is None else qs.filter(group=group)
    if author is not None:
        qs = qs.filter(author=author)
    return qs


def feed_posts(user, include_groups=False):
    """The home feed's posts, newest-first.

    By default this is exactly ``visible_posts`` — your personal posts plus your
    connections' (no group posts). With ``include_groups`` the viewer has opted
    in to *also* see posts from groups they're an active member of, merged into
    the same strictly-chronological stream (no ranking — the merge is by time
    only, so the no-algorithm rule holds). Two gates apply to those group posts,
    exactly as on the group timeline itself: you must be an active member of the
    group, **and** be connected with the post's (active) author — so opting in
    never surfaces a co-member you aren't connected with, and a block (which
    severs the connection) keeps their posts out of your feed here too.
    """
    connected_ids = connected_user_ids(user)
    if not include_groups:
        return visible_posts(user, connected_ids=connected_ids)

    group_ids = GroupMembership.objects.filter(
        user=user, status=ACTIVE
    ).values_list("group_id", flat=True)
    return (
        Post.objects.filter(
            Q(author=user) | Q(author__in=connected_ids, hidden_at__isnull=True),
            author__is_active=True,
        )
        .filter(Q(group__isnull=True) | Q(group_id__in=group_ids))
        .select_related("author", "group")
        .prefetch_related("images", "reactions")
    )


def can_view_post(user, post, connected_ids=None):
    """Whether ``user`` is allowed to *see* ``post`` — the same private-by-default
    gate the feed, profiles and the comments view apply, in one place so a caller
    that needs a yes/no (rather than a queryset) can't drift from it. A group post
    additionally requires active membership. Pass ``connected_ids`` if the caller
    already has it, to avoid recomputing.
    """
    if post.group_id and not is_group_member(user, post.group_id):
        return False
    return (
        visible_posts(user, connected_ids=connected_ids, group=post.group_id or None)
        .filter(pk=post.pk)
        .exists()
    )


def comment_thread_filter(comment):
    """The ORM filter selecting **the thread ``comment`` belongs to** — every
    comment on the same post, or on the same event.

    A one-liner with a real job: ``post_id IS NULL`` is true of *every* event
    comment in the database, so any query that reaches for ``post_id`` without
    checking which target is set silently widens from "this thread" to "every
    event thread there has ever been". That's a correctness bug in the tree
    walk and a leak in anything that then reads authors out of the result, so
    the choice is made once, here, rather than at each call site.
    """
    return {"event_id": comment.event_id} if comment.event_id else {
        "post_id": comment.post_id
    }


def _comment_chain_visible(comment, visible_author_ids):
    """Whether ``comment`` survives the tree walk — itself **and every ancestor**.

    The prune in ``build_visible_comment_tree`` is a *subtree* prune: a hidden
    comment takes everything below it, so a reply by someone you're connected
    with is still invisible when its parent is a stranger's. Checking only
    ``comment.author`` therefore over-approximates, which is the same trap
    ``comment_counts_for_posts`` documents for a naive author-filtered COUNT.
    The walk here is the yes/no form of that same rule.

    One query loads the post's comments and the chain is walked in Python, so
    cost is independent of nesting depth (the tree builder makes the same
    trade for the same reason). ``author__is_active`` is checked at every level
    because the tree builder drops deactivated authors *before* walking, which
    orphans their replies — an orphan is never reached from a root, so it is
    hidden as surely as a pruned one.
    """
    if not comment.author.is_active or comment.author_id not in visible_author_ids:
        return False
    if comment.parent_id is None:
        return True
    rows = {
        row["id"]: row
        # Scoped to the comment's own thread, whichever kind it is. Reading
        # ``post_id`` unconditionally here would load the *whole* set of
        # post-less comments for an event comment (every event comment in the
        # database shares ``post_id IS NULL``), and the walk below would then
        # find ancestors that belong to other events.
        for row in Comment.objects.filter(**comment_thread_filter(comment)).values(
            "id", "parent_id", "author_id", "author__is_active"
        )
    }
    parent_id = comment.parent_id
    seen = set()
    while parent_id is not None:
        if parent_id in seen:
            # Not reachable through the API (a parent must exist before its
            # reply), but a cycle in the data would otherwise spin forever, and
            # a cycle has no root to be reached from either.
            return False
        seen.add(parent_id)
        row = rows.get(parent_id)
        if row is None:
            # An ancestor on another post, or gone: the chain doesn't reach a
            # root of this thread, so the tree never renders this comment.
            return False
        if not row["author__is_active"] or row["author_id"] not in visible_author_ids:
            return False
        parent_id = row["parent_id"]
    return True


def can_view_comment(user, comment, connected_ids=None):
    """Whether ``user`` can see ``comment``. Mirrors the pruned comment tree
    (``PostCommentsView`` / ``EventCommentsView``): the comment's **target** must
    be visible, and the comment must survive the tree builder's **connection**
    prune — so its author, *and the author of every comment above it*, must be
    active and be the viewer or one of their connections.

    The target gate is the only thing that differs between the two kinds: a post
    comment goes through ``can_view_post``, an event comment through
    ``can_view_event`` (group membership **and** a connection to the organiser).
    The connection prune above it is identical, and deliberately so — a comment
    on an event is authored content in a group, exactly like a comment on a
    group post, so the same rule about whose words reach you applies. Note the
    two gates compose rather than overlap: you can be able to see the event
    (connected to its organiser) and still not see a given comment on it
    (not connected to its author), which is precisely the group timeline's
    behaviour one level down.

    The tree builder's *other* prune — a tombstone with no visible replies left
    to hold up — is deliberately **not** applied here. Every caller handles
    deleted content explicitly and with better words than a bare 404
    ("there's nothing to report", "that comment was deleted"), and the rule
    costs a walk down the subtree that only the reply path has a reason to pay
    for; ``PostCommentsView.post`` applies it there.
    """
    if connected_ids is None:
        connected_ids = connected_user_ids(user)
    if not _comment_chain_visible(comment, set(connected_ids) | {user.id}):
        return False
    if comment.event_id:
        return can_view_event(user, comment.event, connected_ids=connected_ids)
    return can_view_post(user, comment.post, connected_ids=connected_ids)


def visible_events(user, group, connected_ids=None):
    """The events in ``group`` that ``user`` is allowed to see (Phase 8b).

    The app's one connection gate applied to events — the *same* rule as
    ``visible_posts``, but keyed on the event's ``organiser`` instead of a post's
    author: you see an event iff its organiser is you or one of your connections,
    and the organiser is still active. Group **membership** is gated by the caller
    (as with ``visible_posts``); this applies only the connection prune, so each
    member sees a *partial* set of a group's events — their connections' events
    under a shared label — exactly as they see a partial set of its posts.

    A block deletes the ``Connection`` row (see ``BlockView``), so a blocked
    organiser's events fall out of ``connected_ids`` for free — no separate block
    check needed. Cancelled events stay visible (RSVP'd members need the
    tombstone); the caller's ``window`` decides upcoming/past/all.
    """
    if connected_ids is None:
        connected_ids = connected_user_ids(user)
    visible_organiser_ids = set(connected_ids) | {user.id}
    return (
        Event.objects.filter(
            group=group,
            organiser_id__in=visible_organiser_ids,
            organiser__is_active=True,
        )
        .select_related("organiser", "group")
    )


def can_view_event(user, event, connected_ids=None):
    """Whether ``user`` may see ``event`` — the yes/no form of ``visible_events``,
    in one place so the detail/vote/RSVP views can't drift from the list.

    Two gates, mirroring the group timeline: active **membership** of the event's
    group, **and** a connection to its (active) organiser (or being the organiser).
    A member not connected to the organiser gets a 404 — the event doesn't exist
    for them, exactly like one of the organiser's posts.
    """
    if not is_group_member(user, event.group_id):
        return False
    if not event.organiser.is_active:
        return False
    if connected_ids is None:
        connected_ids = connected_user_ids(user)
    return event.organiser_id == user.id or event.organiser_id in connected_ids


def can_manage_event(user, event):
    """Whether ``user`` may shape ``event`` — the organiser or a co-organiser
    (issue #419). The **one** copy of that rule: every organiser-only check in
    the event views (edit, polls, finalise, cancel, photo removal) asks this,
    so adding a co-organiser can't half-work because one view still compares
    ``organiser_id`` by hand.

    It answers *may manage*, not *may see* — callers have already passed the
    visibility gate (``_event_or_404`` / ``_poll_or_404``), which is what keeps
    a co-organiser who has since disconnected from the organiser out: they 404
    before they get here.
    """
    if event.organiser_id == user.id:
        return True
    return EventCoOrganiser.objects.filter(event=event, user=user).exists()


def can_view_event_photo(user, photo, connected_ids=None):
    """Whether ``user`` may see ``photo`` — the yes/no form of the album query in
    ``EventPhotosView.get`` / ``event_photo_previews``, so a route that acts on a
    single photo can't drift from the list it was picked out of.

    Two gates that **compose**, exactly as ``can_view_comment``'s do: the
    **event** must be visible (membership plus a connection to its organiser),
    *and* the photo must survive the album's own prune — its **uploader** must
    still be active and be the viewer or one of their connections. You can be
    able to see the event and still not see a given photo on it, which is the
    group timeline's behaviour two levels down, and it's why "can I see the
    event" is not a safe stand-in for "does this photo exist for me".
    """
    if connected_ids is None:
        connected_ids = connected_user_ids(user)
    if not photo.uploader.is_active:
        return False
    if photo.uploader_id != user.id and photo.uploader_id not in connected_ids:
        return False
    return can_view_event(user, photo.event, connected_ids=connected_ids)


def connection_status_annotation(user):
    """Annotate a User queryset with ``connection_status`` — the requesting
    user's relationship to each row, driving the Connect button:

    - ``"connected"``  — an accepted connection (either direction),
    - ``"requested"``  — you sent a request, awaiting their approval,
    - ``"incoming"``   — they sent a request, awaiting *your* approval,
    - ``"none"``       — no connection.
    """
    accepted = Connection.objects.filter(
        Q(requester=user, requestee=OuterRef("pk"))
        | Q(requester=OuterRef("pk"), requestee=user),
        status=ACCEPTED,
    )
    outgoing = Connection.objects.filter(
        requester=user, requestee=OuterRef("pk"), status=PENDING
    )
    incoming = Connection.objects.filter(
        requester=OuterRef("pk"), requestee=user, status=PENDING
    )
    return Case(
        When(Exists(accepted), then=Value("connected")),
        When(Exists(outgoing), then=Value("requested")),
        When(Exists(incoming), then=Value("incoming")),
        default=Value("none"),
    )


def build_visible_comment_tree(
    comments, visible_author_ids, root_id=None, viewer_id=None
):
    """Turn a flat list of a post's comments into the nested tree a viewer may
    see, pruning whole subtrees rooted at an author they can't see.

    ``visible_author_ids`` is the set of authors the viewer may see: themselves
    plus their (active) connections. Visibility rule (issue #12): a comment shows
    only if its author is in that set. Crucially, if a comment is hidden,
    everything **below** it is hidden too — even a reply from someone the viewer
    *is* connected with — so they never see half a conversation with invisible
    participants, and strangers can't be surfaced second-hand through a thread.

    Note the caller is expected to have already dropped comments by deactivated
    authors from ``comments`` (see ``PostCommentsView``); those then take their
    subtrees with them here too, since an orphaned reply is never reached from a
    root.

    **Deleted comments (issue #128) are kept only while they still hold
    something up.** A tombstone exists to stop a delete taking other people's
    replies with it, so one with no replies *this viewer can see* is carrying
    nothing and is dropped — it has no text to show, and an empty "comment
    deleted" row would be litter. Because the check runs per viewer, the same
    tombstone can be a placeholder for someone who sees the replies under it and
    invisible to someone who doesn't; that's the same per-viewer tree the
    connection prune already produces, applied to one more rule. It also means
    the row left behind when the last visible reply is later deleted needs no
    sweeping — it simply stops rendering.

    Each surviving comment gets a ``_visible_children`` list of its visible
    replies (read by the serializer). ``comments`` is assumed to arrive in the
    model's ``created_at, id`` order, which we preserve within each sibling set.

    ``root_id`` is where the walk starts: ``None`` for a post's whole thread (the
    usual call), or a comment id to build just that comment's visible replies —
    which is how ``CommentDetailView`` renders an edit response without a second
    copy of these rules.

    ``viewer_id`` keeps a comment of the viewer's own that we've hidden, so they
    see the notice about it. To everyone else it's a tombstone like any other.
    """
    children = defaultdict(list)
    for comment in comments:
        children[comment.parent_id].append(comment)

    def build(parent_id):
        nodes = []
        for comment in children.get(parent_id, []):
            if comment.author_id not in visible_author_ids:
                # Prune this node AND its whole subtree: don't recurse into it.
                continue
            # Recurse first: whether a tombstone survives depends on what's
            # under it once the rules above have been applied.
            comment._visible_children = build(comment.id)
            theirs_and_hidden = comment.hidden_at and comment.author_id == viewer_id
            if (
                comment.is_deleted
                and not comment._visible_children
                and not theirs_and_hidden
            ):
                continue
            nodes.append(comment)
        return nodes

    # ``root_id`` is None for a whole thread (the usual call) or a comment id to
    # build just that comment's visible replies — what the edit response needs.
    return build(root_id)


def comment_counts_for_posts(posts, viewer, visible_author_ids=None):
    """``{post_id: {"total": int, "new": int}}`` for a page of posts (issue #63).
    See ``_comment_counts``, which does the work for both kinds of thread.
    """
    return _comment_counts(posts, viewer, "post", visible_author_ids)


def comment_counts_for_events(events, viewer, visible_author_ids=None):
    """``{event_id: {"total": int, "new": int}}`` for a list of events.

    The event twin of ``comment_counts_for_posts``, and the *same* function
    underneath — the counting rules (subtree pruning, tombstones counting toward
    the total but never toward "new", your own comments never new) are
    properties of a comment tree, not of what it hangs off. A second copy would
    be a second place for the "new" definition to drift, and drift there is
    invisible: a wrong badge looks exactly like a right one.
    """
    return _comment_counts(events, viewer, "event", visible_author_ids)


# How many of an album's photos ride along on an event payload. Four fills the
# two-column grid both clients render on a timeline entry exactly twice over,
# and anything past it is reached through the lightbox (which fetches the album
# properly) or the event page. Kept here rather than in ``imaging`` because it's
# a payload-shape decision, not a limit on what may be uploaded.
EVENT_PHOTO_PREVIEW_COUNT = 4


def event_photo_previews(events, viewer, visible_uploader_ids=None):
    """``{event_id: {"photos": [EventPhoto, ...], "count": int}}`` for a page of
    events — the first few photos each one shows on a card, plus the album's
    full size, both **pruned to this viewer**.

    The prune is on ``uploader``, which is what makes an album per-viewer in the
    first place (see ``EventPhoto``): you see the organiser's photos and your
    connections', and a photo from someone you aren't connected to is neither
    shown nor counted. So ``count`` here is **not** the album's true size — and
    that's the point, unlike the poll/RSVP tallies on the same page, which are
    complete. The rule follows the thing being counted: a tally is a shared
    coordination number, a photo is authored content.

    **Two bounded queries, never a prefetch.** ``prefetch_related("photos")``
    would pull every row of every album on the page — up to
    ``MAX_PHOTOS_PER_EVENT`` × the page size — to render four tiles each. The
    window function asks the database for the first ``n`` per event instead, and
    a second aggregate gets the totals. Cost is then a function of the page
    size, not of how many photos the busiest album happens to hold, which is the
    same bargain ``_comment_counts`` strikes one function up.
    """
    event_ids = [e.id for e in events]
    if not event_ids:
        return {}

    if visible_uploader_ids is None:
        visible_uploader_ids = connected_user_ids(viewer) | {viewer.id}

    visible = EventPhoto.objects.filter(
        event_id__in=event_ids,
        uploader_id__in=visible_uploader_ids,
        # 🔒 Deactivating an account is the maintainer's takedown lever, and it
        # has to reach *everything* that account authored, not most of it — a
        # banned member's posts (``visible_posts``), comments
        # (``_comment_counts``) and events (``visible_events``) all drop out on
        # exactly this filter, so their photos do too. ``connected_user_ids``
        # doesn't check it, which is why every consumer of that set has to.
        uploader__is_active=True,
    )

    # The first N of each album. ``order_by`` inside the window must match the
    # model's ordering, or the "first four" here and the first page of
    # ``EventPhotosView`` would be different four photos.
    #
    # There is deliberately **no** ``.order_by()`` call on the queryset itself.
    # An empty one *clears* ``Meta.ordering``, which would leave the wrapping
    # subquery below with no ``ORDER BY`` at all — the rows would then come back
    # in whatever order the query plan felt like, and a preview tile's index
    # would stop matching the album's, so tapping the third tile could open a
    # different photo. Letting ``Meta.ordering`` stand is what keeps the two
    # queries agreeing.
    previews = defaultdict(list)
    windowed = visible.annotate(
        rank=Window(
            expression=RowNumber(),
            partition_by=[F("event_id")],
            order_by=["created_at", "id"],
        )
    ).select_related("uploader")
    # A window annotation can't be filtered in the same query (the database
    # computes it after WHERE), so the rank test goes in a wrapping subquery —
    # which is what ``filter`` on a QuerySet with a window expression compiles
    # to on Django 4.2+.
    for photo in windowed.filter(rank__lte=EVENT_PHOTO_PREVIEW_COUNT):
        previews[photo.event_id].append(photo)

    counts = {
        row["event_id"]: row["n"]
        for row in visible.values("event_id").annotate(n=Count("id"))
    }

    return {
        event_id: {
            "photos": previews.get(event_id, []),
            "count": counts.get(event_id, 0),
        }
        for event_id in event_ids
    }


def _comment_counts(targets, viewer, field, visible_author_ids=None):
    """``{target_id: {"total": int, "new": int}}`` for a page of posts or events.

    ``total`` is how many comments ``viewer`` would see if they expanded the
    thread; ``new`` is how many of those they haven't seen yet. Both honour the
    *exact* same pruning as the comment tree itself (``build_visible_comment_tree``)
    — a comment from a not-connected or deactivated author, and its whole subtree,
    is excluded — so the number next to *Comments* always matches what actually
    opens. (A plain ``COUNT`` can't do this: subtree pruning at arbitrary depth
    isn't expressible in one SQL filter, and a naive author-filtered count would
    over-count a connected author's reply that sits under a hidden parent.)

    Cost is bounded and independent of page size: **one** query loads every
    comment on the page's targets, one loads this viewer's last-seen markers, and
    the trees are built in Python — no per-target query. Fine at family scale
    (mirrors why the tree prune itself runs in Python, see the comment view).

    "New" = a visible comment authored by *someone else* with ``created_at`` after
    the viewer's ``PostCommentRead.last_seen_at`` for that target; a missing marker
    (thread never opened) makes every such comment new. Your own comments never
    count as new — you've self-evidently seen them — matching how ``ConversationRead``
    excludes your own messages from an unread count.

    ``visible_author_ids`` is the viewer's connections plus themselves (exactly
    ``visible_reactor_ids``); pass it in when the caller already has it — the
    post-serving views do, via ``ReactionContextMixin`` — to skip recomputing the
    connections query.

    ``field`` is ``"post"`` or ``"event"`` and is a **required** argument, not a
    default. Every filter below keys off it, and defaulting it to ``"post"``
    would make an event caller that forgot it return counts for the wrong
    thread rather than fail — the counts would simply be wrong, everywhere, and
    look fine.
    """
    target_ids = [t.id for t in targets]
    if not target_ids:
        return {}

    if visible_author_ids is None:
        visible_author_ids = connected_user_ids(viewer) | {viewer.id}

    id_field = f"{field}_id"
    # One query for all comments on the page. Drop deactivated authors up front,
    # exactly as PostCommentsView does, so a banned author's comment takes its
    # subtree with it here too. Only the fields the tree walk needs.
    comments_by_target = defaultdict(list)
    for comment in (
        Comment.objects.filter(
            **{f"{id_field}__in": target_ids}, author__is_active=True
        )
        # ``deleted_at`` is in the field list because the tree builder reads it
        # (issue #128) — deferring it would make every tombstone cost a query.
        .only("id", id_field, "parent_id", "author_id", "created_at", "deleted_at",
              "hidden_at")
    ):
        comments_by_target[getattr(comment, id_field)].append(comment)

    # One query for this viewer's last-seen markers across the page.
    last_seen = dict(
        PostCommentRead.objects.filter(
            user=viewer, **{f"{id_field}__in": target_ids}
        ).values_list(id_field, "last_seen_at")
    )

    def walk(nodes, seen_at):
        total = new = 0
        for node in nodes:
            total += 1
            # A surviving tombstone occupies a row in the thread, so it counts
            # toward the total — but it can never be *new*: there's nothing left
            # to read, and badging "1 new" for a comment that was written and
            # deleted between your visits would send you to an empty slot.
            if (
                not node.is_deleted
                and node.author_id != viewer.id
                and (seen_at is None or node.created_at > seen_at)
            ):
                new += 1
            sub_total, sub_new = walk(node._visible_children, seen_at)
            total += sub_total
            new += sub_new
        return total, new

    counts = {}
    for target_id in target_ids:
        tree = build_visible_comment_tree(
            comments_by_target.get(target_id, []),
            visible_author_ids,
            viewer_id=viewer.id,
        )
        total, new = walk(tree, last_seen.get(target_id))
        counts[target_id] = {"total": total, "new": new}
    return counts


class CommentCountMixin:
    """Attach ``comment_count`` / ``new_comment_count`` to a *page* of posts in
    one pass (issue #63), so a post-list endpoint carries the counts without
    firing a query per post.

    Computes the counts for exactly the paginated page (not the whole queryset),
    stashes them on the instance, and hands them to the serializer via context.
    Mixed into the feed, profile, and group timelines — every list that renders
    ``PostSerializer``. Combine with ``ReactionContextMixin`` (all three do) so
    the count pass reuses its memoised visible-author set instead of firing its
    own connections query.
    """

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["comment_counts"] = getattr(self, "_comment_counts", {})
        return context

    def list(self, request, *args, **kwargs):
        queryset = self.filter_queryset(self.get_queryset())
        page = self.paginate_queryset(queryset)
        posts = page if page is not None else list(queryset)
        # Reuse ReactionContextMixin's memoised set when present, so total/new
        # counts don't recompute the connections query the reaction pruning
        # already ran this request.
        get_visible = getattr(self, "visible_reactor_ids", None)
        visible_author_ids = get_visible() if get_visible else None
        self._comment_counts = comment_counts_for_posts(
            posts, request.user, visible_author_ids=visible_author_ids
        )
        serializer = self.get_serializer(posts, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)


@api_view(["GET"])
@permission_classes([AllowAny])
def hello(request):
    """Phase 0 smoke-test endpoint.

    Proves the frontend can reach the backend and the backend is alive.
    Returns a tiny JSON payload; no database or auth involved.
    """
    return Response(
        {
            "message": "Hello from the TimeLine backend 👋",
            "service": "backend",
            "time": timezone.now().isoformat(),
        }
    )


@api_view(["GET"])
def media_auth(request):
    """Authorization gate for uploaded media (Phase 7 security hardening).

    Uploaded photos and avatars are real friends'/family's images, so they must
    not be world-readable. In production they're served straight off disk by
    Caddy (fast), but Caddy asks *this* endpoint first via ``forward_auth`` on
    every ``/media/`` request — we return 204 only for a logged-in, **active**
    account, and Caddy serves the file only on that 2xx. Anything else (no
    cookie, expired/invalid token, a since-deactivated account) is a non-2xx
    here, so Caddy denies the file. Net effect: a media URL that leaks off the
    site (referrer header, shared link, someone's browser history) is useless to
    a logged-out stranger, and a banned member's saved URLs stop resolving.

    This is *authentication* gating: any logged-in member may fetch any media
    whose UUID filename they already hold. Full per-author connection gating
    (checking the viewer is connected to the photo's author) is a heavier,
    deferred step — see docs/reference/feed-and-posts.md. The unguessable UUID filename
    (``api/imaging.py``) remains a second layer underneath this.

    Relies on the default auth (JWT-in-cookie) + ``IsAuthenticated`` permission;
    ``get_user`` in SimpleJWT already rejects an inactive user's token, so no
    extra active-check is needed here. It's a safe GET, so no CSRF applies.

    Nobody may load what's under ``kept/`` (see ``hiding``). Caddy says which file
    was asked for in ``X-Forwarded-Uri``.
    """
    asked_for = unquote(urlsplit(request.headers.get("X-Forwarded-Uri", "")).path)
    if "kept" in asked_for.lower().split("/"):
        raise PermissionDenied()
    return Response(status=status.HTTP_204_NO_CONTENT)


@api_view(["GET"])
@permission_classes([AllowAny])
def healthz(request):
    """Liveness/readiness probe for uptime monitoring (Phase 7).

    A tiny public endpoint the on-box healthcheck timer curls every few minutes
    (``deploy/healthcheck.sh``): a 200 means the whole serving path is alive —
    Caddy routed the request, gunicorn answered, and the database is reachable.
    We deliberately run a trivial ``SELECT 1`` because "Django process up but
    Postgres down" is a real outage the monitor must catch; a bare "return 200"
    would report healthy while the site was actually broken.

    On a DB error we return **503** (not 500) so the check reads as "temporarily
    unavailable" rather than a code bug. The body is intentionally minimal — this
    is unauthenticated, so it must not leak version strings, hostnames, or counts.
    The running release is answered by ``version`` below instead, behind staff
    auth.
    """
    from django.db import connection

    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        return Response(
            {"status": "unhealthy"},
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return Response({"status": "ok"})


@api_view(["GET"])
@permission_classes([IsAdminUser])
def version(request):
    """Which release this backend container is actually running (issue #104).

    ``TIMELINE_VERSION`` is baked into the image at build time from the release
    tag, so this reports the *running code*, not what the repo or the registry
    happens to hold — which is the question nobody could answer during the
    2026-07-20 stall, when autodeploy skipped every deploy and the box served
    six-day-old code behind a healthy ``/api/healthz/``. Locally it reads
    ``"dev"``.

    **Staff-only on purpose.** It would have been a line in ``healthz``, but that
    probe is anonymous and deliberately leaks nothing; the app's source is
    public, so a version string tells a stranger exactly which fixed bugs this
    deployment still has. Behind ``IsAdminUser`` the maintainer can still answer
    it from a browser without SSH, which was the whole point.
    """
    return Response({"version": dj_settings.TIMELINE_VERSION})


class FeedView(CommentCountMixin, ReactionContextMixin, generics.ListAPIView):
    """The home timeline: your own posts plus everyone you're connected with.

    Strictly newest-first (Post's default ordering) — no ranking, ever. This is
    the whole point of TimeLine (see docs/SHARED.md). Paginated.

    ``?include_groups=1`` opts in to merging posts from groups you're a member of
    into the same chronological stream (still time-ordered — see ``feed_posts``).
    """

    serializer_class = PostSerializer

    def get_queryset(self):
        include_groups = parse_bool(
            self.request.query_params.get("include_groups")
        )
        return feed_posts(self.request.user, include_groups=include_groups)


def _new_post_audience(post):
    """The people who asked to be told when ``post``'s author posts, narrowed to
    those who may actually **see** this particular post (issue #382).

    Two filters, and it matters which one lives where.

    Here: the subscriptions themselves, plus **group membership** when the post
    went into a group. That second one is the half the notification choke-point
    cannot do for us — it gates on the connection, which a co-member you aren't
    connected with fails, but a *connected* follower who simply isn't in the
    group would sail through it and be told about a post they'd get a 404 for.
    One query for both, joined rather than intersected in Python — the same
    shape as ``_event_rsvp_audience`` below, which answers the same sort of
    question about an event's audience.

    Not here: the connection gate and the mute. ``create_notifications`` applies
    both, set-wise, to whatever it's handed (``_CONNECTION_GATED_KINDS`` /
    ``MUTABLE_KINDS``), so re-deriving them would be a second copy of the rule
    to keep in step. Between the two, the audience is precisely
    ``can_view_post`` — a follower who couldn't open the post is never told
    about it — and a test pins that equivalence rather than trusting the prose.
    """
    qs = User.objects.filter(
        post_subscriptions__followee_id=post.author_id, is_active=True
    )
    if post.group_id:
        qs = qs.filter(
            group_memberships__group_id=post.group_id,
            group_memberships__status=ACTIVE,
        )
    # ``distinct`` because the joins can multiply rows, and ``only`` because the
    # sole thing the caller reads is ``.id`` — no need to drag every column of
    # every follower across the wire to build a set of primary keys.
    return qs.distinct().only("id")


def notify_new_post(post, connected_ids=None):
    """Tell this author's followers they posted (issue #382).

    **Bulk, not a loop**, for the reason ``EventPhotosView`` spells out: the
    per-recipient path costs about seven statements each and this runs in the
    same request that may have just decoded and re-encoded ten photos on one
    worker. ``create_notifications`` applies the identical rules set-wise.

    ``connected_ids`` is the **author's** accepted-connection set, threaded in
    by a caller that already has it so the choke-point doesn't scan
    ``Connection`` a second time in one request — the same hand-off
    ``EventPhotosView`` makes. Pass the author's set or nothing; anyone else's
    would silently widen the gate.

    **Never raises.** The post is committed by the time this runs, so letting a
    failed fan-out out of here would 500 a request whose post exists and is
    already in the author's feed — and the natural response to that is to press
    Post again, which is how one post becomes two. A notification nobody gets is
    a much smaller wrong than a duplicate post, and a logged error is what lets
    the maintainer notice a genuinely broken fan-out. Same trade, and the same
    idiom, as ``accounts.views._deliver_code``.

    Called only from ``PostCreateView`` — publishing is the event. Editing a
    post deliberately notifies nobody: nobody followed you to be told you fixed
    a typo, and a kind that fired on ``PATCH`` would make an edit a way to buzz
    a phone repeatedly.
    """
    try:
        notifications.create_notifications(
            _new_post_audience(post),
            post.author,
            Notification.Kind.NEW_POST,
            post=post,
            connected_ids=connected_ids,
        )
    except Exception:  # pragma: no cover - defensive; DB/transient failure
        logger.exception(
            "Could not notify followers about post %s", post.pk
        )


class PostCreateView(ReactionContextMixin, generics.CreateAPIView):
    """Create a post as the logged-in user, optionally with photos.

    Accepts JSON (text only) or multipart (text + repeated ``images`` files).
    Every uploaded file is validated + downscaled + metadata-stripped by
    ``api.imaging.process_image`` *before* anything is written, so a bad file
    400s without creating a half-post, and no EXIF/GPS reaches storage. A post
    must have text or at least one photo.

    An optional ``group`` id posts into that group's timeline instead of the
    personal one — but only if the author is an active member of it (403
    otherwise, 404 if the group is unknown). No ``group`` is the original
    personal-post behaviour, unchanged.
    """

    serializer_class = PostSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # Optional group target: you can only post into a group you belong to.
        group = None
        group_id = request.data.get("group")
        # `""` is how a multipart form spells "no group" (a blank select), so it
        # means absent rather than malformed. Anything else present is an id and
        # is held to being one: letting a falsy-but-present value fall through
        # would post into the connections feed something meant for a group.
        if group_id not in (None, ""):
            group_id = _int_id(group_id, "group")
            # 404 (not 403) for both an unknown group and one you're not a member
            # of, so posting can't be used to probe which private groups exist —
            # the same non-member-gets-404 discipline as every other group
            # endpoint (see the phase doc's privacy note).
            group = get_object_or_404(Group, pk=group_id)
            if not is_group_member(request.user, group.id):
                raise NotFound()

        files = request.FILES.getlist("images")
        text = serializer.validated_data.get("text", "")
        if not text and not files:
            raise ValidationError(
                {"detail": "A post needs some text or at least one photo."}
            )
        if len(files) > MAX_IMAGES_PER_POST:
            raise ValidationError(
                {"images": f"A post can have at most {MAX_IMAGES_PER_POST} photos."}
            )
        limits.spend(request.user, "posts")
        if files:
            limits.start_photos(request.user, len(files))

        # Process every file up front: if any is invalid we bail here (400)
        # before creating the post, so there's never an orphaned text row. Name
        # the offending photo in the error — in a batch of 10 an opaque "too
        # large"/"not a valid image" leaves the user guessing which one to drop.
        processed = []
        for f in files:
            try:
                processed.append(
                    process_image(
                        f,
                        max_edge=POST_IMAGE_MAX_EDGE,
                        thumb_edge=POST_THUMB_EDGE,
                    )
                )
            except ValidationError as exc:
                detail = exc.detail
                msg = detail[0] if isinstance(detail, list) else detail
                raise ValidationError({"images": f"{f.name}: {msg}"}) from exc
        if processed:
            limits.check_storage(request.user, sum(p["size"] for p in processed))

        with transaction.atomic():
            # Author comes from the session, never the request body; group is the
            # membership-checked target above (or None for a personal post).
            post = serializer.save(author=request.user, group=group)
            for item in processed:
                image = PostImage(
                    post=post,
                    width=item["width"],
                    height=item["height"],
                    size=item["size"],
                )
                image.image.save(
                    f"image{item['ext']}", item["image"], save=False
                )
                image.thumbnail.save(
                    f"thumb{item['ext']}", item["thumbnail"], save=False
                )
                image.save()

        # Tell anyone who follows this author (#382) — after the commit, like
        # every other fan-out in this file, so nobody is notified about a post
        # that didn't survive. The audience is narrowed to people who can see
        # the post; the connection gate and the per-kind mute are applied inside
        # the choke-point. See ``notify_new_post``, which cannot raise.
        #
        # ``visible_reactor_ids`` is this request's memoised set, already
        # computed by ``ReactionContextMixin`` for the serializer at the top of
        # this method — so threading it here costs nothing and saves the
        # choke-point a second scan of ``Connection`` in the same request. It's
        # the author's connections **plus the author**, so the author is
        # subtracted back out: ``create_notifications`` asks for exactly the
        # actor's set, and handing it something else — even something harmless
        # — is how the "anyone else's would silently widen the gate" warning in
        # its docstring eventually comes true.
        notify_new_post(
            post, connected_ids=self.visible_reactor_ids() - {request.user.id}
        )

        # Re-serialize so the response carries the created images (with URLs).
        out = self.get_serializer(post)
        headers = self.get_success_headers(out.data)
        return Response(
            out.data, status=status.HTTP_201_CREATED, headers=headers
        )


class PostDetailView(ReactionContextMixin, generics.RetrieveUpdateDestroyAPIView):
    """A single post by id (``GET``), plus owner-only edit (``PATCH``) and delete
    (``DELETE``) — all on ``/api/posts/<pk>/``.

    **GET** backs the ``/p/:id`` permalink page, which a notification deep-links to
    so you can open a thread straight to the reply you were notified about — even
    one 20 replies deep, or on a post that isn't on the first page of any feed.
    Fetching the post by id (rather than hoping it's already loaded in some list)
    is the only way that's reliable.

    Same private-by-default gate as every other post surface: ``can_view_post``
    (connection gate, plus active membership for a group post). A post you can't
    see is a 404 — existence isn't leaked, matching the feed/comments/reactions.
    The comment *tree* still comes from ``PostCommentsView``; this returns just the
    post (with its pruned reaction summary, via ``ReactionContextMixin``).

    **Edit / delete (issue #62)** are owner-only and share the same route:

    - **PATCH** updates the post's **text** (v1 scope — adding/removing photos is
      deliberately out of scope) and stamps ``edited_at`` so the feed can show a
      quiet "· edited" marker. Silently changing content others have already read
      would be a trust problem, so the marker isn't optional.
    - **DELETE** removes the post; the model's CASCADE relations take its images,
      comments (and replies), reactions, reports and notifications with it.

    The mutation gate mirrors ``GroupDetailView``: a post you can't see is a 404
    (existence hidden), a post you *can* see but don't own is a 403 — the owner
    check never leaks a hidden post's existence. ``PUT`` is disallowed (405); a
    partial ``PATCH`` is the only edit shape (text is the sole writable field).
    """

    serializer_class = PostSerializer

    def get_serializer_context(self):
        # The permalink (and a PATCH response) render PostSerializer too, so they
        # need the comment counts (issue #63). Both GET and PATCH/DELETE go
        # through _fetch_post, which stashes the single post's counts here.
        context = super().get_serializer_context()
        context["comment_counts"] = getattr(self, "_comment_counts", {})
        return context

    def _fetch_post(self):
        post = get_object_or_404(
            Post.objects.select_related("author", "group").prefetch_related(
                "images", "reactions"
            ),
            pk=self.kwargs["pk"],
        )
        self._comment_counts = comment_counts_for_posts(
            [post], self.request.user, visible_author_ids=self.visible_reactor_ids()
        )
        return post

    def get_object(self):
        post = self._fetch_post()
        if not can_view_post(self.request.user, post):
            raise NotFound()
        # Viewing is seeing — see notifications.see_post_notifications. Safe in
        # get_object because only GET reaches it; PATCH/DELETE gate through
        # _owned_object.
        notifications.see_post_notifications(self.request.user, post)
        return post

    def _owned_object(self):
        """The post, gated for a mutation.

        The author may always edit or delete **their own** post — even a group
        post they've since left the group of (their content stays theirs to
        remove; gating on ``can_view_post`` would 404 them out of their own
        post). For anyone else the same existence-hiding wall as GET applies: a
        post you can't see is 404 (no leak), one you can see but don't own is 403.
        """
        post = self._fetch_post()
        if post.author_id == self.request.user.id:
            return post
        if not can_view_post(self.request.user, post):
            raise NotFound()
        raise PermissionDenied("You can only edit or delete your own posts.")

    def put(self, request, *args, **kwargs):
        # Only a partial text edit is supported — text is the sole writable field,
        # so a full-replace PUT has no meaning here.
        raise MethodNotAllowed("PUT")

    @transaction.atomic
    def patch(self, request, *args, **kwargs):
        post = self._owned_object()
        lock_row(post)
        if post.hidden_at:
            raise ValidationError({"detail": "We removed this post, so it can't be edited."})
        serializer = self.get_serializer(post, data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        new_text = serializer.validated_data.get("text", post.text)
        # A no-op save (text unchanged, or an empty body) must NOT mark the post
        # "edited" — the marker means the content really changed. Return the post
        # as-is without stamping.
        if new_text == post.text:
            return Response(self.get_serializer(post).data)
        # Text-only edit: the post must still have text or at least one photo,
        # mirroring the create rule (a post can't be emptied to nothing).
        if not new_text and not post.images.exists():
            raise ValidationError(
                {"detail": "A post needs some text or at least one photo."}
            )
        # edited_at is read-only from the body; stamp it here on a real edit.
        serializer.save(edited_at=timezone.now())
        return Response(serializer.data)

    def delete(self, request, *args, **kwargs):
        post = self._owned_object()
        # Cascades to the image rows; their JPEGs are swept off storage by the
        # post_delete receiver in api/media_cleanup.py, once this commits.
        post.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class UserPostsView(CommentCountMixin, ReactionContextMixin, generics.ListAPIView):
    """One person's own posts, newest-first — drives the profile page.

    Private-by-default: you only see a user's posts if it's you, or you're
    connected. Otherwise the list is empty (the profile page explains why and
    offers a Connect button).
    """

    serializer_class = PostSerializer

    def get_queryset(self):
        # 404 for someone whose profile you can't open rather than a silently
        # empty list; visible_posts then applies the shared private-by-default
        # gate (their posts if we're allowed to see them, otherwise nothing).
        author = viewable_person_or_404(self.request.user, self.kwargs["pk"])
        return visible_posts(self.request.user, author=author)


class UserListView(generics.ListAPIView):
    """People you're connected with, or have a request open with either way.

    Not a member directory: to find someone new, see ``PeopleSearchView`` and
    ``InviteDetailView``.

    - ``?filter=connected`` — only your connections (the People hub's
      **Connections** tab, and the message and group pickers),
    - ``?filter=discover`` — only open requests. Nothing current asks for this,
      but app version 1.0 does for its Discover tab, so it has to keep answering.
    """

    serializer_class = UserListSerializer

    def get_queryset(self):
        user = self.request.user
        qs = (
            User.objects.filter(is_active=True)
            .annotate(connection_status=connection_status_annotation(user))
            .exclude(connection_status="none")
            .order_by("first_name", "last_name", "email")
        )
        filter_ = self.request.query_params.get("filter")
        if filter_ == "connected":
            qs = qs.filter(connection_status="connected")
        elif filter_ == "discover":
            qs = qs.exclude(connection_status="connected")
        return qs


class UserDetailView(generics.RetrieveAPIView):
    """One person's details, for the profile header. A 404 unless you have a
    reason to know them: see ``viewable_people``."""

    serializer_class = UserListSerializer

    def get_queryset(self):
        user = self.request.user
        return viewable_people(user).annotate(
            connection_status=connection_status_annotation(user),
            # Whether *you* have blocked this person, so the profile can offer
            # Unblock and hide the Message button. (A block severs any
            # connection, so "connected" already implies "not blocked".)
            is_blocked=Exists(
                Block.objects.filter(
                    blocker=user, blocked=OuterRef("pk")
                )
            ),
            # Whether *you* have asked to be notified when this person posts
            # (#382), so the profile can render Follow vs Following without a
            # second round trip. Annotated here and not on ``UserListView``:
            # the toggle exists on profiles only, so the people lists would be
            # paying for an EXISTS per row to render a control they don't have.
            is_following=Exists(
                PostNotificationSubscription.objects.filter(
                    follower=user, followee=OuterRef("pk")
                )
            ),
        )


# How many same-named people one search returns. Names aren't unique, but this
# many matches already means the invite link is the better way to find someone.
PEOPLE_SEARCH_MAX = 10


def findable_people(user):
    """Active members ``user`` could be shown when looking for someone new:
    everyone but themselves and anyone blocked, in either direction."""
    return (
        User.objects.filter(is_active=True)
        .exclude(pk=user.pk)
        .exclude(pk__in=Block.objects.filter(blocker=user).values("blocked"))
        .exclude(pk__in=Block.objects.filter(blocked=user).values("blocker"))
        .annotate(connection_status=connection_status_annotation(user))
    )


class PeopleSearchView(APIView):
    """Find someone by their full name: ``GET /users/search/?q=Ada Lovelace``.

    For finding a person you already know, not for browsing. So it matches the
    **whole** name (ignoring case and extra spaces) and never a fragment: a
    prefix search would let anyone read out the membership a letter at a time.
    A single word therefore finds nothing, and the clients ask for both names.

    People who turned ``findable_by_name`` off never appear, nor does anyone on
    either side of a block. Results carry names only (``UserListSerializer``).
    """

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "people_search"

    def get(self, request):
        # NUL is valid in a query string and an error in Postgres.
        words = request.query_params.get("q", "").replace("\x00", "").split()
        if len(words) < 2:
            return Response({"results": []})
        people = (
            findable_people(request.user)
            .filter(findable_by_name=True)
            .annotate(full_name=Concat("first_name", Value(" "), "last_name"))
            .filter(full_name__iexact=" ".join(words))
            .order_by("pk")[:PEOPLE_SEARCH_MAX]
        )
        remember_found(request.user, [person.pk for person in people])
        return Response(
            {
                "results": UserListSerializer(
                    people, many=True, context={"request": request}
                ).data
            }
        )


class InviteLinkView(APIView):
    """Your own invite code: GET returns it (creating it the first time), POST
    replaces it, which stops every link and QR code you've already shared,
    including for anyone who opened one but hasn't asked to connect.

    Only the code is returned. The clients build the ``/i/<code>`` address.
    """

    def get(self, request):
        # Filtering on NULL means two first visits at once can't each hand out a
        # code and leave one of them dead: the second write matches no row.
        User.objects.filter(pk=request.user.pk, invite_code=None).update(
            invite_code=secrets.token_urlsafe(16)
        )
        request.user.refresh_from_db(fields=["invite_code"])
        return Response({"code": request.user.invite_code})

    def post(self, request):
        code = secrets.token_urlsafe(16)
        User.objects.filter(pk=request.user.pk).update(invite_code=code)
        ProfileAccess.objects.filter(person=request.user).delete()
        return Response({"code": code})


class InviteDetailView(APIView):
    """Who an invite link belongs to: ``GET /invites/<code>/``.

    **Opening a link connects nobody.** It answers with the person's name and
    your connection status, so you can check it's who you meant and then *ask*
    to connect. Links get forwarded and QR codes get photographed, so the other
    person still approves.

    Members only. A wrong, reset or deactivated code and a block in either
    direction are all the same 404. Your own link works, so you can check it.
    """

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "invite_open"

    def get(self, request, code):
        if "\x00" in code:
            raise NotFound()
        if request.user.invite_code == code:
            person = request.user
            person.connection_status = "none"
        else:
            person = get_object_or_404(
                findable_people(request.user), invite_code=code
            )
            remember_found(request.user, [person.pk])
        return Response(
            UserListSerializer(person, context={"request": request}).data
        )


def drop_post_subscriptions(user, other):
    """Delete the follow rows **in both directions** between two people (#382).

    Leaving them dormant would mean that reconnecting months later silently
    resumed pushes neither person had re-consented to, which is precisely the
    kind of quiet resurrection a privacy-first app shouldn't have. Following is
    cheap to re-establish and its absence is the safe state, so it goes with the
    connection.

    Both directions because a connection ending is symmetric even though a
    follow isn't: whoever pressed disconnect, neither of them is entitled to be
    notified about the other any more.
    """
    PostNotificationSubscription.objects.filter(
        Q(follower=user, followee=other) | Q(follower=other, followee=user)
    ).delete()


def end_connection(user, other, when):
    """Everything that has to happen when an **accepted or pending connection
    ends** between two people — the one copy of a four-step sequence.

    Two callers reach it, and they are the two ways a connection dies:
    ``ConnectView.delete`` (disconnect, or withdraw a request) and
    ``BlockView.post`` (blocking severs the connection too). Both must run this
    **inside their own transaction**, because the block also writes a ``Block``
    row that has to land or not land with it.

    The order is load-bearing and is why this is one function rather than four
    lines repeated:

    1. ``sever_shared_chats`` **before** the delete — it needs the ``Connection``
       row still there, and it closes the initiator's interval (see its
       docstring).
    2. Delete the ``Connection`` itself, in either direction: the row is the
       unordered pair, so both ``Q``s are needed whoever asked whom.
    3. Drop the follow subscriptions riding on it (#382), and any
       **co-organiser seat** either holds on the other's events (#419) — a
       seat rests on being in the organiser's audience, and a seat left behind
       would vanish from the organiser's list (it's name-gated) while quietly
       coming back to life if the two ever reconnected.
    4. ``promote_participants`` **after** the delete, deferred for the reason
       ``sever_shared_chats`` explains.

    Returns nothing; the callers had no use for the conversations afterwards.

    **Rejecting a connection request does not come through here**, and that is
    correct rather than an omission: ``ConnectionRequestActionView`` only ever
    deletes a still-``pending`` row, which shares no chats to sever and can
    carry no subscription (``FollowView`` requires an *accepted* connection). It
    deletes the row directly so its request notification cascades away with it.
    """
    convos = sever_shared_chats(user, other, when)
    Connection.objects.filter(
        Q(requester=user, requestee=other)
        | Q(requester=other, requestee=user)
    ).delete()
    drop_post_subscriptions(user, other)
    EventCoOrganiser.objects.filter(
        Q(user=user, event__organiser=other)
        | Q(user=other, event__organiser=user)
    ).delete()
    for convo in convos:
        promote_participants(convo, when)


class ConnectView(APIView):
    """Request a connection (POST) or disconnect / cancel a request (DELETE)
    with the user at ``/users/<pk>/connect/``.

    Accounts are private: POST creates a **pending** request that the other
    person must approve before either of you sees the other's posts — it grants
    nothing on its own. **Except** when they've *already* requested you: then the
    mutual intent is clear, so POST accepts the existing request instead of
    creating a competing row (which the one-row-per-pair constraint would reject
    anyway). Both verbs are idempotent. You can't connect with yourself (400) or
    someone whose profile you can't open (404, see ``viewable_people``). DELETE
    removes the row whatever its status, so it cancels a pending request or ends
    an accepted connection.
    """

    def _existing(self, user, target):
        return Connection.objects.filter(
            Q(requester=user, requestee=target)
            | Q(requester=target, requestee=user)
        ).first()

    def post(self, request, pk):
        target = viewable_person_or_404(request.user, pk)
        if target == request.user:
            return Response(
                {"detail": "You can't connect with yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # A block bars (re)connecting — the explicit cut is meant to stick until
        # the blocker lifts it (Phase 5). If *they* blocked *you*, the lookup
        # above has already 404ed.
        if is_blocked_between(request.user, target):
            return Response(
                {"detail": "You can't connect with this person."},
                status=status.HTTP_403_FORBIDDEN,
            )
        existing = self._existing(request.user, target)
        if existing is None:
            # Only a new request counts. Answering one never does.
            if RejectedRequest.objects.filter(
                requester=request.user,
                requestee=target,
                expires_at__gt=timezone.now(),
            ).exists():
                raise PermissionDenied(
                    "You've already asked to connect. "
                    "They can still send you a request."
                )
            limits.check_waiting_requests(request.user)
            limits.spend(request.user, "requests")
            try:
                # Own savepoint so a lost race rolls back just this insert, not
                # the whole request transaction (which ATOMIC_REQUESTS may wrap).
                with transaction.atomic():
                    connection = Connection.objects.create(
                        requester=request.user, requestee=target
                    )
                    # Asking someone you once turned down lets them ask you.
                    RejectedRequest.objects.filter(
                        requester=target, requestee=request.user
                    ).delete()
            except IntegrityError:
                # A reciprocal request landed between our read and our write;
                # the one-row-per-pair constraint rejected this insert. Re-read
                # and fall through to resolve it (their pending row → accept).
                existing = self._existing(request.user, target)
                if existing is None:
                    raise
            else:
                # Notify the addressee that someone wants to connect (Phase 8).
                notifications.create_notification(
                    recipient=target,
                    actor=request.user,
                    kind=Notification.Kind.CONNECTION_REQUEST,
                    connection=connection,
                )
                return Response(
                    {
                        "detail": "Request sent.",
                        "connection_status": "requested",
                    },
                    status=status.HTTP_201_CREATED,
                )
        if existing.status == ACCEPTED:
            return Response(
                {
                    "detail": "Already connected.",
                    "connection_status": "connected",
                },
                status=status.HTTP_200_OK,
            )
        # A pending request already exists between the two of you.
        if existing.requestee_id == request.user.id:
            # They asked you first — approving it connects you both now.
            existing.status = ACCEPTED
            existing.save(update_fields=["status"])
            promote_shared_chats(existing.requester, existing.requestee, timezone.now())
            # Approving here resolves *their* request notification to you, and
            # tells the requester you accepted (Phase 8).
            notifications.address_connection_request(request.user, existing)
            notifications.create_notification(
                recipient=existing.requester,
                actor=request.user,
                kind=Notification.Kind.CONNECTION_ACCEPTED,
                connection=existing,
            )
            return Response(
                {"detail": "Connected.", "connection_status": "connected"},
                status=status.HTTP_200_OK,
            )
        # You'd already requested them; nothing to do (idempotent).
        return Response(
            {
                "detail": "Request already sent.",
                "connection_status": "requested",
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        target = viewable_person_or_404(request.user, pk)
        now = timezone.now()
        with transaction.atomic():
            remember_ended(request.user, target)
            if Connection.objects.filter(
                requester=target, requestee=request.user, status=PENDING
            ).exists():
                remember_rejected(target, request.user)
            # Severing shared chats, deleting the row, dropping any follow that
            # rode on it, and re-promoting — in that order, for reasons that
            # live in ``end_connection``.
            end_connection(request.user, target, now)
        return Response(
            {"detail": "Removed.", "connection_status": "none"},
            status=status.HTTP_200_OK,
        )


class FollowView(APIView):
    """Ask to be notified when someone posts (POST), or stop (DELETE), at
    ``/users/<pk>/follow/`` — issue #382.

    **This is not a second relationship, and the URL's word is the user's word,
    not the model's.** A follow grants nothing: you can already see every post
    this person writes, because you're connected — that's the precondition for
    following them, not something following gives you. All it changes is
    whether their next post also reaches your activity centre and your phone.
    See ``PostNotificationSubscription`` for why that distinction is worth
    keeping in the code as well as the docs.

    POST is refused unless you're **currently connected** (400). That gate is
    re-applied at send time inside the notification choke-point, so the check
    here is about giving an honest answer to a button press rather than about
    security — a subscription that outlived its connection would notify nobody
    either way.

    Both verbs are **idempotent** — following twice is following, unfollowing
    something you don't follow is fine — because this is a toggle and a
    double-tap or a retried request must not be an error. Shaped like
    ``BlockView`` rather than ``ConnectView``: there's no pending state and no
    second party to wait for, so there is nothing for a 201 to mean that 200 and
    ``is_following`` don't already say.
    """

    def post(self, request, pk):
        target = viewable_person_or_404(request.user, pk)
        if target == request.user:
            return Response(
                {"detail": "You can't follow yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        # Belt-and-braces: a block deletes the ``Connection`` row outright
        # (``BlockView.post``), so a blocked pair already fails the connection
        # check below. Kept explicit because it's the check that would still be
        # right if that ever stopped being true, and because "You can't follow
        # this person" is the honest answer to a block, where "you're not
        # connected" would invite them to go and connect — the same wording
        # ``ConnectView`` gives for the same situation.
        if is_blocked_between(request.user, target):
            return Response(
                {"detail": "You can't follow this person."},
                status=status.HTTP_403_FORBIDDEN,
            )
        # **The check and the insert are one transaction, holding a lock on the
        # `Connection` row**, and that is not belt-and-braces — it is the only
        # thing standing between this feature and the "quiet resurrection" its
        # model docstring promises can't happen.
        #
        # Without the lock: A presses Follow and the connection check passes; B
        # presses Disconnect, whose ``end_connection`` deletes the row and drops
        # the subscriptions — finding none, because A's insert hasn't happened
        # yet — and commits; A's insert then lands. The result is a subscription
        # with no connection behind it. The send-time gate keeps it silent, so
        # nothing looks wrong, until the two reconnect months later and the gate
        # starts passing: A is now pushed about everything B writes, having
        # never asked for it after the disconnect. The row is invisible in the
        # UI as well, because ``is_following`` renders only for a connection.
        #
        # ``select_for_update`` closes it from both sides. If we get the lock
        # first, B's delete blocks until we commit, and ``drop_post_subscriptions``
        # — which runs *after* the delete inside ``end_connection`` — then sees
        # our row and removes it. If B gets there first, the row is gone by the
        # time we look and this is a plain 400. Re-checking after the insert
        # would not do: under READ COMMITTED our re-read still sees B's
        # not-yet-committed delete as a live row.
        with transaction.atomic():
            # ``.first()`` rather than ``.exists()``: the row itself has to be
            # selected for the ``FOR UPDATE`` to lock anything.
            connected = (
                Connection.objects.select_for_update()
                .filter(
                    Q(requester=request.user, requestee=target)
                    | Q(requester=target, requestee=request.user),
                    status=ACCEPTED,
                )
                .first()
            )
            if connected is None:
                return Response(
                    {
                        "detail": (
                            "You can only follow people you're connected with."
                        )
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            # ``get_or_create`` rather than ``create``: it takes its own
            # savepoint and re-reads on the unique-constraint violation, so two
            # taps racing each other resolve to one row instead of a 500.
            PostNotificationSubscription.objects.get_or_create(
                follower=request.user, followee=target
            )
        return Response(
            {"detail": "Following.", "is_following": True},
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        # Delete first and look the person up only if there was nothing to
        # delete, like ``BlockView.delete``: withdrawing your own subscription is
        # cleanup, and it must not be blocked by the other account having been
        # deactivated in the meantime.
        deleted, _ = PostNotificationSubscription.objects.filter(
            follower=request.user, followee_id=pk
        ).delete()
        if not deleted:
            viewable_person_or_404(request.user, pk)
        return Response(
            {"detail": "Unfollowed.", "is_following": False},
            status=status.HTTP_200_OK,
        )


class ConnectionRequestListView(generics.ListAPIView):
    """Incoming connection requests: people who've asked to connect with *you*
    and are waiting on your approval."""

    serializer_class = ConnectionRequestSerializer

    def get_queryset(self):
        return (
            Connection.objects.filter(
                requestee=self.request.user, status=PENDING
            )
            .select_related("requester")
            .order_by("-created_at")
        )


class ConnectionRequestActionView(APIView):
    """Approve (make the connection mutual) or reject (delete the request) an
    incoming connection request. Wired to two URLs via ``.as_view(action=...)``:
    ``/connection-requests/<pk>/approve/`` and ``.../reject/``.

    Only the requestee may act on it: the row must have ``requestee == you`` and
    still be pending, else 404 (we don't reveal requests addressed to others).
    """

    # Set per-URL by as_view(action="approve"|"reject").
    action = None

    def post(self, request, pk):
        connection = get_object_or_404(
            Connection, pk=pk, requestee=request.user, status=PENDING
        )
        if self.action == "approve":
            connection.status = ACCEPTED
            connection.save(update_fields=["status"])
            promote_shared_chats(connection.requester, connection.requestee, timezone.now())
            # Resolve the request notification we're acting on, and notify the
            # requester that we accepted (Phase 8). Rejecting instead deletes the
            # Connection, which cascade-deletes its request notification.
            notifications.address_connection_request(request.user, connection)
            notifications.create_notification(
                recipient=connection.requester,
                actor=request.user,
                kind=Notification.Kind.CONNECTION_ACCEPTED,
                connection=connection,
            )
            return Response({"detail": "Approved."}, status=status.HTTP_200_OK)
        # Turning someone down is when you're most likely to want to block them.
        with transaction.atomic():
            remember_ended(request.user, connection.requester)
            remember_rejected(connection.requester, request.user)
            connection.delete()
        return Response({"detail": "Rejected."}, status=status.HTTP_200_OK)


class BaseCommentsView(APIView):
    """The comment tree for one thing (GET) and adding a comment/reply (POST).

    Subclassed twice — for a **post** (``/posts/<pk>/comments/``) and for a
    group **event** (``/events/<pk>/comments/``). Everything about a thread is
    identical between the two: the connection prune, the tombstone rules, the
    reply-target check, the last-seen marker, the notification-seen sweep. Only
    three things differ, and each is a hook below: which gate decides you can
    reach the thread at all, which field the comment hangs off, and who gets
    told when a top-level comment arrives.

    **The prune is the same rule in both cases** — a not-connected author's
    comment and its whole subtree are omitted server-side, so hidden content
    never reaches the client. What differs is only the gate on the *target*:

    - **Personal post** (no group): visible if you're its author or connected
      with them — else 404.
    - **Group post**: you must be an active **member** of the group *and* (as on
      the group timeline) connected with the post's author — else 404. Inside a
      group you only see comments from members you're connected with, matching
      the connection-gated timeline; a co-member you don't know (or have blocked)
      stays hidden.
    - **Event**: active membership of its group **and** a connection to its
      organiser (``can_view_event``) — else 404, exactly as the event detail
      answers. The comment prune then runs on top, so you can be able to see the
      event and still not see a given comment on it.

    POST adds a comment, or a reply when ``parent`` is given; the author is taken
    from the session, never the body. **``parent`` is held to the same prune the
    GET applies** (issue #211) — you may only reply to a comment your own tree
    would have shown you — so the connection boundary gates writing as well as
    reading. Unknown id, wrong target and invisible parent all answer with the
    one ``PARENT_UNAVAILABLE`` sentence; see it for why they must be identical.
    """

    #: ``"post"`` or ``"event"`` — the ``Comment`` / ``PostCommentRead`` field
    #: this thread hangs off. Every filter and every write below keys off it.
    target_field = None

    def _get_target_or_404(self, request, pk):
        """Return ``(target, connected_ids)`` the requester may see + comment on,
        or 404. ``connected_ids`` comes back so GET can prune the tree without a
        second query."""
        raise NotImplementedError

    def _see_notifications(self, request, target):
        """Mark unread notifications about this target as seen — opening the
        thread is reading them."""
        raise NotImplementedError

    def _notify_top_level(self, request, target, comment):
        """Tell whoever owns ``target`` that someone commented on it."""
        raise NotImplementedError

    def get(self, request, pk):
        target, connected_ids = self._get_target_or_404(request, pk)
        # Opening the thread is the "seen" event (issue #63): stamp the viewer's
        # last-seen marker to now, which clears the target's "N new" count on
        # their next load. Consistent with how opening a conversation clears its
        # unread badge — seen is thread-level, not per-comment. Cheap upsert; the
        # GET already fires only on a deliberate open, so no extra round-trip.
        now = timezone.now()
        target_kwargs = {self.target_field: target}
        try:
            PostCommentRead.objects.update_or_create(
                **target_kwargs,
                user=request.user,
                defaults={"last_seen_at": now},
            )
        except IntegrityError:
            # Two near-simultaneous opens (double-click / duplicate tab) can both
            # miss the row and race to INSERT; the loser hits the unique (target,
            # user) constraint. Fall back to a plain UPDATE of the row the winner
            # just created — the timestamps are within milliseconds either way.
            PostCommentRead.objects.filter(
                **target_kwargs, user=request.user
            ).update(last_seen_at=now)
        # The same seen event, applied to the activity centre.
        self._see_notifications(request, target)
        # Drop comments by deactivated (banned) authors before building the
        # tree, so a banned member's comments vanish just like their posts do —
        # and their replies go with them (an orphaned reply is never reached).
        comments = list(
            target.comments.select_related("author")
            .prefetch_related("reactions")
            .filter(author__is_active=True)
        )
        # Prune to the viewer's connections (plus themselves) — the same rule for
        # personal posts, group posts and events. Reactions on those comments
        # prune to the very same set, so it's passed straight into the context.
        visible_author_ids = connected_ids | {request.user.id}
        tree = build_visible_comment_tree(
            comments, visible_author_ids, viewer_id=request.user.id
        )
        data = CommentSerializer(
            tree,
            many=True,
            context={
                "request": request,
                "visible_reactor_ids": visible_author_ids,
            },
        ).data
        return Response(data)

    def post(self, request, pk):
        target, connected_ids = self._get_target_or_404(request, pk)
        serializer = CommentCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        parent = serializer.validated_data.get("parent")
        if parent is not None and (
            # A reply must be on *this* thread. Read through the parent's own
            # target field, so a post comment can't be named as the parent of an
            # event comment or the reverse — the two id spaces are shared, and
            # comparing only ``post_id`` would let an event's ``pk`` match a
            # different post's comment by coincidence of numbering.
            getattr(parent, f"{self.target_field}_id") != target.id
            or not can_view_comment(request.user, parent, connected_ids)
        ):
            # The connection graph gates writing here as well as reading (issue
            # #211). Without the visibility half you could reply into a branch
            # pruned out of your own tree — addressing someone invisible to you,
            # who then gets a reply from a stranger in a conversation you were
            # never part of. Nothing leaks (you still can't read the parent), but
            # it's the one place the boundary was one-directional.
            #
            # One message for both halves, matching the serializer's
            # ``does_not_exist``: see PARENT_UNAVAILABLE for why the three cases
            # must be indistinguishable. The list is load-bearing — a bare
            # string here would render as ``{"parent": "..."}`` against the
            # field error's ``{"parent": ["..."]}``, and the *shape* would tell
            # the three cases apart just as well as the wording would.
            raise ValidationError({"parent": [PARENT_UNAVAILABLE]})
        if parent is not None and parent.is_deleted:
            # A tombstone has nothing to answer, and a reply arriving under one
            # would resurrect a slot its author had finished with. (It would also
            # keep the tombstone alive indefinitely — the tree only renders one
            # while replies still hang off it.)
            #
            # But say so *only* if this viewer's tree still renders it. The tree
            # builder's second prune drops a tombstone once it holds nothing up,
            # and that state is reachable — a soft delete leaves the tombstone,
            # then its last reply is hard-deleted out from under it. Answering
            # "that was deleted" there would confirm a comment once stood at an
            # id the viewer's own thread no longer shows, which is the same
            # oracle PARENT_UNAVAILABLE exists to close, so it takes the same
            # answer. ``can_view_comment`` deliberately doesn't fold this in:
            # reactions and reports want the explicit deleted-content message,
            # and it costs a walk that only this path needs.
            visible_author_ids = connected_ids | {request.user.id}
            still_rendered = build_visible_comment_tree(
                list(
                    target.comments.select_related("author").filter(
                        author__is_active=True
                    )
                ),
                visible_author_ids,
                root_id=parent.id,
            )
            if not still_rendered:
                raise ValidationError({"parent": [PARENT_UNAVAILABLE]})
            raise ValidationError(
                {"parent": ["That comment was deleted, so you can't reply to it."]}
            )
        limits.spend(request.user, "comments")
        comment = serializer.save(
            author=request.user, **{self.target_field: target}
        )
        # Notify the person being replied to (Phase 8). A top-level comment
        # notifies whoever owns the target (post_reply / event_comment); a reply
        # notifies the parent comment's author (comment_reply) whatever the
        # thread hangs off — the recipient and the target are the same question
        # there either way. create_notification handles the self/mute/visibility
        # rules and no-ops when they apply.
        if parent is None:
            self._notify_top_level(request, target, comment)
        else:
            notifications.create_notification(
                recipient=parent.author,
                actor=request.user,
                kind=Notification.Kind.COMMENT_REPLY,
                comment=comment,
            )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class PostCommentsView(BaseCommentsView):
    """A post's comment tree at ``/posts/<pk>/comments/``. See
    ``BaseCommentsView`` for everything but the gate."""

    target_field = "post"

    def _get_target_or_404(self, request, pk):
        """The single visibility gate for both regimes: fetch via
        ``visible_posts`` (author-or-connected, author active) scoped to the
        post's timeline, after a membership check for group posts."""
        post = get_object_or_404(Post.objects.select_related("author"), pk=pk)
        connected_ids = connected_user_ids(request.user)
        # Group posts gate on active membership first (404 for a non-member, so
        # the group's existence isn't leaked); visibility below then also prunes
        # to authors you're connected with.
        if post.group_id and not is_group_member(request.user, post.group_id):
            raise NotFound()
        visible = visible_posts(
            request.user,
            connected_ids=connected_ids,
            group=post.group_id or None,
        )
        if not visible.filter(pk=pk).exists():
            raise NotFound()
        return post, connected_ids

    def _see_notifications(self, request, target):
        notifications.see_post_notifications(request.user, target)

    def _notify_top_level(self, request, target, comment):
        notifications.create_notification(
            recipient=target.author,
            actor=request.user,
            kind=Notification.Kind.POST_REPLY,
            post=target,
        )


class EventCommentsView(BaseCommentsView):
    """A group event's comment tree at ``/events/<pk>/comments/``.

    The gate is ``can_view_event`` — the *same* one the event detail, RSVP and
    poll routes use, never a fourth copy — so an event you can't see 404s here
    identically to how it 404s there, and the comments can't become an oracle
    for an event that doesn't exist for you.

    A **cancelled** event keeps its thread, readable and writable. The tombstone
    is deliberately kept so RSVP'd members can see what happened, and "sorry,
    can't do the new date" is exactly the conversation a cancellation starts —
    closing the thread at the moment it becomes most useful would be the wrong
    reading of what the tombstone is for. A **past** event likewise: a recap is
    a fine place to say thanks.
    """

    target_field = "event"

    def _get_target_or_404(self, request, pk):
        event = get_object_or_404(
            Event.objects.select_related("organiser", "group"), pk=pk
        )
        connected_ids = connected_user_ids(request.user)
        if not can_view_event(request.user, event, connected_ids=connected_ids):
            raise NotFound()
        return event, connected_ids

    def _see_notifications(self, request, target):
        notifications.see_event_notifications(request.user, target)

    def _notify_top_level(self, request, target, comment):
        # Everyone running the event hears about it — the organiser and the
        # co-organisers (issue #419) — each through the usual gate, so a
        # co-organiser not connected to the commenter isn't shown a stranger.
        # Only co-organisers who can still see the event: ``end_connection``
        # drops a seat when its holder disconnects from the organiser, and this
        # check means a seat that somehow outlived that still can't deliver a
        # notice about an event that 404s for its recipient.
        organiser_connected = connected_user_ids(target.organiser)
        recipients = [target.organiser] + [
            r.user
            for r in target.co_organisers.select_related("user")
            if r.user.is_active and r.user_id in organiser_connected
        ]
        for recipient in recipients:
            notifications.create_notification(
                recipient=recipient,
                actor=request.user,
                kind=Notification.Kind.EVENT_COMMENT,
                event=target,
            )


class CommentDetailView(APIView):
    """Edit (``PATCH``) or delete (``DELETE``) **your own** comment at
    ``/comments/<pk>/`` (issue #128).

    Comments were create-and-report-only until now, which meant a typo in a
    comment was permanent and a comment you regretted could only be removed by
    asking the maintainer. Posts have had both since issue #62; this is the same
    contract for the other thing you can write.

    **The permission shape is ``PostDetailView``'s, deliberately identical:**

    - The **author may always** edit or delete their own comment, even one they
      can no longer see — you can lose sight of your own comment by disconnecting
      from the person whose comment you replied under, and your words should
      still be yours to remove. So the owner check runs *before* the visibility
      gate.
    - A comment you **can't see** is a **404** (existence isn't leaked, matching
      the pruned tree, reactions and reports).
    - A comment you **can** see but don't own is a **403**.

    ``PATCH`` takes ``{"text": ...}`` and stamps ``edited_at``, so the clients can
    show the same quiet "· edited" marker posts carry. As with posts, a **no-op
    edit does not stamp** — the marker only ever means the content really
    changed — and there is **no edit window** (unlike a message, which has 15
    minutes). A comment is post-shaped content sitting on a page anyone can
    re-read at leisure, so the honest disclosure is the marker, not a deadline;
    the window exists in chat because a message is read once, in passing, and
    usually never scrolled back to.

    ``DELETE`` is **hard when it can be and soft when it must be** — see
    ``Comment.deleted_at`` for the rule and why. Either way it returns **204**:
    which of the two happened is a property of the thread, not of your request,
    and both clients refetch the thread rather than trying to guess. Whichever
    path runs, everything hanging off the comment goes — reactions, its
    notifications, its reports — so a tombstone is as gone as a deleted row in
    every respect except the shape it holds up.
    """

    def _owned_comment(self, request, pk):
        comment = get_object_or_404(
            Comment.objects.select_related(
                "author", "post", "post__author",
                # The event branch of ``can_view_comment`` reads the organiser
                # (the gate) and the group (the membership check).
                "event", "event__organiser", "event__group",
            ),
            pk=pk,
        )
        if comment.author_id == request.user.id:
            return comment
        if not can_view_comment(request.user, comment):
            raise NotFound()
        raise PermissionDenied("You can only edit or delete your own comments.")

    def _serialise(self, request, comment):
        """``comment`` as this viewer's thread would render it.

        The nested ``replies`` have to be the *pruned* ones — a response built
        without them would tell the client this comment has no replies, and a
        client that trusted it would drop the subtree from its cache. So the
        edit response runs the same tree walk ``BaseCommentsView`` does, rooted
        at this comment — on whichever thread it belongs to, hence
        ``comment.target`` rather than ``comment.post``.
        """
        visible_author_ids = connected_user_ids(request.user) | {request.user.id}
        comments = list(
            comment.target.comments.select_related("author")
            .prefetch_related("reactions")
            .filter(author__is_active=True)
        )
        comment._visible_children = build_visible_comment_tree(
            comments, visible_author_ids, root_id=comment.id
        )
        return CommentSerializer(
            comment,
            context={
                "request": request,
                "visible_reactor_ids": visible_author_ids,
            },
        ).data

    @transaction.atomic
    def patch(self, request, pk):
        comment = self._owned_comment(request, pk)
        lock_row(comment)
        if comment.is_deleted:
            # Nothing left to correct, and re-filling a tombstone would bring
            # back a comment the thread has already shown as gone (the same rule
            # the message editor applies).
            raise ValidationError("That comment was deleted.")
        serializer = CommentEditSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        new_text = serializer.validated_data["text"]
        if new_text == comment.text:
            # A no-op save must NOT mark the comment "edited" — same rule as
            # posts, so the marker keeps meaning something.
            return Response(self._serialise(request, comment))
        comment.text = new_text
        comment.edited_at = timezone.now()
        comment.save(update_fields=["text", "edited_at"])
        return Response(self._serialise(request, comment))

    def delete(self, request, pk):
        comment = self._owned_comment(request, pk)
        if comment.hidden_at:
            # They've read the notice and want it gone. It stays a tombstone.
            comment.hidden_at = None
            comment.save(update_fields=["hidden_at"])
        if comment.is_deleted:
            # Idempotent: a retry or a double-tap on an already-deleted comment
            # is a no-op, not an error.
            return Response(status=status.HTTP_204_NO_CONTENT)
        with transaction.atomic():
            # Decided on **all** replies, not the ones this viewer can see, so
            # one delete has one outcome for everybody.
            if comment.replies.exists():
                hiding.keep_if_reported(comment)
                comment.text = ""
                comment.deleted_at = timezone.now()
                comment.save(update_fields=["text", "deleted_at"])
                # A tombstone keeps the thread's shape and nothing else.
                # Reactions go because a blank placeholder can't carry them and
                # can't take new ones; notifications go because each one is a
                # deep-link, and a link into an empty slot is exactly the
                # dangling deep-link the activity centre promises never to
                # render (see notifications.md).
                comment.reactions.all().delete()
                comment.notifications.all().delete()
                # Reports stay, here and in a hard delete. See ``Report``.
            else:
                comment.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


# --- Reactions (Phase 7b) ------------------------------------------------------


def _toggle_reaction(request, target_kwargs, visible_ids, allow_add=True):
    """Add or remove the requesting user's emoji reaction on a target.

    ``target_kwargs`` is ``{"post": post}``, ``{"comment": comment}`` or
    ``{"message": message}`` — the caller has already checked the target is
    visible to the user, and for a message that they may still write to it.
    Re-adding an emoji you've already used removes it (the toggle). Adding a
    *new* emoji is capped per user per target to bound abuse. Returns the
    target's freshly aggregated summary so the client can update in place.

    ``visible_ids`` is the caller's pruning decision, stated rather than assumed:
    ``visible_reactor_ids(user)`` for a post or comment, ``EVERYONE`` for a
    message (a chat is already a clique — see the sentinel).

    ``allow_add=False`` makes this endpoint **removal-only** — the toggle still
    takes a reaction off, but adding a new one is a 400. A soft-deleted message
    uses it: there's nothing left to react *to*, but someone who reacted before
    it was deleted must still be able to take that reaction back, and this is
    their only route (a tombstone has no long-press menu). Framed as a parameter
    rather than a check in the view because only the toggle knows which half of
    the toggle it's about to do.
    """
    raw = _body(request).get("emoji", "")
    try:
        emoji = normalise_emoji(raw)
    except InvalidEmoji as exc:
        # Return a fixed, author-controlled message rather than the exception's
        # text. normalise_emoji only ever raises safe literals, but piping an
        # exception's string into an API response is the "information exposure
        # through an exception" pattern CodeQL flags — so we don't. `from exc`
        # still chains the original for server-side logs.
        raise ValidationError(
            {"emoji": "That's not a valid emoji."}
        ) from exc

    mine = Reaction.objects.filter(user=request.user, **target_kwargs)
    existing = mine.filter(emoji=emoji).first()
    if existing is not None:
        existing.delete()
    else:
        if not allow_add:
            # Removal-only target (a deleted message). Taking a reaction off is
            # still fine — see the docstring — but putting a new one on isn't.
            raise ValidationError("This message was deleted.")
        # Count distinct emoji I've put on this target (one row per emoji, by the
        # unique constraint) and refuse once the cap is hit.
        if mine.count() >= MAX_REACTIONS_PER_USER_PER_TARGET:
            raise ValidationError(
                {
                    "emoji": (
                        "You've reacted to this as many times as allowed "
                        f"({MAX_REACTIONS_PER_USER_PER_TARGET})."
                    )
                }
            )
        try:
            # Own savepoint so a lost race rolls back just this insert, not the
            # whole request transaction (which ATOMIC_REQUESTS may wrap).
            with transaction.atomic():
                Reaction.objects.create(
                    user=request.user, emoji=emoji, **target_kwargs
                )
        except IntegrityError:
            # A concurrent identical "add" (e.g. a double-click) landed the same
            # (user, target, emoji) row between our read and our write. Both
            # clicks wanted it added, so honour that: swallow the duplicate and
            # return the current summary rather than 500.
            pass
        # Notify the target's author that someone reacted (Phase 8) — only on an
        # *add*, never a removal. create_notification dedupes an unread reaction
        # notification per (recipient, actor, target), so react/un-react/re-react
        # or a second emoji bumps one row rather than stacking near-duplicates.
        #
        # **Messaging is deliberately excluded.** It sits outside the bell
        # entirely (see messaging.md: a Notification per message would
        # double-surface every one of them), and buzzing someone's phone for a 👍
        # is how people end up turning notifications off. A message reaction is
        # seen the next time you look at the thread, which is enough.
        # Whose content it is depends on the target: a post/comment has an
        # ``author``, an event has an ``organiser``. Spelled out rather than
        # reached for with a shared attribute name, because the two models
        # genuinely call it different things and a `getattr` chain here would
        # silently notify nobody the day a third shape appears.
        reacted_target = target_kwargs.get("post") or target_kwargs.get("comment")
        event = target_kwargs.get("event")
        owner = reacted_target.author if reacted_target is not None else (
            event.organiser if event is not None else None
        )
        if owner is not None:
            notifications.create_notification(
                recipient=owner,
                actor=request.user,
                kind=Notification.Kind.REACTION,
                **target_kwargs,
            )

    target = _reaction_target(target_kwargs)
    summary = summarise_reactions(
        target.reactions.all(), visible_ids, request.user.id
    )
    return Response({"reactions": summary})


def _reaction_target(target_kwargs):
    """The single target out of ``{"post"|"comment"|"message"|"event": obj}``."""
    return (
        target_kwargs.get("post")
        or target_kwargs.get("comment")
        or target_kwargs.get("message")
        or target_kwargs.get("event")
    )


def _reactors_grouped(request, target, visible_ids):
    """Who reacted to ``target``, grouped by emoji.

    ``visible_ids`` is the caller's pruning decision, the same one
    ``_toggle_reaction`` takes and for the same reason: post/comment reactors are
    pruned to people the viewer may see (so a not-connected reactor never
    appears), while a message's aren't (the chat is already a clique). It's a
    required argument in both so neither caller can prune by accident.

    Returns ``[{emoji, count, users:[{id, display_name, avatar_thumb}]}]``,
    ordered by count (desc) then emoji, matching the embedded summary's order.
    """
    rows = target.reactions.select_related("user").order_by("created_at", "id")
    if visible_ids is not EVERYONE:
        rows = rows.filter(user_id__in=visible_ids)
    grouped = {}
    for reaction in rows:
        grouped.setdefault(reaction.emoji, []).append(reaction.user)
    items = [
        {
            "emoji": emoji,
            "count": len(users),
            "users": AuthorSerializer(
                users, many=True, context={"request": request}
            ).data,
        }
        for emoji, users in grouped.items()
    ]
    items.sort(key=lambda item: (-item["count"], item["emoji"]))
    return Response(items)


class PostReactionView(APIView):
    """Toggle your emoji reaction on a post (POST ``/posts/<pk>/react/``) or list
    who reacted, grouped by emoji (GET ``/posts/<pk>/reactions/``).

    Both are gated by ``can_view_post`` — the same wall the feed and comments
    enforce — so you can't react to (or probe reactions on) a post you can't see;
    a non-visible post gets a 404, never leaking its existence.
    """

    def _get_post_or_404(self, request, pk):
        post = get_object_or_404(Post.objects.select_related("author"), pk=pk)
        if not can_view_post(request.user, post):
            raise NotFound()
        return post

    def post(self, request, pk):
        return _toggle_reaction(
            request,
            {"post": self._get_post_or_404(request, pk)},
            visible_reactor_ids(request.user),
        )

    def get(self, request, pk):
        return _reactors_grouped(
            request,
            self._get_post_or_404(request, pk),
            visible_reactor_ids(request.user),
        )


class CommentReactionView(APIView):
    """Toggle your emoji reaction on a comment/reply (POST
    ``/comments/<pk>/react/``) or list who reacted (GET
    ``/comments/<pk>/reactions/``). Gated by ``can_view_comment`` — the same
    connection-pruned visibility the comment tree uses.
    """

    def _get_comment_or_404(self, request, pk):
        comment = get_object_or_404(
            Comment.objects.select_related("author", "post"), pk=pk
        )
        if not can_view_comment(request.user, comment):
            raise NotFound()
        return comment

    def post(self, request, pk):
        comment = self._get_comment_or_404(request, pk)
        if comment.is_deleted:
            # A tombstone is a placeholder, not content — reacting to one reacts
            # to nothing, and the delete cleared the existing reactions anyway.
            raise ValidationError("That comment was deleted.")
        return _toggle_reaction(
            request,
            {"comment": comment},
            visible_reactor_ids(request.user),
        )

    def get(self, request, pk):
        return _reactors_grouped(
            request,
            self._get_comment_or_404(request, pk),
            visible_reactor_ids(request.user),
        )


class EventReactionView(APIView):
    """Toggle your emoji reaction on a group event (POST
    ``/events/<pk>/react/``) or list who reacted (GET
    ``/events/<pk>/reactions/``). Gated by ``can_view_event`` — the same wall the
    event detail, its comments, its polls and its RSVP enforce.

    **Pruned per viewer, like a post's — deliberately not like the event's own
    polls.** An event page carries two different rules and both are right. A
    poll tally and an RSVP count are *complete*, counting people the viewer
    can't see, because they're shared coordination numbers: "only 2 free on
    Saturday" when really 5 are would mislead a group decision. A reaction is
    the opposite — a personal signal, the same thing it is on a post — so it
    counts only the viewer plus the people they may see, and a not-connected
    reactor is never surfaced second-hand. See reactions.md and events.md; this
    is the inversion those two docs describe, resolved in favour of the rule
    that governs the thing being counted rather than the page it sits on.
    """

    def _get_event_or_404(self, request, pk):
        event = get_object_or_404(
            Event.objects.select_related("organiser", "group"), pk=pk
        )
        if not can_view_event(request.user, event):
            raise NotFound()
        return event

    def post(self, request, pk):
        return _toggle_reaction(
            request,
            {"event": self._get_event_or_404(request, pk)},
            visible_reactor_ids(request.user),
        )

    def get(self, request, pk):
        return _reactors_grouped(
            request,
            self._get_event_or_404(request, pk),
            visible_reactor_ids(request.user),
        )


class MessageReactionView(APIView):
    """Toggle your emoji reaction on a message (POST ``/messages/<pk>/react/``)
    or list who reacted (GET ``/messages/<pk>/reactions/``) — Phase 9b M2.

    The route pair mirrors posts and comments exactly, but the gate is the
    *messaging* gate rather than the feed's, and it differs in three ways worth
    stating because each one is a decision:

    - **Visibility is interval-clipped, via ``can_view_message``** — the same
      rule the thread, the report gate and the edit route use, never a fourth
      copy. A member who was ``pending`` across a gap gets a 404 for a message
      from inside it, so reacting can't become an existence oracle for history
      they were clipped out of.
    - **Reacting requires that you could still *send* here** (403), for the same
      reason editing does: a reaction is content you put into a thread that
      everyone else sees, so someone disconnected or severed from it must not be
      able to keep adding to it.
    - **The reactor list is not pruned per viewer.** Post reactions are, because
      a reactor might be someone the viewer can't see. In a conversation the
      active participants are a clique by construction, so anyone who can see the
      message can already see everyone who reacted. Clipping happens on the
      message, not on the people.

    A **deleted** message is **removal-only** (400 on an add). There's nothing
    left to react *to*, so a new reaction is refused the way the edit route
    refuses a new edit — but taking one *off* has to keep working, because the
    tombstone still shows reactions left before the delete and has no long-press
    menu to remove them from. Blocking both would strand someone with a 😂 on a
    message that no longer exists and no way to retract it.
    """

    def _get_message_or_404(self, request, pk):
        message = get_object_or_404(
            Message.objects.select_related("sender", "conversation"), pk=pk
        )
        if not can_view_message(request.user, message):
            raise NotFound()
        return message

    def post(self, request, pk):
        message = self._get_message_or_404(request, pk)
        convo = message.conversation
        _assert_can_send(
            request.user, convo, _viewer_participant_status(convo, request.user)
        )
        return _toggle_reaction(
            request,
            {"message": message},
            EVERYONE,
            allow_add=not message.is_deleted,
        )

    def get(self, request, pk):
        return _reactors_grouped(
            request, self._get_message_or_404(request, pk), EVERYONE
        )


# --- Direct messaging (Phase 5) ------------------------------------------------


def _blocked_with_ids(user):
    """Flatten ``user``'s ``Block`` rows (either direction) into the set of
    user ids they're blocked-with — the endpoint that isn't them in each
    pair."""
    blocked_ids = set(
        Block.objects.filter(Q(blocker=user) | Q(blocked=user)).values_list(
            "blocker_id", "blocked_id"
        )
    )
    return {
        blocker if blocker != user.id else blocked
        for blocker, blocked in blocked_ids
    }


def _conversation_visible(convo, user, blocked=None):
    """Whether ``user`` may reach ``convo`` at all — **the** rule, in one place.

    Group chats are always visible — the Participant rows already gate
    membership, and a pending member is meant to see a locked row (see
    ``chat_display_for``/``.my_status``). A direct thread is hidden if the
    other party is deactivated or blocked either way — the Phase 5 rule,
    unchanged: a block cuts the pair off from each other so the thread
    disappears from both lists, consistent with the feed hiding a banned
    member.

    It reads as a *list* rule and is really a **reachability** rule, which is
    how it came to be applied in some places and not others: the list called
    this, the per-message routes re-derived the block half in
    ``_thread_for_viewer``, the detail view wrote a third copy inline, and the
    read/mute routes checked neither. Three spellings of one sentence is two
    too many, so everything that resolves a thread now asks here.

    ``blocked`` is the caller's precomputed set of ids they're blocked with
    (``_blocked_with_ids``): the list builds it once for a whole page, while a
    single-thread caller passes ``None`` and pays one query for the pair. Same
    shape as ``connected_ids`` on the post/comment side.
    """
    if convo.kind != Conversation.Kind.DIRECT:
        return True
    other = convo.other_participant(user)
    if other is None or not other.is_active:
        return False
    if blocked is None:
        return not is_blocked_between(user, other)
    return other.id not in blocked


def user_conversations(user):
    """The conversations ``user`` participates in that should be shown to
    them, newest-activity first.

    Participant-based: matches any conversation with a non-left
    ``Participant`` row for ``user`` — active *or* pending, so a pending group
    member still sees the locked chat in their list. Also matches the legacy
    ``user_a``/``user_b`` pair directly, so a direct thread that predates
    Participant rows (or is built straight off the model, as some tests still
    do) keeps showing up — every 1:1 opened through the API gets participant
    rows going forward (see ``_ensure_direct_participants``).
    ``_conversation_visible`` then applies the Phase 5 block/deactivation rule
    to the direct ones. Returns a plain list (not a queryset) — the caller
    paginates it directly.
    """
    blocked = _blocked_with_ids(user)
    participant_convo_ids = Participant.objects.filter(
        user=user, left_at__isnull=True
    ).values_list("conversation_id", flat=True)
    qs = (
        Conversation.objects.filter(
            Q(id__in=participant_convo_ids) | Q(user_a=user) | Q(user_b=user)
        )
        .select_related("user_a", "user_b", "group")
        .order_by("-updated_at", "-id")
    )
    return [c for c in qs if _conversation_visible(c, user, blocked)]


def _ensure_direct_participants(convo):
    """Give a direct conversation two active ``Participant`` rows + open
    intervals, idempotently — mirrors the ``0009`` backfill migration, so a 1:1
    opened via the API is immediately participant-complete (Task 4's
    ``_create_direct`` didn't wire this; the participant-based views need it
    for a freshly created thread to behave like a promoted group chat).

    Intervals always open at ``convo.created_at``, never "now": a 1:1's two
    participants have implicitly been in the thread since it was created —
    there's no pending/gap concept for direct chats. Using ``convo.created_at``
    is a no-op for a brand-new conversation (created_at ≈ now) but is essential
    for a pre-existing thread that never got Participant rows (e.g. one built
    directly off the model, as Phase 5's tests do, then re-opened via this
    view) — opening at "now" there would clip the whole prior history out of
    ``visible_messages_for`` for both participants.
    """
    for user_id in (convo.user_a_id, convo.user_b_id):
        if user_id is None:
            continue
        participant, _created = Participant.objects.get_or_create(
            conversation=convo, user_id=user_id, defaults={"status": ACTIVE_P},
        )
        activate(participant, convo.created_at)


class ConversationListCreateView(generics.ListCreateAPIView):
    """List your conversations (GET) or open one with a connected person (POST).

    GET returns your threads most-recent-activity first, each with the other
    person, a last-message preview, and your unread count — time-ordered, never
    ranked. POST is **get-or-create**: body ``{ user_id }`` returns the existing
    1:1 thread with that person or makes a new one, but only if you *can* message
    them (mutually connected, both active, neither blocked) — otherwise 403, or
    404 for an unknown/inactive user.
    """

    serializer_class = ConversationSerializer

    def get_queryset(self):
        return user_conversations(self.request.user)

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        source = page if page is not None else list(queryset)
        decorate_conversations(source, request.user)
        serializer = self.get_serializer(source, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        if "participant_ids" in _body(request):
            return self._create_group(request)
        return self._create_direct(request)

    def _create_direct(self, request):
        user_id = request.data.get("user_id")
        if user_id is None:
            raise ValidationError({"user_id": "This field is required."})
        other = get_object_or_404(User, pk=_int_id(user_id, "user_id"), is_active=True)
        if other == request.user:
            raise ValidationError(
                {"user_id": "You can't message yourself."}
            )
        if not can_message(request.user, other):
            raise PermissionDenied(
                "You can only message people you're connected with."
            )

        a, b = sorted((request.user, other), key=lambda u: u.id)
        try:
            with transaction.atomic():
                convo, _created = Conversation.objects.get_or_create(
                    user_a=a, user_b=b
                )
        except IntegrityError:
            # A concurrent open created the row between our check and insert;
            # the one-per-pair constraint rejected ours — just fetch theirs.
            convo = Conversation.objects.get(
                Q(user_a=a, user_b=b) | Q(user_a=b, user_b=a)
            )
        # Idempotent: makes both sides active Participants with an open
        # interval, whether this is a brand-new thread or a pre-Task-4 one
        # that never got them.
        _ensure_direct_participants(convo)

        decorate_conversations([convo], request.user)
        serializer = self.get_serializer(convo)
        return Response(serializer.data, status=status.HTTP_201_CREATED)

    def _create_group(self, request):
        """Open a group chat: creator active, invitees pending then promoted
        per the clique rule (``promote_participants``).

        Connection-gated exactly like a 1:1 (``can_add_to_group`` — same gate
        as ``can_message``): every invitee must be one of the creator's
        connections, or this 403s. A ``group_id`` additionally scopes the chat
        to a Phase 6 ``Group`` — the caller must be a member (404, not leaking
        the group's existence, if not) and so must every invitee (400 — a
        validation error on the invite list, not a permission error, since the
        caller *can* message them, just not into this group).
        """
        ids = _chat_invitee_ids(request.data.get("participant_ids") or [], "participant_ids")
        if not ids:
            raise ValidationError({"participant_ids": "Pick at least one connection."})
        raw_title = request.data.get("title")
        if raw_title is not None and not isinstance(raw_title, str):
            # Same defect as the ids above, one field over: ``.strip()`` on a
            # list is an AttributeError, and an unhandled one is a 500. Checked
            # before the `or ""` below, or an *empty* list would coerce to "" and
            # quietly make an untitled chat while `["x"]` 400s.
            raise ValidationError({"title": "Expected a title."})
        title = (raw_title or "").strip()[:CONVERSATION_TITLE_MAX_LENGTH]
        group_id = request.data.get("group_id")
        group = None
        if group_id is not None:
            group = get_object_or_404(Group, pk=_int_id(group_id, "group_id"))
            if not is_group_member(request.user, group.id):
                raise NotFound()

        # Ordered by id so the Participant rows below are created in a stable
        # order. `filter(id__in=...)` has no inherent ordering, and the row order
        # decides who wins a promotion tie in `promote_participants` — leaving it
        # to Postgres made that outcome nondeterministic.
        invitees = list(
            User.objects.filter(id__in=ids, is_active=True)
            .exclude(id=request.user.id)
            .order_by("id")
        )
        if not invitees:
            # Every id was unknown/inactive/yourself — don't silently create a
            # "group chat of one" (the direct path 404s an unknown user; this is
            # the same guard for the multi-person path).
            raise ValidationError(
                {"participant_ids": "Pick at least one connection to start a chat."}
            )
        for invitee in invitees:
            if not can_add_to_group(request.user, invitee):
                raise PermissionDenied("You can only add people you're connected with.")
            if group is not None and not is_group_member(invitee, group.id):
                raise ValidationError({"participant_ids": f"{invitee.pk} isn't in this group."})

        now = timezone.now()
        with transaction.atomic():
            convo = Conversation.objects.create(
                kind=Conversation.Kind.GROUP, group=group, title=title,
                created_by=request.user, updated_at=now,
            )
            creator = Participant.objects.create(
                conversation=convo, user=request.user, status=ACTIVE_P,
            )
            activate(creator, now)
            for invitee in invitees:
                Participant.objects.create(
                    conversation=convo, user=invitee, status=PENDING_P,
                    invited_by=request.user,
                )
            promote_participants(convo, now)
        decorate_conversations([convo], request.user)
        return Response(self.get_serializer(convo).data, status=status.HTTP_201_CREATED)


class ConversationParticipantsView(APIView):
    """Add more people to an existing chat
    (``POST /conversations/<pk>/participants/`` body ``{user_ids: [...]}``).

    Only a **group** chat can be added to. A 1:1 is a closed thing between two
    people: neither of them agreed to an audience, and the other party gets no
    say in — or signal of — a third person arriving, because a direct thread's
    UI has no sender attribution and names nobody in its header. Both clients
    have always hidden "Add people" on a 1:1, so this is the server catching up
    with what they already promise; without the guard, a hand-made POST to a
    direct conversation's id let one participant put a stranger into the other
    participant's private thread, with every message from that moment on
    visible to them. ``_mentionable_user_ids`` refuses the analogous thing for
    mentions and this now matches it.

    Beyond that: any *active* member (not pending, not left) can invite more of
    their own connections — same gate as opening the chat
    (``can_add_to_group``), plus group membership for a group-scoped chat,
    consistent with ``_create_group``. New rows land pending, then
    ``promote_participants`` runs the clique rule immediately, so an invitee
    connected to everyone already active goes straight in. ``get_or_create``
    keeps re-adding an existing participant a no-op rather than a duplicate row.
    """

    def post(self, request, pk):
        convo = get_object_or_404(Conversation, pk=pk)
        if convo.kind != Conversation.Kind.GROUP:
            raise ValidationError(
                {"user_ids": "Only a group chat can have people added to it."}
            )
        me = convo.participants.filter(
            user=request.user, status=ACTIVE_P, left_at__isnull=True
        ).first()
        if me is None:
            raise PermissionDenied("Only an active member can add people.")
        ids = _chat_invitee_ids(_body(request).get("user_ids") or [], "user_ids")
        invitees = list(User.objects.filter(id__in=ids, is_active=True).exclude(id=request.user.id))
        for invitee in invitees:
            if not can_add_to_group(request.user, invitee):
                raise PermissionDenied("You can only add people you're connected with.")
            if convo.group_id and not is_group_member(invitee, convo.group_id):
                raise ValidationError({"user_ids": f"{invitee.pk} isn't in this group."})
        now = timezone.now()
        with transaction.atomic():
            for invitee in invitees:
                participant, created = Participant.objects.get_or_create(
                    conversation=convo, user=invitee,
                    defaults={"status": PENDING_P, "invited_by": request.user},
                )
                if not created and participant.left_at is not None:
                    # They previously left/declined — re-adding must actually
                    # bring them back, not silently no-op on the tombstoned
                    # row get_or_create just found.
                    participant.left_at = None
                    participant.status = PENDING_P
                    participant.save(update_fields=["left_at", "status"])
            promote_participants(convo, now)
        return Response({"detail": "Added."}, status=status.HTTP_200_OK)


class ConversationLeaveView(APIView):
    """Leave (or decline) a chat (``POST /conversations/<pk>/leave/``).

    Works from either ``active`` or ``pending`` status — an active member
    leaving, or a pending invitee declining. Closes the participant's open
    access interval (see ``deactivate``), tombstones the row with
    ``left_at``, then re-runs ``promote_participants`` so anyone still
    pending gets re-checked against the (now smaller) active clique. 404 if
    the caller has no non-left participant row for this conversation —
    a chat you're not in shouldn't even reveal it exists — and 404 for a
    thread ``_thread_for_viewer`` hides, since mutating participant state on a
    thread a block has taken away is the same hole the read-marker and mute
    routes had.

    Only a **group** chat can be left; a 1:1 is a 400, like adding people to
    one. Leaving a direct thread only ever half-worked: the tombstone stopped
    pushes, but ``_viewer_participant_status`` then fell back to the legacy
    ``user_a``/``user_b`` pair and reported the leaver active again, and
    ``_messages_for_viewer`` found no row to clip against — so the thread
    stayed listed and fully readable while the server answered "Left the
    chat." Both clients have only ever offered Leave on a group chat. The
    visibility 404 runs first, so a blocked thread still doesn't reveal it
    exists by answering 400.
    """

    def post(self, request, pk):
        convo, _my_status = _thread_for_viewer(pk, request.user)
        if convo.kind != Conversation.Kind.GROUP:
            raise ValidationError({"detail": "Only a group chat can be left."})
        p = get_object_or_404(
            Participant, conversation_id=pk, user=request.user, left_at__isnull=True
        )
        now = timezone.now()
        with transaction.atomic():
            deactivate(p, now)
            p.left_at = now
            p.save(update_fields=["left_at"])
            promote_participants(p.conversation, now)
        return Response({"detail": "Left the chat."}, status=status.HTTP_200_OK)


def _viewer_conversation_or_404(pk, user):
    """Fetch a conversation ``user`` is a member of (any status), or 404.

    Matches either a ``Participant`` row (any status, not left — every group
    chat, and every 1:1 opened since ``_ensure_direct_participants``) or the
    legacy ``user_a``/``user_b`` pair (a direct thread predating Participant
    rows). 404, not 403, for a non-member — a thread you're not in shouldn't
    even reveal it exists.
    """
    return get_object_or_404(
        Conversation.objects.select_related("user_a", "user_b", "group")
        .filter(
            Q(user_a=user)
            | Q(user_b=user)
            | Q(participants__user=user, participants__left_at__isnull=True)
        )
        .distinct(),
        pk=pk,
    )


class ConversationDetailView(generics.RetrieveAPIView):
    """A single conversation (``GET /conversations/<pk>/``) — the other person
    (direct) or the member list (group), last-message preview, your unread
    count, and ``my_status``/``must_connect_with`` (drives a group's locked
    pending panel). ``PATCH`` renames a group chat (Phase 9b M6).

    Drives the thread page's header so it's correct even on a cold page
    load/refresh, not only when arriving from the list. Participant-scoped —
    404 if you're not a member at all, or (direct only) if the pair is blocked
    either way **or the other account is deactivated**; both halves come from
    ``_conversation_visible``, so this can't drift from what the list shows.

    It's also where **read receipts** live (Phase 9b M4): each participant's
    read marker rides on the ``participants`` list here and nowhere else, so the
    ticks cost one small field on a payload the thread screen already loads —
    rather than anything per message. The conversation *list* deliberately
    doesn't carry them: a row shows an unread count, not who's read what, and
    the extra queries would be paid once per row.
    """

    serializer_class = ConversationSerializer

    def patch(self, request, *args, **kwargs):
        """Rename a group chat (Phase 9b M6) — body ``{title}``.

        Until now a title could only be set when the chat was created, which
        made "Weekend plans" permanent long after the weekend. Four rules, each
        a decision:

        - **Group chats only** (400). A 1:1's name *is* the other person,
          resolved per-viewer — there is no shared title to change, and letting
          one side rename the other would be a small act of vandalism.
        - **Any active member**, no admin role (403 otherwise). Chats have no
          admin concept at all (see ``messaging.md``'s membership state machine)
          and inventing one for a text field would be the wrong first place to
          start. A ``pending`` member is excluded for the same reason they can't
          send: they haven't been let in yet.
        - **It does not bump ``updated_at``.** A rename isn't activity, so it
          mustn't jump the thread to the top of everyone's list — the same rule
          an edit and a reaction follow. ``update_fields`` is what makes that
          true, since ``updated_at`` is written explicitly by the send path.
        - **Nobody is told.** There's no system message ("Sam renamed this
          chat") because there's no system-message concept in the model, and
          inventing one for this is a bigger change than the feature.
          Acknowledged as a real gap rather than an oversight: the name simply
          changes for everyone next time they look.
        """
        convo = self.get_object()
        if convo.kind != Conversation.Kind.GROUP:
            raise ValidationError({"title": "Only a group chat can be renamed."})
        if convo.my_status != ACTIVE_P:
            raise PermissionDenied("Only an active member can rename this chat.")
        serializer = ConversationRenameSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        convo.title = serializer.validated_data["title"]
        convo.save(update_fields=["title"])
        # Re-serialize the decorated instance the gate already fetched, so the
        # caller gets the same payload shape as a GET and doesn't need a second
        # round trip to refresh the header it just changed.
        return Response(self.get_serializer(convo).data)

    def get_object(self):
        user = self.request.user
        convo = _viewer_conversation_or_404(self.kwargs["pk"], user)
        decorate_conversations([convo], user)
        if convo.my_status is None:
            raise NotFound()
        attach_read_receipts(convo, user)
        if not _conversation_visible(convo, user):
            raise NotFound()
        if convo.kind == Conversation.Kind.DIRECT:
            # Whether new messages are still allowed (drives the composer).
            # History stays readable after a disconnect even when this is
            # False.
            convo._can_message = can_message(user, convo.other_participant(user))
        else:
            # A pending group member can read the locked panel but not send.
            convo._can_message = convo.my_status == ACTIVE_P
        return convo


# How long after sending you can still correct a message (Phase 9b M1).
#
# *Why a window at all* — a thread is a record two people share. Unlimited
# editing lets someone rewrite what you already read and replied to, so your
# reply ends up sitting under words that were never said. Fifteen minutes covers
# "I typed teh" and excludes "I rewrote yesterday". It is one constant on
# purpose: if it annoys people more than it protects them, change this line.
MESSAGE_EDIT_WINDOW = timedelta(minutes=15)

# How many ids ``?ids=`` will resolve in one request (Phase 9b M5).
#
# The caller is a screenful of collapsed reply quotes, so a handful is the real
# workload and this is a guard rail rather than a budget. It exists because the
# parameter is otherwise an unbounded ``IN`` clause built straight from a query
# string — one page of the transcript can't need more than this, so a request
# that asks for more is a bug or a probe, and either way 400 is the answer.
#
# **It is not how many come back.** The response is paginated like every list
# here, at ``PAGE_SIZE`` (20), so asking for more ids than fit in a page is
# answered short with a ``next`` — a caller that ignores it has silently not
# resolved the rest. Deliberately not lowered to the page size: the two numbers
# answer different questions, and a caller has to cope with pagination anyway.
MESSAGE_IDS_MAX = 50


def _message_id_param(raw, field):
    """One id from a query parameter, or a 400.

    Parsing and range-checking are :func:`_int_id`'s — one definition of what an
    id is, so a query parameter and a body field can't drift into answering
    differently. All this adds is the wording: these two parameters name a
    *message*, and saying so beats a bare "a valid integer is required" when the
    caller has pasted the wrong kind of id. Shared by ``?thread_root=`` and
    ``?ids=``.
    """
    try:
        return _int_id(raw, field)
    except ValidationError:
        # ``from None``: the inner error is the same fact in duller words.
        raise ValidationError(f"{field} must be a message id.") from None


def _thread_for_viewer(pk, user):
    """Resolve a conversation the viewer may *reach*, as ``(convo, my_status)``.

    404 for a thread they're not in, and 404 for a direct thread
    ``_conversation_visible`` hides — a block, or the other account going
    inactive, takes the thread away from both sides entirely. This is the gate
    every per-thread route starts from, so that probing a conversation or
    message id can never reveal anything about a thread you have no business
    seeing.

    ``_viewer_conversation_or_404`` is deliberately **not** that gate: it
    answers membership only, and reaching for it instead of this is what left
    the read-marker and mute routes writable on a thread the block had already
    taken away. Call this one unless you specifically want membership without
    visibility.
    """
    convo = _viewer_conversation_or_404(pk, user)
    my_status = _viewer_participant_status(convo, user)
    if my_status is None:
        raise NotFound()
    if not _conversation_visible(convo, user):
        raise NotFound()
    return convo, my_status


def _assert_can_send(user, convo, my_status):
    """Raise 403 unless ``user`` may put text into ``convo`` right now.

    The send gate, in one place: for a direct thread the pair must still be able
    to message (a disconnect or block stops *future* messages though history
    stays readable), and for a group the viewer must be ``active``. Both sending
    and **editing** consult it — an edit writes new text into the thread, so
    someone who has been severed from it must not be able to slip words in via
    the edit window.
    """
    if convo.kind == Conversation.Kind.DIRECT:
        other = convo.other_participant(user)
        if not can_message(user, other):
            raise PermissionDenied("You can no longer message this person.")
    elif my_status != ACTIVE_P:
        raise PermissionDenied("Connect with everyone to join this chat.")


class ConversationMessagesView(generics.ListAPIView):
    """The messages in a conversation (GET) and sending one (POST) at
    ``/conversations/<pk>/messages/``.

    You must be a participant, else 404 (we don't reveal a thread you're not
    in). A direct thread that ``_conversation_visible`` hides — a blocked pair,
    or the other account deactivated — can't be seen at all (404), the same
    rule the list applies. A pending
    group member sees the thread exists (via the detail view) but can't read
    or send here — 403 — until they're promoted to active. GET returns
    messages oldest-first, paginated, clipped to your access interval(s) for a
    group chat. POST re-checks the send gate — disconnecting/a block (direct)
    or dropping to pending (group) stops *future* messages even though history
    stays visible — takes the sender from the session, bumps the
    conversation's activity time, and marks it read for you.

    **``?thread_root=<id>`` narrows GET to one reply thread** (Phase 9b M3) —
    that root plus every reply hanging off it, which is what the app's focused
    thread view loads. It's a *filter on the same clipped queryset*, deliberately
    not an endpoint of its own: a second route would be a second place for the
    visibility rule to live, and this way a thread can't show a message the
    transcript wouldn't.

    **``?ids=<a,b,c>`` narrows GET to specific messages** (Phase 9b M5) — the
    same trick for the same reason. The app needs it to render a reply's
    collapsed quote once the transcript pages lazily: a reply carries a bare
    ``{id}`` and nothing else, so the words and the author have to be *fetched*,
    and this is the front door they come through. Being one more filter on this
    queryset, an id the viewer is clipped out of simply isn't in the response —
    the same silence as an id that never existed, with no separate code path to
    get wrong. Capped at ``MESSAGE_IDS_MAX`` per request, and **paginated like
    the rest of this endpoint**: absent from the response means "clipped *or*
    on a later page", so a caller asking for more than a page must follow
    ``next`` before it can read anything into a missing id.

    **``?order=desc`` returns newest-first** (Phase 9b M5), which is what lets a
    client open a thread without loading its whole history. Oldest-first paging
    puts the *newest* messages on the last page, so "show me this chat" meant
    walking every page to reach the bottom — fine at family scale on day one and
    worse every month. Newest-first makes page 1 the screenful you actually open
    to, and ``next`` walks backwards into history as you scroll up. It's an
    opt-in parameter rather than a change of default because the web client
    (M9 has yet to port any of this) still reads the thread oldest-first, and an
    old client meeting a reordered payload is exactly the break the phase's
    *Compatibility* rule exists to prevent.
    """

    serializer_class = MessageSerializer

    def _conversation(self):
        return _thread_for_viewer(self.kwargs["pk"], self.request.user)

    def get_queryset(self):
        convo, my_status = self._conversation()
        if my_status != ACTIVE_P:
            raise PermissionDenied(
                "Connect with everyone to join this chat."
            )
        # Prefetch here rather than inside ``_messages_for_viewer``: this is the
        # one caller that serialises the rows (and so reads each message's
        # reaction summary). The others count, or look up a single message, and
        # would pay for a join they never use.
        # No ``select_related`` for the quote: ``reply_to`` serialises to a bare
        # id (see ``MessageSerializer.get_reply_to``), so the quoted row is never
        # fetched at all — cheaper *and* nothing there to leak.
        visible = _messages_for_viewer(convo, self.request.user).prefetch_related(
            "reactions", "attachments", "mentions"
        )
        queryset = _with_reply_counts(visible)

        root_id = self.request.query_params.get("thread_root")
        if root_id is not None:
            root_id = _message_id_param(root_id, "thread_root")
            # The root itself is part of its own thread — it's the first thing
            # the focused view shows. If the viewer is clipped out of the root
            # they simply get the replies they can see and the client renders
            # the missing head; nothing here has to special-case that, because
            # the clipping already did.
            queryset = queryset.filter(Q(pk=root_id) | Q(thread_root_id=root_id))

        # ``?ids=`` (Phase 9b M5) — resolve specific messages, which is how the
        # app renders a reply's collapsed quote now that the transcript pages
        # lazily. Composes with ``thread_root`` rather than excluding it: both
        # are filters on one queryset, so there's nothing to arbitrate.
        raw_ids = self.request.query_params.get("ids")
        if raw_ids is not None:
            # ``"1,,2"`` and a trailing comma are the ordinary shape of a joined
            # list, not an error worth a 400 — drop the empties and judge what's
            # left. Anything that isn't a number still fails loudly.
            parts = [part for part in raw_ids.split(",") if part.strip()]
            if len(parts) > MESSAGE_IDS_MAX:
                raise ValidationError(
                    f"ids takes at most {MESSAGE_IDS_MAX} message ids."
                )
            ids = [_message_id_param(part, "ids") for part in parts]
            # An empty ``ids=`` asks for nothing, and gets it. Falling through to
            # an unfiltered queryset would quietly hand back the whole thread —
            # the one wrong answer available here.
            queryset = queryset.filter(pk__in=ids)

        # ``?media=1`` (Phase 9b M7) — only messages carrying a photo, which is
        # what the thread info screen's media gallery loads. A third filter on
        # the same queryset for the third time and the same reason: the gallery
        # must not be able to show a photo the transcript above it wouldn't, and
        # the surest way to guarantee that is for both to be the *same* clipped
        # set with the same code deciding it. Pairs with ``?order=desc`` — a
        # gallery reads newest-first — which composes because these are all just
        # filters.
        #
        # Tombstones are excluded here, not just blanked: a deleted message's
        # attachments are actually gone (see ``MessageDetailView.delete``), so a
        # gallery row for one would be a permanent broken image.
        if self.request.query_params.get("media") == "1":
            queryset = queryset.filter(
                attachments__isnull=False, deleted_at__isnull=True
            ).distinct()

        # Newest-first on request (Phase 9b M5). Mirrors ``Message.Meta.ordering``
        # exactly, reversed on both terms — the id tiebreak matters as much here
        # as it does ascending, or two messages sharing a timestamp can swap
        # places between pages and land in the list twice.
        if self.request.query_params.get("order") == "desc":
            queryset = queryset.order_by("-created_at", "-id")
        return queryset

    def post(self, request, pk):
        convo, my_status = self._conversation()
        _assert_can_send(request.user, convo, my_status)
        visible = _messages_for_viewer(convo, request.user)
        serializer = MessageCreateSerializer(
            data=request.data,
            context={
                # The sender's own clipped set decides what they may reply to —
                # see the serializer. Sending it in keeps the clipping rule in
                # this module, where its four other callers already live.
                "visible_messages": visible,
                # And who they may *name* (Phase 9b M8), for the same reason:
                # membership is decided here, so the serializer is handed the
                # answer rather than working it out a second way.
                "mentionable_ids": _mentionable_user_ids(convo, request.user),
            },
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        limits.spend(request.user, "messages")
        files = data.get("attachments") or []
        if files:
            limits.start_photos(request.user, len(files))
            limits.check_storage(
                request.user,
                sum(f.size for f in [*files, *data["attachment_thumbnails"]]),
            )
        now = timezone.now()
        with transaction.atomic():
            message = Message.objects.create(
                conversation=convo,
                sender=request.user,
                text=data["text"],
                # ``thread_root`` is derived from this in ``Message.save`` — one
                # level deep, always.
                reply_to_id=data.get("reply_to_id"),
            )
            # Photos (Phase 9b M7). Written straight to storage: they arrive
            # already resized, EXIF-stripped and re-encoded by the phone, and
            # deliberately do **not** go through ``api.imaging.process_image`` —
            # that path decodes, which is exactly what stops working when the
            # server is handed ciphertext under E2E. See ``MessageAttachment``.
            # Inside the transaction with the message, so a half-attached message
            # can never be announced by the push enqueued below it.
            # ``strict=True``: the serializer has already refused a payload whose
            # lists don't line up, so a mismatch here is a bug in *this* file, and
            # silently truncating to the shortest list would store a photo with
            # another photo's dimensions rather than raising.
            for file, thumbnail, width, height in zip(
                files,
                data.get("attachment_thumbnails") or [],
                data.get("attachment_widths") or [],
                data.get("attachment_heights") or [],
                strict=True,
            ):
                MessageAttachment.objects.create(
                    message=message,
                    kind=MessageAttachment.Kind.IMAGE,
                    file=file,
                    thumbnail=thumbnail,
                    size=file.size + thumbnail.size,
                    width=width,
                    height=height,
                )
            # Mentions (Phase 9b M8). Written *before* the push enqueue below,
            # which reads them to decide who a muted thread still has to reach —
            # the ordering inside the transaction is what makes the override
            # work on the very message that does the mentioning.
            MessageMention.objects.bulk_create(
                [
                    MessageMention(message=message, user_id=user_id)
                    for user_id in data.get("mention_ids") or []
                ]
            )
            # Bump activity so the thread rises to the top of both lists.
            Conversation.objects.filter(pk=convo.pk).update(updated_at=now)
            # Sending implies you've read everything up to now.
            ConversationRead.objects.update_or_create(
                conversation=convo,
                user=request.user,
                defaults={"last_read_at": now},
            )
            # Buzz the other participants' phones (issue #118). Enqueue only —
            # the send is out-of-band, so Expo being slow or down can never slow
            # down or fail sending a message. Who actually gets one (visibility,
            # mute, coalescing) is decided in one place; see the helper.
            notifications.enqueue_message_pushes(message)
        out = MessageSerializer(message, context={"request": request})
        return Response(out.data, status=status.HTTP_201_CREATED)


class ConversationReadView(APIView):
    """Your read marker for one thread. ``POST`` marks it read up to now, which
    clears your unread count; ``DELETE`` marks it **unread** again (Phase 9b
    M6).

    Participant-only (404 otherwise) — resolved via ``_thread_for_viewer`` so
    this works for a group chat member (any non-left status) too, not just a
    legacy direct pair; a pending member marking read is harmless (they can't
    see any messages yet anyway, since ``visible_messages_for`` clips to their
    intervals).

    **It resolves through the same gate the reads do.** It used to take the
    membership-only route, so after a block the thread 404'd on the list, the
    detail and ``/messages/`` while these two still answered: ``DELETE``
    returned a live unread count computed off the hidden thread — a yes/no
    oracle for "does the person who blocked me still have an undeleted message
    waiting for me" — and ``POST`` wrote a ``ConversationRead`` row, which *is*
    the read receipt the other side sees, so a blocked party could still move a
    tick that surfaces to them the moment the block is lifted. A block is the
    safety feature; it can't be the one gate a write path skips.
    """

    def post(self, request, pk):
        user = request.user
        convo, _my_status = _thread_for_viewer(pk, user)
        ConversationRead.objects.update_or_create(
            conversation=convo,
            user=user,
            defaults={"last_read_at": timezone.now()},
        )
        # The new total rides on the answer so a phone can correct its icon badge
        # at once. Fetching it separately is a second round trip, and iOS may
        # suspend the app before that lands when someone reads and leaves.
        return Response(
            {
                "detail": "Marked read.",
                "unread_total": unread_message_total(user),
            },
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        """Mark the thread unread — for the people who use the badge as a
        to-do list ("I'll reply properly later").

        **It moves the marker to just behind the newest message you didn't
        send, rather than deleting the row.** Deleting is the obvious reading of
        "un-read this" and it's wrong: with no marker at all, *every* message in
        the thread's history counts as unread, so a chat you have read to the
        end and flagged for later would come back wearing "99+". The count is
        supposed to mean "this many are waiting for you", so the smallest edit
        that makes the thread unread is the honest one — and it lands at 1,
        because everything after the newest incoming message is your own.

        Three details, each load-bearing:

        - **Interval-clipped**, through ``_messages_for_viewer`` like everything
          else here. A member with a gap in their membership must not have their
          marker parked against a message they were never shown, which would
          hand them a permanent unread count for something they can't open.
        - **Not your own message, and not a tombstone** — neither counts toward
          unread (see ``unread_count_for``), so aiming at one would produce a
          thread that says it's read the moment you refresh.
        - **A microsecond behind**, because the unread rule is strictly
          ``created_at > last_read_at``. Postgres stores microsecond precision,
          so this is the smallest representable step rather than an arbitrary
          nudge.

        🔒 **It retracts your read receipt too, and that is the intended
        reading.** ``last_read_at`` is one column and ``attach_read_receipts``
        serves the ticks from it, so moving the marker back flips the sender's
        ✓✓ to ✓ on the message you just un-read. Deliberately not given a second
        never-decreasing column: two markers would mean the badge and the tick
        could disagree about whether you read something, which is the drift this
        module keeps closing everywhere else. Saying "actually, I haven't dealt
        with this" to yourself and to them is one honest statement — and on a
        privacy-first app the direction to err is *fewer* claims about what
        someone has read, not more. Pinned by
        ``test_marking_unread_retracts_the_read_receipt``.

        400 when there's nothing to mark unread (an empty thread, or one where
        every visible message is yours). The clients hide the action in that
        case; saying so plainly beats a 200 that visibly does nothing.
        """
        user = request.user
        convo, _my_status = _thread_for_viewer(pk, user)
        target = (
            _messages_for_viewer(convo, user)
            .filter(deleted_at__isnull=True)
            .exclude(sender=user)
            .order_by("-created_at", "-id")
            .first()
        )
        if target is None:
            raise ValidationError(
                {"detail": "There's nothing here to mark unread."}
            )
        last_read_at = target.created_at - timedelta(microseconds=1)
        ConversationRead.objects.update_or_create(
            conversation=convo, user=user, defaults={"last_read_at": last_read_at},
        )
        return Response(
            {"unread_count": unread_count_for(convo, user, last_read_at)},
            status=status.HTTP_200_OK,
        )


class ConversationMuteView(APIView):
    """Mute or unmute this thread's push notifications for *you*
    (``POST``/``DELETE /conversations/<pk>/mute/``) — issue #118.

    POST mutes, DELETE unmutes; both return the mute state so a client can
    render from the response without a refetch. Per-participant, so muting a
    busy group chat is your choice alone and doesn't silence it for anyone else.

    **Mute stops the buzz, not the messages.** The thread keeps accruing unread
    messages and keeps its badge — see ``Participant.muted_at`` for why that's
    the deliberate scope rather than hiding the thread.

    Member-only (404 otherwise, like every other conversation endpoint — a
    thread you're not in doesn't reveal it exists), and resolved through
    ``_thread_for_viewer`` so a thread a block has taken away can't still be
    muted; see ``ConversationReadView``, which skipped the same gate for the
    same reason. A ``pending`` member may mute too: they'll be promoted
    eventually, and pre-emptively silencing a chat you were dragged into is a
    reasonable thing to want. 404 for a legacy Participant-less direct thread,
    which has no row to hold the flag; those can't generate message pushes
    either, so they're already silent.
    """

    def _participant(self, pk, user):
        convo, _my_status = _thread_for_viewer(pk, user)
        participant = Participant.objects.filter(
            conversation=convo, user=user, left_at__isnull=True
        ).first()
        if participant is None:
            raise NotFound()
        return participant

    def _set(self, request, pk, muted_at):
        participant = self._participant(pk, request.user)
        participant.muted_at = muted_at
        participant.save(update_fields=["muted_at"])
        return Response({"muted": muted_at is not None}, status=status.HTTP_200_OK)

    def post(self, request, pk):
        return self._set(request, pk, timezone.now())

    def delete(self, request, pk):
        return self._set(request, pk, None)


class ConversationPushPreviewView(APIView):
    """What this conversation's notification should say
    (``GET /conversations/<pk>/push-preview/``) — Phase 10b.

    Called by the **iOS notification service extension**, not by the app: a push
    arrives carrying the contentless body, the extension wakes, asks this, and
    replaces the body before the notification is shown. So the message text
    reaches the phone over TLS from us, on the one leg of the journey with no
    third party on it, and never enters the push path at all. See
    ``api/push_preview.py`` for the credential and docs/reference/notifications.md
    for the delivery pipeline.

    **Conversation-scoped, not message-scoped**, which is not merely a taste.
    ``enqueue_message_pushes`` coalesces a burst into one queued row, so a
    message id in the payload would be the *first* message of the burst — asking
    about it would show the oldest unread message and never the newest. Asking
    "what should this thread's notification say" sidesteps that, is the right
    question for a notification that is about a thread, and is the shape Phase 9c
    will want when the answer comes from local decryption instead.

    **404, never 403**, for a thread the caller isn't in — the convention every
    other conversation route follows, and it matters more here than most: this
    endpoint is reachable with a credential that has no other power, so a 403
    would let anyone holding one walk ``1..5000`` and map how many private
    threads the install has and, ids being sequential, roughly when each was
    created. Throttled for the same reason; DRF's throttling is opt-in per view
    (there is no ``DEFAULT_THROTTLE_CLASSES``), so leaving it off would leave
    that walk unlimited.

    **204 means "keep the body you already have."** Three separate cases produce
    it — previews off for this device, nothing visible to describe, or every
    visible message being the caller's own — and the extension treats all of them
    the same way it treats a timeout or a 500: show the contentless line the
    server already composed. Every failure path lands on a notification that
    still says *something*, because a push that goes silent when an extension has
    a bad day is worse than a vague one.

    **Returns a finished ``body``, not its ingredients.** Composition stays on
    the side that can be unit-tested; an extension assembling fields would put a
    title over a blank line for the uncaptioned photo that ``message_push_body``
    handles, and render "Ada in " for every 1:1.

    ``unread_count`` is returned before anything renders it — the wording
    question ("3 new messages" as prose or as a badge?) is deliberately left
    until there is a real lock screen to look at. It is **not** free: it costs
    about four statements, because ``unread_count_for`` re-enters
    ``_messages_for_viewer`` and repeats the participant and interval lookups
    done a few lines above, plus the ``ConversationRead`` read that feeds it.
    Paid on purpose. That helper is documented as the single implementation of
    the unread rule precisely so the thread badge and the nav total can't
    disagree, and inlining a cheaper copy here to save three queries on a
    once-per-push request is how a third answer to "what is unread" gets born.
    """

    authentication_classes = [PushPreviewAuthentication]
    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "push_preview"

    def get(self, request, pk):
        device = request.auth
        # Checked first, and before the thread is resolved: a device with
        # previews off should learn nothing at all here, not even whether the
        # conversation exists. It shouldn't be asking — the push it received
        # carried no ``mutableContent``, so its extension was never woken — but
        # the flag is the user's decision and this is the side that enforces it.
        # A plain attribute read, not a defaulting ``getattr``: the field is
        # concrete and non-nullable on the only object this view's one
        # authenticator ever returns, so a default could only ever paper over a
        # future wiring mistake — and it would paper over it as a permanent 204,
        # indistinguishable from the user having turned previews off, with
        # nothing raised and nothing logged.
        if not device.show_previews:
            return Response(status=status.HTTP_204_NO_CONTENT)

        user = request.user
        # The whole visibility rule, and deliberately the *same* gate every other
        # per-thread route starts from rather than a second copy of it: 404 for a
        # thread they aren't in, have left, or that a block has taken away.
        convo, _my_status = _thread_for_viewer(pk, user)
        message = (
            # Interval-clipped, so a member sitting at ``pending`` or in the gap
            # between two intervals gets nothing — they cannot read the thread,
            # and a preview must never show what the app would then refuse to.
            _messages_for_viewer(convo, user)
            .filter(deleted_at__isnull=True)
            # Your own message is excluded for a case that happens constantly:
            # reply from the web between a push being queued and delivered, and
            # without this the lock screen shows a notification titled "New
            # message from Ada" whose body is your own words.
            .exclude(sender=user)
            .order_by("-created_at", "-id")
            # ``mentions`` only: the body helper iterates those, but asks
            # ``attachments`` for an ``exists()``, which doesn't read a prefetch
            # cache — prefetching it would buy a second query, not save one.
            .prefetch_related("mentions")
            .select_related("conversation")
            .first()
        )
        if message is None:
            return Response(status=status.HTTP_204_NO_CONTENT)

        # **Mute is deliberately not consulted.** It is a delivery policy, not a
        # permission one, and by the time this is called a push has already been
        # delivered — which means the mute question was answered upstream at
        # enqueue, including the @mention carve-out that beats it. This
        # endpoint's job is visibility only, and second-guessing that decision
        # here would silence the previews for exactly the mentions that were
        # allowed through to be read.
        read_at = (
            ConversationRead.objects.filter(conversation=convo, user=user)
            .values_list("last_read_at", flat=True)
            .first()
        )
        return Response(
            {
                "body": notifications.message_push_body(
                    message, user.id, preview=True
                ),
                "unread_count": unread_count_for(convo, user, read_at),
            },
            status=status.HTTP_200_OK,
        )


class MessageDetailView(APIView):
    """Edit (PATCH) or delete (DELETE) one message at
    ``/conversations/<pk>/messages/<message_id>/``.

    **Delete** is a soft delete (v1 scope): only the sender can delete, and only
    their own message. The row stays — blanked, with ``deleted_at`` set — so the
    thread still renders a "message deleted" placeholder in the right spot rather
    than silently reshuffling. 404 if it isn't your message or isn't in this
    thread.

    **Edit** (Phase 9b M1) answers the first real beta complaint — there was no
    way to fix a typo. Body ``{ "text": ... }``, validated by exactly the same
    rules as sending. Four things must hold, and each one is a deliberate answer
    to "why not just let people edit anything":

    - **The message must be one you can see** (404) — looked up through
      ``_messages_for_viewer``, so it's interval-clipped exactly like the thread
      and like ``can_view_message``'s report gate. A member who was ``pending``
      across a gap can't so much as learn that a message from inside that gap
      exists: without this the 403/404 split below would answer that question for
      them. Same rule in all three places, deliberately — a second copy of the
      messaging safety gate would drift from the first.
    - **You must be the sender** (403, not 404 — unlike delete, which never had a
      legitimate cross-user caller. Within the clipped set the message is visibly
      there in your thread and you already know who sent it, so 403 leaks nothing
      and pretending it doesn't exist would be theatre).
    - **Not deleted** (400) — there's no text left to correct, and re-filling a
      tombstone would resurrect a message the thread already showed as gone.
    - **Within ``MESSAGE_EDIT_WINDOW``** (403) — see the constant.
    - **You must still be able to send here** — an edit writes new text into the
      thread, so a member who was severed or disconnected can't use their
      unexpired window as a back door.

    *(The 404-for-delete / 403-for-edit asymmetry on one URL is deliberate and
    settled: both are safe now that each is scoped to what the caller can already
    see, and re-shaping DELETE's long-shipped contract to match would be churn
    for symmetry's sake.)*

    Deliberately, an edit does **not** bump ``Conversation.updated_at``: fixing a
    typo shouldn't jump the thread to the top of everyone's conversation list.
    The list preview still updates, because it reads the latest message row.
    """

    @transaction.atomic
    def patch(self, request, pk, message_id):
        convo, my_status = _thread_for_viewer(pk, request.user)
        # Scoped to the viewer's *visible* messages, not the whole thread — see
        # the first bullet above. Your own message inside the edit window is
        # always in this set, so nothing legitimate is excluded.
        message = get_object_or_404(
            _messages_for_viewer(convo, request.user), pk=message_id
        )
        if message.sender_id != request.user.id:
            raise PermissionDenied("You can only edit your own messages.")
        lock_row(message)
        if message.is_deleted:
            raise ValidationError("This message was deleted.")
        if timezone.now() - message.created_at > MESSAGE_EDIT_WINDOW:
            raise PermissionDenied(
                "It's too late to edit this message."
            )
        _assert_can_send(request.user, convo, my_status)

        # ``text`` is optional on *create* (M7: a photo needs no caption), which
        # gave it a ``""`` default — and a default turns "the client forgot the
        # field" into "the client asked for an empty caption". On create that's
        # harmless, because the cross-field check still refuses a message that is
        # neither text nor photo. On an edit it isn't: a PATCH that omits ``text``
        # would sail through for a photo message and silently wipe its caption.
        # An edit is a statement about the text, so the text has to be present.
        if "text" not in request.data:
            raise ValidationError({"text": "This field is required."})

        serializer = MessageCreateSerializer(
            data=request.data,
            # An edit sends no files, so the serializer can't see that this is a
            # photo message — and a photo message may be edited down to no
            # caption at all, where a text one may not be edited into nothing.
            # Told, not fetched: on the create path there's no row to ask.
            # (Attachments themselves are **not** editable — the parts are
            # ignored here. Swapping the photo under a message someone has
            # already seen is the thing the "Edited" marker can't honestly
            # disclose, and the 15-minute window doesn't make it safer.)
            context={"has_attachments": message.attachments.exists()},
        )
        serializer.is_valid(raise_exception=True)
        message.text = serializer.validated_data["text"]
        message.edited_at = timezone.now()
        message.save(update_fields=["text", "edited_at"])
        out = MessageSerializer(message, context={"request": request})
        return Response(out.data, status=status.HTTP_200_OK)

    def delete(self, request, pk, message_id):
        message = get_object_or_404(
            Message,
            pk=message_id,
            conversation_id=pk,
            sender=request.user,
        )
        if message.hidden_at:
            # As for a comment: this only dismisses the notice.
            message.hidden_at = None
            message.save(update_fields=["hidden_at"])
        if not message.is_deleted:
            with transaction.atomic():
                hiding.keep_if_reported(message)
                message.text = ""
                message.deleted_at = timezone.now()
                message.save(update_fields=["text", "deleted_at"])
                # 🔒 Photos are **hard** deleted, files and all, even though the
                # message itself is only soft deleted (Phase 9b M7).
                #
                # The tombstone exists to keep the thread's shape — an empty slot
                # where something was — and blanked text achieves that. A photo
                # is different in kind: the row's ``file`` is a URL any signed-in
                # member can fetch directly (media is gated at the door, not
                # per-author — see deploy.md), so leaving it would mean "delete"
                # removed the caption and left the picture on the internet. When
                # someone deletes a photo they sent, the photo is what they mean.
                #
                # Deleting the rows alone would orphan the files on disk; the
                # post_delete receiver (api/media_cleanup.py) sweeps them once
                # this transaction commits. Not inline, because a rollback would
                # otherwise restore the attachment rows with their JPEGs already
                # destroyed: a live row pointing at nothing, which renders as a
                # permanently broken image.
                message.attachments.all().delete()
        return Response(
            {"detail": "Message deleted."}, status=status.HTTP_200_OK
        )


def unread_message_total(user):
    """``user``'s unread-message count across every conversation they can see.

    Mirrors the per-thread unread rule (not yours, not deleted, newer than your
    read marker) applied to each conversation's interval-clipped visible set (a
    query per conversation — family scale, same trade-off
    ``decorate_conversations`` makes), and ignores blocked/inactive threads via
    ``user_conversations``.

    Extracted from ``UnreadMessageCountView`` so the push drain's icon-badge
    count (issue #179) is the *same* number the nav badge shows rather than a
    second, subtly-different reimplementation of the unread rule — the failure
    mode being an icon that says 3 over an app that says 2.
    """
    conversations = user_conversations(user)
    if not conversations:
        return 0
    read_at_by_convo = dict(
        ConversationRead.objects.filter(
            conversation_id__in=[c.id for c in conversations], user=user
        ).values_list("conversation_id", "last_read_at")
    )
    return sum(
        unread_count_for(convo, user, read_at_by_convo.get(convo.id))
        for convo in conversations
    )


class UnreadMessageCountView(APIView):
    """Your total unread-message count across all conversations, for the nav
    badge (``GET /messages/unread-count/``). See ``unread_message_total``."""

    def get(self, request):
        return Response({"count": unread_message_total(request.user)})


class BlockView(APIView):
    """Block (POST) or unblock (DELETE) the user at ``/users/<pk>/block/``.

    Blocking is the strong, explicit cut: it hides your conversation from both
    of you, stops further messages, and bars (re)connecting — and it also removes
    any existing connection between you, so blocking someone disconnects them.
    Idempotent both ways. You can't block yourself (400) or someone whose profile
    you can't open (404), since ``GET /blocks/`` names whoever you've blocked.
    DELETE lifts only *your* block; if they've also blocked you, that stays.
    """

    def post(self, request, pk):
        target = viewable_person_or_404(request.user, pk, include_blockers=True)
        if target == request.user:
            return Response(
                {"detail": "You can't block yourself."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        now = timezone.now()
        with transaction.atomic():
            Block.objects.get_or_create(
                blocker=request.user, blocked=target
            )
            remember_ended(request.user, target)
            # Blocking severs any connection — you shouldn't stay "connected"
            # to someone you've blocked — so it ends it exactly the way
            # disconnecting does, including dropping the follow rows that rode
            # on it (#382): unblocking must not silently switch those pushes
            # back on, which is what leaving them would do.
            end_connection(request.user, target, now)
            # Having found you before doesn't survive you blocking them.
            ProfileAccess.objects.filter(
                viewer=target, person=request.user
            ).delete()
        return Response(
            {"detail": "Blocked.", "is_blocked": True},
            status=status.HTTP_200_OK,
        )

    def delete(self, request, pk):
        # Looked up only if there was nothing to lift, so you can unblock an
        # account that has since been deactivated.
        deleted, _ = Block.objects.filter(
            blocker=request.user, blocked_id=pk
        ).delete()
        if not deleted:
            viewable_person_or_404(request.user, pk)
        return Response(
            {"detail": "Unblocked.", "is_blocked": False},
            status=status.HTTP_200_OK,
        )


class BlockedPeopleView(APIView):
    """``GET /blocks/`` — the people *you* have blocked, most recent first.

    Blocked people are left out of search, so without this there'd be no way
    back to an Unblock button. It never says who has blocked you. Names only,
    like anyone you're not connected with, and not paginated: a partial list
    would hide a block from the person who set it.
    """

    def get(self, request):
        blocks = (
            Block.objects.filter(blocker=request.user, blocked__is_active=True)
            .select_related("blocked")
            .order_by("-created_at", "-pk")
        )
        return Response(
            {
                "results": [
                    {"id": b.blocked_id, "display_name": b.blocked.display_name}
                    for b in blocks
                ]
            }
        )


class DisconnectImpactView(APIView):
    """``GET /users/<pk>/disconnect-impact/`` — the chats a disconnect or
    block against this user would drop you out of, so the frontend can warn
    before the user confirms."""

    def get(self, request, pk):
        other = viewable_person_or_404(request.user, pk)
        chats = _shared_active_chats(request.user, other)
        data = [
            {"id": c.id, "title": _chat_label(c, request.user), "kind": c.kind}
            for c in chats
        ]
        return Response({"chats": data})


# --- Groups (Phase 6) ----------------------------------------------------------


def _active_admin_count(group_id):
    return GroupMembership.objects.filter(
        group_id=group_id, status=ACTIVE, role=ADMIN
    ).count()


def _member_group_or_404(user, pk):
    """Fetch a group the user is an **active** member of, or 404.

    404 (not 403) for a non-member so a private group's existence isn't leaked —
    the same discipline as a non-connection's profile. Stashes the caller's role
    on the instance as ``_your_role`` for the admin-gate checks and the response.
    """
    group = get_object_or_404(Group, pk=pk)
    role = group_role(user, group.id)
    if role is None:
        raise NotFound()
    group._your_role = role
    return group


def _attach_roles(groups, user):
    """Attach each group's ``_your_role`` for ``user`` in one query (no N+1)."""
    groups = list(groups)
    ids = [g.id for g in groups]
    roles = dict(
        GroupMembership.objects.filter(
            group_id__in=ids, user=user, status=ACTIVE
        ).values_list("group_id", "role")
    )
    for g in groups:
        g._your_role = roles.get(g.id)
    return groups


def parse_bool(value):
    """Coerce a request flag (query param or form field) to a bool.

    Accepts the common truthy spellings a browser or user might send; anything
    else (including ``None``) is False. One helper so every boolean flag in the
    API reads the same tokens instead of each endpoint inventing its own set.
    """
    return str(value).strip().lower() in ("1", "true", "on", "yes")


class GroupListCreateView(generics.ListCreateAPIView):
    """List the groups you're an active member of (GET) or create one (POST).

    GET is ordered by name (not "relevance" — the no-algorithm rule applies here
    too), each row carrying ``member_count`` and ``your_role``. POST creates the
    group and makes you its first member as an **admin**, atomically; accepts an
    optional multipart ``avatar`` (validated + downscaled + EXIF-stripped).
    """

    serializer_class = GroupSerializer
    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def get_queryset(self):
        user = self.request.user
        # Filter via Exists (a subquery, no join) so the member_count Count has
        # the memberships table to itself and can't double-count.
        mine = GroupMembership.objects.filter(
            group=OuterRef("pk"), user=user, status=ACTIVE
        )
        return (
            Group.objects.filter(Exists(mine))
            .annotate(
                member_count=Count(
                    "memberships", filter=Q(memberships__status=ACTIVE)
                )
            )
            .order_by("name", "id")
        )

    def list(self, request, *args, **kwargs):
        queryset = self.get_queryset()
        page = self.paginate_queryset(queryset)
        source = page if page is not None else list(queryset)
        _attach_roles(source, request.user)
        serializer = self.get_serializer(source, many=True)
        if page is not None:
            return self.get_paginated_response(serializer.data)
        return Response(serializer.data)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        avatar_file = request.FILES.get("avatar")
        limits.spend(request.user, "groups")
        processed = (
            limits.accept_avatar(request.user, avatar_file) if avatar_file else None
        )

        with transaction.atomic():
            group = Group.objects.create(
                name=serializer.validated_data["name"],
                description=serializer.validated_data.get("description", ""),
                creator=request.user,
            )
            if processed is not None:
                save_avatar(group, processed)
                group.save(update_fields=AVATAR_FIELDS)
            # The creator is the group's first member, and its admin.
            GroupMembership.objects.create(
                group=group, user=request.user, role=ADMIN, status=ACTIVE
            )

        group.member_count = 1
        group._your_role = ADMIN
        out = self.get_serializer(group)
        return Response(out.data, status=status.HTTP_201_CREATED)


class GroupDetailView(APIView):
    """A single group: read (GET, members), edit (PATCH, admins), delete
    (DELETE, admins) at ``/groups/<pk>/``.

    Non-members get 404 everywhere (don't leak a private group's existence); a
    member who isn't an admin gets 403 on PATCH/DELETE.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def _serialize(self, group, request):
        group.member_count = group.active_member_count()
        return GroupSerializer(group, context={"request": request}).data

    def get(self, request, pk):
        group = _member_group_or_404(request.user, pk)
        return Response(self._serialize(group, request))

    def patch(self, request, pk):
        group = _member_group_or_404(request.user, pk)
        if group._your_role != ADMIN:
            raise PermissionDenied("Only an admin can edit this group.")
        serializer = GroupSerializer(
            group,
            data=request.data,
            partial=True,
            context={"request": request},
        )
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        update_fields = []
        if "name" in data:
            group.name = data["name"]
            update_fields.append("name")
        if "description" in data:
            group.description = data["description"]
            update_fields.append("description")

        avatar_file = request.FILES.get("avatar")
        remove_avatar = avatar_file is None and parse_bool(
            request.data.get("remove_avatar")
        )
        # Validate/downscale before opening the transaction: it's the expensive
        # part, and a rejected upload should 400 without having started one.
        processed = (
            limits.accept_avatar(request.user, avatar_file)
            if avatar_file is not None
            else None
        )
        if processed is not None or remove_avatar:
            update_fields += AVATAR_FIELDS

        if not update_fields:
            return Response(self._serialize(group, request))

        # Atomic because replacing or clearing an avatar destroys the *old*
        # files, and that sweep is deferred to the commit (issue #224).
        # ``ATOMIC_REQUESTS`` is off, so with no transaction open the sweep runs
        # immediately — and a failure in the ``save()`` below would then leave
        # every member looking at a group avatar whose JPEG is already gone,
        # unrepairable without a re-upload.
        with transaction.atomic():
            if processed is not None:
                save_avatar(group, processed)
            elif remove_avatar:
                clear_avatar(group)
            group.save(update_fields=list(dict.fromkeys(update_fields)))
        return Response(self._serialize(group, request))

    def delete(self, request, pk):
        group = _member_group_or_404(request.user, pk)
        if group._your_role != ADMIN:
            raise PermissionDenied("Only an admin can delete this group.")
        # Cascades to memberships, the group's posts (and their image rows +
        # comments), its events (and their album photos) and its chats (and
        # their messages + attachment rows) via the FKs. Every file behind those
        # rows — **including other members' photos**, which outlive their author
        # leaving the group — is swept by the post_delete receiver as the
        # collector walks the cascade. See api/media_cleanup.py. Its events'
        # polls are locked first so a vote in flight can't deadlock the delete
        # (``_lock_polls``).
        with transaction.atomic():
            _lock_polls(Poll.objects.filter(event__group=group))
            group.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class GroupPostsView(CommentCountMixin, ReactionContextMixin, generics.ListAPIView):
    """A group's timeline (``GET /groups/<pk>/posts/``): its posts, newest-first,
    paginated. Members only — a non-member (or unknown group) gets 404, so a
    private group's contents and existence stay hidden.

    Within the group the same connection gate as everywhere else applies (via
    ``visible_posts``): you see posts by members you're connected with, not by
    co-members you don't know — and never by a deactivated author."""

    serializer_class = PostSerializer

    def get_queryset(self):
        pk = self.kwargs["pk"]
        if not is_group_member(self.request.user, pk):
            raise NotFound()
        return visible_posts(self.request.user, group=pk)


class GroupMembersView(APIView):
    """List a group's members (GET) or invite someone (POST) at
    ``/groups/<pk>/members/``.

    Members only (404 otherwise). **Any active member** may invite — but only
    one of their own connections (``can_add_to_group``), so no stranger is pulled
    into a shared space. The invite lands as a pending row the invitee accepts
    from their invites inbox (consent-first).
    """

    def get(self, request, pk):
        if not is_group_member(request.user, pk):
            raise NotFound()
        members = (
            GroupMembership.objects.filter(
                group_id=pk, status=ACTIVE, user__is_active=True
            )
            .select_related("user")
            # Admins first, then by name — a stable, non-ranked order.
            .order_by(
                "role",
                "user__first_name",
                "user__last_name",
                "user__email",
            )
        )
        return Response(
            GroupMemberSerializer(
                members, many=True, context={"request": request}
            ).data
        )

    def post(self, request, pk):
        group = get_object_or_404(Group, pk=pk)
        if not is_group_member(request.user, group.id):
            raise NotFound()

        user_id = _body(request).get("user_id")
        if user_id is None:
            # `is None`, not falsy: a `user_id` of `false` or `0` was *sent*, so
            # "this field is required" would be the wrong answer — and `false`
            # has to reach `_int_id` to be refused as an id rather than read as
            # user 1. Matches `_create_direct`.
            raise ValidationError({"user_id": "This field is required."})
        invitee = get_object_or_404(
            User, pk=_int_id(user_id, "user_id"), is_active=True
        )
        if invitee == request.user:
            raise ValidationError({"user_id": "You're already in this group."})

        # Report an existing membership/invite *before* the connection gate:
        # co-members needn't be connected, so an already-in member who isn't your
        # connection should hear "already a member", not a misleading "you're not
        # connected".
        existing = GroupMembership.objects.filter(
            group=group, user=invitee
        ).first()
        if existing is not None:
            detail = (
                "They're already a member."
                if existing.status == ACTIVE
                else "They've already been invited."
            )
            raise ValidationError({"user_id": detail})

        if not can_add_to_group(request.user, invitee):
            raise PermissionDenied(
                "You can only invite people you're connected with."
            )
        try:
            with transaction.atomic():
                GroupMembership.objects.create(
                    group=group,
                    user=invitee,
                    role=MEMBER,
                    status=INVITED,
                    invited_by=request.user,
                )
        except IntegrityError:
            # A concurrent invite won the race; the one-row-per-pair constraint
            # rejected ours.
            raise ValidationError(
                {"user_id": "They've already been invited."}
            ) from None
        # Notify the invitee (Phase 8).
        notifications.create_notification(
            recipient=invitee,
            actor=request.user,
            kind=Notification.Kind.GROUP_INVITE,
            group=group,
        )
        return Response(
            {"detail": "Invitation sent."}, status=status.HTTP_201_CREATED
        )


class GroupMemberDetailView(APIView):
    """Remove a member, or leave the group yourself
    (``DELETE /groups/<pk>/members/<user_id>/``).

    You can always remove **yourself** (leave); removing **someone else** is
    admin-only. The last-admin guardrail applies either way: an admin can't leave
    or be removed while they're the only admin — promote someone first — so a
    group is never orphaned.

    Dropping the membership also drops the departing user from every chat
    scoped to this group: their participant row in each such ``Conversation``
    is deactivated and tombstoned with ``left_at`` (mirroring
    ``ConversationLeaveView``), then ``promote_participants`` re-runs for the
    others. Membership delete + chat departure happen in one transaction.
    """

    def delete(self, request, pk, user_id):
        group = get_object_or_404(Group, pk=pk)
        my_role = group_role(request.user, group.id)
        if my_role is None:
            raise NotFound()

        is_self = user_id == request.user.id
        if not is_self and my_role != ADMIN:
            raise PermissionDenied("Only an admin can remove members.")

        target = get_object_or_404(
            GroupMembership, group=group, user_id=user_id, status=ACTIVE
        )
        if target.role == ADMIN and _active_admin_count(group.id) <= 1:
            raise ValidationError(
                {
                    "detail": (
                        "Promote another member to admin first — a group must "
                        "keep at least one admin."
                    )
                }
            )
        with transaction.atomic():
            target.delete()
            now = timezone.now()
            for convo in Conversation.objects.filter(group_id=group.id):
                p = convo.participants.filter(user_id=user_id, left_at__isnull=True).first()
                if p is not None:
                    deactivate(p, now)
                    p.left_at = now
                    p.save(update_fields=["left_at"])
                    promote_participants(convo, now)
            # An event's visibility gate hangs off a *present* organiser (Phase
            # 8b), so a departing member's events can't linger — hand them to a
            # co-organiser, or cancel them (issue #419).
            events_on_departure(user_id, group.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class GroupMemberRoleView(APIView):
    """Promote/demote a member between admin and member
    (``POST /groups/<pk>/members/<user_id>/role/``), admin-only.

    Body ``{ role: "admin" | "member" }``. The last-admin guardrail blocks
    demoting the only admin.
    """

    def post(self, request, pk, user_id):
        group = get_object_or_404(Group, pk=pk)
        my_role = group_role(request.user, group.id)
        if my_role is None:
            raise NotFound()
        if my_role != ADMIN:
            raise PermissionDenied("Only an admin can change roles.")

        role = _body(request).get("role")
        if role not in (ADMIN, MEMBER):
            raise ValidationError({"role": 'Must be "admin" or "member".'})

        target = get_object_or_404(
            GroupMembership, group=group, user_id=user_id, status=ACTIVE
        )
        if (
            target.role == ADMIN
            and role == MEMBER
            and _active_admin_count(group.id) <= 1
        ):
            raise ValidationError(
                {"detail": "A group must keep at least one admin."}
            )
        if target.role != role:
            target.role = role
            target.save(update_fields=["role"])
        return Response({"detail": "Role updated."}, status=status.HTTP_200_OK)


class GroupInviteListView(generics.ListAPIView):
    """Your pending group invitations (``GET /group-invites/``) — the ones
    awaiting *your* acceptance, newest-first. Mirrors the connection-requests
    inbox."""

    serializer_class = GroupInviteSerializer

    def get_queryset(self):
        return (
            GroupMembership.objects.filter(
                user=self.request.user, status=INVITED
            )
            .select_related("group", "invited_by")
            .order_by("-created_at")
        )


class GroupInviteActionView(APIView):
    """Accept (join the group) or reject (delete the invite) a group invitation.
    Wired to two URLs via ``.as_view(action=...)``:
    ``/group-invites/<pk>/accept/`` and ``.../reject/``.

    Only the invitee may act on it: the row must be theirs and still pending,
    else 404 (we don't reveal invites addressed to others).
    """

    action = None

    def post(self, request, pk):
        invite = get_object_or_404(
            GroupMembership, pk=pk, user=request.user, status=INVITED
        )
        # Either way the invite has been dealt with — address its notification so
        # the unified badge stops counting it (reject deletes the membership row
        # but the notification targets the Group, which lives on). (Phase 8.)
        notifications.address_group_invite(request.user, invite.group)
        if self.action == "accept":
            invite.status = ACTIVE
            invite.save(update_fields=["status"])
            return Response({"detail": "Joined."}, status=status.HTTP_200_OK)
        invite.delete()
        return Response({"detail": "Declined."}, status=status.HTTP_200_OK)


# --- Notifications / activity centre (Phase 8) --------------------------------


def _notifications_for(user):
    """A user's notifications, newest-first, with everything the serializer needs
    to render text + deep-link URLs prefetched (no N+1 over a page)."""
    return (
        Notification.objects.filter(recipient=user)
        .select_related(
            "actor", "post", "post__author", "comment", "comment__post", "group",
            "event",
            # A comment now hangs off a post *or* an event, and the deep-link
            # builder reads the event's group to spell `/g/<gid>/events/<eid>`.
            # Without both of these a page of event-comment notifications is two
            # extra queries per row.
            "comment__event", "comment__event__group",
        )
        .order_by("-created_at", "-id")
    )


class NotificationListView(generics.ListAPIView):
    """Your notifications, newest-first, paginated (``GET /notifications/``).

    Scoped to ``request.user`` as recipient — you only ever see your own. Each
    item is the push-ready payload (see ``NotificationSerializer``). All target
    FKs cascade-delete, so a notification never outlives its target; there are no
    dead deep-links to filter here.
    """

    serializer_class = NotificationSerializer

    def get_queryset(self):
        return _notifications_for(self.request.user)


def unread_notification_total(user):
    """``user``'s unread (not-yet-*seen*) notification count. One aggregate."""
    return Notification.objects.filter(
        recipient=user, seen_at__isnull=True
    ).count()


def badge_count_for(user):
    """The number on ``user``'s **app icon** (issue #179): unread messages plus
    unread activity.

    One icon badge is one number, and there are deliberately two counts — the
    Messages badge and the activity bell — because messaging sits outside the
    activity centre (``docs/reference/notifications.md``). So the icon has to
    pick, and it sums: the icon means "things waiting for you", and precisely
    *because* messages are excluded from the bell there is nothing counted
    twice. The same decision that makes two in-app badges correct is what makes
    one summed icon badge honest.

    Deliberately the sum of the two numbers the app itself shows, via the same
    helpers the two endpoints use — the server's badge and the app's own
    ``setBadgeCountAsync`` have to agree, or the icon flickers between two
    answers every time a push lands.
    """
    return unread_message_total(user) + unread_notification_total(user)


class NotificationUnreadCountView(APIView):
    """Your unread (not-yet-*seen*) notification count, for the nav bell badge
    (``GET /notifications/unread-count/``). Unread = ``seen_at IS NULL`` — opening
    the centre clears the badge even though the items stay in the list."""

    def get(self, request):
        return Response({"count": unread_notification_total(request.user)})


class NotificationSeenView(APIView):
    """Mark your unread notifications **seen** (``POST /notifications/seen/``) —
    called when the activity centre is opened, clearing the badge while keeping
    every item in the list. Optional body ``{ids: [...]}`` scopes it to specific
    notifications; omit it to mark all currently-unread seen. Idempotent."""

    def post(self, request):
        qs = Notification.objects.filter(
            recipient=request.user, seen_at__isnull=True
        )
        body = _body(request)
        # `in`, not `.get() is not None`: an absent `ids` means "all my unread",
        # and a client that sent `{"ids": null}` because its array came back
        # undefined asked for something else entirely. Silently marking the whole
        # activity centre seen is the wrong way to read that.
        if "ids" in body:
            qs = qs.filter(id__in=_int_ids(body["ids"], "ids"))
        updated = qs.update(seen_at=timezone.now())
        return Response({"updated": updated})


class NotificationAddressedView(APIView):
    """Mark one notification **addressed** (``POST /notifications/<pk>/addressed/``)
    — the dulled, dealt-with state — when the user clicks it through to its
    target. Marking addressed also implies seen (you can't act on what you
    haven't seen), so we set ``seen_at`` too if it wasn't already. 404 if the
    notification isn't yours. Idempotent."""

    def post(self, request, pk):
        notification = get_object_or_404(
            Notification, pk=pk, recipient=request.user
        )
        now = timezone.now()
        fields = []
        if notification.addressed_at is None:
            notification.addressed_at = now
            fields.append("addressed_at")
        if notification.seen_at is None:
            notification.seen_at = now
            fields.append("seen_at")
        if fields:
            notification.save(update_fields=fields)
        return Response({"detail": "Addressed."})


class NotificationPreferencesView(APIView):
    """Read (GET) or update (PATCH) your per-kind notification preferences at
    ``/notification-preferences/``.

    Presented as a flat ``{kind: bool}`` map over the **mutable** kinds only
    (reply/reaction) — the connection/invite kinds are always-on and never
    appear. Absence of a stored row means enabled; PATCH accepts a partial map
    and upserts. A muted kind stops new notifications (``create_notification``
    checks this), which also suppresses future push."""

    def get(self, request):
        return Response(
            NotificationPreferencesSerializer().to_representation(request.user)
        )

    def patch(self, request):
        serializer = NotificationPreferencesSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        for kind, enabled in serializer.validated_data.items():
            NotificationPreference.objects.update_or_create(
                user=request.user, kind=kind, defaults={"enabled": enabled}
            )
        # Return the full, freshly-merged map so the client has the source of truth.
        return Response(
            NotificationPreferencesSerializer().to_representation(request.user)
        )


# --- Content reports (Phase 7 — takedown path) ---------------------------------


def can_view_message(user, message):
    """Whether ``user`` may see ``message`` — the report gate for a message
    target, and the exact same rule the thread itself uses.

    Three conditions:

    1. They're a member of the conversation at all (``_viewer_participant_status``).
    2. For a direct thread, the pair isn't blocked either way — a blocked thread
       404s everywhere else, so it must here too. **This is deliberately the
       block half of ``_conversation_visible`` and not the whole of it**: that
       helper also hides a direct thread whose other account is *deactivated*,
       and applying it here would take the report path away exactly when the
       other party has been banned. Reporting is the safety valve, and the
       reasoning below about demotion applies just as much to the other person
       vanishing — being unable to reach the thread shouldn't disarm you.
       The consequence is that a message in a deactivated pair's thread stays
       reactable/reportable by id while the thread itself 404s; nothing is
       readable that wasn't already, and neither action reaches a banned
       account. Don't "fix" this into ``_conversation_visible`` without
       deciding that question first.
    3. The message falls inside one of their access intervals
       (``_messages_for_viewer``). This is what stops a member who was ``pending``
       across a gap from reporting — and thereby reading back, via the admin — a
       message from inside that gap. A never-active member has no interval at all,
       so they're excluded by the same test with no special case.

    Deliberately **not** gated on being *currently* ``active``, unlike the thread
    endpoint. Someone who has since dropped to ``pending`` can still report a
    message from one of their past intervals — i.e. something they genuinely read at
    the time. Being demoted shouldn't disarm you: the abuse you want to report is
    often the reason the chat fell apart. Nothing leaks either way, since the
    snapshot goes to the maintainer and is never returned to the reporter. Someone
    who *left* is excluded, because ``_viewer_participant_status`` ignores rows with
    ``left_at`` set.
    """
    convo = message.conversation
    if _viewer_participant_status(convo, user) is None:
        return False
    if convo.kind == Conversation.Kind.DIRECT:
        other = convo.other_participant(user)
        if is_blocked_between(user, other):
            return False
    return _messages_for_viewer(convo, user).filter(pk=message.pk).exists()


class ReportCreateView(generics.CreateAPIView):
    """Flag a post, comment or message for the maintainer
    (``POST /api/reports/``).

    Any logged-in member can raise a report; the reporter is the session user
    (never the body). The report just records the flag — the maintainer reviews
    it in the Django admin (where the reported post/comment is moderatable) and
    removes the content if warranted.

    **Messages (Phase 9b M0) are the reason this endpoint matters more than it
    used to.** The admin can no longer render a conversation's messages at all, so
    a report is now the *only* path by which message text reaches the maintainer —
    which is the point: they see what someone deliberately showed them. Two
    message-specific rules:

    - The report stores a **snapshot** of the text, written here from the message
      row and never from the request body. A reporter must not be able to invent
      what someone said, and message deletion is soft, so without a snapshot a
      sender could blank the evidence a second after being reported.
    - A **deleted** message can't be reported (400). There's no content left to
      moderate, and the tombstone is all anyone can see anyway.

    Two guards beyond the serializer's exactly-one/length checks:

    - **You can only report content you can see.** Without this, reporting would
      be a way to *act on* — and for a message, read back via the admin — content
      you have no relationship to, straight through the private-by-default wall the
      feed and comments enforce. A non-visible target gets the same 404 it gets
      everywhere else. For a message that check is ``can_view_message``, which is
      interval-clipped: reporting must not become a way to read history you were
      clipped out of.
      - **Known, accepted leak:** a *nonexistent* id 400s (DRF's FK validation)
        while an *existing but invisible* one 404s, so the pair of status codes
        does reveal whether an id exists. That's Phase 7 behaviour for posts and
        comments, inherited here for messages. It leaks row existence and nothing
        else — no content, no author, no participants — so it's not worth
        diverging one target from the other two. Closing it means resolving all
        three targets by hand instead of via ``ModelSerializer`` FK fields; do all
        three together if it's ever worth doing.
    - **One flag per (reporter, target).** A repeat/double-click returns your
      existing report (200) instead of stacking duplicates in the queue; the
      model's unique constraints are the race-proof backstop.

    Returns 201 with the created report, or 200 with the existing one.
    """

    serializer_class = ReportCreateSerializer

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        post = serializer.validated_data.get("post")
        comment = serializer.validated_data.get("comment")
        message = serializer.validated_data.get("message")

        connected_ids = connected_user_ids(request.user)
        if post is not None and not can_view_post(
            request.user, post, connected_ids
        ):
            raise NotFound()
        if comment is not None:
            if not can_view_comment(request.user, comment, connected_ids):
                raise NotFound()
            if comment.is_deleted:
                # Same rule as a deleted message (issue #128 gave comments a
                # tombstone too): there's no content left to moderate, and the
                # blank placeholder is all anyone can see.
                raise ValidationError(
                    "That comment was deleted, so there's nothing to report."
                )
        if message is not None:
            if not can_view_message(request.user, message):
                raise NotFound()
            if message.is_deleted:
                raise ValidationError(
                    "That message was deleted, so there's nothing to report."
                )

        # Idempotent: already flagged this item? Return that report, don't stack a
        # duplicate. (The unique constraint still guards against a concurrent race
        # slipping past this check.)
        target = post or comment or message
        existing = Report.objects.filter(
            reporter=request.user, kind=target._meta.model_name, number=target.pk
        ).first()
        if existing is not None:
            data = self.get_serializer(existing).data
            return Response(data, status=status.HTTP_200_OK)

        # ``Report.save`` copies the text from the row.
        serializer.save(reporter=request.user)
        headers = self.get_success_headers(serializer.data)
        return Response(
            serializer.data, status=status.HTTP_201_CREATED, headers=headers
        )


# --- Account deletion (Phase 7 — delete-my-data path) --------------------------


def hand_over_groups(user):
    """Make sure every group ``user`` alone runs has another admin.

    Passes to the longest-standing member who can log in. Returns the ids of
    groups with nobody else in them.
    """
    empty = []
    for m in GroupMembership.objects.filter(user=user, status=ACTIVE):
        others = GroupMembership.objects.filter(
            group_id=m.group_id, status=ACTIVE
        ).exclude(user=user)
        if not others.exists():
            empty.append(m.group_id)
            continue
        able = others.filter(user__is_active=True)
        if m.role == ADMIN and not able.filter(role=ADMIN).exists():
            candidates = able if able.exists() else others
            heir = candidates.order_by("created_at", "id").first()
            heir.role = ADMIN
            heir.save(update_fields=["role"])
    return empty


def delete_account(user):
    """Hard-delete ``user`` and everything of theirs, safely and in one txn.

    "Delete my data" for real (UK GDPR erasure): the account and its posts,
    comments, messages, connections, memberships, blocks and reports all go.
    Three things a naive ``user.delete()`` gets wrong, handled here:

    1. **Media files.** The cascade drops ``PostImage``/avatar/``EventPhoto``/
       ``MessageAttachment`` *rows* but leaves the actual JPEGs on disk. The
       ``post_delete`` receiver in ``api/media_cleanup.py`` sweeps each one as
       the collector walks the cascade, **on commit** — file deletes aren't
       transactional, so doing them only once the rows are certainly gone means
       a rolled-back delete can't leave the account intact but its images
       vanished. This used to be a hand-written gather here, and its hard part
       was that several cascades reach *other people's* files (``Event.organiser``
       takes their events' whole albums, ``Conversation.user_a``/``user_b`` takes
       the other party's chat photos). Following the cascade is exactly what the
       collector already does, so the receiver gets that set right for free.
    2. **Last-admin groups.** A group outlives its members (``Group.creator`` is
       SET_NULL, admin memberships CASCADE), so deleting a group's *only* admin
       would leave it ungovernable. If other active members remain, we promote
       the longest-standing one to admin before leaving.
    3. **Emptied groups.** A group the user was the sole active member of becomes
       memberless — dead space — so we delete it (and its avatar files) outright.

    Everything runs in a transaction: either the account and all its traces go,
    or nothing does.
    """
    with transaction.atomic():
        groups_to_delete = hand_over_groups(user)
        hiding.forget(user)

        # Every poll this delete is about to cascade through — the events this
        # person organised, and those of the groups dying with them — is
        # locked first, so a vote in flight on one of them makes the deletion
        # queue rather than deadlock it (``_lock_polls``).
        _lock_polls(
            Poll.objects.filter(
                Q(event__organiser=user) | Q(event__group_id__in=groups_to_delete)
            )
        )

        # Delete the account. Cascades: posts (+ image rows), comments, sent
        # messages, 1:1 conversations, chat participations, connections, blocks,
        # read markers, group memberships. Reports stay (see ``Report``).
        user.delete()

        # Now-memberless groups: remove them. A group can still hold posts and
        # chat photos from members who have since *left* it (leaving drops the
        # membership row, not the content), and those die with the group — the
        # cascade reaches them, so the receiver sweeps them.
        Group.objects.filter(id__in=groups_to_delete).delete()


class DeleteAccountView(APIView):
    """Delete your own account and all your data (``POST /api/account/delete/``).

    Irreversible, so it's **password-reconfirmed**: the body must carry the
    caller's current ``password``. This guards against a one-click mistake or an
    unattended/hijacked session doing something unrecoverable — the same reason a
    bank asks again before a transfer. On success everything is torn down (see
    ``delete_account``) and 204 is returned; the client then clears its session.

    Rate-limited per user (``account_delete`` scope): the password re-check is a
    guessing oracle of the same shape as password change, so it gets the same
    treatment — a burst of wrong-password attempts is cut off with a 429.
    """

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "account_delete"

    def post(self, request):
        password = _body(request).get("password", "")
        if not request.user.check_password(password):
            raise ValidationError(
                {"password": ["Password is incorrect."]}
            )
        delete_account(request.user)
        return Response(status=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Phase 8b — group events, polls, RSVPs, calendars
#
# Two gates apply throughout, mirroring the group timeline: **membership** gates
# the group's event endpoints (a non-member 404s), and each **individual event is
# connection-gated to its organiser** (``can_view_event`` / ``visible_events``) —
# an event you're not connected to the organiser of is a 404, exactly like one of
# their posts. Managing an event (polls, edits, finalise, photo removal) is the
# organiser's or a co-organiser's (``can_manage_event``, issue #419); cancel adds
# a group admin; hard-delete is the organiser or a group admin.
# ---------------------------------------------------------------------------

# Aliases so call sites read as names, not string literals (like ACTIVE/ADMIN).
EV_PLANNING = Event.Status.PLANNING
EV_SCHEDULED = Event.Status.SCHEDULED
EV_CANCELLED = Event.Status.CANCELLED
POLL_OPEN = Poll.Status.OPEN
POLL_CLOSED = Poll.Status.CLOSED
DIM_DATE = Poll.Dimension.DATE
DIM_TIME = Poll.Dimension.TIME
DIM_LOCATION = Poll.Dimension.LOCATION
DIM_CUSTOM = Poll.Dimension.CUSTOM
GOING = EventRSVP.Response.GOING
MAYBE = EventRSVP.Response.MAYBE
DECLINED = EventRSVP.Response.DECLINED

# A generous cap on how many events one window of the group-events list returns,
# so the (unpaginated) endpoint can't grow unbounded with a group's whole history.
# Upcoming/planning events are naturally few; the cap mainly bounds the "past"
# window, whose recap cards interleave with the (separately-paginated) posts feed.
EVENTS_LIST_CAP = 200

_DEFAULT_POLL_QUESTION = {
    DIM_DATE: "Which date works?",
    DIM_TIME: "What time?",
    DIM_LOCATION: "Where should we meet?",
}

# Refusing a second open poll on a built-in dimension. One string because four
# places say it: the create and re-open views each pre-check it *and* catch the
# ``one_open_poll_per_event_dimension`` violation behind that check, and an
# organiser who lost the race deserves the same sentence as one who didn't.
_POLL_ALREADY_OPEN = "There's already an open poll for that. Close it first."


def _event_or_404(user, pk):
    """Fetch an event the user may see, or 404 (membership + organiser-connection
    gate via ``can_view_event``). Light fetch — used for permission checks and
    mutations; the response is re-serialised from a prefetched query afterwards."""
    event = get_object_or_404(
        Event.objects.select_related("organiser", "group"), pk=pk
    )
    if not can_view_event(user, event):
        raise NotFound()
    return event


def _event_detail_qs():
    """Everything ``serialize_event(detail=True)`` reads, prefetched — no N+1 over
    an event's polls, options, votes, RSVPs, reactions **or co-organisers**."""
    return Event.objects.select_related("organiser", "group").prefetch_related(
        "polls__options__votes__voter", "rsvps__user", "reactions",
        "co_organisers__user",
    )


def _event_response(event_id, request, status_code=status.HTTP_200_OK):
    """Serialise an event freshly (post-mutation) into a detail Response."""
    event = _event_detail_qs().get(pk=event_id)
    visible_ids = visible_reactor_ids(request.user)
    is_admin = is_group_admin(request.user, event.group_id)
    data = serialize_event(
        event, viewer=request.user, visible_ids=visible_ids, request=request,
        is_group_admin=is_admin,
        # One event, so the "page" is a list of one — the counts still go
        # through the shared walk rather than a shortcut, because the shortcut
        # is where the subtree prune gets forgotten.
        comment_counts=comment_counts_for_events(
            [event], request.user, visible_author_ids=visible_ids
        ).get(event.id),
        photos=event_photo_previews(
            [event], request.user, visible_uploader_ids=visible_ids
        ).get(event.id),
    )
    return Response(data, status=status_code)


def _poll_response(poll_id, request, status_code=status.HTTP_200_OK):
    poll = (
        Poll.objects.select_related("event", "event__group")
        .prefetch_related("options__votes__voter")
        .get(pk=poll_id)
    )
    data = serialize_poll(
        poll, visible_ids=visible_reactor_ids(request.user),
        me_id=request.user.id, request=request,
    )
    return Response(data, status=status_code)


def _event_audience(event):
    """Active members of the event's group other than the organiser — the
    superset the notification choke-point then prunes to *organiser-connections*.
    We don't gate here: ``create_notification`` already drops anyone not connected
    to the actor (the organiser), so this stays "no new gating code"."""
    return (
        User.objects.filter(
            group_memberships__group_id=event.group_id,
            group_memberships__status=ACTIVE,
            is_active=True,
        )
        .exclude(id=event.organiser_id)
        .distinct()
    )


def _event_rsvp_audience(event, responses, include_organiser=False):
    """Members who RSVP'd with one of ``responses`` (going/maybe) — the
    recipients of ``event_updated`` / ``event_cancelled`` / ``event_photos``.

    The organiser is excluded by default because they are the **actor** for the
    first two, and the choke-point would drop them anyway (no
    self-notifications). ``event_photos`` passes ``include_organiser=True``: its
    actor is the *uploader*, so an organiser who RSVP'd going is a genuine
    recipient — and the choke-point still drops the uploader themselves,
    whoever they are.
    """
    qs = User.objects.filter(
        event_rsvps__event=event,
        event_rsvps__response__in=responses,
        is_active=True,
    )
    if not include_organiser:
        qs = qs.exclude(id=event.organiser_id)
    return qs.distinct()


def _notify_event(event, kind, recipients, acted_by=None):
    """Fire one event notification per recipient with the organiser as actor.
    The choke-point suppresses self-notifications, muted kinds, and (crucially)
    any recipient not connected to the organiser — so the row only reaches the
    audience that can see the event.

    **The organiser stays the actor even when a co-organiser acted** (issue
    #419). The actor is what the connection gate checks, and the gate has to be
    the event's audience — the organiser's connections. Naming the co-organiser
    instead would either prune the broadcast to *their* connections or put
    their name in front of people who aren't connected to them. ``acted_by`` is
    whoever actually did it, skipped so a co-organiser isn't told about their
    own poll. (Known edge: the organiser isn't told either — they're the actor,
    so the self-notification rule drops them. The event page shows the change.)
    """
    for recipient in recipients:
        if acted_by is not None and recipient.id == acted_by.id:
            continue
        notifications.create_notification(
            recipient, event.organiser, kind, event=event
        )


def _recompute_event_status(event):
    """An event is ``scheduled`` once it has a date, else ``planning``. Never
    touches a cancelled event (cancel is terminal in v1)."""
    if event.status == EV_CANCELLED:
        return
    event.status = EV_SCHEDULED if event.event_date is not None else EV_PLANNING


def _event_is_over(event, today):
    """Whether an event belongs in the **past** region — it has finished
    (``is_past``), or it's a **cancelled** tombstone whose date has already gone
    by. A cancelled *future* event stays in the upcoming region as a dimmed
    tombstone until its date passes; a *planning* (date-less) event is never
    over."""
    if event.is_past:
        return True
    return (
        event.status == EV_CANCELLED
        and event.event_date is not None
        and event.event_date < today
    )


def _event_sort_key(event):
    """Chronological sort key. Date-less ("being planned") events have no slot in
    time, so they sort **after** all dated events (the tuple's first element keeps
    the two groups apart, so a datetime is never compared against the placeholder)."""
    start = event.starts_at
    return (1, "") if start is None else (0, start)


def events_on_departure(user_id, group_id):
    """Hand over — or, failing that, cancel — the events a departing member
    organises in a group, and drop their co-organiser seats there (issue #419).

    Called when someone **leaves or is removed from** a group: an event's
    visibility hangs off a present organiser, so it can't stay anchored to a
    non-member. For each of their live events:

    - **Handover.** If it has a co-organiser who is still an active member and
      still connected to the departing organiser — i.e. one who can see the
      event and would be running it today — the longest-standing one becomes
      the organiser and is told so (``EVENT_HANDOVER``). The gate re-anchors on
      them, so the audience becomes *their* connections: going/maybe RSVPs from
      people they aren't connected with stop seeing it. That was the user's
      call — the plan outliving its planner beats keeping it for everyone — and
      it isn't silent: the new organiser's event page counts those RSVPs
      (``unreachable_rsvp_count``). A successor the organiser had **blocked or
      disconnected from** is passed over: they couldn't see the event, and the
      organiser cut them off, so it isn't theirs to inherit.
    - **Cancel** otherwise, as before: soft-cancel (tombstone + notify going/
      maybe RSVPs) rather than delete, so anyone who'd RSVP'd learns the plan is
      off — the same courtesy as an explicit cancel.

    (Account **deletion** doesn't come through here: the ``organiser`` FK is
    CASCADE, so the events go with the account, co-organisers or not.)
    """
    EventCoOrganiser.objects.filter(
        user_id=user_id, event__group_id=group_id
    ).delete()
    events = list(
        Event.objects.filter(group_id=group_id, organiser_id=user_id)
        .exclude(status=EV_CANCELLED)
        .select_related("organiser", "group")
        .prefetch_related("co_organisers__user")
    )
    if not events:
        return
    departing = events[0].organiser
    departing_connected = connected_user_ids(departing)
    member_ids = set(
        GroupMembership.objects.filter(
            group_id=group_id, status=ACTIVE
        ).values_list("user_id", flat=True)
    )
    for event in events:
        successor = next(
            (
                r.user
                for r in event.co_organisers.all()
                if r.user.is_active
                and r.user_id in member_ids
                and r.user_id in departing_connected
            ),
            None,
        )
        if successor is not None:
            event.organiser = successor
            event.save(update_fields=["organiser", "updated_at"])
            # The successor's own seat goes (they're the organiser now), and so
            # does any seat held by someone *not* connected to them: the gate
            # has just moved to the successor's connections, so those people
            # can't see the event, and a seat they can't see would only wake up
            # unannounced if they connected later — the disconnect case
            # ``end_connection`` closes, arrived at by a different road.
            successor_connected = connected_user_ids(successor)
            EventCoOrganiser.objects.filter(event=event).exclude(
                user_id__in=successor_connected
            ).delete()
            notifications.create_notification(
                successor, departing, Notification.Kind.EVENT_HANDOVER,
                event=event,
            )
            continue
        event.status = EV_CANCELLED
        event.save(update_fields=["status", "updated_at"])
        _notify_event(
            event, Notification.Kind.EVENT_CANCELLED,
            _event_rsvp_audience(event, [GOING, MAYBE]),
        )


class GroupEventsView(APIView):
    """List a group's events you can see (GET) or plan one (POST) at
    ``/groups/<gid>/events/``.

    GET — members only (404 otherwise); each event further pruned to those
    organised by someone you're connected with (``visible_events``). ``window``
    is ``upcoming`` (default), ``past``, or ``all``. The split keys off
    ``is_past`` (a *timed* event moves to ``past`` the moment its time passes, an
    all-day event once its day ends — see ``_event_is_over``), **not** the raw
    date, so an event earlier today doesn't linger in ``upcoming`` until midnight.
    Time-ordered, never ranked. POST — **any active member** may create an event
    (low-friction, like posting); it starts in ``planning`` with the creator as
    organiser, and notifies the organiser's connections in the group.
    """

    def get(self, request, gid):
        if not is_group_member(request.user, gid):
            raise NotFound()
        connected = connected_user_ids(request.user)
        window = request.query_params.get("window", "upcoming")
        today = timezone.localdate()
        base = visible_events(
            request.user, gid, connected_ids=connected
        ).prefetch_related(
            "polls__options__votes__voter", "rsvps__user", "reactions",
            "co_organisers__user",
        )
        # Narrow to a DB superset of the window and **cap** it, so the response
        # can't grow with a group's whole event history. is_past is a per-event
        # property (tz-aware, all-day vs timed), so the exact prune then happens
        # in Python over the capped rows, and the final ordering respects the time.
        if window == "past":
            rows = base.filter(event_date__lte=today).order_by(
                "-event_date", "-id"
            )[:EVENTS_LIST_CAP]
            events = sorted(
                (e for e in rows if _event_is_over(e, today)),
                key=_event_sort_key, reverse=True,
            )
        elif window == "all":
            rows = base.order_by("-event_date", "-id")[:EVENTS_LIST_CAP]
            events = sorted(rows, key=_event_sort_key)
        else:  # upcoming — everything not yet over (incl. date-less planning)
            rows = base.filter(
                Q(event_date__isnull=True) | Q(event_date__gte=today)
            ).order_by("event_date", "id")[:EVENTS_LIST_CAP]
            events = sorted(
                (e for e in rows if not _event_is_over(e, today)),
                key=_event_sort_key,
            )
        visible_ids = set(connected) | {request.user.id}
        is_admin = is_group_admin(request.user, gid)
        # One query for the whole page's counts, not one per event — and the
        # same again for its photo previews.
        counts = comment_counts_for_events(
            events, request.user, visible_author_ids=visible_ids
        )
        photos = event_photo_previews(
            events, request.user, visible_uploader_ids=visible_ids
        )
        data = [
            serialize_event(
                e, viewer=request.user, visible_ids=visible_ids,
                request=request, is_group_admin=is_admin, detail=False,
                comment_counts=counts.get(e.id), photos=photos.get(e.id),
            )
            for e in events
        ]
        return Response(data)

    def post(self, request, gid):
        if not is_group_member(request.user, gid):
            raise NotFound()
        s = EventWriteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        event = Event.objects.create(
            group_id=gid,
            organiser=request.user,
            title=data["title"],
            description=data.get("description", ""),
            location_url=data.get("location_url", ""),
            location_note=data.get("location_note", ""),
            end_time=data.get("end_time"),
            timezone=data.get("timezone") or dj_settings.TIME_ZONE,
            status=EV_PLANNING,
        )
        _notify_event(event, Notification.Kind.EVENT_CREATED, _event_audience(event))
        return _event_response(event.id, request, status.HTTP_201_CREATED)


class EventDetailView(APIView):
    """A single event: read (GET), edit fields (PATCH, organiser), hard-delete
    (DELETE, organiser or group admin) at ``/events/<pk>/``.

    404 for anyone who can't see the event (non-member, or not connected to the
    organiser). PATCH covers the organiser-authored *non-scheduling* fields
    (title, description, location link/note, timezone, end time); the date, start
    time, and location name are set through ``finalise`` so the advisory-poll rule
    and the status recompute stay in one place.
    """

    def get(self, request, pk):
        event = _event_or_404(request.user, pk)
        # Viewing is seeing — see notifications.see_event_notifications.
        notifications.see_event_notifications(request.user, event)
        return _event_response(event.id, request)

    def patch(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not can_manage_event(request.user, event):
            raise PermissionDenied("Only the organisers can edit this event.")
        s = EventWriteSerializer(event, data=request.data, partial=True)
        s.is_valid(raise_exception=True)
        for field, value in s.validated_data.items():
            setattr(event, field, value)
        event.save()
        return _event_response(event.id, request)

    def delete(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not (
            event.organiser_id == request.user.id
            or is_group_admin(request.user, event.group_id)
        ):
            raise PermissionDenied(
                "Only the organiser or a group admin can delete this event."
            )
        # Cascades to polls, options, votes, RSVPs, photos, notifications. The
        # album's files go with it — everyone's, not just the organiser's, since
        # the whole album dies with the event — swept on commit by the
        # post_delete receiver (api/media_cleanup.py). Its polls are locked
        # first so a vote in flight can't deadlock the delete (``_lock_polls``).
        with transaction.atomic():
            _lock_polls(event.polls.all())
            event.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class EventCancelView(APIView):
    """Soft-cancel an event (``POST /events/<pk>/cancel/``) — organiser or a group
    admin. Keeps the row as a tombstone (honest history, and RSVP'd members are
    notified) rather than deleting it. Notifies everyone who RSVP'd going/maybe."""

    def post(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not (
            can_manage_event(request.user, event)
            or is_group_admin(request.user, event.group_id)
        ):
            raise PermissionDenied(
                "Only the organisers or a group admin can cancel this event."
            )
        if event.status != EV_CANCELLED:
            event.status = EV_CANCELLED
            event.save()
            _notify_event(
                event, Notification.Kind.EVENT_CANCELLED,
                _event_rsvp_audience(event, [GOING, MAYBE]),
                acted_by=request.user,
            )
        return _event_response(event.id, request)


# Issue #417 — how often one thing may be reminded about. Per event for an
# RSVP reminder and per poll for a vote reminder, shared by the organiser and
# every co-organiser (see ``EventReminder``).
REMINDER_COOLDOWN = timedelta(hours=24)


def _reminder_recipients(event, poll, sender, audience_ids):
    """Who a reminder would go to: the event's audience — active members of its
    group connected to the **organiser** — who haven't answered, minus the
    organiser and whoever is sending it.

    "Answered" is an RSVP of any kind for an RSVP reminder, and a vote in
    ``poll`` for a poll reminder. Someone who has **declined** the event isn't
    asked to vote on its details: they've answered the bigger question.

    The audience is computed from the organiser's connections, not the sender's,
    because the reminder goes out in the organiser's name and the choke-point
    gates on the actor. For a co-organiser that set can include people they
    aren't connected to — which is why the endpoint hands back a **count** and
    never this list. ``audience_ids`` is the organiser's connection set, passed
    in so a panel with several rows scans ``Connection`` once.
    """
    qs = User.objects.filter(
        id__in=set(audience_ids) - {event.organiser_id, sender.id},
        is_active=True,
        group_memberships__group_id=event.group_id,
        group_memberships__status=ACTIVE,
    )
    if poll is None:
        qs = qs.exclude(event_rsvps__event=event)
    else:
        # A subquery, not ``exclude(event_rsvps__event=…, event_rsvps__response=…)``:
        # on a multi-valued relation ``exclude`` doesn't hold both conditions
        # to the *same* row, so that form also drops anyone who has any RSVP
        # here and declined some other event.
        declined = EventRSVP.objects.filter(
            event=event, response=DECLINED
        ).values("user_id")
        qs = qs.exclude(poll_votes__option__poll=poll).exclude(id__in=declined)
    return qs.distinct()


def _reminder_cooldown(event, poll, now):
    """When ``(event, poll)`` was last reminded about, and when it may be
    again — ``None`` once the cooldown has run out. The one copy of the rule,
    read by the panel and enforced by the send."""
    last = (
        EventReminder.objects.filter(event=event, poll=poll)
        .values_list("sent_at", flat=True)
        .first()
    )
    if last is None or now - last >= REMINDER_COOLDOWN:
        return last, None
    return last, last + REMINDER_COOLDOWN


def _reminder_state(event, poll, sender, audience_ids, now):
    """One target's row in the reminder panel: how many haven't answered, when
    it was last reminded about, and when it may be again (``None`` = now)."""
    last, next_at = _reminder_cooldown(event, poll, now)
    return {
        "pending_count": _reminder_recipients(
            event, poll, sender, audience_ids
        ).count(),
        "last_sent_at": last,
        "next_allowed_at": next_at,
    }


def _remindable_polls(event, now):
    """The polls a vote reminder can be about: open, and not past their soft
    deadline — a poll that won't take a vote has nothing to remind about."""
    return [
        p
        for p in event.polls.filter(status=POLL_OPEN).order_by("created_at", "id")
        if p.closes_at is None or p.closes_at > now
    ]


class EventRemindView(APIView):
    """"Remind people who haven't answered" (issue #417) at
    ``/events/<pk>/remind/`` — the organiser or a co-organiser.

    GET — the reminder panel: whether reminding is possible at all
    (``available``: not for a past or cancelled event), then one row for the
    RSVP and one per open poll, each with ``pending_count``, ``last_sent_at``
    and ``next_allowed_at``.

    POST ``{poll_id?}`` — send one. No ``poll_id`` reminds people who haven't
    RSVP'd; a ``poll_id`` reminds people who haven't voted in that poll. One
    ``event_reminder`` notification each, in the **organiser's** name (the same
    reason as ``_notify_event``: the actor is what the connection gate checks).

    **Counts, never names.** The organiser is connected to everyone in the
    audience and could be shown them, but a co-organiser needn't be, and one
    payload shape for both is simpler than a second gate.

    **Rate-limited on the server**: one reminder per target per
    ``REMINDER_COOLDOWN``, shared by every organiser of the event — 429
    otherwise, with ``next_allowed_at`` and a ``Retry-After``. The check and
    the write run under a row lock on the event so two presses at once can't
    both get through. A send that would reach nobody (everyone has answered) is
    a 409 and doesn't use up the allowance.
    """

    def _event(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not can_manage_event(request.user, event):
            raise PermissionDenied(
                "Only the organisers can send reminders for this event."
            )
        return event

    @staticmethod
    def _available(event):
        return event.status != EV_CANCELLED and not event.is_past

    def get(self, request, pk):
        event = self._event(request, pk)
        now = timezone.now()
        available = self._available(event)
        audience = connected_user_ids(event.organiser)
        return Response({
            "available": available,
            "rsvp": _reminder_state(event, None, request.user, audience, now),
            "polls": [
                {
                    "poll_id": p.id,
                    "question": p.question,
                    "closes_at": p.closes_at,
                    **_reminder_state(event, p, request.user, audience, now),
                }
                for p in (_remindable_polls(event, now) if available else [])
            ],
        })

    def post(self, request, pk):
        event = self._event(request, pk)
        poll_id = _body(request).get("poll_id")
        if poll_id is not None:
            poll_id = _int_id(poll_id, "poll_id")

        # Everything from here runs under a row lock on the event, so the
        # checks and the send are one step: two presses at once can't both read
        # "no reminder yet", and a cancel (which saves the same row) can't land
        # between "it's still on" and the notifications going out.
        with transaction.atomic():
            event = (
                # ``of=("self",)``: the joins are for reading, and a bare
                # FOR UPDATE would lock the organiser's user row and the
                # group's row along with the event.
                Event.objects.select_for_update(of=("self",))
                .select_related("organiser", "group")
                .get(pk=event.pk)
            )
            if event.status == EV_CANCELLED:
                return Response(
                    {"detail": "This event has been cancelled."},
                    status=status.HTTP_409_CONFLICT,
                )
            if event.is_past:
                return Response(
                    {"detail": "This event has already happened."},
                    status=status.HTTP_409_CONFLICT,
                )
            now = timezone.now()
            poll = None
            if poll_id is not None:
                poll = Poll.objects.filter(pk=poll_id, event=event).first()
                if poll is None:
                    raise ValidationError(
                        {"poll_id": "No such poll on this event."}
                    )
                if poll.status != POLL_OPEN or (
                    poll.closes_at is not None and poll.closes_at <= now
                ):
                    return Response(
                        {"detail": "That poll isn't taking votes."},
                        status=status.HTTP_409_CONFLICT,
                    )
            _, next_at = _reminder_cooldown(event, poll, now)
            if next_at is not None:
                wait = int((next_at - now).total_seconds()) + 1
                return Response(
                    {
                        "detail": "A reminder about this went out in the last "
                        "24 hours.",
                        "next_allowed_at": next_at,
                    },
                    status=status.HTTP_429_TOO_MANY_REQUESTS,
                    headers={"Retry-After": str(wait)},
                )
            audience = connected_user_ids(event.organiser)
            recipients = list(
                _reminder_recipients(event, poll, request.user, audience)
            )
            if not recipients:
                return Response(
                    {"detail": "Everyone has already answered."},
                    status=status.HTTP_409_CONFLICT,
                )
            EventReminder.objects.create(
                event=event, poll=poll, sent_by=request.user,
                recipient_count=len(recipients),
            )
            # Inside the transaction with the record, so a failure here rolls
            # the allowance back rather than spending it on a send that never
            # happened.
            notifications.create_notifications(
                recipients, event.organiser, Notification.Kind.EVENT_REMINDER,
                event=event, connected_ids=audience,
            )
        state = _reminder_state(
            event, poll, request.user, audience, timezone.now()
        )
        # Who it was *addressed* to — before mutes, deliberately: reporting
        # what actually landed would tell the sender how many of the audience
        # have muted reminders — the recipients' business, not the organiser's.
        state["sent_count"] = len(recipients)
        return Response(state, status=status.HTTP_201_CREATED)


class EventIcsView(APIView):
    """One event as an ``.ics`` file (``GET /events/<pk>/ics/``) — "Add to my
    calendar" (issue #418). The file is built in ``api/ics.py``.

    Behind the same wall as everything else on an event: a 404 for anyone who
    can't see it. An event with no date yet is a **409** — it exists, there is
    just nothing to put in a calendar until the organiser sets one. A cancelled
    event with a date still exports, as ``STATUS:CANCELLED``, so someone who
    added it can re-import to have it marked off.

    One file on demand, deliberately — not a subscription feed, which would
    need a long-lived secret URL and would have a third-party calendar server
    polling the API for events on a schedule.

    The link back and the ``UID``'s domain both come from ``SITE_URL`` (the web
    app's origin), not the request's host: in dev the API and the SPA are on
    different ports, and a fixed domain keeps the ``UID`` from changing with
    whichever host a client happened to call.
    """

    def perform_content_negotiation(self, request, force=False):
        # A client asking for ``Accept: text/calendar`` must still be able to
        # read a 404 / 409: without ``force``, DRF finds no renderer for that
        # type and turns every error into a 406. The success path is a plain
        # ``HttpResponse`` and never negotiates.
        return super().perform_content_negotiation(request, force=True)

    def get(self, request, pk):
        event = _event_or_404(request.user, pk)
        if event.event_date is None:
            return Response(
                {"detail": "This event doesn't have a date yet."},
                status=status.HTTP_409_CONFLICT,
            )
        site = dj_settings.SITE_URL
        link = f"{site}/g/{event.group_id}/events/{event.id}"
        body = event_ics(event, link, urlsplit(site).hostname or "timeline")
        response = HttpResponse(body, content_type="text/calendar; charset=utf-8")
        response["Content-Disposition"] = (
            f'attachment; filename="{ics_filename(event)}"'
        )
        # It carries the event's location and description: keep it out of
        # shared caches and off disk-backed browser caches.
        response["Cache-Control"] = "private, no-store"
        return response


class EventCoOrganisersView(APIView):
    """Add a co-organiser (``POST /events/<pk>/co-organisers/``, body
    ``{user_id}``) — **the organiser only** (issue #419).

    A co-organiser must already be in the event's audience: an active member of
    the group **and** connected to the organiser — exactly ``can_view_event``
    for them. That is what keeps co-organisers from widening who sees the
    event: the gate stays on the organiser, and nobody can be handed controls
    for an event that doesn't exist for them. Since the organiser is connected
    to anyone who'd pass, the refusal reveals nothing they couldn't already see.

    Idempotent: adding someone already there is a 200 and doesn't re-notify; a
    new co-organiser is a 201 and is told (``EVENT_CO_ORGANISER``).
    """

    def post(self, request, pk):
        event = _event_or_404(request.user, pk)
        if event.organiser_id != request.user.id:
            raise PermissionDenied("Only the organiser can choose co-organisers.")
        user_id = _int_id(_body(request).get("user_id"), "user_id")
        if user_id == event.organiser_id:
            raise ValidationError(
                {"user_id": "You're already organising this event."}
            )
        target = User.objects.filter(pk=user_id, is_active=True).first()
        if target is None or not can_view_event(target, event):
            raise ValidationError(
                {
                    "user_id": (
                        "A co-organiser has to be someone in this group "
                        "you're connected with."
                    )
                }
            )
        _, created = EventCoOrganiser.objects.get_or_create(
            event=event, user=target
        )
        # Told once per event, not once per seat: the kind is always-on, so
        # without this an organiser could remove and re-add someone to buzz
        # their phone as often as they liked, with no way to mute it.
        if created and not Notification.objects.filter(
            recipient=target, kind=Notification.Kind.EVENT_CO_ORGANISER,
            event=event,
        ).exists():
            notifications.create_notification(
                target, request.user, Notification.Kind.EVENT_CO_ORGANISER,
                event=event,
            )
        return _event_response(
            event.id, request,
            status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class EventCoOrganiserCandidatesView(APIView):
    """Who the organiser could make a co-organiser —
    ``GET /events/<pk>/co-organiser-candidates/`` (organiser only, issue #419).

    Exactly the people ``EventCoOrganisersView`` would accept: active members of
    the group the organiser is connected to, minus the organiser and anyone
    already co-organising. Built server-side rather than by intersecting the
    member list with the connections list on each client, so the picker can't
    offer someone the add endpoint would then refuse. Sorted by name — a list
    to pick from, not a ranking. Everyone on it is the organiser's own
    connection, so it reveals nothing the organiser couldn't already see.
    """

    def get(self, request, pk):
        event = _event_or_404(request.user, pk)
        if event.organiser_id != request.user.id:
            raise PermissionDenied("Only the organiser can choose co-organisers.")
        taken = set(
            EventCoOrganiser.objects.filter(event=event).values_list(
                "user_id", flat=True
            )
        )
        candidates = (
            User.objects.filter(
                group_memberships__group_id=event.group_id,
                group_memberships__status=ACTIVE,
                is_active=True,
                id__in=connected_user_ids(request.user) - taken,
            )
            .distinct()
            .order_by("first_name", "last_name", "id")
        )
        return Response(
            AuthorSerializer(
                candidates, many=True, context={"request": request}
            ).data
        )


class EventCoOrganiserDetailView(APIView):
    """Remove a co-organiser (``DELETE /events/<pk>/co-organisers/<user_id>/``).

    The organiser may remove anyone; a co-organiser may **step down** (remove
    themselves). Anyone else is a 403; someone who isn't a co-organiser is a
    404. Returns the event, so the client redraws from the new state.
    """

    def delete(self, request, pk, user_id):
        event = _event_or_404(request.user, pk)
        if not (
            event.organiser_id == request.user.id or user_id == request.user.id
        ):
            raise PermissionDenied(
                "Only the organiser can remove a co-organiser."
            )
        deleted, _ = EventCoOrganiser.objects.filter(
            event=event, user_id=user_id
        ).delete()
        if not deleted:
            raise NotFound()
        return _event_response(event.id, request)


class EventRSVPView(APIView):
    """Upsert your RSVP (``PUT /events/<pk>/rsvp/``) — any member who can see the
    event. One RSVP per person; a new response replaces the old."""

    def put(self, request, pk):
        event = _event_or_404(request.user, pk)
        s = RSVPWriteSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        EventRSVP.objects.update_or_create(
            event=event,
            user=request.user,
            defaults={
                "response": data["response"],
                "guests": data.get("guests", 0),
                "note": data.get("note", ""),
            },
        )
        return _event_response(event.id, request)


class EventRSVPListView(APIView):
    """The event's RSVPs (``GET /events/<pk>/rsvps/``): **complete counts** plus
    **connection-gated named lists** (decision 2 — the tally is honest, the names
    are only those you're connected with)."""

    def get(self, request, pk):
        event = _event_or_404(request.user, pk)
        event = _event_detail_qs().get(pk=event.id)
        summary = build_rsvp_summary(
            event, visible_ids=visible_reactor_ids(request.user),
            me_id=request.user.id, request=request, named=True,
        )
        return Response(summary)


class EventPhotosView(APIView):
    """An event's photo album — ``GET/POST /events/<pk>/photos/``.

    **Anyone who can see the event can add to it**, before, during or after.
    That's the one deliberate asymmetry with the rest of this feature: polls,
    finalising and cancelling are the organiser's, but the photos from a day out
    belong to whoever took them, and an album only one person may fill is a
    gallery, not a shared memory.

    The gate on both verbs is ``can_view_event`` — the *same* wall the detail,
    comments, polls, RSVP and reaction routes use, never a sixth copy. An event
    you can't see 404s here identically to how it 404s there, so the album can't
    become an oracle for an event that doesn't exist for you.

    **GET is pruned per viewer, on the uploader.** You see the organiser's
    photos and your connections', exactly as you see their comments and their
    reactions — see ``EventPhoto`` for why an album follows the authored-content
    rule rather than the complete-count rule the polls and RSVP above it use.
    Paginated, because unlike a post's ten an album is added to over the life of
    an event and can genuinely reach ``MAX_PHOTOS_PER_EVENT``.

    **Allowed on a cancelled and on a past event**, deliberately, and for the
    two halves of the same reason ``EventCommentsView`` stays open: a past event
    is precisely when the photos exist, and a cancellation that turned into a
    pub instead is still a day people photographed.
    """

    parser_classes = [MultiPartParser, FormParser, JSONParser]

    def _event_or_404(self, request, pk):
        """The event, plus the viewer's connection set — the same shape (and for
        the same reason) as ``EventCommentsView._get_target_or_404``. Both verbs
        need that set again a line later, and recomputing it means a second full
        scan of ``Connection`` in one request."""
        event = get_object_or_404(
            Event.objects.select_related("organiser", "group"), pk=pk
        )
        connected_ids = connected_user_ids(request.user)
        if not can_view_event(request.user, event, connected_ids=connected_ids):
            raise NotFound()
        return event, connected_ids

    def get(self, request, pk):
        event, connected_ids = self._event_or_404(request, pk)
        visible_ids = connected_ids | {request.user.id}
        is_admin = is_group_admin(request.user, event.group_id)
        manager_ids = event_manager_ids(event)
        qs = (
            EventPhoto.objects.filter(
                event=event,
                uploader_id__in=visible_ids,
                # Same filter, same reason as ``event_photo_previews`` — a
                # deactivated member's photos leave the album exactly as their
                # posts leave the feed. The two must agree, or the grid on a
                # card and the album it opens would disagree about the count.
                uploader__is_active=True,
            )
            .select_related("uploader")
        )
        paginator = PageNumberPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        data = [
            serialize_event_photo(
                p, viewer=request.user, request=request,
                manager_ids=manager_ids, is_group_admin=is_admin,
            )
            for p in page
        ]
        return paginator.get_paginated_response(data)

    def post(self, request, pk):
        event, connected_ids = self._event_or_404(request, pk)
        files = request.FILES.getlist("photos")
        if not files:
            raise ValidationError({"photos": "Choose at least one photo."})
        if len(files) > MAX_PHOTOS_PER_UPLOAD:
            raise ValidationError(
                {"photos": f"You can add at most {MAX_PHOTOS_PER_UPLOAD} photos at a time."}
            )
        # The album cap counts **every** photo on the event, not just the ones
        # this viewer can see. It's a storage bound, not a visibility rule, and
        # counting only your own slice of a pruned album would let the true
        # total drift past the cap one connection-group at a time.
        existing = EventPhoto.objects.filter(event=event).count()
        if existing + len(files) > MAX_PHOTOS_PER_EVENT:
            raise ValidationError(
                {
                    "photos": (
                        f"This event's album is full "
                        f"({MAX_PHOTOS_PER_EVENT} photos). Remove some first."
                    )
                }
            )

        limits.start_photos(request.user, len(files))

        # Process every file before writing any row, as ``PostCreateView`` does:
        # one bad photo in a batch of eight fails the whole request cleanly
        # rather than half-uploading. The offending name is in the message —
        # "which one do I drop?" is the only question the user has here.
        processed = []
        for f in files:
            try:
                processed.append(
                    process_image(
                        f,
                        max_edge=POST_IMAGE_MAX_EDGE,
                        thumb_edge=POST_THUMB_EDGE,
                    )
                )
            except ValidationError as exc:
                detail = exc.detail
                msg = detail[0] if isinstance(detail, list) else detail
                raise ValidationError({"photos": f"{f.name}: {msg}"}) from exc
        limits.check_storage(request.user, sum(p["size"] for p in processed))

        created = []
        with transaction.atomic():
            for item in processed:
                photo = EventPhoto(
                    event=event,
                    uploader=request.user,
                    width=item["width"],
                    height=item["height"],
                    size=item["size"],
                )
                photo.image.save(f"image{item['ext']}", item["image"], save=False)
                photo.thumbnail.save(
                    f"thumb{item['ext']}", item["thumbnail"], save=False
                )
                photo.save()
                created.append(photo)

        # Tell the people who said they'd be there. The actor is the uploader,
        # not the organiser — so unlike the five organiser-broadcast kinds this
        # one needs the connection gate to do real work, which it does inside
        # the notification choke-point (see ``_CONNECTION_GATED_KINDS``): a
        # recipient not connected to the uploader can't see these photos, so
        # telling them about them would be a link to an empty page.
        #
        # **Bulk, not a loop over ``create_notification``.** Per-recipient this
        # costs seven queries each — preference, connection, dedup, insert,
        # insert, and the transaction around them — and it runs in the same
        # request that has just synchronously decoded and re-encoded up to ten
        # photos, on one gunicorn worker on a home PC. Thirty people going was
        # 211 statements. ``create_notifications`` applies the identical rules
        # set-wise instead, in a handful. ``connected_ids`` is threaded in
        # because the uploader is the actor and we already have their set from
        # the gate above — the same reason ``EventCommentsView`` threads it.
        notifications.create_notifications(
            _event_rsvp_audience(event, [GOING, MAYBE], include_organiser=True),
            request.user,
            Notification.Kind.EVENT_PHOTOS,
            event=event,
            connected_ids=connected_ids,
        )

        is_admin = is_group_admin(request.user, event.group_id)
        manager_ids = event_manager_ids(event)
        return Response(
            [
                serialize_event_photo(
                    p, viewer=request.user, request=request,
                    manager_ids=manager_ids, is_group_admin=is_admin,
                )
                for p in created
            ],
            status=status.HTTP_201_CREATED,
        )


class EventPhotoDetailView(APIView):
    """Remove one photo from an event's album —
    ``DELETE /event-photos/<pk>/``.

    Three people may remove it: the **uploader** (your photo stays yours to
    take down), the **organiser** (or a **co-organiser**, issue #419), and a
    **group admin** — the same people who can cancel the event itself. An album anyone can add to needs someone
    who can take something out of it, and that's the moderation shape this
    codebase already chose everywhere else. The organiser and the admin can only
    reach what *they* can see: the album's per-viewer prune is not widened for
    them (the maintainer's lever behind them is ``EventPhotoAdmin``, which sees
    everything).

    **The permission shape is ``CommentDetailView``'s** — the two checks in the
    order that view spells out, and for the same two reasons:

    - **The uploader may always remove their own photo**, checked *before* the
      visibility gate. You can lose sight of a photo you added by leaving the
      group or by disconnecting from the organiser, and your photo should still
      be yours to take down; there is no other self-service route to it.
    - **A photo you can't see is a 404, not a 403** — and that means the album's
      prune, not just the event's gate. ``EventPhoto.id`` is a global sequential
      key, so a 403 on a photo you're merely not connected to the uploader of
      would answer "does row 4291 exist, and is it on an event I'm in?" for
      content belonging to people you have never connected with: an existence
      and counting oracle, walkable by id. ``can_view_event_photo`` composes both
      halves of the album query, exactly as ``can_view_comment`` composes the
      thread's, so a hidden photo is as absent here as it is in the list.
    - A photo you **can** see but may not remove is a **403**.
    """

    def delete(self, request, pk):
        photo = get_object_or_404(
            EventPhoto.objects.select_related(
                "event", "event__organiser", "event__group", "uploader"
            ),
            pk=pk,
        )
        event = photo.event
        if photo.uploader_id != request.user.id:
            connected_ids = connected_user_ids(request.user)
            if not can_view_event_photo(
                request.user, photo, connected_ids=connected_ids
            ):
                raise NotFound()
            if not (
                can_manage_event(request.user, event)
                or is_group_admin(request.user, event.group_id)
            ):
                raise PermissionDenied(
                    "Only the person who added a photo, the organisers or a "
                    "group admin can remove it."
                )
        # The JPEGs go with the row, swept on commit by the post_delete receiver
        # (api/media_cleanup.py). ``ATOMIC_REQUESTS`` is off, so there's no
        # transaction open *here* — but the receiver registers its sweep from
        # inside ``Collector.delete``'s own ``atomic`` block, so the callback
        # still waits for the delete to commit and is dropped if it rolls back.
        # That's why no path needs its own ``atomic`` for this any more.
        photo.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


def _build_option_kwargs(dimension, opt, order):
    """Turn one validated poll-option dict into ``PollOption`` kwargs for the
    dimension, filling a sensible ``label`` from the value when blank. Raises a
    ``ValidationError`` if the typed value the dimension needs is missing."""
    label = (opt.get("label") or "").strip()
    if dimension == DIM_DATE:
        value = opt.get("date_value")
        if value is None:
            raise ValidationError("Each date option needs a date.")
        return {"date_value": value, "label": label or value.isoformat(), "order": order}
    if dimension == DIM_TIME:
        value = opt.get("time_value")
        if value is None:
            raise ValidationError("Each time option needs a time.")
        return {"time_value": value, "label": label or value.strftime("%H:%M"), "order": order}
    # location / custom — free text
    text = (opt.get("text_value") or "").strip() or label
    if not text:
        raise ValidationError("Each option needs a label.")
    return {"text_value": text, "label": label or text, "order": order}


class EventPollsView(APIView):
    """Open a poll on an event (``POST /events/<pk>/polls/``) — organiser only.

    Enforces **at most one open poll per built-in dimension** (you can't run two
    date polls at once); ``custom`` polls have no such cap. ``allow_multiple``
    defaults to true for date/time ("pick every option you can do") and false for
    a single-choice location/custom. Notifies the organiser's connections."""

    def post(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not can_manage_event(request.user, event):
            raise PermissionDenied("Only the organisers can open a poll.")
        s = PollCreateSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        dimension = data["dimension"]
        question = (data.get("question") or "").strip()
        if dimension == DIM_CUSTOM:
            if not question:
                raise ValidationError("A custom poll needs a question.")
        else:
            if event.polls.filter(dimension=dimension, status=POLL_OPEN).exists():
                raise ValidationError(_POLL_ALREADY_OPEN)
            question = question or _DEFAULT_POLL_QUESTION[dimension]
        allow_multiple = data.get("allow_multiple")
        if allow_multiple is None:
            allow_multiple = dimension in (DIM_DATE, DIM_TIME)

        option_kwargs = [
            _build_option_kwargs(dimension, opt, i)
            for i, opt in enumerate(data["options"])
        ]
        try:
            with transaction.atomic():
                poll = Poll.objects.create(
                    event=event,
                    dimension=dimension,
                    question=question,
                    allow_multiple=allow_multiple,
                    closes_at=data.get("closes_at"),
                    created_by=request.user,
                )
                PollOption.objects.bulk_create(
                    [PollOption(poll=poll, **kw) for kw in option_kwargs]
                )
        except IntegrityError as exc:
            # Two organisers opening a date poll at the same moment both pass
            # the check above; the partial unique index lets one through, and the
            # loser gets the answer the check would have given a moment later
            # rather than a 500. Because the whole block is one savepoint, its
            # options roll back with it and leave nothing orphaned.
            #
            # Re-read rather than assume it was the race: this block inserts the
            # options too, and a ``custom`` poll isn't subject to the index at
            # all, so an integrity error that *isn't* a second open poll must not
            # be dressed up as one.
            #
            # The re-read leaves one sliver: if the winning poll is *closed*
            # between our refused insert and this query, we re-raise and the
            # organiser gets a 500. Accepted deliberately. Closing that needs
            # either a retry loop or reading the violated constraint's name off
            # the driver's exception, and neither is worth the machinery for a
            # sub-millisecond window whose 500 is honest about a state that
            # really is contradictory.
            if dimension == DIM_CUSTOM or not event.polls.filter(
                dimension=dimension, status=POLL_OPEN
            ).exists():
                raise
            raise ValidationError(_POLL_ALREADY_OPEN) from exc
        _notify_event(
            event, Notification.Kind.POLL_OPENED, _event_audience(event),
            acted_by=request.user,
        )
        return _poll_response(poll.id, request, status.HTTP_201_CREATED)


def _poll_or_404(user, pk):
    """Fetch a poll whose event the user may see, or 404."""
    poll = get_object_or_404(
        Poll.objects.select_related("event", "event__organiser", "event__group"),
        pk=pk,
    )
    if not can_view_event(user, poll.event):
        raise NotFound()
    return poll


def _lock_poll(poll):
    """Re-read ``poll`` under a row lock — for a write whose rule is a fact about
    the poll as a whole. Call inside ``transaction.atomic()``.

    Two writes have one: a vote ("one choice on a pick-one poll", "only while
    open") and an edit ("only while nobody has voted"). Each used to check its
    fact and then write, with nothing stopping the other landing in between, so
    a vote could slip under an edit that was about to delete or rewrite its
    option, and a double-tap could cast two votes on a pick-one poll. **Both
    sides have to take this lock** — one side alone serialises nothing. Close
    and re-open need no call here: saving the poll row takes the same lock.
    Deletes do (``_lock_polls``), for a reason of their own — see there.

    Fetched afresh rather than locking the instance in hand, because the point
    is to read the poll *as of the lock*; and with no joins, so the lock covers
    the poll's row and nothing else (see ``EventRemindView`` for the ``of=``
    needed otherwise).

    Callers keep ``_poll_or_404`` first, outside the lock, so someone who can't
    see the event never gets as far as taking it.
    """
    return Poll.objects.select_for_update().get(pk=poll.pk)


def _lock_polls(polls):
    """Lock every poll in ``polls`` before a delete that cascades through them.
    Call inside the same ``transaction.atomic()`` as the delete.

    **This is about lock order, not a rule.** A delete walks its cascade
    children first — votes, then options, then the poll — while a vote takes the
    poll (``_lock_poll``) and then, inserting, a key lock on its option for the
    foreign key. Opposite orders, and a delete racing a vote fails one of two
    ways depending on what it reaches first:

    - **Options first:** the delete waits for the poll the vote holds, the vote
      waits for the option the delete holds, and Postgres breaks the cycle by
      killing one — in practice the delete, which 500s and leaves the poll
      standing. New with votes taking the poll lock.
    - **The poll first** (an account deletion's ``created_by`` SET NULL is an
      update on it): the vote commits while the delete waits, but the cascade
      listed the poll's votes *before* that one existed, so it deletes the
      option out from under it and the foreign key refuses. As old as the
      cascade itself.

    Taking every poll first, before the cascade lists anything, puts deletes in
    the same order as everything else: the delete simply queues behind an
    in-flight vote, then sees it and removes it with the rest.

    In id order, so two deletes covering overlapping polls (an event's, and its
    group's) can't deadlock with each other either.
    """
    list(polls.select_for_update().order_by("id").values_list("id", flat=True))


class PollDetailView(APIView):
    """A poll's detail (``GET``), typo-fix edit (``PATCH``), or removal
    (``DELETE``) — the last two organiser-only."""

    def get(self, request, pk):
        poll = _poll_or_404(request.user, pk)
        return _poll_response(poll.id, request)

    def patch(self, request, pk):
        """Fix a poll's mistakes (``PATCH /polls/<pk>/``) — organiser only.

        Editable: the ``question``, ``allow_multiple`` (pick-one vs pick-any),
        and the ``options`` — the same fields, and the same "at least two", as
        opening a poll. When ``options`` is given it's the **full desired set**:
        an entry with an ``id`` rewrites that existing option, an entry without
        one is a new option, and any existing option missing from the set is
        removed — so the edit form is the create form pre-filled. **A poll locks
        the moment its first vote lands** — editing a voted poll is refused with
        a 409, because rewriting or dropping an option someone already voted for
        would silently redefine their vote (the integrity guard behind the
        honest-coordination-number rule); reconciling the set is only safe
        *because* of that zero-votes guard. Never re-notifies: a fix isn't a new
        poll."""
        poll = _poll_or_404(request.user, pk)
        if not can_manage_event(request.user, poll.event):
            raise PermissionDenied("Only the organisers can edit a poll.")
        # The zero-votes guard and the rewrite are one step, under the poll's
        # row lock (``_lock_poll``). Checked and then written separately, a vote
        # landing in between was exactly what the guard exists to prevent: an
        # option deleted out from under it takes the vote with it (CASCADE), a
        # rewritten one silently redefines it, and flipping ``allow_multiple``
        # off under a fresh multi-vote leaves a pick-one poll holding two votes
        # from one person. The serializer runs inside too, only so a voted
        # poll's 409 still comes before a bad body's 400, as it always has.
        with transaction.atomic():
            poll = _lock_poll(poll)
            if PollVote.objects.filter(option__poll=poll).exists():
                return Response(
                    {"detail": "This poll has votes and can no longer be edited."},
                    status=status.HTTP_409_CONFLICT,
                )
            s = PollEditSerializer(data=request.data)
            s.is_valid(raise_exception=True)
            data = s.validated_data
            poll_fields = []
            if "question" in data:
                poll.question = data["question"]
                poll_fields.append("question")
            if "allow_multiple" in data:
                poll.allow_multiple = data["allow_multiple"]
                poll_fields.append("allow_multiple")
            if poll_fields:
                poll.save(update_fields=poll_fields)
            if "options" in data:
                self._reconcile_options(poll, data["options"])
        return _poll_response(poll.id, request)

    @staticmethod
    def _reconcile_options(poll, submitted):
        """Make the poll's options match ``submitted`` (the full desired set):
        rewrite entries carrying an ``id``, create id-less ones, and delete any
        existing option the set dropped. Safe only under the zero-votes guard the
        caller has already checked (no cast vote can be redefined or orphaned)."""
        if len(submitted) < 2:
            raise ValidationError({"options": "A poll needs at least two options."})
        by_id = {o.id: o for o in poll.options.all()}
        seen_ids = set()
        to_update, to_create = [], []
        for order, opt in enumerate(submitted):
            # Reuse the create-time normalisation: it validates the value the
            # dimension needs and re-derives the label, keeping labels in sync
            # exactly as on create.
            kwargs = _build_option_kwargs(poll.dimension, opt, order)
            oid = opt.get("id")
            if oid is not None:
                existing = by_id.get(oid)
                if existing is None:
                    raise ValidationError(
                        {"options": "An option doesn't belong to this poll."}
                    )
                if oid in seen_ids:
                    # The same option twice would collapse into one row while the
                    # min-two check (on submitted length) still passed — leaving
                    # the poll with fewer real options than it should have.
                    raise ValidationError(
                        {"options": "An option is listed more than once."}
                    )
                for field, value in kwargs.items():
                    setattr(existing, field, value)
                to_update.append(existing)
                seen_ids.add(oid)
            else:
                to_create.append(PollOption(poll=poll, **kwargs))
        stale_ids = [oid for oid in by_id if oid not in seen_ids]
        if stale_ids:
            PollOption.objects.filter(id__in=stale_ids).delete()
        if to_update:
            PollOption.objects.bulk_update(
                to_update,
                ["label", "date_value", "time_value", "text_value", "order"],
            )
        if to_create:
            PollOption.objects.bulk_create(to_create)

    def delete(self, request, pk):
        poll = _poll_or_404(request.user, pk)
        if not can_manage_event(request.user, poll.event):
            raise PermissionDenied("Only the organisers can remove a poll.")
        with transaction.atomic():
            _lock_polls(Poll.objects.filter(pk=poll.pk))
            poll.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class PollVoteView(APIView):
    """Cast/replace your votes on a poll (``PUT /polls/<pk>/vote/``).

    Any member who can see the event may vote, but only while the poll is
    ``open`` (a closed poll 403s) and before any ``closes_at`` soft deadline. The
    body is ``{option_ids: [...]}`` — your full selection: it **replaces** your
    previous votes on this poll (so a single-choice poll swaps, a multi-choice
    poll re-sets). An empty list clears your vote.
    """

    def put(self, request, pk):
        poll = _poll_or_404(request.user, pk)
        # Everything from here is one step under the poll's row lock
        # (``_lock_poll``). The replace below is a delete-then-insert, and two of
        # them for the same voter used to interleave: someone with no vote yet
        # who double-tapped two options on a pick-one poll gave neither DELETE a
        # row to wait on, so both inserts landed and the tally counted them
        # twice — and on a pick-any poll two selections merged into their union
        # instead of the later one replacing the earlier. The checks move inside
        # with it, in their old order, because each is a fact the lock is there
        # to hold still: a close, or an edit to the options or to
        # ``allow_multiple``, can no longer land between reading it and voting.
        with transaction.atomic():
            poll = _lock_poll(poll)
            if poll.status != POLL_OPEN:
                raise PermissionDenied("This poll is closed.")
            if poll.closes_at is not None and poll.closes_at < timezone.now():
                raise PermissionDenied("Voting has closed for this poll.")
            # Absent is an empty selection (which clears your vote); an explicit
            # `null` is not — it reaches `_int_ids` as a non-list and 400s,
            # rather than deleting the votes of a client whose field came back
            # null.
            option_ids = _int_ids(
                _body(request).get("option_ids", []), "option_ids"
            )
            valid_ids = set(
                poll.options.values_list("id", flat=True)
            )
            # De-dupe while preserving order: a client that repeats an id
            # ("[5, 5]") would otherwise create two identical votes and trip the
            # (option, voter) unique constraint — a 500 instead of a harmless
            # single vote.
            chosen = []
            seen = set()
            for oid in option_ids:
                if oid not in valid_ids:
                    raise ValidationError(
                        {"option_ids": "An option doesn't belong to this poll."}
                    )
                if oid not in seen:
                    seen.add(oid)
                    chosen.append(oid)
            if not poll.allow_multiple and len(chosen) > 1:
                raise ValidationError(
                    {"option_ids": "This poll only allows one choice."}
                )
            PollVote.objects.filter(
                option__poll=poll, voter=request.user
            ).delete()
            PollVote.objects.bulk_create(
                [PollVote(option_id=oid, voter=request.user) for oid in chosen]
            )
        return _poll_response(poll.id, request)


class PollCloseView(APIView):
    """Close a poll without deciding (``POST /polls/<pk>/close/``) — organiser.
    Closing freezes the tally; it does **not** finalise (polls are advisory —
    ``finalise`` is the separate, explicit decision)."""

    def post(self, request, pk):
        poll = _poll_or_404(request.user, pk)
        if not can_manage_event(request.user, poll.event):
            raise PermissionDenied("Only the organisers can close a poll.")
        if poll.status != POLL_CLOSED:
            poll.status = POLL_CLOSED
            poll.save(update_fields=["status"])
        return _poll_response(poll.id, request)


class PollReopenView(APIView):
    """Re-open a closed poll (``POST /polls/<pk>/reopen/``) — organiser only.

    The inverse of close, for when a poll was shut early. Re-opening a built-in
    poll re-checks the **one-open-poll-per-built-in-dimension** rule (you can't
    have two live date polls) — even if the dimension itself is already set, a
    second *open* poll for it is refused. It does not un-finalise anything;
    voting simply resumes on the tally.

    Any elapsed ``closes_at`` soft deadline is **cleared** on re-open: otherwise
    the poll would read ``open`` yet ``PollVoteView`` would keep 403-ing every
    vote (it independently refuses votes past ``closes_at``), so re-opening would
    silently fail to restore voting."""

    def post(self, request, pk):
        poll = _poll_or_404(request.user, pk)
        if not can_manage_event(request.user, poll.event):
            raise PermissionDenied("Only the organisers can re-open a poll.")
        if poll.status != POLL_OPEN:
            if poll.dimension != DIM_CUSTOM and poll.event.polls.filter(
                dimension=poll.dimension, status=POLL_OPEN
            ).exclude(pk=poll.pk).exists():
                raise ValidationError(_POLL_ALREADY_OPEN)
            poll.status = POLL_OPEN
            update_fields = ["status"]
            if poll.closes_at is not None and poll.closes_at < timezone.now():
                poll.closes_at = None
                update_fields.append("closes_at")
            try:
                with transaction.atomic():
                    poll.save(update_fields=update_fields)
            except IntegrityError as exc:
                # A re-open racing a create (or another re-open) on the same
                # dimension. The index refuses the second live poll, so this one
                # stays closed and says so — after confirming that's what
                # happened, for the reason the create path spells out.
                if poll.dimension == DIM_CUSTOM or not poll.event.polls.filter(
                    dimension=poll.dimension, status=POLL_OPEN
                ).exclude(pk=poll.pk).exists():
                    raise
                raise ValidationError(_POLL_ALREADY_OPEN) from exc
        return _poll_response(poll.id, request)


class EventFinaliseView(APIView):
    """Finalise a dimension (``POST /events/<pk>/finalise/``) — organiser only.

    **The decision, not the poll.** The organiser sets a value on a dimension —
    for a built-in this writes the structured field (``event_date`` /
    ``start_time`` / ``location_name``), recomputes ``status``, and (by default)
    closes the related open poll; for ``custom`` it pins a winning option. The
    written value **need not** be a poll option (decision 3 — "actually, let's do
    Friday"). Setting a date for the first time flips the event to ``scheduled``
    and notifies the organiser's connections; a later change to an
    already-scheduled event notifies those who RSVP'd going/maybe.
    """

    def post(self, request, pk):
        event = _event_or_404(request.user, pk)
        if not can_manage_event(request.user, event):
            raise PermissionDenied("Only the organisers can finalise a decision.")
        s = FinaliseSerializer(data=request.data)
        s.is_valid(raise_exception=True)
        data = s.validated_data
        dimension = data["dimension"]
        raw_value = (data.get("value") or "").strip()
        close_poll = data.get("close_poll", True)
        was_scheduled = event.status == EV_SCHEDULED

        with transaction.atomic():
            if dimension == DIM_CUSTOM:
                self._finalise_custom(event, data, close_poll)
                # A pinned custom outcome is informational — no status change,
                # no structured notification (matches the notifications table,
                # which only covers date/time/location changes).
                return _event_response(event.id, request)

            self._finalise_builtin(event, dimension, raw_value)
            _recompute_event_status(event)
            event.save()
            if close_poll:
                event.polls.filter(
                    dimension=dimension, status=POLL_OPEN
                ).update(status=POLL_CLOSED)

        newly_scheduled = event.status == EV_SCHEDULED and not was_scheduled
        if newly_scheduled:
            _notify_event(
                event, Notification.Kind.EVENT_SCHEDULED, _event_audience(event),
                acted_by=request.user,
            )
        elif was_scheduled:
            _notify_event(
                event, Notification.Kind.EVENT_UPDATED,
                _event_rsvp_audience(event, [GOING, MAYBE]),
                acted_by=request.user,
            )
        return _event_response(event.id, request)

    def _finalise_builtin(self, event, dimension, raw_value):
        if dimension == DIM_DATE:
            value = parse_date(raw_value)
            if value is None:
                raise ValidationError({"value": "Expected a date (YYYY-MM-DD)."})
            event.event_date = value
        elif dimension == DIM_TIME:
            if raw_value:
                value = parse_time(raw_value)
                if value is None:
                    raise ValidationError({"value": "Expected a time (HH:MM)."})
                event.start_time = value
            else:
                # An explicit empty value clears the time (back to all-day).
                event.start_time = None
        elif dimension == DIM_LOCATION:
            event.location_name = raw_value

    def _finalise_custom(self, event, data, close_poll):
        option_id = data.get("option_id")
        if option_id is None:
            raise ValidationError(
                {"option_id": "Pick an option to pin as the decision."}
            )
        option = get_object_or_404(
            PollOption, pk=option_id, poll__event=event,
            poll__dimension=DIM_CUSTOM,
        )
        poll = option.poll
        poll.decided_option = option
        if close_poll:
            poll.status = POLL_CLOSED
        poll.save(update_fields=["decided_option", "status"])


class GroupCalendarView(APIView):
    """One group's dated events in a window (``GET /groups/<gid>/calendar/?from=&to=``)
    for the month grid — members only, connection-gated, chronological."""

    def get(self, request, gid):
        if not is_group_member(request.user, gid):
            raise NotFound()
        connected = connected_user_ids(request.user)
        qs = (
            visible_events(request.user, gid, connected_ids=connected)
            .filter(event_date__isnull=False)
            .prefetch_related(
                "polls__options__votes__voter", "rsvps__user", "reactions",
                "co_organisers__user",
            )
        )
        qs = _apply_calendar_window(qs, request)
        visible_ids = set(connected) | {request.user.id}
        is_admin = is_group_admin(request.user, gid)
        events = list(qs.order_by("event_date", "start_time", "id"))
        counts = comment_counts_for_events(
            events, request.user, visible_author_ids=visible_ids
        )
        photos = event_photo_previews(
            events, request.user, visible_uploader_ids=visible_ids
        )
        data = [
            serialize_event(
                e, viewer=request.user, visible_ids=visible_ids,
                request=request, is_group_admin=is_admin, detail=False,
                comment_counts=counts.get(e.id), photos=photos.get(e.id),
            )
            for e in events
        ]
        return Response(data)


class PersonalCalendarView(APIView):
    """The personal calendar (``GET /calendar/?from=&to=``): a **pure time-merge**
    of the dated events you can see across **every group you're an active member
    of** — connected to the organiser, no ranking (the same discipline as the
    ``include_groups`` feed toggle). Each event carries its group label."""

    def get(self, request):
        connected = connected_user_ids(request.user)
        group_ids = GroupMembership.objects.filter(
            user=request.user, status=ACTIVE
        ).values_list("group_id", flat=True)
        visible_organisers = set(connected) | {request.user.id}
        qs = (
            Event.objects.filter(
                group_id__in=list(group_ids),
                organiser_id__in=visible_organisers,
                organiser__is_active=True,
                event_date__isnull=False,
            )
            .select_related("organiser", "group")
            .prefetch_related(
                "polls__options__votes__voter", "rsvps__user", "reactions",
                "co_organisers__user",
            )
        )
        qs = _apply_calendar_window(qs, request)
        events = list(qs.order_by("event_date", "start_time", "id"))
        counts = comment_counts_for_events(
            events, request.user, visible_author_ids=visible_organisers
        )
        photos = event_photo_previews(
            events, request.user, visible_uploader_ids=visible_organisers
        )
        data = [
            serialize_event(
                e, viewer=request.user, visible_ids=visible_organisers,
                request=request, detail=False,
                comment_counts=counts.get(e.id), photos=photos.get(e.id),
            )
            for e in events
        ]
        return Response(data)


def _apply_calendar_window(qs, request):
    """Clamp a calendar queryset to the optional ``from``/``to`` date params."""
    frm = parse_date(request.query_params.get("from", "") or "")
    to = parse_date(request.query_params.get("to", "") or "")
    if frm is not None:
        qs = qs.filter(event_date__gte=frm)
    if to is not None:
        qs = qs.filter(event_date__lte=to)
    return qs


# --- Push device registration (Phase 9, Milestone A) ---------------------------


class DevicePushTokenView(APIView):
    """Register (POST) or unregister (DELETE) this device for push at
    ``/push-tokens/``.

    The app POSTs on login and on every launch thereafter — Expo can rotate a
    device's token, so re-registering keeps it current and bumps ``last_seen``.
    It DELETEs on logout, so a shared or handed-on phone stops receiving the
    previous user's notifications.

    POST **upserts on ``expo_token``**, deliberately overwriting ``user``: an
    Expo token identifies a *device*, so if someone logs out and another family
    member logs in on that phone, the row must move rather than leaving the
    previous owner's notifications going somewhere they no longer control.

    Nothing sends push here — that's Milestone D. This exists now so the app has
    somewhere to register from the moment it can log in.

    Throttled per user (``push_register`` scope): registration upserts, so a
    device re-registering is free, but each *distinct* token value creates a row
    and nothing else caps how many a single account can accumulate.
    """

    throttle_classes = [ScopedRateThrottle]
    throttle_scope = "push_register"

    def post(self, request):
        serializer = DevicePushTokenSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        expo_token = serializer.validated_data["expo_token"]

        # Read the row before writing it, because Phase 10b needs to know
        # whether this device is changing hands — which the upsert would
        # otherwise erase the evidence of.
        existing = DevicePushToken.objects.filter(expo_token=expo_token).first()
        changed_owner = existing is not None and existing.user_id != request.user.id

        # Minted fresh on every registration, which is what makes a lost
        # credential self-repairing: the app registers on every launch, so the
        # next open replaces it with no recovery path of its own. Nothing else
        # ever mints or writes it, so rotating here can't leave a second process
        # holding a dead one — see ``DevicePushToken.new_preview_token``.
        preview_token, preview_hash = DevicePushToken.new_preview_token()
        defaults = {
            "user": request.user,
            "platform": serializer.validated_data["platform"],
            "preview_token_hash": preview_hash,
        }
        if existing is None or changed_owner:
            # A preference about a lock screen must not be inherited. The row
            # deliberately *moves* to the new user (see the class docstring), and
            # that is right for the device registration — but Ada's choice about
            # her own lock screen is hers, not her partner's, once the tablet has
            # changed hands.
            #
            # **Reset to the field's default, not to off.** The point is that the
            # next owner starts where a fresh install starts; sending them
            # somewhere stricter than that would be a second, invisible setting
            # nobody chose either. Read off the model so the two cannot drift.
            #
            # The ``is None`` half covers the race the read above can lose: if a
            # concurrent request created the row between the two statements, this
            # writes the intended value rather than whatever it decided.
            defaults["show_previews"] = DevicePushToken.PREVIEWS_DEFAULT
        # Still update_or_create rather than a save() on the row read above: it
        # resolves the create/create race on the unique ``expo_token`` (catching
        # the IntegrityError and re-fetching) instead of 500ing on it. Two
        # launches registering at once is exactly the shape #219 describes.
        device, _created = DevicePushToken.objects.update_or_create(
            expo_token=expo_token, defaults=defaults
        )

        # 200 rather than the old 204: the plaintext credential exists here and
        # nowhere else afterwards, so this response is the only chance to hand it
        # over. Old clients ignore an unexpected body, so this is compatible with
        # the builds already on testers' phones.
        #
        # ``show_previews`` rides along because **there is nowhere else to learn
        # it** (Phase 10b M5). The settings toggle has to render the switch in
        # the position it is actually in, and the only two things that ever
        # change that are this upsert — which resets it when the phone changes
        # hands — and the PATCH below. Answering it here means the app can keep
        # a local copy that cannot drift, without a GET that would have to carry
        # a device identifier in the URL.
        return Response(
            {"preview_token": preview_token, "show_previews": device.show_previews},
            status=status.HTTP_200_OK,
        )

    def patch(self, request):
        """Turn lock-screen previews on or off for one of *your* devices."""
        serializer = DevicePushTokenPreviewSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Scoped to the caller, exactly like DELETE below and for the same
        # reason: a leaked token value must not let anyone turn previews *on*
        # for someone else's phone.
        updated = DevicePushToken.objects.filter(
            user=request.user, expo_token=serializer.validated_data["expo_token"]
        ).update(show_previews=serializer.validated_data["show_previews"])
        if not updated:
            raise NotFound()
        return Response(
            {"show_previews": serializer.validated_data["show_previews"]},
            status=status.HTTP_200_OK,
        )

    def delete(self, request):
        serializer = DevicePushTokenDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        # Scoped to the caller on purpose: you can only unregister your *own*
        # device. Filtering on user as well as token means a leaked token value
        # can't be used to silence someone else's phone.
        DevicePushToken.objects.filter(
            user=request.user, expo_token=serializer.validated_data["expo_token"]
        ).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

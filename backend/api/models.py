import hashlib
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models.functions import Greatest, Least

from .imaging import (
    event_photo_thumb_upload_to,
    event_photo_upload_to,
    group_avatar_thumb_upload_to,
    group_avatar_upload_to,
    kept_file_upload_to,
    message_attachment_thumb_upload_to,
    message_attachment_upload_to,
    post_image_upload_to,
    post_thumb_upload_to,
)


class Post(models.Model):
    """A single text post by a user — the core unit of TimeLine.

    Photos arrive in Phase 4; for now a post is just author + text + when.
    ``created_at`` is what the feed sorts on (newest first, always — the
    project's non-negotiable reverse-chronological rule), so it's indexed.
    """

    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="posts",
    )
    # A post is either a personal-timeline post (``group`` is NULL — the
    # original Phase 3 behaviour, and what the home feed shows) or a post made
    # into a group's shared timeline (Phase 6). Keeping it as one nullable FK
    # rather than a separate ``GroupPost`` model means group posts reuse *all*
    # the post machinery: photos, the comment tree, the serializer, and the
    # imaging pipeline. Deleting a group takes its posts with it. Indexed
    # because both the home feed (``group IS NULL``) and a group timeline
    # (``group = X``) filter on it.
    group = models.ForeignKey(
        "Group",
        on_delete=models.CASCADE,
        related_name="posts",
        null=True,
        blank=True,
        db_index=True,
    )
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    # When the author last edited the post's text (issue #62). **Null until the
    # first edit** — that's how "created but never edited" is told apart, so the
    # feed can show a quiet "· edited" marker only on posts that really were
    # changed. Set explicitly in the update view (not ``auto_now``) so it tracks
    # a real content edit, never an incidental ``save()`` — mirroring how
    # ``Conversation.updated_at`` is bumped deliberately, not automatically.
    edited_at = models.DateTimeField(null=True, blank=True)
    # Set while we've taken this down. The content is in ``KeptContent``, and its
    # author sees a notice. Change it only through ``api.hiding``.
    hidden_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        # Default to newest-first everywhere this model is queried. The ``-id``
        # tiebreaker keeps pagination stable: posts sharing a ``created_at``
        # (same clock tick) get a deterministic total order, so paging through
        # the feed can't duplicate or skip a post at a page boundary.
        ordering = ["-created_at", "-id"]

    def __str__(self):
        preview = self.text[:40] + ("…" if len(self.text) > 40 else "")
        return f"{self.author} · {preview}"


class PostImage(models.Model):
    """One photo attached to a ``Post`` — a post can have several (Phase 4).

    Its own table (rather than a single field on ``Post``) is what lets a post
    carry multiple photos. Both ``image`` (the bounded original) and
    ``thumbnail`` (what the feed renders) are produced by
    ``api.imaging.process_image`` in the view — validated + metadata-stripped —
    so nothing here trusts a raw upload. ``width``/``height`` are the stored
    original's dimensions, handed to the client so it can reserve layout space
    and avoid reflow. Deleting a post cascades to its images.
    """

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="images",
    )
    image = models.ImageField(upload_to=post_image_upload_to)
    thumbnail = models.ImageField(upload_to=post_thumb_upload_to)
    # Bytes on disk, both files together. Adds up to a person's photo storage.
    size = models.PositiveIntegerField(default=0)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Show a post's photos in the order they were uploaded. ``id`` breaks
        # ties for images created in the same tick, keeping galleries stable.
        ordering = ["id"]

    def __str__(self):
        return f"image #{self.pk} of {self.post}"


class Connection(models.Model):
    """A connection between two accounts — mutual once accepted.

    ``requester`` asks to connect with ``requestee``. Accounts are
    private-by-default: the connection starts **pending** and grants no access
    on its own. Once the requestee **approves** it (``status`` becomes
    ``accepted``) the connection is **symmetric** — each account sees the
    other's posts. There is no one-way "follow" **in the graph**: approving is
    the whole relationship. (The app does have a Follow button — see
    ``PostNotificationSubscription`` directly below, which is a notification
    subscription between two people already connected here, and grants no
    access.) Rejecting or disconnecting deletes the row.

    While pending, direction still matters (who asked whom, for the requests
    inbox). Once accepted, the row is treated as an undirected edge and every
    "who am I connected with" query checks *both* endpoints — so a single row is
    the one source of truth and there's no reciprocal row to drift out of sync.

    Two guardrails live in the database (not just the API) so bad data can't
    sneak in another way:
    - at most one row per unordered pair — no duplicate in *either* direction
      (``UniqueConstraint`` on the min/max of the two ids),
    - you can't connect with yourself (``CheckConstraint``).
    """

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        ACCEPTED = "accepted", "Accepted"

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="connections_requested",
    )
    requestee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="connections_received",
    )
    status = models.CharField(
        max_length=8,
        choices=Status.choices,
        default=Status.PENDING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One row per unordered pair: because a connection is symmetric,
            # A↔B and B↔A are the *same* relationship, so we forbid a second
            # row in the reverse direction too — not just an exact duplicate.
            # The unique index is on the smaller/larger of the two user ids, so
            # the pair is order-independent at the database level.
            models.UniqueConstraint(
                Least("requester_id", "requestee_id"),
                Greatest("requester_id", "requestee_id"),
                name="unique_connection_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(requester=models.F("requestee")),
                name="no_self_connection",
            ),
        ]

    def __str__(self):
        arrow = "↔" if self.status == self.Status.ACCEPTED else "→"
        return f"{self.requester} {arrow} {self.requestee} ({self.status})"


class PostNotificationSubscription(models.Model):
    """One person asking to be **told** when another posts — a "follow" (#382).

    **Read this against ``Connection`` directly above, because the word invites
    exactly the wrong reading.** This is *not* a second social graph, and it is
    not the one-directional follow that model's docstring rules out. It grants
    no access to anything: ``follower`` can already see every post ``followee``
    writes, because the two are connected — that is the *precondition* for a row
    existing here, not something the row confers. All it changes is whether a
    post the follower would have scrolled past on their own timeline also
    buzzes their phone and lands in their activity centre.

    Two invariants follow from that, and both are load-bearing:

    - **It never widens visibility.** ``connected_user_ids`` / ``visible_posts``
      remain the single gate; nothing reads this table to decide what may be
      *seen*. The notification fan-out applies the ordinary gates on top of this
      list, so a subscription can only ever produce a notification about a post
      the follower was already entitled to read.
    - **It never touches the feed.** No ranking, no filtering, no "followed
      people first" — the timeline stays strictly reverse-chronological for
      everyone (``docs/SHARED.md``). A follow is a *notification* preference
      that happens to be per-person.

    Unlike ``Connection`` this row genuinely **is** directional, and that is the
    point: A can want telling about B's posts without B wanting telling about
    A's, and neither needs the other's permission for something that only
    changes their own phone.

    **Off by default, always.** There is no follow-on-connect and no backfill —
    the absence of a row *is* the off state, so the feature ships silent and
    stays silent until someone presses the button. The rows are deleted when the
    connection ends (disconnect or block), because leaving them dormant would
    mean reconnecting months later silently resumed pushes nobody re-consented
    to.

    Guardrails live in the database, the same standard ``Connection`` holds
    itself to: one row per (follower, followee) ordered pair, and you can't
    follow yourself.
    """

    follower = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="post_subscriptions",
    )
    followee = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="post_subscribers",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # Ordered pair, not unordered: A→B and B→A are two different facts
            # here, which is the one place this table's rules differ from
            # ``Connection``'s.
            models.UniqueConstraint(
                fields=["follower", "followee"],
                name="unique_post_subscription",
            ),
            models.CheckConstraint(
                condition=~models.Q(follower=models.F("followee")),
                name="no_self_post_subscription",
            ),
        ]

    def __str__(self):
        return f"{self.follower} → {self.followee} (posts)"


class Comment(models.Model):
    """A comment on a post **or a group event**, or a reply to another comment —
    a node in a tree.

    The target is exactly one of a ``Post`` or an ``Event``, guarded by a check
    constraint. That's the same shape ``Reaction`` uses, and it was chosen for
    the same reason: the targets are concrete and few, so two nullable FKs plus
    a constraint beats ``GenericForeignKey``/contenttypes machinery, and it
    keeps **one** tree builder, one prune, one edit/delete route and one reply
    rule rather than a parallel ``EventComment`` that would drift from all five.
    ``post`` is nullable *only* because of this — every comment still has
    exactly one target.

    An **event** comment is the ordinary "are we still on for Saturday?" that
    used to have nowhere to go but the group timeline, detached from the plan it
    was about. Its tree behaves identically to a post's; only the gate differs
    (``can_view_event`` instead of ``can_view_post`` — see ``can_view_comment``).

    ``parent`` is null for a top-level comment on the target, or points at the
    comment being replied to. The tree can nest to any depth; the reply chain is
    walked in Python when building the (visibility-pruned) tree the API returns.
    A reply always shares its parent's target — enforced in the view, which
    refuses a ``parent`` from a different post/event.

    Deleting a comment cascades to its replies (``on_delete=CASCADE`` on
    ``parent``): removing a node removes the branch under it, which matches how
    the tree reads — a reply with no visible parent makes no sense. **That
    cascade is exactly why author-deletion is only sometimes a row delete** —
    see ``deleted_at``.

    Visibility is **not** stored here — it's computed per-viewer against their
    connections when the tree is served (a comment, and everything under it, is
    hidden from anyone not connected with its author). See the comments view.
    """

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
        blank=True,
    )
    # The event this comment is on, when it isn't on a post. CASCADE like
    # ``post``: delete the thing and its conversation goes with it.
    event = models.ForeignKey(
        "Event",
        on_delete=models.CASCADE,
        related_name="comments",
        null=True,
        blank=True,
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="comments",
    )
    parent = models.ForeignKey(
        "self",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="replies",
    )
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    # When the author last edited the text (issue #128) — **null until the first
    # edit**, exactly like ``Post.edited_at``, so "written and never touched" is
    # told apart without timestamp-comparison guesswork. Set explicitly in the
    # detail view rather than ``auto_now``, so an incidental ``save()`` (the
    # soft-delete write below, say) can't mislabel a comment as edited.
    edited_at = models.DateTimeField(null=True, blank=True)
    # Set when the author deletes a comment that has replies (issue #128).
    #
    # **Deletion is hard when it can be and soft when it must be**, decided by
    # whether the comment has any replies at all:
    #
    # - **No replies** → the row is deleted outright. This is the common case (a
    #   typo, a comment you regret) and it should leave nothing behind.
    # - **Has replies** → the row stays, ``text`` blanked and ``deleted_at``
    #   stamped, so the thread renders a "comment deleted" tombstone with the
    #   replies still hanging off it. A hard delete here would take *other
    #   people's* replies down with it via the ``parent`` cascade above, which is
    #   not a thing your own delete should be able to do.
    #
    # The choice is made on **all** replies, not the ones a given viewer can see,
    # so every viewer gets the same outcome from one delete. A tombstone whose
    # replies a viewer can't see is then hidden *for that viewer* by the tree
    # builder — see ``build_visible_comment_tree``.
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Set while we've taken this down. The content is in ``KeptContent``, and its
    # author sees a notice. Change it only through ``api.hiding``.
    hidden_at = models.DateTimeField(null=True, blank=True, editable=False)

    class Meta:
        # Oldest-first: a comment thread reads top-to-bottom in the order it was
        # written (unlike the feed). The ``id`` tiebreaker keeps siblings that
        # share a timestamp in a stable, deterministic order.
        ordering = ["created_at", "id"]
        constraints = [
            # A comment hangs off exactly one thing — a post or an event. Never
            # both (which target would its replies belong to?), and never
            # neither (a comment on nothing is unreachable and unprunable, since
            # every gate starts from the target).
            models.CheckConstraint(
                name="comment_targets_exactly_one",
                condition=(
                    models.Q(post__isnull=False, event__isnull=True)
                    | models.Q(post__isnull=True, event__isnull=False)
                ),
            ),
        ]
        indexes = [
            # The event thread's one query, mirroring the implicit index the
            # ``post`` FK already gives the post thread.
            models.Index(fields=["event", "created_at"]),
        ]

    @property
    def target(self):
        """The ``Post`` or ``Event`` this comment is on.

        The constraint guarantees exactly one, so callers that only need "the
        thing this hangs off" (the notification deep-link, the reply-target
        check) can ask once instead of branching on two FKs and getting it
        subtly wrong in one of the places.
        """
        return self.post if self.post_id else self.event

    @property
    def is_deleted(self):
        return self.deleted_at is not None

    @property
    def is_edited(self):
        return self.edited_at is not None

    def __str__(self):
        if self.is_deleted:
            return f"{self.author} · (deleted)"
        preview = self.text[:40] + ("…" if len(self.text) > 40 else "")
        return f"{self.author} · {preview}"


class PostCommentRead(models.Model):
    """How recently a user last opened a post's **or event's** comment thread
    (issue #63).

    One row per (target, user): ``last_seen_at`` is stamped whenever the user
    opens the thread (the ``GET`` on the comments endpoint). It's the marker the
    feed uses to show a "N new" count next to *Comments* — a visible comment is
    "new" to you if its ``created_at`` is after this timestamp (a missing row
    means you've never opened the thread, so every comment is new).

    Widened for event threads the same way ``Comment`` itself was: a nullable
    ``event`` beside a now-nullable ``post``, exactly one set. **The name is
    now half-wrong and is kept anyway** — renaming the model is a table rename
    plus a `related_name` change across the read paths, and the cost of that
    lands on a live database holding real beta data for no behavioural gain. If
    it's ever renamed, do it on its own, not folded into a feature.

    Deliberately the same shape as ``ConversationRead`` (which tracks how far a
    participant has read a message thread): a single last-seen timestamp per
    (thing, user), cheap to upsert on open and cheap to left-join when counting.
    "Seen" here is thread-level, not per-comment — opening the thread clears the
    whole count at once, matching how opening a conversation clears its unread
    badge.
    """

    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="comment_reads",
        null=True,
        blank=True,
    )
    event = models.ForeignKey(
        "Event",
        on_delete=models.CASCADE,
        related_name="comment_reads",
        null=True,
        blank=True,
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="post_comment_reads",
    )
    last_seen_at = models.DateTimeField()

    class Meta:
        constraints = [
            # Both are **conditional** on their FK being set. The original was a
            # plain unique (post, user); left that way once ``post`` went
            # nullable, every event row would have NULL there — and Postgres
            # treats NULLs as distinct, so it would stop enforcing anything for
            # events while silently still looking like it did.
            models.UniqueConstraint(
                fields=["post", "user"],
                condition=models.Q(post__isnull=False),
                name="unique_post_comment_read",
            ),
            models.UniqueConstraint(
                fields=["event", "user"],
                condition=models.Q(event__isnull=False),
                name="unique_event_comment_read",
            ),
            models.CheckConstraint(
                name="comment_read_targets_exactly_one",
                condition=(
                    models.Q(post__isnull=False, event__isnull=True)
                    | models.Q(post__isnull=True, event__isnull=False)
                ),
            ),
        ]

    def __str__(self):
        target = self.post if self.post_id else self.event
        return f"{self.user} saw {target} comments @ {self.last_seen_at}"


class Conversation(models.Model):
    """A private 1:1 message thread between two accounts (Phase 5).

    Same symmetric-pair shape as ``Connection``: the two participants are
    ``user_a``/``user_b`` and a single row represents the unordered pair, so
    there's exactly one conversation per pair whichever way it's opened. The two
    database guardrails mirror ``Connection`` — at most one row per unordered
    pair, and no conversation with yourself.

    ``updated_at`` is bumped whenever a message is sent (see the message-create
    view), so the conversation list can sort by most-recent-activity cheaply —
    time-ordered, never "relevance" (the project's non-negotiable rule applies to
    messaging too). It's indexed for that ordering.

    Group threads are a later extension (Phase 6a): the read-marker lives in its
    own ``ConversationRead`` table rather than as two timestamps here, so adding
    more participants doesn't require reshaping this model.
    """

    class Kind(models.TextChoices):
        DIRECT = "direct", "Direct"
        GROUP = "group", "Group"

    kind = models.CharField(
        max_length=6, choices=Kind.choices, default=Kind.DIRECT, db_index=True
    )
    # A group chat scoped to a Phase 6 Group. NULL = standalone (1:1 or ad-hoc
    # multi-person). CASCADE: deleting a group deletes its chats (agreed 2026-07-07).
    group = models.ForeignKey(
        "Group", on_delete=models.CASCADE, null=True, blank=True,
        related_name="chats",
    )
    title = models.CharField(max_length=100, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="conversations_created",
    )
    user_a = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="conversations_as_a",
        null=True,
        blank=True,
    )
    user_b = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="conversations_as_b",
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        constraints = [
            # One row per unordered pair — A↔B and B↔A are the same thread.
            # Order-independent at the database level (index on min/max id).
            models.UniqueConstraint(
                Least("user_a_id", "user_b_id"),
                Greatest("user_a_id", "user_b_id"),
                name="unique_conversation_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(user_a=models.F("user_b")),
                name="no_self_conversation",
            ),
        ]

    def other_participant(self, user):
        """The participant who isn't ``user`` — the person they're talking to."""
        return self.user_b if self.user_a_id == user.id else self.user_a

    def __str__(self):
        return f"{self.user_a} ↔ {self.user_b}"


class Message(models.Model):
    """One message in a ``Conversation`` (Phase 5).

    ``sender`` is always one of the conversation's two participants (enforced in
    the view — it's taken from the session, never the request body). Deleting a
    conversation cascades to its messages. ``created_at`` is indexed because the
    thread and the unread count both query on it.

    Soft delete: a sender can delete their own message (v1 scope). Rather than
    dropping the row — which would break the "oldest-first, stable" ordering and
    lose the tombstone — we blank ``text`` and set ``deleted_at``, so the thread
    still renders a "message deleted" placeholder in the right place.

    Edit (Phase 9b M1): a sender can correct their own message for a short window
    after sending, which stamps ``edited_at``. We keep no revision history — the
    row holds the current text only. ``edited_at`` exists so the client can mark
    the bubble "Edited": a thread is a shared record, and silently changing what
    someone already read would make the record untrustworthy. The *window* is the
    other half of that guarantee and lives in the view (``MESSAGE_EDIT_WINDOW``).

    Reply threads (Phase 9b M3): ``reply_to`` is the message this one answers and
    ``thread_root`` the head of the thread it belongs to — see ``save``. The
    reply's *text* is never carried on the quoting message; a client that wants
    the quoted body fetches it through the interval-clipped messages endpoint
    like any other message, which is what keeps a reply from becoming a window
    into history the viewer was clipped out of.

    Mentions (Phase 9b M8): naming someone with ``@`` writes a ``MessageMention``
    row rather than leaving the fact in the text, so the "a mention notifies even
    in a muted chat" rule is decided from metadata — which is what keeps it
    working once the text is ciphertext.
    """

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="messages",
    )
    sender = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="sent_messages",
    )
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    # Set while we've taken this down. The content is in ``KeptContent``, and its
    # author sees a notice. Change it only through ``api.hiding``.
    hidden_at = models.DateTimeField(null=True, blank=True, editable=False)
    # NULL = never edited. Not ``auto_now``: only an edit stamps it, whereas
    # ``auto_now`` would also fire on the soft-delete write and mislabel a
    # deleted message as edited.
    edited_at = models.DateTimeField(null=True, blank=True)
    # Phase 9b M3. The message this one answers — what the collapsed quote and
    # the focused thread view render. ``SET_NULL``, not CASCADE: deleting a
    # quoted message must not delete the replies to it (and message deletion is
    # soft anyway, so the row usually survives — this covers a hard delete).
    reply_to = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="replies",
    )
    # The message at the head of the reply thread this one belongs to — NULL on
    # a message that isn't part of one. Denormalised in ``save`` below.
    thread_root = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        db_index=True,
        related_name="thread_messages",
    )

    class Meta:
        # Oldest-first, like a comment thread — a conversation reads top to
        # bottom in send order. ``id`` breaks ties within a clock tick so paging
        # is stable.
        ordering = ["created_at", "id"]

    def save(self, *args, **kwargs):
        """Keep ``thread_root`` in step with ``reply_to``.

        **Reply threads are one level deep, always.** Replying to a reply joins
        the thread that reply is already in rather than starting a nested one —
        so ``thread_root`` is the *reply target's* root if it has one, else the
        target itself. A tree would need recursive reads to render and would let
        a conversation grow branches nobody can follow on a phone screen; one
        flat thread per root is the shape every mainstream messenger settled on.

        Derived here rather than in the view so it can't be forgotten by a second
        write path (an import, a management command, a future bulk send). The
        column exists at all because it turns "give me this thread" and "how many
        replies has this got" into single indexed queries instead of a recursive
        walk.
        """
        # Only on insert. Later writes pass ``update_fields`` (the edit and
        # soft-delete paths both do), so recomputing here would silently not be
        # persisted — better to derive it once, where it's true.
        if self._state.adding and self.reply_to_id and not self.thread_root_id:
            self.thread_root_id = self.reply_to.thread_root_id or self.reply_to_id
        super().save(*args, **kwargs)

    @property
    def is_deleted(self):
        return self.deleted_at is not None

    @property
    def is_edited(self):
        return self.edited_at is not None

    def __str__(self):
        if self.is_deleted:
            return f"{self.sender} · (deleted)"
        preview = self.text[:40] + ("…" if len(self.text) > 40 else "")
        return f"{self.sender} · {preview}"


class MessageAttachment(models.Model):
    """A photo sent in a chat (Phase 9b M7) — the same shape as ``PostImage``,
    with two deliberate differences.

    **1. It is a table with a ``kind``, not an image field on ``Message``.**
    Phase 13 adds video clips (``docs/phases/phase-13-video-clips.md``) and that
    should slot in as another ``kind`` on this row — same endpoint, same bubble
    layout, same lightbox — rather than growing a parallel model and a second
    upload path beside this one. ``thumbnail`` is already the right field for a
    video's poster frame. Only ``IMAGE`` exists today; adding ``VIDEO`` before
    anything can produce one would be a promise the code doesn't keep.

    The row is a table for a second reason: a message carrying *several* photos
    is then additive. Today the API accepts **one attachment per message** and
    the app sends a multi-photo pick as several messages — see messaging.md for
    why that's the better chat shape (each photo gets its own bubble, and so its
    own reactions, replies and delete).

    **2. 🔒 Nothing here was decoded by us.** ``PostImage`` is written by
    ``api.imaging.process_image`` — validated by opening it, EXIF-stripped,
    downscaled. A message attachment is processed **on the client** instead, so
    the pipeline still works when the server is handed ciphertext under E2E
    (phase 9c). The server enforces byte size and count only, which are the
    limits that survive an opaque blob. Consequences worth knowing:

    - ``width``/``height`` are what the **client says** they are. They're layout
      hints — the bubble reserves space so the transcript doesn't reflow — and
      nothing security-sensitive keys off them. They're bounds-checked so a
      nonsense value can't wedge a layout, not trusted.
    - The stored filename always ends ``.jpg`` regardless of what was uploaded
      (``message_attachment_upload_to``), because the file server picks a
      Content-Type from the extension and an unverified blob served as markup
      would be stored XSS. See that callable for the whole argument.
    - A ``FileField``, not an ``ImageField``: ``ImageField`` validation would
      open the file with Pillow on every save, which is exactly the server-side
      decode this design is built to do without.
    """

    class Kind(models.TextChoices):
        IMAGE = "image", "Image"

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="attachments",
    )
    kind = models.CharField(max_length=16, choices=Kind.choices, default=Kind.IMAGE)
    file = models.FileField(upload_to=message_attachment_upload_to)
    thumbnail = models.FileField(upload_to=message_attachment_thumb_upload_to)
    # Bytes on disk, both files together. Adds up to a person's photo storage.
    size = models.PositiveIntegerField(default=0)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Upload order, ``id`` breaking ties — same rule as ``PostImage``, so a
        # message that carries more than one attachment renders stably.
        ordering = ["id"]

    def __str__(self):
        return f"{self.kind} #{self.pk} on message #{self.message_id}"


class MessageMention(models.Model):
    """Someone named with ``@`` in a message (Phase 9b M8).

    **A real relation, not a name parsed out of the text.** Two reasons, and both
    are the kind that only bite later:

    - **Display names change.** A mention resolved by matching text would stop
      notifying the moment someone married, and would start notifying the wrong
      person if two members' names ever collided.
    - **🔒 Under E2E the server cannot read the message at all.** Whoever a
      mention notifies has to be decidable from *metadata*, because the words
      will be ciphertext (phase 9c). A row per mentioned user is exactly that,
      and it's why this table exists on the day mentions ship rather than being
      "extracted properly later".

    What it's *for* is one thing only: **a mention notifies even in a muted
    thread** (see ``notifications.enqueue_message_pushes``). That's the whole
    point of naming someone, and it's also the one justified exception to
    ``Participant.muted_at`` — so it's opt-out per user, via the ``mention``
    notification preference.

    The **client** decides who it offers to mention and sends the ids; the
    serializer checks each one is an active participant of that conversation, so
    a message can never carry a mention of someone who isn't in the room.
    ``CASCADE`` on both sides: the mention is a fact about a message and a user,
    and outlives neither.
    """

    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="mentions",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="message_mentions",
    )

    class Meta:
        constraints = [
            # Naming someone twice in one message is one mention of them — the
            # notification rule is per-person, so a second row would be a second
            # chance to get the "did we already queue one" logic wrong.
            models.UniqueConstraint(
                fields=["message", "user"], name="unique_message_mention"
            ),
        ]
        indexes = [
            # The push path's question: who did this message name?
            models.Index(fields=["message"]),
        ]

    def __str__(self):
        return f"@{self.user} in message #{self.message_id}"


class ConversationRead(models.Model):
    """How far a participant has read in a conversation (Phase 5).

    One row per (conversation, user): ``last_read_at`` is the moment they last
    marked it read. Your unread count for a conversation is the number of
    messages with ``created_at > last_read_at`` that you didn't send (a missing
    row means you've never opened it, so everything is unread).

    Kept as its own table rather than two timestamps on ``Conversation`` so the
    same shape carries over to group threads (Phase 6a) — N participants, N read
    rows — without a migration.
    """

    conversation = models.ForeignKey(
        Conversation,
        on_delete=models.CASCADE,
        related_name="reads",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="conversation_reads",
    )
    last_read_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "user"],
                name="unique_conversation_read",
            ),
        ]

    def __str__(self):
        return f"{self.user} read {self.conversation} @ {self.last_read_at}"


class Block(models.Model):
    """One account blocking another (Phase 5) — directional, but enforced both
    ways.

    ``blocker`` blocks ``blocked``. A block in *either* direction is enough to
    cut the pair off from each other: it prevents messaging and (re)connecting,
    whichever of them set it. Storing it directionally (rather than as an
    unordered pair like ``Connection``) records *who* did the blocking — needed
    so unblock only lets the blocker lift their own block, and so a mutual block
    is two independent rows.

    ``unique_together`` stops a duplicate block in the same direction; a check
    constraint stops blocking yourself.
    """

    blocker = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="blocks_made",
    )
    blocked = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="blocks_received",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["blocker", "blocked"],
                name="unique_block_pair",
            ),
            models.CheckConstraint(
                condition=~models.Q(blocker=models.F("blocked")),
                name="no_self_block",
            ),
        ]

    def __str__(self):
        return f"{self.blocker} ⊘ {self.blocked}"


# How long finding someone keeps their profile open to you. Long enough to come
# back to a search result or a scanned code later the same day.
PROFILE_ACCESS_LIFETIME = timedelta(days=1)


class ProfileAccess(models.Model):
    """``viewer`` found ``person``, so may open their profile and ask to connect.

    Written when someone opens an invite link or gets a name-search result, and
    when they disconnect from or block a connection, or turn down a request, so
    the profile they're looking at doesn't vanish under them. Read only by
    ``views.viewable_people``.

    It's kept on the server so clients have nothing extra to send. It is also a
    record of who looked for whom, so it's short-lived: expired rows are deleted
    whenever a new one is written, and it isn't in the admin.
    """

    viewer = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    person = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["viewer", "person"], name="unique_profile_access"
            ),
        ]

    def __str__(self):
        return f"{self.viewer_id} → {self.person_id} until {self.expires_at}"


# How long after being turned down before the same person can be asked again.
REJECTED_REQUEST_LIFETIME = timedelta(days=90)


class RejectedRequest(models.Model):
    """``requestee`` turned down a connection request from ``requester``, who
    can't send another until ``expires_at``.

    One-directional: the person who said no can still ask, which deletes this.
    Expired rows are deleted whenever a new one is written.
    """

    requester = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    requestee = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["requester", "requestee"], name="unique_rejected_request"
            ),
        ]

    def __str__(self):
        return f"{self.requester_id} → {self.requestee_id} until {self.expires_at}"


class UsageCounter(models.Model):
    """How much of one kind of thing a person has done lately. See
    ``api.limits.spend``, the only thing that reads or writes it."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+"
    )
    # A key of ``settings.USAGE_LIMITS``.
    kind = models.CharField(max_length=32)
    used = models.PositiveIntegerField(default=0)
    resets_at = models.DateTimeField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "kind"], name="unique_usage_counter"
            ),
        ]

    def __str__(self):
        return f"{self.user_id} {self.kind}: {self.used}"


class Participant(models.Model):
    """One person's membership of a conversation (Phase 6a).

    Generalises Phase 5's user_a/user_b pair into a set. ``status`` is the
    current state: ``active`` (in the chat, counts toward the clique) or
    ``pending`` (invited but not yet connected to every active member).
    ``left_at`` tombstones a self-leave/decline. History visibility is *not* a
    single join point — see ``ParticipantInterval``.
    """

    class Status(models.TextChoices):
        ACTIVE = "active", "Active"
        PENDING = "pending", "Pending"

    conversation = models.ForeignKey(
        Conversation, on_delete=models.CASCADE, related_name="participants"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="chat_participations",
    )
    status = models.CharField(
        max_length=7, choices=Status.choices, default=Status.PENDING, db_index=True
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="chat_invites_sent",
    )
    left_at = models.DateTimeField(null=True, blank=True)
    # When this person muted the thread's **push notifications** (null = unmuted).
    #
    # Per-participant, not per-conversation: muting a noisy group chat is one
    # member's choice and must not silence it for everyone else. It lives here
    # rather than in ``NotificationPreference`` because messaging is deliberately
    # not part of the activity centre (see docs/reference/messaging.md), so there
    # is no notification *kind* to hang a preference off.
    #
    # A timestamp rather than a boolean for the same reason ``left_at`` is: it
    # records *when*, which is free to store and answers "since when has this
    # been quiet?" when someone reports missing messages.
    #
    # Mute affects **push only**. The thread still accrues unread messages and
    # still shows its unread badge — muting means "don't buzz my phone", not
    # "hide this conversation", which would be a much bigger promise and would
    # risk someone silently missing a thread entirely.
    muted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["conversation", "user"], name="unique_conversation_participant"
            ),
        ]

    def __str__(self):
        return f"{self.user} · {self.conversation_id} ({self.status})"


class ParticipantInterval(models.Model):
    """A span during which a participant was ``active`` (Phase 6a).

    A message is visible to a participant iff its ``created_at`` falls inside one
    of their intervals. Becoming active opens an interval; dropping to pending /
    leaving closes it (``ended_at``); returning opens a new one — so a
    blocked-then-returned member keeps pre-gap history and never sees the gap.
    """

    participant = models.ForeignKey(
        Participant, on_delete=models.CASCADE, related_name="intervals"
    )
    started_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["started_at", "id"]
        constraints = [
            # At most one *open* interval per participant (issue #209). The rule
            # is conditional, which is no reason to leave it out of the database:
            # a partial unique index expresses "unique where ``ended_at IS NULL``"
            # directly, exactly as ``Reaction`` does for its NULL-sided targets.
            #
            # ``activate()`` still pre-checks, and that check is the first line of
            # defence; this is the backstop for the race it cannot win. Two
            # promotion paths (a connection being accepted, someone leaving a
            # chat) can both read "no open interval" and both insert, and the
            # damage is silent: visibility survives (``visible_messages_for`` ORs
            # the spans) but ``attach_read_receipts`` keys a dict by participant,
            # so it would keep whichever duplicate came last and compute read
            # receipts from the wrong ``active_since``.
            models.UniqueConstraint(
                fields=["participant"],
                condition=models.Q(ended_at__isnull=True),
                name="one_open_interval_per_participant",
            ),
        ]

    def __str__(self):
        return f"{self.participant_id}: {self.started_at} → {self.ended_at or '…'}"


def interval_spans(when):
    """A ``Q`` matching a ``Participant`` one of whose intervals covers ``when``
    — i.e. "could this person read a message sent at ``when``?".

    **One home for the rule, because it had grown two.** The push enqueue
    (``notifications.enqueue_message_pushes``) and the drain's
    ``_readable_mentions`` both need this exact question, and the drain's copy
    simply didn't ask it — so a mention of someone during a period they had left
    the thread still counted (issue #366). A rule stated in two places is a rule
    that drifts; stated once, the two callers cannot disagree about *this* part.
    On the drain's side that home is ``_readable_mentions``, the single queryset
    both mention lookups start from, for the same reason again: a mention the
    cooldown counted and the wording didn't would mean a push channelled as a
    mention and phrased as chatter (issue #346).

    It is only the interval half. The enqueue additionally requires the
    participant to be ``active``, present and not deactivated, and that is
    deliberately **not** in here: those describe membership at the instant the
    query runs, which is the message's own instant at enqueue but the drain's
    instant on the read side, and the two are not the same question. Someone who
    drops to ``pending`` after being mentioned keeps their pre-gap history —
    readability is what the interval says, and nothing else.

    ``when`` is a datetime for a fixed instant, or an expression (``OuterRef``,
    ``F``) when the moment is a column of the query being filtered.

    **Apply it in a single ``filter()`` call.** Split across two, Django joins
    the interval table twice and lets *different* interval rows satisfy the
    start and the end halves — so somebody with a closed interval before the
    message and another one after it (exactly the gap this excludes) would pass.
    That is the whole reason this returns one combined ``Q`` rather than two.
    """
    return models.Q(intervals__started_at__lte=when) & (
        models.Q(intervals__ended_at__isnull=True)
        | models.Q(intervals__ended_at__gt=when)
    )


# A report reason is free text but bounded — a sentence or two of "why", not an
# essay. Optional (the flag itself is the signal); capped to bound the DB row.
# Defined here (next to the model) so the serializer's cap and the field's cap
# are the same number from one source, not two that can drift.
REPORT_REASON_MAX_LENGTH = 1000


class ContentKind(models.TextChoices):
    POST = "post", "Post"
    COMMENT = "comment", "Comment"
    MESSAGE = "message", "Message"
    EVENT_PHOTO = "event-photo", "Event photo"
    PROFILE_PHOTO = "profile-photo", "Profile photo"
    BIO = "bio", "Bio"
    # Only ever kept, not hidden.
    GROUP_PHOTO = "group-photo", "Group photo"


class Report(models.Model):
    """A member's report of something or someone, for us to look at.

    **It outlives what it's about.** ``kind``, ``number``, ``reported_user_number``
    and ``reported_text`` are copied from the row when the report is made, never
    from the request, so a reporter can't put words in someone's mouth and an
    author can't empty a report by deleting the thing. If the content is deleted
    while the report is open, ``api.hiding`` keeps a copy with its photos.
    ``describe`` does the copying.

    For a message this is the only way its text reaches us: the admin can't show
    a conversation. We see what someone chose to show us, and nothing around it.
    """

    class Kind(models.TextChoices):
        # The first four are spelled as in ``ContentKind``.
        POST = "post", "Post"
        COMMENT = "comment", "Comment"
        MESSAGE = "message", "Message"
        EVENT_PHOTO = "event-photo", "Event photo"
        PERSON = "person", "Person"
        EVENT = "event", "Event"
        GROUP = "group", "Group"

    class Category(models.TextChoices):
        CHILD = "child", "A child at risk"
        DANGER = "danger", "A threat or danger"
        ABUSE = "abuse", "Bullying, harassment or hate"
        SEXUAL = "sexual", "Sexual or violent content"
        FAKE = "fake", "Spam, scam or fake account"
        OTHER = "other", "Something else"

    URGENT = (Category.CHILD, Category.DANGER)

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        RESOLVED = "resolved", "Action taken"
        DISMISSED = "dismissed", "No action"

    reporter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="reports_made",
    )
    # The live row, while there is one.
    post = models.ForeignKey(
        Post, on_delete=models.SET_NULL, null=True, blank=True, related_name="reports"
    )
    comment = models.ForeignKey(
        Comment, on_delete=models.SET_NULL, null=True, blank=True, related_name="reports"
    )
    message = models.ForeignKey(
        "Message", on_delete=models.SET_NULL, null=True, blank=True, related_name="reports"
    )
    kind = models.CharField(max_length=20, choices=Kind.choices, editable=False)
    number = models.PositiveBigIntegerField(editable=False)
    # Empty from versions of the app that don't ask.
    category = models.CharField(
        max_length=10, choices=Category.choices, blank=True, default=""
    )
    # Whose it is. Null for a group, which belongs to nobody in particular.
    reported_user_number = models.PositiveBigIntegerField(null=True, editable=False)
    # Who ran it, by account number, if it's a group.
    group_admins = models.JSONField(default=list, editable=False)
    reported_text = models.TextField(blank=True, default="")
    reason = models.TextField(blank=True, max_length=REPORT_REASON_MAX_LENGTH)
    status = models.CharField(
        max_length=9,
        choices=Status.choices,
        default=Status.OPEN,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # When we were emailed about it (``api.reports``). Two, as a report can become
    # urgent after we've been told about it.
    emailed_at = models.DateTimeField(null=True, blank=True, editable=False)
    urgent_emailed_at = models.DateTimeField(null=True, blank=True, editable=False)
    closed_at = models.DateTimeField(null=True, blank=True, editable=False)
    closed_by = models.CharField(max_length=100, blank=True, editable=False)
    closing_note = models.TextField(blank=True, editable=False)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["kind", "number"])]
        constraints = [
            # Never two targets. None is fine: it's been deleted, or it's one of
            # the kinds with no link here.
            models.CheckConstraint(
                condition=(
                    models.Q(post__isnull=True, comment__isnull=True)
                    | models.Q(post__isnull=True, message__isnull=True)
                    | models.Q(comment__isnull=True, message__isnull=True)
                ),
                name="report_targets_at_most_one",
            ),
            # A double-click mustn't make two. The view checks first; this covers
            # two requests at once. Once it's closed they can report it again.
            models.UniqueConstraint(
                fields=["reporter", "kind", "number"],
                condition=models.Q(status="open"),
                name="one_open_report_per_reporter_target",
            ),
        ]

    def save(self, *args, **kwargs):
        if self._state.adding and not self.kind:
            self.describe(self.post or self.comment or self.message)
        super().save(*args, **kwargs)

    def describe(self, target):
        """Copy down what this is about. ``target`` is any row we take reports of."""
        kind, owner, text_fields = {
            "post": (self.Kind.POST, "author_id", ["text"]),
            "comment": (self.Kind.COMMENT, "author_id", ["text"]),
            "message": (self.Kind.MESSAGE, "sender_id", ["text"]),
            "eventphoto": (self.Kind.EVENT_PHOTO, "uploader_id", []),
            "user": (self.Kind.PERSON, "pk", ["display_name", "bio"]),
            "event": (
                self.Kind.EVENT,
                "organiser_id",
                ["title", "description", "location_name", "location_url",
                 "location_note"],
            ),
            "group": (self.Kind.GROUP, None, ["name", "description"]),
        }[target._meta.model_name]
        if kind in (self.Kind.POST, self.Kind.COMMENT, self.Kind.MESSAGE):
            setattr(self, kind.value, target)
        self.kind = kind
        self.number = target.pk
        self.reported_user_number = getattr(target, owner) if owner else None
        if kind == self.Kind.GROUP:
            self.group_admins = list(
                target.memberships.filter(role="admin", status="active")
                .order_by("user_id")
                .values_list("user_id", flat=True)
            )
        self.reported_text = "\n".join(
            filter(None, (getattr(target, field) for field in text_fields))
        )

    @property
    def is_open(self):
        return self.status == self.Status.OPEN

    @property
    def is_urgent(self):
        return self.category in self.URGENT

    def category_label(self):
        return self.get_category_display() or "No reason chosen"

    def target_label(self):
        return f"{self.get_kind_display().lower()} #{self.number}"

    def __str__(self):
        return f"{self.reporter} → {self.target_label()} ({self.status})"


class KeptContent(models.Model):
    """A copy of something a member shared, out of everyone's reach.

    Made when we hide something, when we ask to keep it, or when its author
    deletes it while a report about it is open. ``api.hiding`` does all three.
    """

    Kind = ContentKind

    kind = models.CharField(max_length=20, choices=ContentKind.choices)
    # The row's id. For a profile photo or bio, the account's.
    # ``user`` is whose it is. A group's photo is under whoever made the group.
    number = models.PositiveBigIntegerField()
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="kept_content",
    )
    user_number = models.PositiveBigIntegerField(null=True)
    text = models.TextField(blank=True, default="")
    reason = models.TextField()
    # Set while it's hidden, so null for a copy of something still showing.
    hidden_at = models.DateTimeField(null=True, blank=True)
    # Not deleted with the account or when the time to appeal runs out.
    keep = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [models.Index(fields=["kind", "number"])]

    def __str__(self):
        return f"{self.kind} {self.number}"


class KeptFile(models.Model):
    """One photo belonging to a ``KeptContent``, with what's needed to put it back.

    Under ``kept/``, which ``media_auth`` refuses to everyone.
    """

    content = models.ForeignKey(
        KeptContent, on_delete=models.CASCADE, related_name="files"
    )
    image = models.FileField(upload_to=kept_file_upload_to)
    thumbnail = models.FileField(upload_to=kept_file_upload_to)
    details = models.JSONField(default=dict)

    class Meta:
        ordering = ["id"]


class Group(models.Model):
    """A private, invite-only shared space with its own timeline (Phase 6).

    A family group, a friend circle, a shared-interest group. Members post into
    the group's timeline (``Post.group`` points here) and read it
    reverse-chronological, exactly like the home feed but scoped to the group —
    no ranking, ever. Group posts deliberately stay *inside* the group and do
    **not** appear in members' home feeds (see the phase doc): the home feed
    means "my connections", a group means "this group", and the two have
    different visibility rules, so they stay separate surfaces.

    Groups are always private/invite-only in this phase — there's no public or
    discoverable group. The ``avatar``/``avatar_thumb`` reuse the same validated,
    EXIF-stripped, downscaled imaging pipeline as user avatars and post photos
    (``api.imaging`` — never a raw upload). URLs are numeric (``/g/:id``), no
    slug, consistent with profiles.
    """

    name = models.CharField(max_length=100)
    description = models.TextField(blank=True)
    avatar = models.ImageField(
        upload_to=group_avatar_upload_to, null=True, blank=True
    )
    avatar_thumb = models.ImageField(
        upload_to=group_avatar_thumb_upload_to, null=True, blank=True
    )
    avatar_size = models.PositiveIntegerField(default=0, editable=False)
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        # Keep the group (and its timeline) if the creator's account is deleted —
        # a group outlives any one member. The creator is a record of who made
        # it; the ≥1-admin rule (enforced in the views) keeps the group
        # governable regardless.
        on_delete=models.SET_NULL,
        null=True,
        related_name="groups_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name", "id"]

    def __str__(self):
        return self.name

    def active_member_count(self):
        """The number of active members (excludes pending invites). The one
        definition of "how many members" — the API list annotates this in bulk
        (no N+1), but the serializer, admin, and detail view all fall back to
        this so the count can't mean different things in different places."""
        return self.memberships.filter(
            status=GroupMembership.Status.ACTIVE
        ).count()


class GroupMembership(models.Model):
    """One person's membership of a ``Group`` — their role and join state.

    A single row per (group, user): an invitation and an active membership are
    the *same* row moving ``status`` from ``invited`` → ``active``, so a person
    can't end up with two rows for one group. "Members of a group" means the
    ``active`` rows; an ``invited`` row grants no access until the invitee
    accepts (consent-first, mirroring ``Connection``).

    Two roles only (see the phase doc): ``member`` (read/post/comment/leave) and
    ``admin`` (also invite-removal, edit, delete, promote). The creator starts as
    an ``admin``; the views enforce that at least one admin always remains.
    ``invited_by`` records who sent the invite (for the "X invited you" line in
    the invites inbox) and survives that person leaving.
    """

    class Role(models.TextChoices):
        MEMBER = "member", "Member"
        ADMIN = "admin", "Admin"

    class Status(models.TextChoices):
        INVITED = "invited", "Invited"
        ACTIVE = "active", "Active"

    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="group_memberships",
    )
    role = models.CharField(
        max_length=6,
        choices=Role.choices,
        default=Role.MEMBER,
    )
    status = models.CharField(
        max_length=7,
        choices=Status.choices,
        default=Status.INVITED,
        db_index=True,
    )
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="group_invites_sent",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # One membership row per person per group — an invite and an active
            # membership are the same row, so never two for one (group, user).
            models.UniqueConstraint(
                fields=["group", "user"],
                name="unique_group_membership",
            ),
        ]

    def __str__(self):
        return f"{self.user} · {self.group} ({self.role}, {self.status})"


class Reaction(models.Model):
    """An emoji reaction by a user on a single post, comment **or message**.

    The target is exactly one of a ``Post``, a ``Comment`` or a ``Message`` —
    never two, never none. Rather than a ``GenericForeignKey`` (contenttypes
    machinery we don't need when the targets are concrete, few, and already
    exist), it's three nullable FKs guarded by a check constraint. A comment
    reaction covers replies too, since ``Comment`` already backs both.

    ``message`` was added in Phase 9b M2. Widening this model rather than
    building a parallel ``MessageReaction`` keeps one toggle path, one emoji
    validator and one aggregation function — three copies of "one row per
    (user, target, emoji)" would have drifted, and the constraint work is the
    same either way.

    ``emoji`` is a normalised/validated Unicode emoji string (see
    ``api.emoji.normalise_emoji``) — the picker sends real emoji, but the API
    validates server-side and never trusts the client.

    Visibility is **not** stored here, and it differs by target:

    - A post/comment reaction is **pruned per viewer** when served (you only see
      reactions from yourself + people you may see), so a not-connected reactor
      is never surfaced.
    - A *message* reaction needs no pruning: a conversation's active
      participants are a clique by construction, so anyone who can see the
      message can already see everyone who could have reacted to it. The clip is
      on the message itself, not on the reactors.

    See the reactions views/serializers, and ``docs/reference/reactions.md``.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="reactions",
    )
    post = models.ForeignKey(
        Post,
        on_delete=models.CASCADE,
        related_name="reactions",
        null=True,
        blank=True,
    )
    comment = models.ForeignKey(
        Comment,
        on_delete=models.CASCADE,
        related_name="reactions",
        null=True,
        blank=True,
    )
    message = models.ForeignKey(
        Message,
        on_delete=models.CASCADE,
        related_name="reactions",
        null=True,
        blank=True,
    )
    # The fourth target: a group event. Same widening as ``message`` before it,
    # for the same reason — one toggle path, one validator, one aggregation.
    event = models.ForeignKey(
        "Event",
        on_delete=models.CASCADE,
        related_name="reactions",
        null=True,
        blank=True,
    )
    emoji = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            # A reaction targets exactly one thing — post, comment, message or
            # event. Spelled as "one is set and the other three aren't" four
            # times over rather than something clever: it's the shape Postgres
            # can check per-row, and the previous version of this comment said
            # it was obvious what a fourth target would need, which turned out
            # to be true when the event became one.
            models.CheckConstraint(
                name="reaction_targets_exactly_one",
                condition=(
                    models.Q(
                        post__isnull=False, comment__isnull=True,
                        message__isnull=True, event__isnull=True,
                    )
                    | models.Q(
                        post__isnull=True, comment__isnull=False,
                        message__isnull=True, event__isnull=True,
                    )
                    | models.Q(
                        post__isnull=True, comment__isnull=True,
                        message__isnull=False, event__isnull=True,
                    )
                    | models.Q(
                        post__isnull=True, comment__isnull=True,
                        message__isnull=True, event__isnull=False,
                    )
                ),
            ),
            # One of each emoji per user per target, so re-adding toggles off.
            # Conditional on the FK being set: a plain unique tuple treats the
            # NULL side as always-distinct, which would let duplicates through.
            models.UniqueConstraint(
                fields=["user", "post", "emoji"],
                condition=models.Q(post__isnull=False),
                name="unique_user_post_emoji",
            ),
            models.UniqueConstraint(
                fields=["user", "comment", "emoji"],
                condition=models.Q(comment__isnull=False),
                name="unique_user_comment_emoji",
            ),
            models.UniqueConstraint(
                fields=["user", "message", "emoji"],
                condition=models.Q(message__isnull=False),
                name="unique_user_message_emoji",
            ),
            models.UniqueConstraint(
                fields=["user", "event", "emoji"],
                condition=models.Q(event__isnull=False),
                name="unique_user_event_emoji",
            ),
        ]

    def __str__(self):
        if self.post_id:
            target = f"post {self.post_id}"
        elif self.comment_id:
            target = f"comment {self.comment_id}"
        elif self.message_id:
            target = f"message {self.message_id}"
        else:
            target = f"event {self.event_id}"
        return f"{self.user} · {self.emoji} · {target}"


class Notification(models.Model):
    """One thing that happened *to* a user, for the in-site activity centre (8).

    A notification is generated where the action happens (a reply, a reaction, a
    connection request/accept, a group invite) and points the recipient at what
    to look at. Like ``Reaction``, the **target** is one of a few concrete FKs
    (post / comment / group / connection) rather than a ``GenericForeignKey`` —
    the target set is small and known, so concrete FKs are indexable, cascade
    cleanly, and need no contenttypes machinery. ``kind`` says which FK to read
    and how to phrase/deep-link the notification.

    **Three states, two nullable timestamps** (the product ask — a notification
    is *kept*, not dropped the moment it's glanced at):

    - ``seen_at is null``  → **unread**: bold, and it counts toward the nav badge.
    - ``seen_at`` set, ``addressed_at`` null → **seen**: the badge has been
      cleared (the centre was opened) but the item still stands out until dealt
      with.
    - ``addressed_at`` set → **addressed**: acted on (clicked through, or the
      underlying request/invite was resolved elsewhere) — dulled but retained in
      history.

    The badge count is the number of **unread** rows. Notifications are never
    auto-deleted; the read endpoint just skips any whose target no longer
    resolves (a reply whose comment was deleted, say) so we never render a dead
    deep-link.
    """

    class Kind(models.TextChoices):
        POST_REPLY = "post_reply", "Reply to your post"
        COMMENT_REPLY = "comment_reply", "Reply to your comment"
        REACTION = "reaction", "Reaction to your content"
        CONNECTION_REQUEST = "connection_request", "Connection request"
        CONNECTION_ACCEPTED = "connection_accepted", "Connection accepted"
        GROUP_INVITE = "group_invite", "Group invitation"
        # Group events (Phase 8b) — the organiser's five broadcasts. The actor is
        # always the event's organiser, so these ride the same connection gate as
        # the content kinds: a member not connected to the organiser gets no row
        # (see notifications.py). Like the two event kinds added below them (a
        # comment on an event, and photos added to one, both of which have a
        # different actor), they target the ``event`` FK and deep-link to
        # /g/<gid>/events/<eid>.
        EVENT_CREATED = "event_created", "New group event"
        POLL_OPENED = "poll_opened", "Poll opened on an event"
        EVENT_SCHEDULED = "event_scheduled", "Event date set"
        EVENT_UPDATED = "event_updated", "Event changed"
        EVENT_CANCELLED = "event_cancelled", "Event cancelled"
        # A top-level comment on an event, notifying its organiser — the event
        # twin of ``POST_REPLY``. A *reply* to an event comment reuses
        # ``COMMENT_REPLY``, because the recipient and the target are the same
        # question there whatever the comment hangs off; only "someone commented
        # on the thing you made" needs to know it was an event, since it targets
        # the ``event`` FK and deep-links to the event page.
        EVENT_COMMENT = "event_comment", "Comment on your event"
        # Photos added to an event's album. Unlike the five broadcast kinds
        # above, the actor is the **uploader**, not the organiser — the same
        # shape as ``EVENT_COMMENT`` — and unlike that one it goes out to the
        # people who RSVP'd going/maybe rather than to the organiser: "photos
        # are up" is worth most to whoever was there. The uploader-as-actor is
        # why the kind must sit in ``_CONNECTION_GATED_KINDS`` (notifications.py)
        # rather than riding the organiser gate the five broadcasts get free.
        EVENT_PHOTOS = "event_photos", "Photos added to an event"
        # Issue #419 — the two co-organiser kinds. Both are addressed to one
        # person about a responsibility they now hold ("you're helping run
        # this", "this is yours now"), which is why neither is mutable: like an
        # invite, it's something you need to know, and it's rare. The actor of
        # ``EVENT_CO_ORGANISER`` is the organiser who added you; the actor of
        # ``EVENT_HANDOVER`` is the organiser who left the group.
        EVENT_CO_ORGANISER = "event_co_organiser", "Made a co-organiser"
        EVENT_HANDOVER = "event_handover", "An event handed over to you"
        # Issue #417. An organiser (or co-organiser) nudging the members who
        # haven't answered — RSVP'd, or voted in one open poll. Sent in the
        # **organiser's** name like the five broadcasts, so it rides the same
        # connection gate and reaches only the event's audience. Mutable and
        # default-on like them; rate-limited at the source (``EventReminder``)
        # so muting is the second line of defence against a nagging organiser,
        # not the first.
        EVENT_REMINDER = "event_reminder", "Reminder to answer an event"
        # Phase 9b M8. **No Notification row is ever created with this kind**,
        # and that isn't an omission. Messaging is deliberately outside the
        # activity centre — it has its own unread badge — so a mention has no
        # bell row to sit in. The kind exists because the *preference* needs a
        # home, and a genuine notification kind belongs in ``NotificationPreference``
        # with the others rather than as a one-off boolean: it inherits the
        # absence-means-enabled rule, the API's ``{kind: bool}`` map, and both
        # clients' settings screens for free. It governs exactly one thing —
        # whether an @mention overrides a *muted* chat (see
        # ``notifications.enqueue_message_pushes``), never whether mentions
        # notify at all. Contrast ``User.send_read_receipts`` (Phase 9b M4),
        # which lives on the user model precisely because there is no
        # notification kind behind it; the two placements are the same rule
        # applied honestly, not an inconsistency.
        MENTION = "mention", "You were mentioned in a chat"
        # Issue #382. Someone you **follow** — a connection whose posts you
        # asked to be told about — published a post. The odd one out among the
        # content kinds in that the recipient asked for it *in advance* rather
        # than it being a response to something of theirs, which is why the
        # activity centre's usual "things that happen *to* you" framing still
        # holds: you requested this one, per person, by name. Targets the
        # ``post`` FK and deep-links to the permalink, exactly like
        # ``POST_REPLY``, so it needs no new target and no new routing.
        NEW_POST = "new_post", "New post from someone you follow"
        # From us, so there's no actor. Never sent as a push: see
        # ``api.reports.close``.
        REPORT_ANSWERED = "report_answered", "We looked at your report"

    # Kinds a user is allowed to mute in preferences. The request/invite kinds
    # are deliberately *always-on*: muting "someone wants to connect" or "you've
    # been invited" would hide something you genuinely need to act on, and with
    # the badges now unified into the activity centre it'd be the only signal.
    # The event kinds *are* mutable (a busy group's event chatter is exactly what
    # a user might mute) and default-on, exactly like the content kinds.
    MUTABLE_KINDS = frozenset(
        {
            Kind.POST_REPLY,
            Kind.COMMENT_REPLY,
            Kind.REACTION,
            Kind.EVENT_CREATED,
            Kind.POLL_OPENED,
            Kind.EVENT_SCHEDULED,
            Kind.EVENT_UPDATED,
            Kind.EVENT_CANCELLED,
            Kind.EVENT_COMMENT,
            Kind.EVENT_PHOTOS,
            Kind.EVENT_REMINDER,
            # Mutable, and default-on like the rest: naming someone is how you
            # get their attention, so it should reach them by default — but
            # punching through a quiet they deliberately asked for has to be
            # something they can decline. See the kind's note above.
            Kind.MENTION,
            # Mutable, and default-*on* like every other kind here — which is
            # not in tension with following being opt-in (#382). This switch
            # can't notify anyone who hasn't first followed somebody by name,
            # so it's a mute for a category you already opted into person by
            # person, not a second consent gate. Shipping it off would be the
            # first exception to the absence-means-enabled rule
            # ``NotificationPreference`` rests on, and would make the profile
            # toggle a dead control: follow someone, get nothing, no indication
            # why, until you find a settings screen you had no reason to visit.
            Kind.NEW_POST,
        }
    )

    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notifications",
        db_index=True,
    )
    # Who did the thing. SET_NULL (not CASCADE) so that if the actor deletes
    # their account we keep the recipient's history rather than silently
    # vanishing rows out from under them; the row just reads as generic/system.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        related_name="notifications_sent",
        null=True,
        blank=True,
    )
    kind = models.CharField(max_length=32, choices=Kind.choices)

    # Concrete-FK target — at most one is set (a future system notice could set
    # none). ``kind`` tells the serializer which to read. All CASCADE: if the
    # target is deleted the notification goes with it (nothing to point at).
    post = models.ForeignKey(
        Post, on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True,
    )
    comment = models.ForeignKey(
        Comment, on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True,
    )
    group = models.ForeignKey(
        "Group", on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True,
    )
    connection = models.ForeignKey(
        Connection, on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True,
    )
    # Group-event target (Phase 8b) — the fifth concrete FK. CASCADE like the
    # others: if the event is deleted the notification has nothing to point at
    # and goes with it. The activity centre was built to grow this way (the
    # constraint already allowed a zero-target row), so this adds a column and a
    # constraint branch, not new machinery.
    event = models.ForeignKey(
        "Event", on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True,
    )
    # What a ``REPORT_ANSWERED`` is worded from. Not a target: there's nowhere to go.
    report = models.ForeignKey(
        Report, on_delete=models.CASCADE, related_name="notifications",
        null=True, blank=True, editable=False,
    )

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    seen_at = models.DateTimeField(null=True, blank=True)
    addressed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at", "-id"]
        constraints = [
            # At most one concrete target set (zero allowed — a future
            # system/system-wide notice may point at nothing). Now five targets.
            models.CheckConstraint(
                name="notification_at_most_one_target",
                condition=(
                    models.Q(post__isnull=True, comment__isnull=True,
                             group__isnull=True, connection__isnull=True,
                             event__isnull=True)
                    | models.Q(post__isnull=False, comment__isnull=True,
                               group__isnull=True, connection__isnull=True,
                               event__isnull=True)
                    | models.Q(post__isnull=True, comment__isnull=False,
                               group__isnull=True, connection__isnull=True,
                               event__isnull=True)
                    | models.Q(post__isnull=True, comment__isnull=True,
                               group__isnull=False, connection__isnull=True,
                               event__isnull=True)
                    | models.Q(post__isnull=True, comment__isnull=True,
                               group__isnull=True, connection__isnull=False,
                               event__isnull=True)
                    | models.Q(post__isnull=True, comment__isnull=True,
                               group__isnull=True, connection__isnull=True,
                               event__isnull=False)
                ),
            ),
        ]
        indexes = [
            # The newest-first list for one recipient.
            models.Index(fields=["recipient", "-created_at"]),
            # The unread-count badge query (recipient + seen_at IS NULL).
            models.Index(fields=["recipient", "seen_at"]),
        ]

    def __str__(self):
        return f"{self.kind} → {self.recipient} (from {self.actor})"


class NotificationPreference(models.Model):
    """A user's on/off choice for one notification ``kind`` (Phase 8).

    One row per ``(user, kind)``, with ``enabled``. Modelled as rows (not a JSON
    blob on the user) so it's queryable and DB-unique, and adding a future kind
    is a data concern, not a migration of everyone's blob.

    **Absence means enabled** (opt-out): a user with no row for a kind is
    notified — new kinds notify by default and users mute what they don't want.
    Only ``Notification.MUTABLE_KINDS`` are ever written here; the always-on
    request/invite kinds are never suppressed.
    """

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="notification_preferences",
    )
    kind = models.CharField(max_length=32, choices=Notification.Kind.choices)
    enabled = models.BooleanField(default=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "kind"], name="unique_user_notification_kind"
            ),
        ]

    def __str__(self):
        state = "on" if self.enabled else "off"
        return f"{self.user} · {self.kind} · {state}"


class Event(models.Model):
    """A plannable group event — a birthday, a book-club night, a trip (8b).

    An event is a *bundle of decisions* (title, date, time, location, plus any
    custom questions). Each decision is a **dimension** that can be unset, being
    polled, or set — the organiser drives them in any order (poll the date, settle
    it, then poll the time, or just set a value outright). This is why the
    when-fields are all nullable: an event can exist as "title + a date poll" long
    before it has a fixed slot.

    **Visibility** is the app's single connection gate, applied to the
    ``organiser`` exactly as a post's gate keys on its author: you see an event
    iff you're an active member of its group **and** connected to its organiser
    (see ``visible_events`` in the views). An event you're not connected to the
    organiser of does not exist for you — a 404, like their posts never reaching
    your feed. That's why ``organiser`` is **CASCADE**, not SET_NULL like
    ``Group.creator``: the gate needs a *living, present* organiser, so if they
    delete their account the event goes with it, and if they leave the group it
    is **handed over** to a co-organiser (``EventCoOrganiser``) — re-anchoring
    the gate on them — or cancelled when there is none.

    **Lifecycle** — ``status`` is derived from the dimensions on write:

    - ``planning`` — created; the must-have dimensions (at minimum a **date**)
      aren't all set. It lives in a "being planned" staging area, off the
      timeline (no slot in time yet).
    - ``scheduled`` — a **date** is set (time optional). Now it has a slot on the
      spine and the month grid. Date-only renders all-day; date + time renders
      timed.
    - ``cancelled`` — called off; kept as a tombstone so RSVP'd members are
      notified and the history stays honest (never silently deleted).

    ``past`` is **derived, not stored** (``starts_at < now``): a past event drops
    out of "upcoming" surfaces and falls into the group timeline among the posts
    as a memory. One row, shown two ways — never a separate model.
    """

    class Status(models.TextChoices):
        PLANNING = "planning", "Planning"
        SCHEDULED = "scheduled", "Scheduled"
        CANCELLED = "cancelled", "Cancelled"

    group = models.ForeignKey(
        Group,
        on_delete=models.CASCADE,
        related_name="events",
        db_index=True,
    )
    organiser = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="events_organised",
    )
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    # The calendar key. NULL until a date is set/finalised — an event in
    # ``planning`` has no position in time. Indexed for the per-group window query.
    event_date = models.DateField(null=True, blank=True, db_index=True)
    start_time = models.TimeField(null=True, blank=True)
    end_time = models.TimeField(null=True, blank=True)
    # One IANA timezone per event (e.g. "Europe/London"). DST / cross-tz nuance
    # is a documented simplification — fine at family scale. Defaults from
    # settings.TIME_ZONE at create time.
    timezone = models.CharField(max_length=64, blank=True)
    location_name = models.CharField(max_length=200, blank=True)
    # An organiser-pasted link (a maps URL, a venue page). Rendered as a plain
    # anchor — **no geocoding, no embedded map tiles** (those would leak every
    # viewer's IP to a third party, breaking the no-trackers principle).
    location_url = models.URLField(blank=True)
    location_note = models.CharField(max_length=200, blank=True)
    status = models.CharField(
        max_length=9,
        choices=Status.choices,
        default=Status.PLANNING,
        db_index=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Upcoming-first isn't meaningful across planning (date-less) events, so
        # order by the date. Rows without a date sort last; ``-id`` is a stable
        # tiebreaker. Views apply their own window ordering on top of this.
        ordering = ["event_date", "id"]
        indexes = [
            # The per-group calendar window query filters (group, event_date).
            models.Index(fields=["group", "event_date"]),
        ]

    @property
    def starts_at(self):
        """A tz-aware datetime for ordering / the personal-calendar union, or
        ``None`` while no date is set. A date-only event starts at midnight in
        its own timezone (it's all-day); date + time uses the time."""
        if self.event_date is None:
            return None
        from datetime import datetime, time
        from zoneinfo import ZoneInfo

        from django.conf import settings as dj_settings

        tzname = self.timezone or dj_settings.TIME_ZONE
        try:
            tz = ZoneInfo(tzname)
        except Exception:
            tz = ZoneInfo(dj_settings.TIME_ZONE)
        return datetime.combine(
            self.event_date, self.start_time or time.min, tzinfo=tz
        )

    @property
    def is_past(self):
        """Derived, never stored. A cancelled event is never "past" — it's a
        tombstone that stays visible as cancelled, not a memory.

        A **timed** event is past once its start time has gone by. A **date-only
        (all-day)** event is past only once its whole day has ended in its own
        timezone — an all-day event happening *today* is still current, not a
        memory (using midnight as the cutoff would wrongly age it out the instant
        the day began)."""
        from django.utils import timezone as dj_tz

        if self.status == self.Status.CANCELLED or self.event_date is None:
            return False
        if self.start_time is None:
            from zoneinfo import ZoneInfo

            from django.conf import settings as dj_settings

            tzname = self.timezone or dj_settings.TIME_ZONE
            try:
                tz = ZoneInfo(tzname)
            except Exception:
                tz = ZoneInfo(dj_settings.TIME_ZONE)
            return self.event_date < dj_tz.now().astimezone(tz).date()
        return self.starts_at < dj_tz.now()

    def __str__(self):
        return f"{self.title} · {self.group} ({self.status})"


class EventCoOrganiser(models.Model):
    """Someone helping the organiser run an event (issue #419).

    A co-organiser may do everything that *shapes* the event — edit it, open,
    fix, close, re-open and remove polls, finalise a decision, cancel, and
    remove photos from its album — through the one ``can_manage_event`` check
    in the views. Two things stay the organiser's alone: **hard-delete** (it
    takes everyone's album photos with it; the group admin keeps it too, as
    before) and **choosing the co-organisers**.

    **Co-organisers never widen the audience.** Visibility stays keyed on the
    ``organiser`` (``can_view_event``), so a co-organiser must already be in it
    — an active member of the group and connected to the organiser — which the
    add endpoint checks. A co-organiser isn't necessarily connected to everyone
    else in that audience, so their view of the tallies has anonymous +1s where
    the organiser's has names: decision 2 applied to them as to anyone.

    The row is what makes **handover** possible: when the organiser leaves the
    group, the event passes to the longest-standing co-organiser still in it
    (``added_at``, then ``id``) instead of being cancelled. See
    ``events_on_departure``.
    """

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="co_organisers"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="events_co_organised",
    )
    added_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["added_at", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["event", "user"], name="unique_event_co_organiser"
            ),
        ]

    def __str__(self):
        return f"{self.user} co-organises {self.event}"


class Poll(models.Model):
    """An advisory poll on one dimension of an ``Event`` (8b).

    A poll **never auto-decides** — closing it and finalising the dimension are
    two distinct organiser actions, and finalising accepts *any* value, not just a
    winning option (see ``Event.finalise`` in the views). The tally *informs*; the
    organiser *decides*. Built-in dimensions (``date``/``time``/``location``) feed
    the event's structured fields on finalise; ``custom`` polls are informational
    ("What should we bring?") and pin a winning option as a recorded decision
    without writing a structured field.

    **At most one open poll per built-in dimension per event** (you can't have two
    open date polls) — a partial unique index, plus the view's own check. Being
    conditional on ``status='open'`` is not a reason to leave it out of the
    database: that is precisely what a partial index is for (issue #209 fixed the
    same mistake on ``ParticipantInterval``). ``custom`` polls have no such cap.
    """

    class Dimension(models.TextChoices):
        DATE = "date", "Date"
        TIME = "time", "Time"
        LOCATION = "location", "Location"
        CUSTOM = "custom", "Custom"

    class Status(models.TextChoices):
        OPEN = "open", "Open"
        CLOSED = "closed", "Closed"

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="polls"
    )
    dimension = models.CharField(max_length=8, choices=Dimension.choices)
    question = models.CharField(max_length=200)
    # Default True for date/time ("pick every option you can do" — the when2meet
    # behaviour), False for a single-choice location/custom. Set by the view from
    # the dimension when the organiser doesn't specify.
    allow_multiple = models.BooleanField(default=False)
    status = models.CharField(
        max_length=6, choices=Status.choices, default=Status.OPEN, db_index=True
    )
    # A *soft* deadline: the view stops accepting new votes past it and nudges the
    # organiser, but it does **not** auto-finalise (polls are advisory).
    closes_at = models.DateTimeField(null=True, blank=True)
    # For a **custom** poll, the option the organiser pinned as the recorded
    # decision on finalise ("we'll bring the cake"). Built-in polls write their
    # outcome onto the event's structured fields instead, so this stays null for
    # them. SET_NULL so deleting the option doesn't erase the whole poll.
    decided_option = models.ForeignKey(
        "PollOption",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="polls_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]
        constraints = [
            # One open poll per built-in dimension per event. ``custom`` is
            # excluded from the index rather than from the model, because the cap
            # genuinely doesn't apply there — an event may run any number of
            # "What should we bring?" polls at once.
            #
            # The create and re-open views keep their ``exists()`` checks, which
            # are what produce the readable 400; this is the backstop for the
            # race between that read and the write, where two organisers opening
            # a date poll at the same moment would otherwise leave the event with
            # two live ones and no way to tell which the tally meant.
            #
            # The two values are spelled out rather than read off ``Status`` /
            # ``Dimension``: a ``Meta`` body can't see names from the class body
            # around it. A migration freezes the literals either way, and the
            # tests assert the index actually refuses a second open date poll,
            # so a typo here can't pass unnoticed.
            models.UniqueConstraint(
                fields=["event", "dimension"],
                condition=models.Q(status="open") & ~models.Q(dimension="custom"),
                name="one_open_poll_per_event_dimension",
            ),
        ]

    def __str__(self):
        return f"{self.get_dimension_display()} poll · {self.event} ({self.status})"


class PollOption(models.Model):
    """One candidate option in a ``Poll`` (8b).

    Organiser-authored in v1 (member-suggested options are a future extension).
    One typed column carries the value per dimension — ``date_value`` for a date
    poll, ``time_value`` for time, ``text_value`` for location/custom — so
    finalising a built-in poll can copy a structured value straight onto the
    event. ``label`` is the display text shown in the tally.
    """

    poll = models.ForeignKey(
        Poll, on_delete=models.CASCADE, related_name="options"
    )
    label = models.CharField(max_length=200)
    date_value = models.DateField(null=True, blank=True)
    time_value = models.TimeField(null=True, blank=True)
    text_value = models.CharField(max_length=200, blank=True)
    order = models.SmallIntegerField(default=0)

    class Meta:
        ordering = ["order", "id"]

    def __str__(self):
        return f"{self.label} · {self.poll_id}"


class PollVote(models.Model):
    """One person's vote for one ``PollOption`` (8b).

    A ``UniqueConstraint(option, voter)`` stops a double-vote for the same option.
    Multi-choice polls let a voter hold several rows across a poll's options;
    single-choice polls additionally enforce one row per ``(poll, voter)`` in the
    view (a new vote replaces the old). Votes are pruned per-viewer when tallied:
    the **count** includes everyone in the event's audience (a shared coordination
    number must be honest), but the **names** shown are gated to your connections
    — see the poll serializer. Both FKs CASCADE.
    """

    option = models.ForeignKey(
        PollOption, on_delete=models.CASCADE, related_name="votes"
    )
    voter = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="poll_votes",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["option", "voter"], name="unique_poll_vote"
            ),
        ]

    def __str__(self):
        return f"{self.voter} → {self.option_id}"


class EventRSVP(models.Model):
    """One person's RSVP to an ``Event`` (8b).

    ``UniqueConstraint(event, user)`` — one RSVP per person, upserted (a new
    response replaces the old). Like poll votes, RSVP tallies are honest across
    the whole audience (the ``going`` count includes people you can't see) while
    the **named** lists are connection-gated — see the RSVP serializer.
    ``guests`` is an optional "+N" headcount; ``note`` an optional short message.
    """

    class Response(models.TextChoices):
        GOING = "going", "Going"
        MAYBE = "maybe", "Maybe"
        DECLINED = "declined", "Declined"

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="rsvps"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_rsvps",
    )
    response = models.CharField(max_length=8, choices=Response.choices)
    guests = models.SmallIntegerField(default=0)
    note = models.CharField(max_length=200, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["event", "user"], name="unique_event_rsvp"
            ),
        ]

    def __str__(self):
        return f"{self.user} · {self.event} ({self.response})"


class EventReminder(models.Model):
    """One "remind people who haven't answered" send (issue #417).

    The **rate limit's** record, not the notifications': it's what lets the
    server refuse a second reminder about the same thing within
    ``REMINDER_COOLDOWN``, and what the clients read to say "Reminded 3 hours
    ago". It can't be derived from ``Notification`` rows — a recipient who muted
    the kind gets no row, a send can be refreshed in place by the de-dup rule,
    and a limit that depended on what landed would let an organiser whose whole
    audience muted reminders send as often as they liked to no one at all.

    ``poll`` null = a reminder to **RSVP**; set = a reminder to **vote in that
    poll**. Each is limited on its own, so a poll opened today can be nudged
    about even if the RSVP was nudged this morning. The limit is per *event*,
    not per sender: the organiser and every co-organiser share one allowance,
    or adding co-organisers would multiply it.
    """

    event = models.ForeignKey(
        Event, on_delete=models.CASCADE, related_name="reminders"
    )
    poll = models.ForeignKey(
        "Poll",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="reminders",
    )
    # SET_NULL: the limit must survive the sender deleting their account, or a
    # co-organiser leaving would reset the event's allowance.
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    sent_at = models.DateTimeField(auto_now_add=True)
    # How many people it was addressed to (before mutes) — for the admin, so a
    # maintainer can see what a send actually did.
    recipient_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-sent_at", "-id"]
        indexes = [
            models.Index(fields=["event", "poll", "sent_at"]),
        ]

    def __str__(self):
        what = f"poll {self.poll_id}" if self.poll_id else "RSVP"
        return f"Reminder · {self.event} ({what})"


class EventPhoto(models.Model):
    """One photo in an ``Event``'s album — added by any member who can see the
    event, before, during or after it.

    Shaped like ``PostImage`` (same two files, same width/height, written by the
    same ``api.imaging.process_image``, so EXIF/GPS stripping and the HEIC
    transcode are inherited rather than re-implemented) with one field a post's
    images don't need: **``uploader``**.

    That field is the whole difference between the two models. A post's photos
    have no author of their own — they inherit the post's, and the post's gate
    covers them. An event's album has *many* authors under one event, and the
    app's one connection gate has to key on each photo's own uploader: you see
    a photo iff you can see the event **and** you're connected to whoever added
    it (or it's yours). So the album prunes per viewer exactly as the event's
    comments and reactions do — see the "photos are authored content" decision
    in ``docs/reference/events.md`` for why it follows those rather than the
    complete-count rule the poll and RSVP tallies beside them use.

    ``uploader`` is CASCADE for the same reason ``Comment.author`` is: a photo
    with no author has nothing for the gate to read, so it goes with the
    account. Deleting the event takes its photos too — and in both cases a
    database cascade doesn't touch storage, so the *files* are swept by the
    ``post_delete`` receiver in ``api/media_cleanup.py``. Don't hand-gather them
    at a new delete path; the receiver already has it, cascades included.
    """

    event = models.ForeignKey(
        Event,
        on_delete=models.CASCADE,
        related_name="photos",
    )
    uploader = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="event_photos",
    )
    image = models.ImageField(upload_to=event_photo_upload_to)
    thumbnail = models.ImageField(upload_to=event_photo_thumb_upload_to)
    # Bytes on disk, both files together. Adds up to a person's photo storage.
    size = models.PositiveIntegerField(default=0)
    width = models.PositiveIntegerField()
    height = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        # Upload order, oldest first — an album reads as the event unfolded,
        # unlike the feed's newest-first. ``id`` breaks ties for photos created
        # in the same tick, which keeps a batch upload's order stable and (more
        # importantly) makes the windowed preview query deterministic.
        ordering = ["created_at", "id"]
        indexes = [models.Index(fields=["event", "created_at"])]

    def __str__(self):
        return f"Photo {self.pk} on {self.event}"


class DevicePushToken(models.Model):
    """One device that can receive push notifications for a user (Phase 9).

    Registered when the app logs in (and refreshed on later launches, since Expo
    can rotate a token), deleted on logout. **One user can have several rows** —
    a phone and a tablet are separate devices and both should buzz.

    ``expo_token`` is an Expo push token, not a raw APNs/FCM one: the backend
    sends to Expo's push service and Expo fans out to Apple or Google. That's why
    a single model covers both platforms and why Phase 10 (Android) needs no
    schema change — only a different value in ``platform``.

    The token is **globally unique**, not unique per user: a physical device maps
    to one Expo token, so if someone logs out and a housemate logs in on the same
    phone, the row must move to the new user rather than leaving the previous
    owner's notifications going to a device they no longer control. Registration
    therefore upserts on ``expo_token`` and overwrites ``user``.

    Sending logic lives in the push outbox, not here. See
    docs/reference/notifications.md for the delivery pipeline and
    docs/reference/mobile-app.md for the app that registers the token.
    """

    class Platform(models.TextChoices):
        IOS = "ios", "iOS"
        ANDROID = "android", "Android"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="push_tokens",
    )
    expo_token = models.CharField(max_length=255, unique=True)
    platform = models.CharField(max_length=16, choices=Platform.choices)
    created_at = models.DateTimeField(auto_now_add=True)
    # Bumped every time the app re-registers, so a device that hasn't been seen
    # for a long time can be pruned later rather than us pushing into the void
    # forever. Expo also reports permanently-dead tokens on send (Milestone D).
    last_seen = models.DateTimeField(auto_now=True)
    # Whether this device's notifications name the sender and say what a message
    # says (Phase 10b). It governs **both halves**, which is the whole shape of
    # the setting:
    #
    #   on  — the push body names the sender ("New message from Ada"), and on
    #         iOS carries ``mutableContent`` so the notification extension is
    #         woken to replace it with the message text.
    #   off — the body says only that something arrived, naming nobody, and the
    #         **Reply** action is withheld: a text field answering an unknown
    #         message from an unknown person is the trap this phase exists to
    #         fix, in a worse form than the one it started with.
    #
    # Turning it off therefore also improves what leaves the box, which is worth
    # knowing: an anonymous body is one Expo and Apple/Google cannot read a
    # correspondent's name out of.
    #
    # **Per device.** What it exposes is a lock screen, and a lock screen belongs
    # to a phone rather than to an account: someone can reasonably want previews
    # on the phone in their pocket and not on the tablet in the kitchen.
    #
    # **On by default**, matching WhatsApp and Signal, and settled with the user
    # on 2026-08-14 after the first build reached a real handset. The earlier
    # "off by default" reasoning — that quietly rendering messages on people's
    # lock screens isn't ours to do — turned out to be answered by iOS rather
    # than by us: *Settings → Notifications → Show Previews* defaults to **When
    # Unlocked** on any Face ID iPhone, so the OS already withholds the content
    # until its owner is looking at it. We supply the words; Apple decides when
    # it is safe to reveal them.
    #
    # **Reset when the row changes hands** (see ``DevicePushTokenView.post``):
    # registration deliberately moves the row to the new user, and a preference
    # about a lock screen must never be inherited along with it. Reset to *this
    # default*, not to off — the point is that the next owner starts where a
    # fresh install starts, not that they start in the strictest state.
    PREVIEWS_DEFAULT = True
    show_previews = models.BooleanField(default=PREVIEWS_DEFAULT)
    # SHA-256 of this device's **preview credential** (Phase 10b), or "" if it
    # has none yet.
    #
    # The iOS notification service extension is a separate process that has to
    # authenticate to fetch a preview, and it deliberately cannot use the
    # account's own tokens. Two reasons, and the first is a correctness one:
    # refreshing rotates and blacklists, so a second process refreshing the
    # account's refresh token would leave the app holding a dead one — spurious
    # logouts nothing could reproduce. And the access token is lazily refreshed,
    # so it is dead exactly overnight, which is exactly when a lock-screen
    # preview matters.
    #
    # So the extension gets its own credential whose only power is
    # ``GET /conversations/<id>/push-preview/``. It is **opaque and random**
    # rather than a JWT precisely so revoking it is a row delete rather than a
    # blacklist: the credential lives on the device row, so logout — which
    # already deletes that row — kills it, with nothing new to keep in sync.
    #
    # Stored as a hash, like a password: a database dump must not yield working
    # credentials. The plaintext exists only in the registration response and in
    # the app's keychain.
    preview_token_hash = models.CharField(max_length=64, blank=True, default="")

    class Meta:
        indexes = [
            # The send path (Milestone D) always asks "which devices does this
            # user have?", so index that lookup.
            models.Index(fields=["user"]),
            # The preview endpoint authenticates by hash, so that lookup needs
            # to be an index rather than a scan of every device in the install.
            models.Index(fields=["preview_token_hash"]),
        ]

    def __str__(self):
        return f"{self.user} · {self.platform} · {self.expo_token[:16]}…"

    @staticmethod
    def hash_preview_token(raw):
        """The stored form of a preview credential.

        A plain SHA-256, deliberately **not** a password hasher. The input is 32
        bytes of ``secrets`` output, so there is no dictionary to attack and
        nothing for a slow KDF to buy; what the hash is for is making sure a
        database dump yields no working credentials. It also has to be fast,
        because it runs on the authentication path of every push preview.
        """
        return hashlib.sha256(raw.encode()).hexdigest()

    @classmethod
    def new_preview_token(cls):
        """Mint a fresh preview credential, as ``(plaintext, hash)``.

        The plaintext is returned rather than stored: this is the only moment it
        exists outside the app's keychain, so the caller has to hand it straight
        to the response.

        Minted fresh on every registration rather than reused, which is possible
        only because the app re-registers on every launch: a device that somehow
        loses its copy repairs itself the next time it opens, with no separate
        recovery path to build or test. Rotating here is safe in a way it would
        not be for the account's refresh token — only the app ever mints or
        writes this, and the extension only ever reads — so there is no second
        process to leave holding a dead credential. The worst case is an
        extension that reads a superseded token, gets a 401, and falls back to
        the body the server already composed, which is what it does for every
        other failure too.
        """
        raw = secrets.token_urlsafe(32)
        return raw, cls.hash_preview_token(raw)


class PushOutbox(models.Model):
    """One push queued for delivery to a user's devices (Phase 9, Milestone D).

    **Why an outbox rather than sending inline.** ``create_notification`` runs
    inside ordinary web requests (someone posts a reply, someone reacts). Calling
    Expo's HTTP API there would put a third-party network round-trip — and its
    timeouts — on the critical path of a request that has nothing to do with
    push. So the request only writes a row; ``manage.py send_pushes`` drains the
    queue out-of-band, as a resident process sweeping every couple of seconds
    (the ``pushes`` compose service; issue #354). A push failure can never fail a
    user's action, and a send that dies halfway is retried rather than lost,
    which a fire-and-forget thread could not promise.

    **No device tokens are stored here.** The recipient's ``DevicePushToken``
    rows are looked up at *send* time, not enqueue time, so a device that
    registers (or re-registers with a rotated token) in between still gets the
    push, and a device that logged out in between correctly doesn't.

    **Two kinds of push, one queue.** Exactly one of ``notification`` and
    ``message`` is set (enforced by a check constraint):

    - ``notification`` — an activity-centre event (a reply, a reaction, an
      invite). Its wording and deep-link come from ``NotificationSerializer``,
      so the phone and the bell always say the same thing.
    - ``message`` — a **direct/group message** (issue #118). Messaging is
      deliberately *not* part of the activity centre — it has its own unread
      badge (see docs/reference/messaging.md) — so a message must be able to
      buzz a phone **without** creating a ``Notification`` row that would
      double-surface every message in the bell. Rather than let this model carry
      a free-text payload, it points at the ``Message`` itself and the send
      command phrases the line; that keeps the cascade guarantee below intact and
      leaves no way to smuggle message text into a stored push body.

    **Deletion is the safety net.** Both FKs cascade, and ``Notification``
    itself cascades from its target — so deleting a post takes its notifications
    and their queued pushes with it, and deleting a conversation takes its
    messages and theirs. A push for since-deleted content cannot fire, which is
    the same guarantee the deep-link map relies on.

    **Muting happens before here, on both paths.** ``create_notification``
    returns ``None`` for a muted kind before any row exists, so the per-type
    ``NotificationPreference`` gate covers push automatically; the message path
    checks ``Participant.muted_at`` at enqueue for the same reason. There is
    deliberately no second mute check at send time to keep in sync.

    Rows are kept after sending (``sent_at`` set) as a short delivery log; the
    send command prunes ones older than a fortnight.
    """

    notification = models.OneToOneField(
        "Notification",
        on_delete=models.CASCADE,
        related_name="push",
        null=True,
        blank=True,
    )
    # The message this push announces — the non-notification target above. Not
    # a OneToOne: one message fans out to every participant, so it's one row per
    # (message, recipient), which the unique constraint below pins down.
    message = models.ForeignKey(
        "Message",
        on_delete=models.CASCADE,
        related_name="pushes",
        null=True,
        blank=True,
    )
    # Who this push is for.
    #
    # Denormalised from ``notification.recipient`` on that path (and backfilled
    # for pre-existing rows in migration 0021) rather than resolved through the
    # FK, so the drain reads one field whichever target is set instead of
    # branching. Safe to denormalise because a notification's recipient is fixed
    # at creation and never reassigned — there is nothing for the copy to drift
    # from.
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="queued_pushes",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    # Null until the row is **settled**. The command selects on
    # `sent_at is null`, so this is the queue marker as well as the log — which
    # is why it is stamped on every terminal state and not only a happy one:
    # delivered to every device, dropped (deleted/already read/no device), every
    # remaining token reaped as dead, or out of retries. A row the drain will
    # never pick up again must not still read as queued; see issue #347 for what
    # it cost when one did. **Settled is not delivered** — `delivered_tokens` is
    # the record of what actually reached a phone, and it is what `_last_pushes`
    # and `__str__` read rather than this.
    sent_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    # Last failure, kept for diagnosis from the admin/shell. Truncated on write.
    last_error = models.TextField(blank=True)
    # Expo tokens this notification has already reached.
    #
    # Needed because one notification fans out to N devices but `sent_at` is a
    # single flag. Without this, a phone that succeeded and a tablet that hit a
    # transient error share one row: marking it sent loses the retry, and
    # leaving it queued re-buzzes the phone that already got it. Recording the
    # delivered tokens lets a retry target only the devices still outstanding.
    delivered_tokens = models.JSONField(default=list, blank=True)

    # Give up after this many failed drains, so one permanently-poisoned row
    # can't be retried forever on every drain.
    MAX_ATTEMPTS = 5

    class Meta:
        constraints = [
            # Exactly one target. A row with neither has nothing to say and
            # nothing to link to; a row with both would have two competing
            # wordings, and the drain would have to pick.
            models.CheckConstraint(
                name="push_outbox_exactly_one_target",
                condition=(
                    models.Q(notification__isnull=False, message__isnull=True)
                    | models.Q(notification__isnull=True, message__isnull=False)
                ),
            ),
            # One push per person per message. The coalescing at enqueue is the
            # real defence against a buzz storm; this is the backstop that makes
            # a double-enqueue (a retried request, a future second call site) an
            # error rather than a second buzz. NULLs compare as distinct in
            # Postgres, so notification rows are unaffected by it.
            models.UniqueConstraint(
                fields=["message", "recipient"],
                name="unique_message_push_per_recipient",
            ),
        ]
        indexes = [
            # The drain query: unsent rows, oldest first.
            models.Index(fields=["sent_at", "created_at"]),
            # Coalescing asks "has this person already got an unsent push for
            # this conversation?" on every message sent, so index the recipient.
            models.Index(fields=["recipient", "sent_at"]),
        ]

    def __str__(self):
        # `sent_at` is stamped on a row that ran out of retries too — it means
        # "settled", not "delivered" — so `attempts` is read first, or the admin
        # would render a total failure as "sent". What actually reached a phone
        # is `delivered_tokens`, which is the same distinction `_last_pushes`
        # makes.
        if self.attempts >= self.MAX_ATTEMPTS:
            state = f"gave up (attempts={self.attempts})"
        elif self.sent_at:
            state = "sent"
        else:
            state = f"queued (attempts={self.attempts})"
        target = "message" if self.message_id else "notification"
        return f"push #{self.pk} · {target} · {state}"


class PushReceipt(models.Model):
    """An Expo ticket awaiting its delivery receipt (Phase 9, Milestone D).

    **Why this exists: a ticket is not a delivery.** When we POST to Expo we get
    back a *ticket* per message, synchronously. ``status: "ok"`` there means only
    that Expo accepted and validated the message — it says nothing about whether
    Apple or Google actually handed it to a handset. That answer arrives later,
    from a separate ``getReceipts`` call.

    Without checking receipts, the failure that matters is silent: a token that
    has gone dead *since* registration (app deleted, token retired by the OS)
    still yields an ``ok`` ticket, so the outbox row is recorded delivered, the
    push is never seen, and the ``DevicePushToken`` is never cleaned up. Dead
    tokens then accumulate forever, and every future notification wastes a
    message on each one. ``DeviceNotRegistered`` *is* handled at ticket time, but
    only for tokens already dead when we sent.

    **Why a separate table rather than a field on ``PushOutbox``:**

    - One outbox row fans out to N devices, so it holds N tickets — the natural
      grain here is the ticket, not the notification.
    - Outbox rows are pruned once delivered (``EXPO_PUSH_RETENTION_DAYS``), which
      would take still-unchecked tickets with them.
    - The two have unrelated lifecycles: receipts are checked after a short delay
      and expire within a day, while outbox rows live a fortnight as a log.

    **``expo_token`` is stored as a string, deliberately denormalised** rather
    than an FK to ``DevicePushToken``. The row's whole purpose is to identify a
    token that may need deleting, and an FK would cascade the receipt away with
    the device it was meant to condemn.
    """

    # Expo's ticket id, the handle used to ask for the receipt later.
    ticket_id = models.CharField(max_length=200, unique=True)
    # Which device this ticket was for — the token to delete if the receipt
    # comes back DeviceNotRegistered. See the class docstring for why it's a
    # plain string.
    expo_token = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [
            # The check query: oldest first, filtered on age.
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return f"receipt {self.ticket_id} · {self.expo_token[:20]}…"

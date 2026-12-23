# Notifications & activity centre

An in-site **activity centre** (a nav "Activity" bell + dropdown) that turns the
things that happen *to* you — replies, reactions, connection requests/accepts,
group invites — into notifications you can see and manage. It **keeps a history**
(notifications don't vanish when you glance at them) and has **per-type
preferences**. This is the current-state reference.

Code: `Notification` + `NotificationPreference` models; `api/notifications.py`
(the generation helper); event calls wired into the comment / reaction /
connection / group-invite views; the list/seen/addressed/preferences endpoints in
`api/views.py`; `NotificationSerializer` (the push-ready payload). Frontend:
`ActivityCenter` (bell + dropdown) in the nav, `NotificationPreferencesSection` on
`/settings`, API + poll constant in `frontend/src/api.js`.

**Push delivery is being added in Phase 9.** The device registry
(`DevicePushToken` + `/api/push-tokens/`) already exists — see
[accounts.md](accounts.md#push-device-registration) — but nothing *sends* yet;
that lands in Milestone D, gated by the same per-type preferences described
below. In-app polling stays as the fallback either way.

Delivery is **polling** (TanStack Query `refetchInterval`, `NOTIFICATIONS_POLL_MS`
= 12s), the same model as [messaging](messaging.md) — a later swap to Django
Channels is non-breaking. No WebSockets.

## Why it exists / the design intent

The activity centre is deliberately **unified**: it is the single "someone needs
your attention" place. It **absorbed** what used to be separate nav badges for
connection requests (on People) and group invitations (on Groups) — those pages
keep their *action* lists, but the badge signal now lives only on the bell.
(Direct/group **messages** keep their own unread badge — a conversation is a place
you return to, not a discrete event to log.)

It also fixes what phone notification centres get wrong: a notification isn't
dropped the moment you tap it. It moves through **three states** and is retained.

## Data model — `Notification`

Like [`Reaction`](reactions.md), the **target** is one of a few concrete FKs, not
a `GenericForeignKey` — the target set is small and known, so concrete FKs are
indexable, cascade cleanly, and need no contenttypes machinery.

```
Notification:
  recipient    FK → User        (CASCADE, indexed)   # who receives it
  actor        FK → User        (SET_NULL, null)      # who did it (null = deleted acct)
  kind         CharField(choices)                     # the event-type enum
  post         FK → Post        (CASCADE, null)       # ── at most one target FK is set
  comment      FK → Comment     (CASCADE, null)       #    (a zero-target row is allowed,
  group        FK → Group       (CASCADE, null)       #    reserved for a future system
  connection   FK → Connection  (CASCADE, null)       #    notice); `kind` says which to read
  created_at   DateTimeField(auto_now_add, indexed)
  seen_at      DateTimeField(null)                    # badge-cleared
  addressed_at DateTimeField(null)                    # acted-on
```

- **`CheckConstraint`** — at most one of the four target FKs is set.
- **Indexes** — `(recipient, -created_at)` for the newest-first list;
  `(recipient, seen_at)` for the unread-count badge.
- **`actor` is `SET_NULL`** (not CASCADE): if the actor deletes their account we
  keep the recipient's history (the row reads as generic/"Someone") rather than
  silently vanishing rows out from under them.
- **All target FKs CASCADE**, so a notification never outlives its target — a
  reply notification whose comment was deleted is gone with it. Consequence: there
  are **no dangling deep-links** to filter at read time. A **soft**-deleted
  comment (issue #128 — the tombstone that survives to hold replies up) has no
  CASCADE to ride, so the delete view clears its notifications by hand: the two
  delete paths must leave the recipient in the same place, and a deep-link into a
  blank placeholder is exactly the dangling link this bullet promises doesn't
  exist.

### The three states (two nullable timestamps)

| State | Condition | UI | Badge? |
|---|---|---|---|
| **unread** | `seen_at is null` | bold, accent dot | **yes** (unread count) |
| **seen** | `seen_at` set, `addressed_at` null | emphasised, badge cleared | no |
| **addressed** | `addressed_at` set | dulled, kept in history | no |

- **Opening the centre** marks all currently-unread items **seen** (`POST
  /notifications/seen/`) → the badge clears, but every item stays in the list.
  ⚠️ **On both clients that write waits for the list to arrive** (#312 for the
  app, #314 for the web). It used to
  fire from a mount effect, unconditionally, and the two came apart in the case
  that matters: open the bell with no signal, the fetch fails, and the screen —
  which had no error branch at all — said *You're all caught up* while the POST
  cleared every unread server-side. The badge that would have brought the reader
  back was gone, and the screen had just told them there was nothing to come
  back for. It is gated on `listLoaded` (the same value the empty/error branches
  read) rather than `isSuccess`, because a warm list whose *refetch* failed is
  still a screen full of notifications someone is looking at. That is the
  #307/#308 rule on a second surface: a write that mirrors what the reader has
  *seen* rides the read that showed it to them, not a render that happened
  anyway. `ActivityCenter.jsx` gates on the same `listLoaded`, fires once per
  *open* (a ref, since the panel stays mounted and the badge poll keeps moving
  underneath it), and carries a `.catch()` — a failed seen-write leaves the
  badge up, which is the honest answer, and the next open tries again. On the
  web it had the extra failure the app can't have: the badge is a *separate*
  query, so a succeeding count poll beside a failing list fetch put "Activity, 5
  unread" directly above "You're all caught up".
- **Acting on an item** marks it **addressed**. Two ways in:
  1. **Click-through** in the dropdown (`POST /notifications/<id>/addressed/`),
     which also implies seen.
  2. **Resolve-elsewhere** — the "unify" correctness piece. Approving a connection
     request on the People page addresses that `connection_request` notification;
     accepting *or* rejecting a group invite addresses the `group_invite` one.
     Without this the unified badge would keep counting something you've already
     dealt with. (See `address_connection_request` / `address_group_invite`.)
- **Viewing the content marks its notifications seen** (2026-08-01) — the
  content half of resolve-elsewhere. Fetching a post's permalink
  (`PostDetailView` GET) or its comment tree (`PostCommentsView` GET) marks
  every unread notification pointing at that post *or any comment on it* seen;
  opening an event (`EventDetailView` GET) does the same for everything aimed at
  that event or at a comment on it. Reading the reply **is** reading the
  notification: without this, the
  badge kept counting a reply someone had gone and read via the feed, which
  read as "the badge won't clear". Seen only, never addressed — the row keeps
  its not-yet-dealt-with weight in the centre. Matched on the target FKs, not
  kinds (anything aimed at content you're looking at is, by definition, seen).
  See `see_post_notifications` / `see_event_notifications` in
  `notifications.py`; the comment-tree hook sits beside the `PostCommentRead`
  stamp, which is the same "opening the thread is the seen event" rule for the
  "N new comments" count. Safe from scroll-by: both clients load comments only
  on a deliberate open (the web feed's thread is lazy; mobile's lives on the
  post screen). The mobile post/event screens invalidate
  `['notificationsUnread']` once their fetch lands, so the icon badge drops
  immediately rather than on the bell's next poll — and dismiss the delivered
  pushes for that post/event from the tray (the #178 rule below: an OS
  notification is a badge signal). The web bell self-corrects on its 12s poll.
- The **badge count is unread** (`seen_at is null`) — the number that means "new
  since I last looked."

## Event kinds & where they're generated

Notifications are created by an **explicit** `create_notification(...)` call in the
view where the action happens — deliberately **not** Django signals (easier to
read, test, and gate). `api/notifications.py` is the single choke-point for three
cross-cutting rules, so no call site can forget one.

| Kind | Generated in | Recipient | Mutable? |
|---|---|---|---|
| `post_reply` | `PostCommentsView` (top-level comment) | post author | yes |
| `comment_reply` | `PostCommentsView` (reply, `parent` set) | parent comment's author | yes |
| `reaction` | `PostReactionView` / `CommentReactionView` (toggle **add** only) | post/comment author | yes |
| `connection_request` | `ConnectView` (new pending request) | the addressee | **always-on** |
| `connection_accepted` | `ConnectView` / `ConnectionRequestActionView` (approve) | the requester | **always-on** |
| `group_invite` | `GroupMembersView` (POST) | the invitee | **always-on** |
| `event_created` / `poll_opened` / `event_scheduled` / `event_updated` / `event_cancelled` | the [group-event](events.md) views | members connected to the organiser (going/maybe RSVPs for updated/cancelled) | yes |
| `event_comment` | `EventCommentsView` (top-level comment) | the event's **organiser and co-organisers** | yes |
| `event_photos` | `EventPhotosView` (POST) | going/maybe RSVPs **∩ the uploader's connections** | yes |
| `event_co_organiser` | `EventCoOrganisersView` (POST, new seat) | the new co-organiser | **always-on** |
| `event_handover` | `events_on_departure` (organiser left the group) | the co-organiser who inherits the event | **always-on** |
| `event_reminder` | `EventRemindView` (POST — an organiser pressed **Remind**) | the audience who haven't RSVP'd, or haven't voted in one open poll (declined RSVPs excepted) — in the **organiser's** name | yes |
| `new_post` | `PostCreateView` (POST) | the author's **followers**, ∩ their connections, ∩ the group's active members for a group post | yes |
| `report_answered` | `resolve_report` (a command) | whoever made the report. No actor or target, and [never pushed](moderation.md#closing-a-report) | no |

The five **event** kinds (Phase 8b) added a fifth concrete target FK
(`Notification.event`) and widened the "at most one target" `CheckConstraint`
accordingly — the model was built to grow this way. Their actor is always the
event's **organiser**, so rule 3 below lands them on exactly the audience that can
see the event, with no event-specific gating. `event_updated` is de-duped while
unread, like `reaction`. See [events](events.md).

The two later event kinds break that "actor is the organiser" pattern, and the
break is what makes each interesting. `event_comment` is the event twin of
`post_reply` — actor the commenter, recipient the organiser — and its Android
channel is **`replies`, not `events`**, because the channel groups by what the
notification *is* to the person getting it and this is somebody answering you.
`event_photos` keeps the `events` channel (an announcement about the event) but
is the one kind here where **rule 3 does real work**: its actor is the
uploader, two people in an event's audience needn't be connected to each other,
and the album prunes on the uploader — so a going RSVP who can't see those
photos must not be told about them. It is also de-duped while unread, because
people upload in batches. See [events](events.md).

`event_reminder` (#417) goes back to the broadcasts' shape — actor the
organiser, even when a co-organiser pressed the button — so rule 3 lands it on
the event's audience for free. It is the one kind a person sends **on demand**
to many people at once, so it carries two brakes: the server's **rate limit**
(one per event, or per poll, per 24 hours, shared by every organiser — see
[events.md](events.md#reminding-people-who-havent-answered)), and **de-dup while
unread**, so a reminder sent while the last one is still unread refreshes that
row and doesn't buzz again. Muting it is the third.

### The three rules `create_notification` enforces

1. **Never notify yourself** — no-op if `recipient == actor`.
2. **Respect preferences** — a muted (mutable) kind produces **no row at all**,
   which also means no future push. This is stronger than the convention
   elsewhere, where muting silences the push but keeps the in-app record to catch
   up on: here a muted event leaves **no trace in the activity centre either**.

   **Deliberate, and reaffirmed 2026-07-21.** Mute is read as "I don't want to
   know about this", not "tell me quietly" — so the event is never recorded. The
   cost is accepted: a muted reply is discoverable only by opening the post
   itself. The benefit is that the preference check sits at the top of
   `create_notification`, so **every** downstream channel (activity centre, push,
   and anything added later) inherits muting for free, with no second check that
   could drift out of sync. Moving the check to the push enqueue would be the
   change to make if this is ever revisited.
3. **Never leak an action from someone you can't see** — for the content kinds
   (`post_reply`/`comment_reply`/`reaction`) the actor must be **connected** with
   the recipient, mirroring the per-viewer pruning of the [comment tree and
   reactions](connections.md). A not-connected replier/reactor on a group post
   never surfaces second-hand. The request/invite kinds are **exempt** (a
   connection request necessarily comes from a non-connection — that's the point).

**Reaction de-dup:** a `reaction` notification is upserted while still **unread** —
react / un-react / re-react, or a second emoji on the same target, **bumps one
row** (refreshes `created_at`) rather than stacking near-identical lines. A removal
sends nothing.

## Preferences — `NotificationPreference`

One row per `(user, kind)` with `enabled` — **not** a JSON blob (queryable,
DB-unique, and adding a kind later is data, not a migration of everyone's blob).
**Absence means enabled** (opt-out): new kinds notify by default; users mute what
they don't want.

Only the **mutable** kinds (`post_reply`, `comment_reply`, `reaction`, all eight
[event](events.md) kinds — the organiser's five broadcasts plus `event_comment`,
`event_photos` and `event_reminder` — `mention`, and `new_post`) are ever written here and
exposed in the API. The
connection/invite kinds are **always-on**: muting "someone wants to connect" would
hide something you must act
on — and with the badges unified, the bell is the only signal. A `PATCH` that tries
to mute an always-on kind is a 400.

**`mention` is the odd one, and deliberately so** (Phase 9b M8). No
`Notification` row is *ever* created with that kind — messaging keeps its own
unread badge and stays outside the bell. The kind exists because the preference
needs a home, and what it governs is a genuine delivery: whether an `@mention`
notifies you **in a chat you muted**. Putting it here buys the
absence-means-enabled rule, the `{kind: bool}` API and both clients' Settings
screens for nothing.

It is *not* a blanket mentions on/off, and it's labelled as exactly what it does
— *"Let @mentions notify me in muted chats"*. A mention in an unmuted thread
notifies either way, through the ordinary message push; a muted thread with this
off stays fully silent. Getting that backwards would hand someone a setting that
silences mentions they wanted. See
[messaging.md](messaging.md#-a-mention-is-a-relation-and-the-only-thing-that-beats-mute).

**What does *not* belong here, and why the boundary is worth stating.** A row is
keyed by a notification *kind*, so a preference only lives here if there is
something being created and delivered to switch off. Two settings deliberately
sit elsewhere:

- **`Participant.muted_at`** — silencing one conversation. Per-thread, and there
  is no "message" notification kind (messaging stays out of the bell entirely —
  see [messaging.md](messaging.md#push-notifications)).
- **`accounts.User.send_read_receipts`** — whether you share read state. Nothing
  is ever notified when someone reads a message; the setting governs a *payload
  field*, not a delivery. See
  [messaging.md](messaging.md#the-setting-usersend_read_receipts). Read it beside
  `mention` above: the two placements are the same rule applied honestly, not an
  inconsistency.

Both are on the object the setting actually describes rather than in a preference
table that would have to invent a fake kind to hold them. The rule is simply: if
switching it off doesn't stop a `Notification` or a push, it isn't a notification
preference.

## Following someone to hear when they post

Issue #382, and the one kind here you **ask for in advance**. On a connection's
profile a **Follow / Following** toggle asks to be notified when that person
publishes a post; their next post then produces a `new_post` notification in the
activity centre and a push, exactly like every other kind.

**It is not a second social graph, and the word invites precisely that misreading.**
[connections.md](connections.md) is still right that the graph has no
one-directional follow. What a row here says is "tell me about this person's
posts", between two accounts that are *already* symmetrically connected. Two
consequences are load-bearing enough to be tested rather than promised:

- **It never widens visibility.** `connected_user_ids` / `visible_posts` remain
  the single gate. Nothing reads `PostNotificationSubscription` to decide what
  may be *seen* — you could already see every post this notifies you about,
  which is exactly why being connected is the precondition for creating the row.
- **It never touches the feed.** No ranking, no filtering, no "followed people
  first". The timeline stays strictly reverse-chronological for everyone
  (`docs/SHARED.md`). A follow is a notification preference that happens to be
  per-person; if it ever reordered a feed, the whole point of the project would
  be gone. See [feed-and-posts.md](feed-and-posts.md#the-feed--reverse-chronological-always).

### Off by default, per person

Nothing here notifies anyone until they turn it on for a **specific** person.
There is no follow-everyone default, no follow-on-connect, and no backfill
seeding subscriptions for existing connections — the migration creates no rows,
and a test asserts that connecting, approving a request and signing up all leave
the table empty. **The absence of a row is the off state**, so the feature
shipped silent and stays silent until someone presses the button; the toggle read
*Follow*, not *Following*, on every profile on day one.

Accepting a connection request is consent to be **seen**, not consent to be
**pushed at**. Those are different asks and the second one is made separately.

### The person being followed is not told, deliberately

There is no "Alice started following you" notification, and there shouldn't be.
Three reasons, in order of weight:

- **Nothing changed for them.** They already granted the follower access to
  everything they post when they accepted the connection; following adds nothing
  to what can be seen. Telling them would be notifying someone about a third
  party's *notification settings*.
- **It is the nearest thing this app could have to a follower count.** "X started
  following you" invites "should I follow them back?", and follow-backs, follower
  counts and reciprocity prompts are precisely the engagement mechanics
  `docs/SHARED.md` rules out. It's a small door, but it opens onto that.
- **It would make people follow less.** Announced, someone might not quietly
  follow a friend for fear of seeming intense — which defeats a feature whose
  entire job is "I don't want to miss this person's posts".

The transparency argument (in a privacy-first app, shouldn't you know who is
watching you closely?) is the serious counter, and it doesn't survive the first
point: there is no exposure to be transparent about, because the follower can
already read all of it.

This also matches the closest thing already in the codebase —
`Participant.muted_at`, silencing a conversation, doesn't tell the other party
either. **A notification preference is private to whoever holds it**, and this is
one.

### The model

```
PostNotificationSubscription:
  follower   FK → User (CASCADE)   # who wants telling
  followee   FK → User (CASCADE)   # about whose posts
  created_at
```

- `UniqueConstraint(follower, followee)` and a no-self-follow `CheckConstraint` —
  guardrails in the database, the standard `Connection` holds itself to.
- **Directional**, unlike `Connection`, and that's the point: A can want telling
  about B's posts without B wanting telling about A's, and neither needs the
  other's permission for something that only changes their own phone. So the
  unique constraint is on the *ordered* pair, where `Connection`'s is on the
  unordered one.
- `is_following` is annotated per-viewer on **`UserDetailView` only**, beside
  `is_blocked` and for the same reason: the toggle exists on profiles, so the
  people lists would be paying for an `EXISTS` per row to render a control they
  don't have. It serializes as `false` wherever it isn't annotated.

### Endpoints

- `POST /api/users/<id>/follow/` — 400 if you're not connected, or it's you;
  403 across a block. Idempotent.
- `DELETE /api/users/<id>/follow/` — unfollow. Idempotent, and deliberately
  **not** gated on the other account still being active: withdrawing your own
  subscription is cleanup, and refusing it because they deactivated would leave
  a row nobody could remove.

Shaped like `BlockView` rather than `ConnectView` — there's no pending state and
no second party to wait for, so there's nothing a 201 would mean that `200` plus
`is_following` doesn't already say.

### The two clients

The same toggle on both, and deliberately the twin rather than a second
interpretation — `frontend/src/components/FollowButton.jsx` and
`mobile/src/components/FollowButton.tsx` (#382 shipped the web half, #383 the
app half). Both render **inside** the `connection_status === 'connected'` branch
of the profile, beside Message, so following is never offered as a fifth
connection state and never on your own profile; both read *Follow* until pressed;
both refetch **`['user', id]` and nothing else** on success.

That last one is the choice worth writing down. There is a shared
`invalidateConnectionChange` helper on each client — seventeen query keys — and
it is the right hammer for a *connection*, which moves the visibility boundary a
dozen screens gate on. A follow moves nothing: you could already read every one
of those posts, `is_following` is annotated on the profile payload and nowhere
else, so the profile query is the whole of what went stale. The reverse direction
is covered for free — ending a connection deletes the subscription server-side,
and `invalidateConnectionChange` already names `['user', id]`, so a disconnect
repaints the toggle back to *Follow* without either file knowing about the other.

**A refusal is the exception, and it inverts that rule.** Every answer
`FollowView` can give a real person is the server saying the relationship the
screen is drawn from has already moved: 400 because you're no longer connected,
403 because a block now stands between you, 404 because the account is gone.
Repainting only the message would leave a header still reading *Connected*, a
Message button and a whole posts wall standing behind an alert saying the
opposite — so *that* failure does take the wide connection set, precisely
because the boundary really did move. A 5xx or a dropped connection says nothing
about the relationship and repaints nothing. (The app does this; the web half
predates the finding — see the note at the end of this section.)

**The success path holds its pending state across the repaint.** React Query
clears `isPending` once it has awaited whatever `onSuccess` returns, so an
invalidation that is fired and forgotten there lets the button leave *Saving…*
while the profile refetch is still on the wire and `is_following` is still the
stale `false` it was pressed with — the label then reads *Follow* again for the
length of a whole GET. That is the "my tap didn't register" appearance the whole
of #236 exists to stop, arrived at from the success side, and it invites a
second press. Returning the promise makes the sequence Follow → Saving… →
Following with nothing in between.

Where the two clients legitimately differ is *where* a refusal is reported
(#236). The web renders it **inline under the button**, and has to track whose
profile it belongs to, because `/u/:id` is one route that doesn't remount
between people — fail to follow Priya, click back to Dana, and the message would
be sitting under Dana's button. The app **alerts**, and has the mirror-image
exposure: unmounting does nothing to the promise the handler is sitting on, so a
press followed by Back would throw a modal *"Couldn't follow Priya"* over the
feed. It guards with a `mounted` ref — if the screen has gone there is nowhere
left to report to — the same way `app/activity.tsx` guards its own late-landing
write. Both clients resolve their wording *at the attempt* and phrase it per
direction — "you're still being notified about their posts" versus "you won't
be" — because which of the two things failed, and what is therefore still true,
is the whole of what the reader needs. The server's own sentence wins wherever
it wrote one.

The app's pending label is **"Saving…"**, the label it uses for every other
write, and not "Following…": a pending label one ellipsis away from *Following*,
the resting label for the state the tap is trying to reach, is no pending label
at all.

**Two of these landed on the app only.** The returned invalidation promise and
the refusal-repaints-the-relationship rule came out of #383's review, after the
web half had already shipped in #384 — `frontend/src/components/FollowButton.jsx`
still fires its invalidation without returning it, and still repaints nothing on
a refusal. Neither is a silent failure (the web has no pending label to flicker,
and its inline message stays put), and web and mobile are separate surfaces with
separate review and testing, so they weren't folded into the app's PR. Worth
tidying when that file is next open.

**Neither client needed anything per-kind for the row or the deep link**, which
is worth stating because it looks like an omission. `NotificationSerializer`
authors both the text and the `url`, so a `new_post` row renders and routes
itself; the app maps `/p/<id>` to `/post/<id>` through the same
`routeForNotification` every push tap uses, and that screen has been safe since
#318 against the post having been deleted between send and tap — the seen-mirror
is bolted to the request, so a 404 rejects before it can dismiss the notification
that brought you there. Tests pin all three rather than leaving them assumed.

### The four gates, and where each lives

A `new_post` notification passes through four filters, and it matters which of
them sit in `PostCreateView` and which in the choke-point:

1. **Still connected at send time** — `new_post` is in `_CONNECTION_GATED_KINDS`,
   so the choke-point drops a recipient who isn't currently connected to the
   author. This is checked on the *fact*, not on the bookkeeping: it's what makes
   a subscription that outlived its connection notify nobody, even if some future
   code path forgets to delete the row.
2. **Group membership** — the one gate the choke-point can't apply, because a
   *connected* follower who simply isn't in the group would sail through it and
   be told about a post whose permalink 404s. `_new_post_audience` narrows on
   `GroupMembership` in one query (the set form of `is_group_member`, exactly as
   `_connected_ids` is the set form of `_are_connected`). Between the two, the
   audience is precisely `can_view_post` — pinned by a test that asserts every
   recipient could actually open the post, rather than trusting this paragraph.
3. **Blocks** — a block deletes the `Connection` row, so gate 1 covers it; the
   subscription is deleted too (below), and `FollowView` refuses across a block
   with its own message rather than the misleading "you're not connected".
4. **The recipient's preference** — `new_post` is in `MUTABLE_KINDS`, so a mute
   produces no row at all, like every other mutable kind.

### Lifecycle, and why the row is deleted rather than left dormant

Disconnecting or blocking **deletes the subscriptions in both directions**
(`drop_post_subscriptions`, called from `ConnectView.delete` and
`BlockView.post`). Leaving them would mean that reconnecting months later
silently resumed pushes neither person had re-consented to — the sort of quiet
resurrection a privacy-first app shouldn't have. Following is cheap to
re-establish and its absence is the safe state. Account deletion cascades.

Publishing is the event: **editing a post notifies nobody**. Nobody followed you
to hear that you fixed a typo, and a kind that fired on `PATCH` would make an
edit a way to buzz a phone repeatedly.

### The global switch is default-*on*, and that isn't a contradiction

`new_post` is in `MUTABLE_KINDS`, so Settings carries one "New posts from people
you follow" switch — **on** out of the box, under the absence-means-enabled rule
every other kind follows. That sits fine beside "off by default": the switch
can't notify anyone who hasn't first followed somebody by name, so it's a mute
for a category you already opted into person by person, not a second consent
gate. Shipping it off would be the first exception to the rule the preference
model rests on, and would make the profile toggle a dead control — follow
someone, get nothing, no indication why, until you find a settings screen you had
no reason to visit.

### What the line says, and what it deliberately doesn't

"**Ada posted**" — no excerpt. This is the first kind where there would be
something to quote, and `NotificationSerializer.get_text` is also the push body
(`send_pushes._payload` reads it straight from there), so the string transits
Expo's servers and Apple's/Google's on its way to a lock screen. The standing
rule that a push names people but never quotes them is what lets message pushes
exist at all, and a post is exactly the friends-and-family content it protects.

It deep-links to the post permalink `/p/<id>`, the same destination a reply to
your own post goes to, and its Android channel is **`posts`**, not `social` —
the app labels `social` "Requests and invites", so filing post pushes there would
mean turning them down silenced connection requests too.

### Known: reading it in the feed doesn't clear the badge

`see_post_notifications` is hooked to the post **permalink** and its comment
tree, so a `new_post` row is marked seen when you open the post — not when you
scroll past it in the feed. This is the first kind whose content is routinely
read on a surface that clears nothing (every other kind points at something you
must navigate to), so four overnight posts can stay counted after you've read
all four in the feed. It clears on the next open of the activity centre, like
any notification you never clicked through.

**Deliberately not "fixed" by hooking the feed.** The seen rule is built on a
*deliberate* open — the doc's own note that the comment hooks are "safe from
scroll-by" is the reason it's safe at all. A feed page is the opposite: it
returns twenty posts to a viewport showing two, so marking their notifications
seen would clear the badge for posts nobody looked at, which is a worse failure
than the one it fixes (the badge would then under-count rather than
over-count, and under-counting loses things). If this becomes a real irritation
the honest fix is client-side viewport tracking, not a server-side hook on the
fetch.

### Known: a burst is a burst

Someone posting four times in a row buzzes a follower four times. There is no
cooldown outside messaging (`PUSH_MESSAGE_COOLDOWN_SECONDS` is per-thread and
message-only), and `new_post` is deliberately **not** in `_DEDUP_KINDS` — that
set collapses repeats aimed at *one* target, and each post is its own target, so
adding it would do nothing. Accepted at this scale rather than overlooked: worth
watching real usage before building machinery for it.

## API

All endpoints are `IsAuthenticated` and **scoped to `request.user`** as recipient
— you can only ever see/mutate your own notifications (someone else's is a 404).
`POST /notifications/seen/` reads its body by hand, so its `ids` go through the
shared id coercion — see
[accounts.md § Security posture](accounts.md#security-posture) for the rule.
**An absent `ids` marks everything unread as seen; an explicit `null` is a 400**,
because a client whose array came back undefined hasn't asked to clear the whole
centre.

- `GET /api/notifications/` — your notifications, newest-first, paginated (standard
  DRF paginator). Each item is the push-ready payload below.
- `GET /api/notifications/unread-count/` — `{count}` where count = `seen_at is
  null`. Drives the bell badge; polled.
- `POST /api/notifications/seen/` — mark all currently-unread **seen**; optional
  `{ids: [...]}` to scope. Called when the dropdown opens. Idempotent.
- `POST /api/notifications/<id>/addressed/` — mark one **addressed** (implies
  seen). Idempotent.
- `GET /api/notification-preferences/` — the `{kind: bool}` map over the mutable
  kinds (defaults filled for kinds with no row).
- `PATCH /api/notification-preferences/` — partial `{kind: bool}` map; upserts.
  Returns the full merged map.

### Push-ready payload (design once, reuse for Phases 9–10)

`NotificationSerializer` emits the shape the web dropdown renders **and** the
future iPhone/Android phases turn into an OS notification + deep-link — so those
phases add only the *transport*, never a new API shape:

```jsonc
{
  "id": 123,
  "kind": "post_reply",
  "actor": { "id": 7, "display_name": "Sam Lee", "avatar_thumb": "..." },
  "text": "Sam Lee replied to your post",   // phrased server-side, per kind
  "target": { "type": "post", "id": 42 },   // the concrete thing it points at
  "url": "/p/42",                            // in-app deep-link route (permalink)
  "created_at": "2026-07-13T09:00:00Z",
  "seen": false,
  "addressed": false
}
```

- **`text`** is built server-side per `kind` (one place to phrase them; web and a
  future push payload share the wording).
- **`url`** is the in-app route. Post/reply/reaction kinds deep-link to the post
  **permalink** `/p/<id>` (see [feed-and-posts](feed-and-posts.md)); a comment
  reply/reaction adds `?comment=<id>` so the permalink page opens the thread *at
  that comment* — even one 20 replies deep. Requests → `/requests`, group invites
  → `/group-invites`, connection-accepted → the new connection's profile.
  `target {type, id}` rides along regardless, so a client can route by target
  directly without parsing the URL.

## Phone push (Phase 9, Milestone D)

Push adds **transport only** — the payload above is what gets delivered, so the
push wording and deep-link are the same `text` and `url` the web dropdown
renders and cannot drift from it.

**Expo, not APNs directly.** The app registers and receives an *Expo push token*;
the backend sends to Expo; Expo fans out to Apple (and Google in Phase 10). So
one code path covers both platforms, the backend holds **no APNs key** (that
lives with EAS), and Phase 10 needs no schema change — only a different
`platform` value, plus the `channelId` described under "Android notification
channels" below.

### Three models

- **`DevicePushToken`** — `user`, `expo_token` (**globally unique**, not per
  user), `platform`, `created_at`, `last_seen`. One user may have several. The
  global uniqueness is deliberate: a physical device maps to one Expo token, so
  registration *upserts on the token and overwrites `user`*. If someone logs out
  and a housemate logs in on the same phone, the row moves rather than leaving
  the previous owner's notifications buzzing a device they no longer control.
- **`PushOutbox`** — a queued delivery: `notification` (one-to-one, CASCADE),
  `message` (FK, CASCADE), `recipient`, `created_at`, `sent_at`, `attempts`,
  `last_error`, `delivered_tokens`.

  **Exactly one of `notification` and `message` is set**, by check constraint.
  The `message` target (issue #118) lets a direct/group message buzz a phone
  **without** creating a `Notification` row: messaging keeps its own unread badge
  and sits outside the activity centre, so a row per message would double-surface
  every one of them in the bell. It points at the `Message` rather than carrying a
  free-text body, which keeps the cascade guarantee below and leaves no way to
  store message text in a push. The wording rules and gating are messaging's, and
  live in [messaging.md](messaging.md#push-notifications).

  `recipient` is denormalised (backfilled from `notification.recipient` in
  migration `0021`) so the drain reads one field whichever target is set. Safe
  because a notification's recipient is fixed at creation — there's nothing for
  the copy to drift from.

  `delivered_tokens` exists because one notification fans out to N devices
  while `sent_at` is a single flag. Without it, a phone that succeeded and a
  tablet that hit a transient error share one row: marking it sent loses the
  retry forever, and leaving it queued re-buzzes the phone that already got it.
  Recording which tokens have been reached lets a retry target **only** the
  devices still outstanding. `DeviceNotRegistered` counts as reached — retrying
  can never help — so one uninstalled app can't hold a row in the queue.

- **`PushReceipt`** — one accepted Expo **ticket** awaiting its delivery
  **receipt**: `ticket_id`, `expo_token`, `created_at`. Its own table rather than
  a field on `PushOutbox` because the grain is the *ticket*, not the
  notification (one row fans out to N devices), because outbox rows are pruned
  once delivered and would take unchecked tickets with them, and because the two
  have unrelated lifecycles. `expo_token` is denormalised as a plain string on
  purpose — an FK would cascade the receipt away with the very device it exists
  to condemn.

### Tickets vs receipts — and why both are needed

Expo answers a send in two stages, and conflating them is the trap here:

- A **ticket** comes back synchronously, one per message. `status: "ok"` means
  Expo *accepted and validated* the message — nothing more.
- A **receipt**, fetched later from `getReceipts`, is what says whether Apple or
  Google actually delivered it.

So an `ok` ticket is **not proof a handset buzzed**. The failure that makes this
matter is silent: a token alive at registration but dead by delivery (app
deleted, token retired by the OS) still produces an `ok` ticket. Settling on the
ticket alone would record the row delivered, never show the push, and never clean
up the `DevicePushToken` — so dead tokens would accumulate forever, each wasting
a message on every future notification. Ticket-time `DeviceNotRegistered`
handling catches only tokens already dead when we sent, which is the easy half.

`send_pushes` therefore records a `PushReceipt` per accepted ticket and checks
them on a later run. Four outcomes:

| Receipt | Action |
|---|---|
| `ok` | Delivered. Drop the row. |
| `DeviceNotRegistered` | **Delete the `DevicePushToken`** — the reason this pass exists. |
| any other error | Log and drop. Nothing to retry: the message is gone and the outbox row was settled at ticket time. |
| absent from the reply | Expo has no receipt *yet*. Leave it for a later run. |

Timing is bounded at both ends (`EXPO_RECEIPT_*` in `settings.py`): a ticket is
asked about after **15 min** (sooner just returns "not ready" and burns a
request) and given up on after **24 h**, which is when Expo discards receipts.
That expiry is load-bearing — without it `PushReceipt` would grow without bound,
reproducing the exact leak it was built to fix.

The check runs **outside the drain's transaction**, so a receipts failure can't
roll back sends that already succeeded, and a send failure can't stop dead
tokens being reaped.

### Why an outbox rather than sending inline

`create_notification` runs inside ordinary web requests. Calling Expo's HTTP API
there would put a third-party round-trip — and its timeouts — on the critical
path of a request that has nothing to do with push. So the request only writes a
row, and `manage.py send_pushes` drains it out-of-band. A push failure can never
fail a user's action, and a send that dies halfway is retried rather than lost —
which a fire-and-forget thread could not promise.

**Three properties fall out of putting the enqueue in `create_notification`:**

- **Muting covers push for free.** A muted kind returns `None` *before* any row
  exists, so there's nothing to enqueue. There is deliberately no second mute
  check to keep in sync.
- **A push for deleted content cannot fire.** The cascade chain is target →
  `Notification` → `PushOutbox`, so deleting a post takes its queued pushes with
  it. This is what makes the deep-link map safe: no dangling targets to defend
  against. Message pushes get the same guarantee from the same cascade
  (`Conversation` → `Message` → `PushOutbox`) **plus** an explicit check at send
  time, because message deletion is *soft* and so leaves the row standing — see
  [messaging.md](messaging.md#push-notifications).
- **Dedup means one buzz, not several.** The `reaction` / `event_updated` /
  `event_photos` / `event_reminder` dedup path (`_DEDUP_KINDS`) refreshes a still-unread
  notification instead of creating one, and returns before the enqueue — so a
  re-reaction, a second edit, or a second batch of photos doesn't buzz again for
  something the recipient was already told about. The mild cost: two quick edits
  to an event produce one push.

### Sending

Device tokens are resolved at **send** time, not enqueue time, so a token that
rotates in between still gets the push and a device that logged out doesn't.
The command batches to Expo (100/request, its documented maximum), then reads
the per-message tickets:

- `ok` → mark `sent_at`.
- `DeviceNotRegistered` → **delete the device row**. This is the only signal Expo
  gives that a token is permanently dead (app uninstalled), so uninstalls
  self-clean instead of accumulating.
- any other error → record it, increment `attempts`, leave queued. After
  `MAX_ATTEMPTS` (5) the row stops being retried, so one poisoned row can't be
  re-sent on every tick forever.

A row is settled four ways, not two (#365):

- **delivered** — something was accepted for at least one device.
- **requeued** — an error, with retries left; try again next tick.
- **reached nobody** — every device it still had outstanding came back
  `DeviceNotRegistered` and was reaped, so there was no error to retry on and no
  delivery either.
- **gave up** — five failed drains; stop.

The last two are counted apart from "sent" and contribute no queue-latency
figure, because a latency number for a push that rang no phone is worse than
none — and because `_last_pushes` already treats a rang-nobody row as such when
it decides whether a cooldown has started. Two readings of one fact; they have to
agree. **"Reached nobody" is asked of the whole row**, via `delivered_tokens`,
not of the last tick: a row that buzzed a phone on attempt one and settles on
attempt two when its remaining tablet token turns out to be dead is a delivery,
and `_last_pushes` counts it as one.

**`sent_at` means settled, not delivered.** It is stamped on every terminal state
— delivered, dropped, all-reaped, and out of retries — so that "is this row still
going to be sent?" has one answer that every reader inherits, rather than a rule
each has to restate. What actually reached a phone is `delivered_tokens`; that is
what `_last_pushes` and `PushOutbox.__str__` read, and it is why a row that gave
up renders as "gave up" rather than "sent".

**"Already queued" means the same thing to both queries** (#347). The enqueue
coalesces onto an unsent row, and the drain only ever selects rows with retries
left — so both filter on `attempts < MAX_ATTEMPTS` as well as `sent_at IS NULL`.
Without that guard on the enqueue side, a row that exhausted its retries kept
`sent_at` NULL for ever and went on absorbing every later message in the thread,
silencing that recipient's phone for it until the 14-day prune deleted the row.
Silently: the messages still arrived, the unread badge stayed right, the only
trace was a `last_error` nobody reads. The give-up stamp above now settles such a
row at the moment it dies, so the guard is belt-and-braces for rows that died
before it existed — but it stays, because agreeing with the drain
column-for-column costs nothing and remembering a rule costs somebody a bug.

One consequence worth knowing: while Expo is down, each message that would once
have coalesced onto a dead row now mints a fresh row of its own, so an outage
leaves behind roughly one dead row per burst per recipient instead of exactly
one. They are small, they hold the `last_error` that says what happened, and
`_prune` clears them on the ordinary retention clock. That is the deliberate
trade against the alternative, which was a thread that never buzzed again.

A recipient with **no** registered device is marked sent immediately without
calling Expo — otherwise a web-only user's rows would retry on every tick.
Delivered rows are kept ~14 days as a delivery log, then pruned.

`EXPO_ACCESS_TOKEN` is optional but wanted in production: with it set, Expo
*rejects* sends that don't carry it, which stops anyone who learns one of your
users' push tokens from pushing to them under your app's name.

Two settings, deliberately separate because they count different things:
`EXPO_PUSH_BATCH_SIZE` is **messages per HTTP request** (100, Expo's documented
maximum); `EXPO_PUSH_MAX_ROWS` is **outbox rows per run** (200). One
notification becomes several messages, so letting one bound the other would
make the drain's real workload hard to reason about.

The drain claims its rows with `select_for_update(skip_locked=True)`, so a
hand-run alongside the resident drain takes different rows rather than sending
the same push twice.

### How often it drains (#354)

`send_pushes --loop` is a **resident process**, run as the `pushes` service in
the compose stack. It starts Django once and sweeps the outbox every
`PUSH_DRAIN_INTERVAL_SECONDS` (2s), so our half of push latency is a couple of
seconds rather than the ~30s average a per-minute timer gave.

It replaced `deploy/send-pushes.{service,timer}`, which ran `docker compose exec
-T backend python manage.py send_pushes` once a minute. **The old cadence was a
cost problem, not a policy.** Every tick paid for a cold Django process; at 60s
that is 1,440 interpreter startups a day, almost all of them to find an empty
queue, and tightening it to seconds would have meant 43,000.

Starting Django once inverts that, and the inversion is big enough to have been
worth measuring rather than assuming. An idle sweep is **one indexed `SELECT`**
(three round-trips with its `BEGIN`/`COMMIT`), because `_drain` returns before any
of its per-batch lookups when nothing is queued. Timed on a dev machine:

| | per pass | passes/day | work/day |
|---|---|---|---|
| old timer, cold oneshot | ~740 ms | 1,440 | ~18 min |
| resident loop, idle sweep | ~7 ms | 43,200 | ~5 min |

So the drain is roughly **three times cheaper at rest while running 30× as
often** — and the 740 ms understates the old side, which also paid for a `docker
compose exec` the loop doesn't. Re-measure on the box if this ever matters; the
shape of the answer, not the exact figures, is the point.

Four details that aren't obvious:

- **Two cadences in one loop.** `handle()` runs drain → receipts → prune
  together, which is fine once a minute. The loop splits them: only the drain
  runs at `PUSH_DRAIN_INTERVAL_SECONDS`, while receipts and pruning stay on
  `PUSH_MAINTENANCE_INTERVAL_SECONDS` (60s, the old timer's interval). Receipts
  aren't even *asked* for until they're 15 minutes old, so checking them every
  two seconds would be 43,000 pointless round-trips to Expo a day.
- **It has to be a compose service, not a systemd unit.** The old unit `exec`ed
  *into* the backend container. A resident process started that way is orphaned
  by the next autodeploy, which replaces that container. So `pushes` is a
  container compose owns — and it is listed in `deploy/autodeploy.sh`'s
  `SERVICES`, without which it would run last month's code for ever while every
  health signal read green (the #104 failure, in a service nobody watches).
- **SIGTERM is a request, not an abort.** It sets a flag — and *only* a flag; the
  current drain finishes and commits. Being killed partway through an Expo call
  would leave rows claimed with no record of whether they were sent. Nothing is
  printed from the handler itself: Python runs it on the main thread between
  bytecodes, so writing there can re-enter a `BufferedWriter` mid-write and
  raise into unrelated code. The container also runs with `init: true`, because
  a bare `python` as PID 1 has *no default action* for a signal it hasn't yet
  installed a handler for — a stop landing during Django's startup would be
  ignored outright and then wait out the full 600s grace.
- **A held row must not squat the selection window.** Held rows keep `sent_at IS
  NULL` and their original `created_at`, so they stay at the head of the
  `[:EXPO_PUSH_MAX_ROWS]` window — for a *minute*, under the cooldown. Once
  enough of them fill a window, every drain would re-select the same rows, send
  nothing, and starve what is queued behind them, including notification rows
  that are subject to no hold at all. So a drain that fills its window and still
  holds something back takes another look past the rows it held, up to
  `_MAX_DRAIN_PAGES` windows, and says so in the heartbeat when it runs out.

An exception in one pass is logged, the database connection dropped (so the next
pass reconnects rather than reusing a socket Postgres has closed), and the loop
carries on after a short backoff. A resident drain that died on a transient fault
would be worse than the timer, which at least got a fresh process next minute.
Two things follow from taking that promise seriously: **the recovery itself is
guarded** (writing to a log whose reader has gone away, or closing an already-dead
connection, both raise — and an exception there would kill the process while
handling the fault it was meant to survive), and **each maintenance step has its
own guard**, so a receipt check that keeps failing can't quietly stop the prune
from ever running and let the outbox grow without bound behind a green site.

**Our half is not the whole latency.** Expo → APNs/FCM → device adds 1–5s that we
don't control, so the honest target was "under ~5s", not "instant", and
tightening below a second or two buys nothing a human can perceive.

#### What the slow timer was doing by accident

Speeding the drain up is not a one-line change, because **a once-a-minute sweep
was quietly providing two behaviours nothing else was enforcing.** Both had to
be written down before it could be removed.

1. **Read-suppression had time to work.** `_should_drop` can only bin a push the
   recipient has *told* us they've read, and that takes a 4s client poll. At 60s
   the drain almost always lost that race in the reader's favour; at 2s it wins
   every time. That is `_should_defer`'s job now — see below.
2. **A thread buzzed at most once a minute.** `enqueue_message_pushes` coalesces
   onto an *unsent* row, so a burst buzzes once and lets the unread badge carry
   the count. But that only worked because rows *sat* unsent. Nothing in the
   enqueue changed here; the thing holding rows up was removed, and the same code
   would now permit thirty buzzes a minute. `_should_space_out` restates the
   guarantee explicitly, at the value the timer used to give it
   (`PUSH_MESSAGE_COOLDOWN_SECONDS`, 60s).

If either of these is ever retuned, retune it against the drain interval. The
tests for both pin values rather than signs for exactly that reason.

### Spacing out message pushes (#354)

`_should_space_out` holds a **message** push back if we sent that recipient one
about *that thread* within `PUSH_MESSAGE_COOLDOWN_SECONDS`. Three things about
it:

- **Held, not dropped.** The row goes out when the cooldown expires, matching
  what the old timer did with the row a coalesced burst left behind. A thread
  nobody reads should nudge again, not fall silent after one push.
- **"Last buzzed" means `delivered_tokens`, not `sent_at`.** The drain stamps
  `sent_at` on rows it settles *without* calling Expo — a recipient with no
  devices, a deleted message, a push dropped as already-read. Counting those as a
  buzz would silence the next message for a minute, and would do it most often to
  people in a live conversation, who are precisely who a fast drain is for. A
  `DeviceNotRegistered` reap is the same case and is deliberately **not** added
  to `delivered_tokens`: it rang nobody, and the moment it fires is a reinstall
  or a token rotation — exactly when the recipient has a working device again.
- **@mentions are exempt**, for the same reason they're exempt from mute: being
  named is how you get someone's attention, and a busy thread is both what puts
  you in cooldown and where a minute's silence is most obviously wrong.

  **The exemption has to look past the row's own message.** A queued row keeps
  pointing at the message it was created for while later ones coalesce onto it,
  so asking `is_mentioned(row.message, …)` answers about the *first* message of
  a burst — and a mention arriving mid-burst creates no row of its own. Since a
  busy thread is the only place a row is reliably already queued, that would
  have broken the exemption in precisely the case it exists for.
  `_mention_marks` asks whether the recipient has been named anywhere in the
  thread since the row's message instead, which is everything the row now stands
  for. Soft-deleted messages are excluded — a mention taken back shouldn't go on
  punching pushes through. The same question decides what the push then *says*;
  see "What a coalesced push says" below.

  **And only mentions the recipient could actually read count** (#366). The
  enqueue is careful that "a mention can't make a message readable that isn't":
  it carves mentions out of an audience already filtered by `ParticipantInterval`
  (see [messaging.md](messaging.md#history-is-interval-clipped)).
  `_readable_mentions` — the queryset `_mention_marks` starts from — asks that
  same question on the read side, so it applies the same interval test; otherwise
  being named during a stretch you had left the thread, or while you were still
  `pending` (with no interval to span it), would punch your next push through the
  cooldown on the strength of a message you will never see. The interval rule now
  lives in one place, `models.interval_spans`, precisely so the write side and
  the read side cannot drift on *that* again; **apply it in a single `filter()`
  call**, or Django joins the interval table twice and lets two *different*
  intervals satisfy the start and end halves, which is exactly the gap it exists
  to exclude.

  **The interval test and nothing else**, and that asymmetry is deliberate. The
  enqueue's other clauses — `status`, `left_at`, `user__is_active` — are read at
  the moment the message is created, so over there they describe that moment; on
  the read side they would describe whenever the drain happened to run. Someone
  who drops to `pending` *after* being mentioned keeps their pre-gap history
  (`visible_messages_for` still returns that message), so the mention is still
  readable and the exemption still stands. Membership *now* is a different
  question from readability *then*.

  **`_later_messages` is the acknowledged exception**, not a second oversight: it
  answers the unmuted half of `_should_drop`'s question and skips the interval
  check on purpose, because it can only ever *rescue* a push — phrased from a
  message the recipient can see — while the reverse failure is silent loss of
  real messages. Its docstring carries the argument. So `_should_drop` does hold
  two answers to "can they see this?", and the difference is the direction each
  one can fail in.

### Dropping a message push, and what "read" has to mean

`_should_drop` bins a message push the recipient has already read, and its whole
appeal is that it needs no presence system: the app moves `ConversationRead` for
its own reasons and the drain just reads it.

**Read *what*, though.** A queued row keeps pointing at the message it was
created for while every later message in the thread coalesces onto it, so
comparing the marker against `row.message.created_at` answers a question about
the *first* message of a burst. Answering "yes, read" there settles the row —
and the nine messages behind it are never announced at all, with nothing
anywhere recording that they were dropped. The cooldown made that the normal
case rather than a race: it holds the row for a minute, which is a minute in
which a glance at the thread on a laptop can silence the phone for everything
that arrives next.

So the marker is compared against **the newest message the row now stands for**
(`_later_messages`), and only a recipient who is genuinely caught up is dropped.
Three carve-outs in that lookup:

- **Their own messages don't count.** Sending stamps the read marker, but the
  marker and the message are two writes rather than one instant, so counting
  your own reply as unread mail would buzz you about something you just typed.
- **A muted thread counts only mentions.** A mention is the only kind of message
  `enqueue_message_pushes` would have queued or coalesced for someone who muted
  the thread, so ordinary chatter afterwards must not revive a push they have
  already read — that would buzz them through a quiet they asked for.
- **Visibility is *not* re-checked.** A message in an interval gap the recipient
  can't read still counts as "the thread has moved on", so it can rescue a row.
  The cost is one push about a thread they are in, phrased from a message they
  can see; the cost of the reverse — re-deriving the enqueue's audience on the
  read side — is a second copy of the visibility rules, which is a worse thing
  to get wrong. See [connections.md](connections.md) for where visibility lives.

What a rescued row *says* is phrased from its first message, except where a
mid-burst @mention overrides it — see "What a coalesced push says" below. A push
naming the wrong sender of a real unread message is a smaller wrong than no push
at all. The deleted-message branch is deliberately left as "drop, full stop" — it
has the same shape of hole, but "a push for deleted content cannot fire" is the
stronger promise and the one this doc makes above.

### What a coalesced push says (#346)

Two rules were still reading the row's own message when the row stood for a whole
burst. This is the one that was fixed; the other is the grace, left alone with
its reasons under "Holding a message push back" below.

`_payload` takes the sender, the photo and — the one that costs something real —
`is_mentioned` off `row.message`. So Ada saying "chatter" and Cara then saying "@Bea can you make
it" inside one drain window got Bea a push phrased **"New message from Ada"** on
the **`messages`** channel. That defeats the entire reason the mentions channel
exists: turn Messages down to quieten a busy group chat and you have silenced
your @mentions with it. `Kind.MENTION` never creates a `Notification` row, so a
mention always rides the message path — there was no other route that could have
caught it.

`_mention_messages` supplies the mention itself for exactly the pairs where the
newest readable mention is **strictly newer** than the message the row points at,
and `_payload` phrases and channels from that instead. Four things follow from
how narrow that is:

- **Nothing is written.** `row.message_id` never moves. Re-pointing the row is
  the obvious fix and is a trap: it can violate
  `unique_message_push_per_recipient` when two concurrent sends have each queued
  a row — and the enqueue runs inside the message-create transaction, so that is
  a **500 for the sender**; it strands `delivered_tokens`, `attempts` and
  `last_error` describing a different message; it lets a later soft-delete bin a
  push that covered earlier undeleted messages; and the UPDATE takes row locks
  `send_pushes` holds across its Expo HTTP calls, so a slow Expo would start
  blocking message *sends* — breaking the one promise the call site makes.
- **Strictly newer, so it stays symmetric.** The reverse case — a mention
  *followed* by chatter — has the mention as the row's own message, and
  re-pointing at the newest message would take the mentions channel *away* from a
  push that correctly had it.
- **Mentions only.** A burst of ordinary chatter still speaks for its first
  message, which is the trade-off `_should_drop` documents above. The preview
  endpoint replaces the body device-side anyway, and it asks the *conversation*
  rather than any message for exactly this reason.
- **Not one they have already read.** The re-point is also gated on the read
  marker. `_should_drop` guarantees only that *something* the row stands for is
  unread, not that the mention is — so without it, someone who read as far as
  being named and then had more chatter arrive would be buzzed on the mentions
  channel for a mention they dealt with a minute ago. That channel is the one
  nobody can turn down without losing real mentions, which is the whole property
  being protected here.
- **The same mentions the cooldown counts.** `_readable_mentions` is the one
  queryset both lookups start from — soft-deleted messages out, and the
  `interval_spans` test applied — because a mention one of them counted and the
  other didn't would mean a push channelled as a mention and phrased as chatter,
  or the reverse.

It costs one extra query, and only on a drain that actually saw a mid-burst
mention: no wanted pairs, no lookup. At a two-second cadence that distinction is
the difference between a rare query and 30 pointless round trips a minute.

### Holding a message push back (#355)

**But the marker can only ever be as current as the client's last poll.** A
client learns a message exists on its own `MESSAGE_POLL_MS` tick — four seconds —
and only then posts the marker. So for the first few seconds of a message's life,
"have they read it?" answers *no* even for someone looking straight at the
thread, and a drain landing in that window buzzes a phone for a message already
on its screen.

Nothing prevented that except the drain being slow. A once-a-minute timer,
randomly phased against a message, landed inside a four-second window about **one
message in fifteen** — rare enough to look like a fluke. That was a coincidence,
not a design, and #354 has since removed it: **at 2s the drain beats the poll
every time, so `_should_defer` is now the only thing between a reader and a
pointless buzz.** It was written in anticipation of that and is now load-bearing.

So `_should_defer` holds a **message** push back when both are true:

- the message is younger than `PUSH_MESSAGE_GRACE_SECONDS` (6s — it has to clear
  the client's 4s poll plus a round trip), **and**
- the recipient's read marker for *that thread* moved within
  `PUSH_ACTIVE_THREAD_SECONDS` (120s), which is as close to "they are in this
  conversation right now" as the server gets without a presence system.

Both conditions matter. Waiting unconditionally would put a floor under every
push including the case push exists for — a phone in a pocket, where nobody is
going to mark anything read and the grace is pure delay. And a *missing* marker
means they have never opened the thread, which is the opposite of active: it
sends at once.

A held row is left **completely untouched** — no `sent_at`, no `attempts`. It is
"ask again shortly", not a failure; spending an attempt would let a busy thread
exhaust `MAX_ATTEMPTS` without Expo ever having been called. The check also sits
*below* the device lookup, so a recipient with no registered device — a web-only
user — is settled immediately rather than held for a drain that could never have
buzzed them anyway.

**"Active" is broader than "reading", and that is the mechanism's weak point.**
`last_read_at` is stamped by three things, only one of which is reading it:
opening the thread, **sending** in it (`MessageCreateView`: "sending implies
you've read everything up to now"), and swiping **Mark read** on the list. So
someone who fires off a reply and pockets the phone looks active for the next
`PUSH_ACTIVE_THREAD_SECONDS`, and a reply landing in that window is held.
Distinguishing the three would need a presence signal, which is exactly what
leaning on `ConversationRead` avoids.

**Known limitation: it asks the row's own message** (#346), which for a coalesced
row is the *oldest* thing the push announces rather than the newest. A row held
the full cooldown is a minute old at release, so the age test reads "far too old
to defer" even when the message it is about to announce landed half a second ago
and hasn't reached the recipient's client yet — the #355 buzz this rule exists to
prevent, on the busy thread where someone is most likely to be reading.

It is knowingly left alone, because the obvious fix removes the cap below.
Comparing against the newest message means a hold ends only when the *thread*
goes quiet, so a busy thread holds a row drain after drain — and since
`_should_defer` is evaluated before `_should_space_out`, it would hold back
exactly the mid-burst @mention the cooldown's exemption exists to let through.
Fixing it properly needs a bound on the hold that the grace does not have, which
is a change to a tuned promise rather than a bug fix.

**The cost, and why the window grew from 15s to 120s.** A held row waits for the
next drain — which used to be up to a minute away and is now two seconds. Since
the age test caps the hold at the grace itself, **the most a defer can now cost
anyone is six seconds**, however wide the active window is.

That inverts the original trade. 15s was chosen because a wide window meant
minute-long holds for the send-and-pocket case above; with holding this cheap,
the expensive mistake is the other one — the **silent reader**. Someone staring
at a quiet thread writes no read marker, because nothing has arrived to move it,
so at 15s their marker looks stale and the 2s drain buzzes them for a message on
the screen in front of them. That is the exact #355 symptom, reintroduced by
making delivery faster. 120s covers "plausibly still in this thread" and costs at
most six seconds to anyone it catches wrongly.

### Replying from the notification (Phase 9b M8)

A **message** push carries `categoryId: "message"` — an iOS notification
category, which is what puts a text field under the push when it's pulled down.
The app registers that category with a single `reply` action at launch (see
`mobile/src/push.ts`), and `opensAppToForeground: false` is the point of it: the
reply is sent without the app taking over the screen someone was on.

Only message pushes carry it. Replying to *"Ada replied to your post"* would mean
posting a comment from the lock screen — a different feature against a different
endpoint. A kind that grows an action later opts in by adding a category to its
payload rather than by changing the sender.

Two things about this are easy to get wrong:

- **The category name must match on both sides.** iOS silently ignores one it
  doesn't know, which looks precisely like the feature not existing — so the
  string is pinned by a test in the backend suite *and* in the app's.
- **The reply comes back through the ordinary send endpoint**, from the app.
  Nothing in the push path receives anything; Expo is a one-way street. What the
  app does when that send fails is described in
  [messaging.md](messaging.md#replying-from-the-notification-phase-9b-m8) — it
  keeps the words rather than dropping them.

### Android notification channels (Phase 10)

Android 8+ files every notification into a **channel**, and the channel — not
the app — owns whether it makes a sound, shows a heads-up banner, or stays
silent. The user tunes each one in system settings, which is the point: *"let
messages interrupt me but keep reactions quiet"* becomes something they decide
without us building a screen for it.

Every push therefore carries a **`channelId`** (`_message` in `send_pushes`),
derived from its `kind` by `notifications.channel_for_kind`. iOS ignores the
field.

Seven channels, mirroring the **per-type preference groups** so the OS control
and the in-app one tell the same story:

| Channel | Kinds | Importance |
|---|---|---|
| `messages` | the message push (no `Notification` row) | high |
| `mentions` | `mention` | high |
| `replies` | `post_reply`, `comment_reply`, `event_comment` | default |
| `reactions` | `reaction` | **low** — nice to know, never urgent, and a popular post shouldn't buzz a pocket twenty times |
| `events` | the organiser's five broadcast kinds **+ `event_photos`, `event_co_organiser`, `event_handover`, `event_reminder`** | default |
| `social` | `connection_request`, `connection_accepted`, `group_invite` | default |
| `posts` | `new_post` | default |

`posts` is its own channel rather than riding `social` (issue #382) because the
app labels `social` **"Requests and invites"** in Android's own settings screen
— so turning post pushes down there would have silenced connection requests too,
having told the user that was what the switch did. Default rather than low, the
call `reactions` went the other way on: this is something the recipient asked
for in advance, per person, by name, and anyone who wants it quieter now has a
switch to do it with.

Deliberately **not one channel per kind**: six separate event channels would be
a wall of switches nobody reads. The two kinds whose actor *isn't* the organiser
land on opposite sides of that grouping — `event_comment` in `replies`,
`event_photos` in `events` — because the channel asks what the notification *is*
to the person receiving it, not who generated it (see above).

Three properties that make this fussier than it looks:

- **A push naming a channel the device doesn't have is dropped silently.** It
  does *not* fall back to a default, and nothing appears in any log — so a
  mismatch between the two lists looks exactly like push being broken. The ids
  are therefore hard-coded on **both** sides (`ANDROID_CHANNELS` here,
  `CHANNELS` in `mobile/src/push.ts`) with a test on each pinning the set. A
  test that derived them from the code it checks would agree with itself while
  the two processes drifted apart. Same belt-and-braces as `MESSAGE_CATEGORY`.
- **A channel is immutable once created on a device.** Changing an importance in
  code does nothing for anyone who already has the app — only a new channel id
  takes effect, and that loses whatever the user had tuned. So the importances
  above are chosen to be lived with.
- **The channels are created at launch, not at login** (`_layout.tsx`), for the
  same reason as the iOS categories: a push can arrive before anyone signs in,
  and the channel must exist before the notification does.

A kind with no mapping falls back to `social` rather than being dropped — but a
test enumerates `Notification.Kind`, so adding a kind without a channel fails the
suite rather than quietly half-working.

### Delivery priority — a different thing from importance (issue #363)

Easy to conflate with the table above, and expensive to conflate, so it is worth
being blunt about the two layers:

- **Importance** (the channel, set by the app) governs **how a notification is
  displayed once it has already arrived** — heads-up banner, sound, silent tray
  entry. It is applied by the device, after FCM has handed the message over.
- **Priority** (Expo's `priority` field, set by the server in `_message`) governs
  **whether FCM delivers it promptly at all.** FCM holds normal-priority
  messages while a device is in **Doze**, batching them until it next wakes; high
  priority is what may wake a sleeping device to open a network connection.

A HIGH-importance channel does not rescue a normal-priority message that FCM is
still holding. Until #363 the field was **not set at all**, so the one thing
deciding whether a phone in a pocket buzzes now or in ten minutes was left to
each platform's own default.

**What the two values actually put on the wire.** This is the part that decides
everything below, and it is asymmetric:

| Value | Android (FCM) | iOS (APNs) |
|---|---|---|
| `high` | high priority — may wake a sleeping device | priority 10 |
| `default` | **normal** | **high** (priority 10) |
| *(omitted)* | identical to `default` | identical to `default` |

| Push | `priority` | Why |
|---|---|---|
| message (and mention — it rides the message branch) | `high` | The one push kind whose entire value is that it arrives *now*. A phone in a pocket is exactly what push is for and exactly what Doze batches. **This is the only branch whose delivery actually changes**, and only on Android: iOS was already sending these at priority 10 under the old omitted field. |
| every `Notification` kind (replies, reactions, events, social) | `default` | Not worth waking a dozing Android radio for. FCM asks that high priority be kept for messages needing immediate attention and **throttles apps that overuse it** — which would cost us the delivery of the pushes that *are* urgent. |

That split is the same one the channel importances already make (`messages` and
`mentions` are the two HIGH channels), so the two layers agree rather than
pulling against each other.

**Why `default` and not `normal` for notification kinds.** `normal` is the value
that would genuinely pin the wire behaviour, and it was rejected on purpose. On
Android the two are the same thing. On **iOS** they are not: `default` is APNs
priority 10, `normal` is priority 5, and priority 5 asks APNs to deliver at a
time that conserves power. Choosing `normal` would therefore demote every
activity-centre push on the platform the app actually ships to today — a
user-visible change nobody asked for and nobody has measured — in exchange for
pinning a value that on Android is already what we want.

So be clear about what writing `default` down buys, because it is not a wire
change: **on the wire, `default` is omission.** It is written for the reader, so
that *"we deliberately did not ask for high here"* and *"nobody thought about
this field"* stop looking identical in the code. The wire fix is the message
branch; the rest is the decision being recorded where the next person will find
it. Both literals are pinned by a test asserting `_payload`'s own return value,
not just the bytes — a wire assertion cannot tell the recorded decision from the
fallback covering for its absence.

`_message` sets the field unconditionally — like `badge`, unlike
`categoryId`/`channelId`, which a kind opts into — and **derives it from the
kind** via `notifications.priority_for_kind`, deliberately shaped like
`channel_for_kind` beside it. Both answer "what goes on the wire for this kind",
so both live in that module, for the reason its docstring gives: every rule about
what may reach someone's phone should be readable in one file.

Deriving it rather than having each `_payload` branch set a key is what makes the
guarantee total. There is no key a branch can forget, no fallback to get wrong,
and — since `priority_for_kind` is closed over `PUSH_PRIORITIES` — no way to put
a value on the wire that Expo would reject. That last part matters more than it
looks: an invalid `priority` is **not** like an unknown `channelId`, which is
dropped silently for the one push. Expo **400s the request**, `_post` raises on
the reply, and every row in that batch is failed and requeued — so one bad value
blocks unrelated pushes, and the next tick rebuilds the same poisoned batch.

A kind added later gets `default`, the same conservative way an unmapped kind
gets `DEFAULT_CHANNEL` — and a test enumerating `Notification.Kind` makes that a
decision someone took rather than one nobody noticed.

**Not yet observed on a real Android handset.** Everything above is reasoned from
Expo's and FCM's documented behaviour; what an idle Android phone does with our
payload shape is a device observation, and it is carried in Phase 10's definition
of done rather than assumed here.

No push moves to a *lower* priority on either platform, so nothing is directly
slowed. The one way this could cost latency is second-order and worth stating
rather than glossing: FCM throttles senders that overuse high priority, and the
message branch is not rate-limited in a way that bounds it — `_should_space_out`
applies a 60s per-thread cooldown but **exempts @mentions by design**, so a busy
group chat that mentions someone repeatedly is the case with no ceiling. That is
the trade the message/notification split exists to keep small (a reaction storm,
the high-volume case, stays at `default`), but "cannot make anything later" would
be too strong a claim. If throttling is ever suspected, the mention exemption is
the first thing to look at.

### What leaves the box, and who sees it

Worth being explicit, since privacy-first is a project non-negotiable and push
is the first feature that hands user data to a third party.

A push carries: the Expo push token, the title `TimeLine`, the server-phrased
line (*"Ada replied to your post"*), and the deep-link route. It travels to
**Expo's push service**, then to **Apple's APNs** or **Google's FCM**, before
reaching the phone. So both see a recipient's device token and the **display
name of the person who acted**.

**The deep-link route is metadata, and it is not nothing.** A message push
carries `"url": "/messages/<conversation id>"`, so the services in the path see
a stable identifier for *which* thread buzzed, and can count how often it does.
That's defensible — it's the price of a push that opens the right screen, it
names no participant and quotes no text — but it means the honest claim is "no
content", **not "no conversation"**. An earlier version of this section claimed
the latter, and it was never true.

A mention says *"Ada mentioned you"* (Phase 9b M8) — which is the same rule, and
earns its place because a chat you silenced suddenly buzzing owes you an
explanation.

**So is the Android notification channel.** Every push carries a `channelId`
(see "Android notification channels" above), so Expo and Google can see which
*category* a push belongs to — `messages`, `mentions`, `reactions`, `social`,
`events` — without reading any of it. It is the most revealing of the metadata
fields on this list, and it earns its place the same way the deep-link route
does: an Android push naming no channel is dropped silently rather than
delivered, so there is no version of this feature without it.

**The icon badge is metadata too** (#179). Every push carries a `badge` — the
recipient's total unread count — so the services in the path also see *how much*
is waiting for a device, and can watch that number rise and fall. Same category
as the deep-link route above: a count, naming nobody and quoting nothing, and
the only way to put a number on the icon of a phone that isn't running the app.

**And the delivery priority** (#363), the weakest of the set but on an
exhaustive list all the same. `high` on a message push and `default` on
everything else lets the services in the path tell a private message from an
activity-centre notification without reading either — which the `channelId`
above and the `/messages/<id>` route already gave them, so it adds nothing new.
It is listed because this section exists to be complete rather than to be
reassuring, and it has been wrong once before by leaving something implied.

Deliberately **not** included: any post, comment **or message** text, any photo,
any email address. A push names people but never quotes them — so a lock screen
in a café leaks no content. That rule is what makes pushing private messages
acceptable: a new message says *"New message from Ada"* and nothing more.

**The known cost of that rule** (2026-07-30). It collides with the **Reply**
action a message push carries (Phase 9b M8): you get a text field for a message
you cannot read. The fix is *not* to start putting message text in the body —
that would hand every private message's plaintext to Expo, Apple and Google, and
under E2E the server won't be able to compose one anyway. It's to fill the body
in **on the device, after the push arrives and before it is shown**, in an iOS
**Notification Service Extension** and its Android equivalent — so the
notification gains content without the content ever entering the push path.
That's [Phase 10b](../phases/phase-10b-notification-content.md), which has the
extension **fetch** the body over TLS from our own server;
[Phase 9c](../phases/phase-9c-e2e-encryption.md) later swaps that fetch for a
local **decrypt**, once there's a ciphertext to decrypt.

### Lock-screen previews (Phase 10b, iOS built)

**The rule above is unchanged and stays unchanged: no push carries message
content.** A test asserts that against the exact bytes sent to Expo. What 10b
adds is a second, private channel for the words — straight from us to the
device over TLS, on the one leg of the journey with no third party on it.

**The iOS path is built end to end, switch included.** *Settings → Message
previews* turns it on for the phone you are holding; it is **off until someone
turns it on**, and set per device, because what it exposes is a lock screen and
a lock screen belongs to a phone rather than to an account. The switch is
absent on Android, deliberately: `mutable-content` is an APNs field with no FCM
equivalent, so there it would set a flag nothing acts on. Android is M4 and may
not land; see *The extension*, below.

The app learns where its own switch stands from the **registration response**
(`POST /push-tokens/` answers `show_previews` alongside the credential) and
mirrors it locally, so Settings can draw the switch without a round trip. Only
two things change the setting — that upsert, which resets it when the phone
changes hands, and the PATCH the switch sends — and both write the mirror, so
there is no third source to reconcile against.

It can still go **stale**, and that is accepted rather than solved: a launch
whose registration POST never lands leaves the previous value in place for the
session, since the failure is swallowed on purpose (push must not break a
launch). The next successful registration corrects it. The mirror's *presence*,
not the Expo token's, is also what tells Settings a server row exists — the
token is written before the POST and can name a row that was never created.

#### The extension

An iOS **notification service extension** — a second process iOS wakes for any
push carrying `mutable-content`, given a few seconds to rewrite the notification
before it is shown. It reads the preview credential from the shared keychain,
parses the conversation id out of the same `/messages/<id>` the deep link uses,
GETs the endpoint below, and sets the body from what comes back.

Three things about it are worth knowing before touching it:

- **It is generated, not committed.** `mobile/ios` is gitignored, so the target
  is created on every prebuild by `mobile/plugins/withNotificationService.ts`,
  from the Swift in `mobile/plugins/notification-service/`. A target added by
  hand in Xcode survives until the next build and no longer. The plugin also
  writes the `keychain-access-groups` entitlement without which
  `SecItemCopyMatching` returns `errSecMissingEntitlement` forever, and inlines
  `EXPO_PUBLIC_API_URL` into the extension's Info.plist — a native target can
  read neither `process.env` nor `Constants`, so without that a dev build's
  extension would ask production.
- **EAS is told separately.** `extra.eas.build.experimental.ios.appExtensions`
  in `app.json` is how EAS learns the target exists at all; it provisions from
  that, not from the Xcode project. The two must agree, and
  `src/__tests__/notificationService.test.ts` is what checks they do.
- **Every failure delivers the original notification**, which is the contentless
  body the server already composed. That is also what makes it hard to test:
  a broken extension is indistinguishable from a working one that fell back. The
  suite above pins the string-equality contracts between the Swift, the
  TypeScript and `app.json`; whether it *runs* is the device matrix in the phase
  doc, and there is no substitute for that.

Two things did change about what leaves the box, and they are small but real:

- **`mutableContent` on the wire.** A message push to an **opted-in iOS device**
  carries it — that flag is what wakes the extension. Its presence is therefore
  a readout of one privacy setting, disclosed to Expo and Apple: not content,
  but the *value* of a preference. It is set only on message pushes (a reaction
  has no preview to fetch) and only on iOS (`mutable-content` is an APNs field;
  FCM has no equivalent, so setting it on Android would be that disclosure for
  no benefit whatever — Android's rewrite path is M4 and may not land).
- **The device learns more, from us.** That is the whole design, not a
  side effect.

**`GET /conversations/<id>/push-preview/`** is what the extension asks. It
returns a **finished** `{body, unread_count}` — the same four-branch wording
`send_pushes` composes (`notifications.message_push_body`), with the message
text appended and truncated to 120 characters, whitespace collapsed so the body
stays one line. Composition is server-side deliberately: an extension
assembling fields would render a blank line under the title for an uncaptioned
photo, and "Ada in " for every 1:1.

- **Conversation-scoped, not message-scoped**, because coalescing means the
  queued row names the *first* message of a burst — a message-scoped question
  would answer with the oldest unread message forever.
- **Visibility comes from `_thread_for_viewer`**, the gate every other
  per-thread route starts from, so it cannot drift from the thread endpoint.
  **404** where the thread is unreachable (not a member, left, blocked) —
  never 403, because ids are sequential and a 403 would let a credential-holder
  walk them and count the install's private threads. **204** where the thread is
  reachable but holds nothing showable: previews off, nothing visible, or every
  visible message being the caller's own (you can reply from the web between a
  push being queued and delivered, and a lock screen headed "New message from
  Ada" whose body is your own words is worse than no preview). Throttled, since
  DRF throttling is opt-in per view and that walk is what it is for.
- **Mute is not consulted.** It is a *delivery* policy, decided upstream at
  enqueue — including the @mention carve-out that beats it. By the time this is
  called a push has already been delivered, so re-deciding it here would blank
  the previews for exactly the mentions that were let through to be read.
- **Every failure falls back** to the contentless body already sitting in the
  payload. No push is ever silent because an extension had a bad day.

**Previews are per device and on by default** (`DevicePushToken.show_previews`),
per device because what it exposes is a lock screen and a lock screen belongs to
a phone rather than to an account. The flag resets to that default when the
device row changes owner — the next owner starts where a fresh install starts.

**Turning them off governs both halves and reaches the wire.** The body becomes
`New message`, naming nobody, and the **Reply** action is withheld. That is a
deliberate reversal of the phase's original "off gets exactly today's behaviour"
rule, which held only while off still named the sender: once it doesn't, a reply
field answers an unknown message from an unknown person. It also means an
anonymous body is what Expo and Apple/Google see — the one privacy gain here
that isn't about a lock screen at all. It applies to **message** pushes only;
"Ada reacted to your post" is not a message preview, and anonymising the
activity centre is a different setting nobody has asked for. See
[accounts.md](accounts.md#push-device-registration) for the endpoint and for the
**preview credential** the extension authenticates with — including an honest
account of what a leaked one can reach, which is more than a single
notification's preview and less than the account.

**Why Expo rather than talking to APNs directly.** Direct APNs would keep
Apple in the path but remove Expo from it, at the cost of holding and rotating
an APNs key on the box, implementing JWT-signed APNs auth, and writing the
whole thing again for FCM in Phase 10. Expo was chosen as the well-trodden
option; the data it sees is one name per notification, and no content. If that
trade ever stops looking right, the swap is confined to `send_pushes` — nothing
else knows how a push is delivered.

### App side (`mobile/src/push.ts`)

**Where registration is possible** is not simply "a real device". `registerForPush`
asks `canRegisterForPush()`, which is `Device.isDevice || Platform.OS === 'android'`.
The `isDevice` check is really asking *"is this the iOS Simulator"*, where
`getExpoPushTokenAsync` throws; an **Android emulator on a Google Play system
image** has genuine Play Services and registers a genuine FCM token. Excluding it
bought nothing and cost the only way to test Android push without owning a phone
— and the failure was silent, indistinguishable from push being broken.

**Registration** runs on sign-in *and* on every launch that restores a session —
Expo can rotate a device's token, and the backend upserts, so re-registering is
cheap and keeps `last_seen` honest. A user permanently logged in would otherwise
register exactly once, ever. It is fire-and-forget on the login path and
**never throws**: no push failure may stop someone signing in. It no-ops on a
simulator (`Device.isDevice`), where `getExpoPushTokenAsync` throws.

**Unregistration runs *before* `api.logout()`**, not after — the endpoint is
authenticated, so once logout has cleared the tokens the DELETE would 401 and
the row would survive, leaving the phone buzzing with the previous user's
notifications. The Expo token is kept in SecureStore precisely so logout can
name *this* device without re-deriving it, which would fail exactly when the
network is flaky. This is the other half of the upsert-on-token rule above.

**Registering and unregistering are sequenced against each other (#219).**
Fire-and-forget registration plus an awaited unregister is a race: sign in and
immediately sign out, and unregister finds no stored token yet, no-ops, and the
registration lands *after* the session ended — recreating the server row and
rewriting the local token, so the phone keeps delivering the previous user's
notifications, message content included. `push.ts` holds the in-flight
registration in a module-level record alongside a **session epoch** that every
teardown bumps. A registration checks the epoch immediately before its first
write and abandons itself if it has moved; the flag saying it got past that
check is set in the *same synchronous step*, so a teardown can tell with
certainty whether it must wait. It waits only for a registration already past
that point — never for the permission prompt, which the user can leave on screen
indefinitely and which nothing could cancel anyway. Two supporting rules make
that enough: only one registration runs at a time (a second joins the first,
since only the newest could be tracked in a single slot), and **the local token
is stored before the POST, not after** — a POST that creates the row and then
loses its response would otherwise leave no token for `unregisterPush` to name
the row with, which is the same leak by way of a network blip.

The **expiry** path closes the same door but deliberately doesn't wait, because
it lands on the login screen: a registration stuck on a slow POST could still be
running when the next person signs in, and the delete would then take out
*their* token, leaving a server row nothing local can unregister. Not waiting is
free there — the row surviving an expiry is the documented behaviour below, so a
committed registration writing its token back leaves the two agreeing rather
than stale.

**A session that *expires* can't unregister at all**, and doesn't try: the
endpoint needs auth, and an expired session is precisely the absence of it —
calling it would 401, trigger a refresh, fail, and re-enter the session-expired
handler that made the call. So that path drops only the local token
(`forgetLocalPushToken`). The server row survives, which is safe: an expiry
doesn't change whose phone it is, the notifications still belong to the person
holding it, and the handed-on-phone case is covered from the other end by
upsert-on-token when the next person logs in.

**Taps** are handled with `useLastNotificationResponse`, which covers a
cold-start launch *and* a tap while running in one API. The listener-only
approach (`addNotificationResponseReceivedListener`) misses the cold start —
the response fires before any listener mounts — which is the classic way this
ships broken. Three guards: dedupe by notification identifier (the hook keeps
returning the same response on re-renders); wait for `signedIn` so a cold-start
tap doesn't race the auth gate's redirect to `/login`; and wait for the login
screen itself to go away. Tapping marks the notification **addressed**, matching
the web dropdown's click-through.

**That third guard is the warm half of the second, and `signedIn` cannot see it**
(#220 §1). Tap a push while signed out and you land on `/login` with the response
held. Sign in, and the status flips while `/login` is *still the top screen* — so
in one render flush `usePushTaps` navigates to the target and then AuthGate's own
effect (`useAuthRedirect`), seeing `signedIn && onLoginScreen`, clears the stack
and goes to `/` over the top of it. The dedupe ref is set by then, so the deep link is gone for good: you
asked for Ada's thread and arrived at the feed with nothing saying why. Holding
until the login screen has gone means the tap is acted on *after* that redirect
instead of racing it.

**The two guards are a pair, not alternatives.** A cold start with no stored
token *does* reach `['login']` — `loading` (Stack unmounted, no segments) →
`signedOut` → the Stack mounts → AuthGate redirects to `/login` — at which point
it simply *is* the warm case. What makes the cold start safe is that the sign-in
guard holds throughout the stretch where segments are still empty, and the
login-screen guard takes over from there; neither covers the sequence alone, and
the mobile tests pin both by deleting each in turn.

"On the login screen" is **one** predicate, `useOnLoginScreen` in `auth.tsx`,
shared by AuthGate and `usePushTaps`. Deliberately not a copy each: move login
into a route group and whoever moved it fixes AuthGate, because AuthGate visibly
breaks — while a second copy in the push guard would silently evaluate false
forever and lose the deep link again, which is the bug it was added to fix.

The same guard covers a **Reply**, which navigates nowhere, for the same reason
the router-readiness guard does: one definition of "ready to act on this" rather
than two that can disagree about a half-started app. Nothing is dropped by
waiting — `useLastNotificationResponse` still returns the response on the next
render, so the reply goes out a render later.

A tap navigates with **`router.navigate`, never `router.push`** (#177). `push`
appends a screen unconditionally, so a push for the thread you were already
reading stacked a second copy of it and Back walked through the duplicates one
at a time instead of returning to the list — one extra copy per push opened.
`navigate` replaces the top screen in place when the route name *and* its path
params match (expo-router's `getSingularId`), reusing the existing screen's key
so nothing remounts, and pushes normally for a genuinely different target. The
activity centre's rows go through the same verb, so in-app and push
click-through still agree.

**A message push is the exception: it opens the thread over the Messages
list** (#398, `openConversationOverList` in `usePushTaps.ts`). Back in a thread
pops the stack, so it lands on whatever the thread was opened over — and a push
is tapped from anywhere, which left Back (and iOS's swipe-back, the same pop)
dropping you on the feed or a post with nothing to do with messaging. So unless
that thread is already on top, the root stack is popped to the tabs, the
Messages tab selected, and the thread opened over it — three router calls,
which expo-router runs in order against the state each leaves. The thread
already on top is still left alone (`navigate` collapses onto it, as above), so
#177 holds. Two things that are easy to get wrong:

- **"What's on top" is read from the container at tap time, one level down.**
  expo-router wraps the app in a navigator of its own whose single route is
  `__root`; the app's stack is that route's nested state. Both
  `useRootNavigationState` and the container's top level are the wrapper, and
  reading either as the stack sees one route forever: never a thread on top,
  never anything to pop.
- **A screen holding a write open is never popped** (#256/#257/#259). Popping
  would unmount the only thing that can show a refusal. While any screen holds
  (`isAnyScreenHeld` in `writeHold.tsx`, counted by `useHoldSwipeBack`), the
  thread is stacked on top as before, and Back lands on the held screen. Every other way into a thread already opens it over the list,
except a profile's Message button, where Back returning to that profile is the
point.

Deliberately **not `dismissTo`**, which would pop back to a match anywhere in the
stack rather than only the top. No screen sets `dangerouslySingular`, so its
router matches by route *name* alone — a push for conversation 5 tapped while
reading conversation 9 would pop 9 off and reuse its screen. Matching on the
params is the point.

**What `navigate` does not cover**, all of it a consequence of it comparing only
the top of the stack:

- A push tapped while a child of its target is on top still stacks the target
  above the child. Message pushes, where this was first seen (a push for
  `/messages/5` tapped on `/messages/5/info`), no longer have the gap: they
  rebuild the stack (above).
- A push whose target is a **tab** (`/`, `/people`, `/groups`), tapped from a
  stack screen like a thread, appends a second `(tabs)` route rather than
  reusing the one underneath. Not the `PUSH`-vs-`NAVIGATE` distinction: expo
  -router downgrades `PUSH` outside a stack, but that test is on the navigator
  where the action and the current state *diverge* (`findDivergentState`), and
  from a thread that navigator is the root **stack**. It doesn't accumulate —
  the second tap diverges inside the tab navigator and jumps — and Back returns
  where you were, so it's left alone.
- Tapping a message push for the thread already on screen is visibly nothing:
  the screen doesn't remount, and its open-at-the-unread-divider jump is
  deliberately once-per-mount so a poll can't yank a reader back
  (`[conversationId].tsx`). The message still arrives on the four-second poll,
  with jump-to-latest one tap away. Making a tap mean "take me to the newest"
  needs a re-open signal into the screen, which is its own change.

  **That "nothing" used to include not marking the thread read** (#355), which
  was the invisible half and much worse than the missing jump. The tap writes
  nothing server-side for a message push — the `markNotificationAddressed` call
  beside it is guarded on `data.notificationId`, and message pushes carry none —
  so with no remount and no focus change, the only thing that could still move
  the marker was the next count change, behind a single un-retried POST. Reading
  a message could leave the server believing it unread until the app was
  force-quit. `useMarkThreadRead` now fires on foreground as well as focus and
  count, which covers the tap-from-background case that produced the report; a
  tap while *already* foregrounded on that same thread still rests on the poll's
  count change, now with retries behind it.

A second deep link **is** honoured within a screen that stays mounted, which
took two fixes once the remount went away: `[postId].tsx` re-arms its
scrolled-once guard when the `comment` param changes, and `CommentThread`
reopens a branch that a *new* target sits in (keyed on the target, not on the
expand set, which is rebuilt on every poll and would otherwise spring open a
branch the reader had just collapsed).

**Route mapping** (`routeForNotification`) translates the server's one `url`
into a mobile route: `/p/42` → `/post/42` (`?comment=` preserved), `/u/3`
unchanged, `/requests` → `/people`, `/group-invites` → `/groups`,
`/g/<gid>/events/<eid>` → `/events/<eid>` (mobile keeps events flat), and
`/messages/<id>` → `/messages/[conversationId]`. Anything unrecognised falls back
to the feed, so a notification always opens the app rather than crashing it.

The message case is the odd one: it's the only push with no `Notification` behind
it, so it arrives with `kind: "message"` and `notificationId: null`. Nothing
downstream needs to care — the tap can't mark an activity-centre row addressed
because there isn't one, and the thread screen's mark-read-on-open is what clears
its badge instead.

A foreground `setNotificationHandler` shows banners while the app is open,
which iOS otherwise suppresses: there's no in-app activity centre on mobile
until Milestone E, so a suppressed notification would be lost, not merely
redundant. Its one exception is the on-screen thread — see below.

### Taking a notification back once it's been dealt with (#178)

Push used to be **write-only**: once delivered, a notification sat in the
phone's notification centre until it was tapped or swiped, however thoroughly
you had since read it *in the app*. Read everything in a thread, go back to the
home screen, and "New message from Ada" was still on the lock screen. The server
already did the *pre*-delivery half well — `_should_drop` bins a queued message
push whose read marker has moved past it, so a thread you read before the timer
ticked never buzzes (with the caveat in [Holding a message push
back](#holding-a-message-push-back-355)) — but nothing existed for after
delivery.

Seven things now remove one. All of them are **local** —
`getPresentedNotificationsAsync` + `dismissNotificationAsync` — with no new
payload field and no backend change.

| When | What it clears | Where |
|---|---|---|
| The thread screen has a message (on open and as messages land) — **only once the transcript has actually loaded** (#321), and deliberately *not* gated on the screen being focused (#355), since a thread sitting behind its own info screen is exactly when its pushes get filed rather than suppressed | every notification whose `url` is `/messages/<this id>` | `useMarkThreadRead.ts` |
| **Mark read** swiped on a row in the conversation list | the same | `(tabs)/messages.tsx` |
| The activity centre marks everything seen (on open) | every notification carrying a `notificationId` | `activity.tsx` |
| A **Reply** typed into a notification *lands* | that conversation's notifications | `usePushTaps.ts` |
| A message arrives for the thread already on screen | that one, as it arrives | `push.ts` |
| The app opens, and each time it returns to the foreground | conversations the payload now reports as `unread_count: 0` | `usePushDismissals.ts` |
| The post / event **GET resolves** (that GET marked the notifications seen — viewing is seeing, above) | that post's (`/p/<id>`, `?comment=` included) / that event's | `post/[postId].tsx`, `events/[eventId].tsx` — inside the `queryFn`, via `dismissPostNotifications` / `dismissEventNotifications` |

Both mark-read paths are listed on purpose: dealing with a thread from the list
is the same act as reading it, and covering only the thread screen left the badge
clearing while the lock screen kept its notification.

⚠️ **A dismissal is not undoable, so the thing that triggers it has to be sure.**
The thread screen's row above waits for the *transcript*, not merely for the
conversation (#321): its header and composer render from a different query and
are fine while the messages are errored, so it used to clear the tray for a
thread whose messages the reader was being told we couldn't load — told there is
nothing there, and robbed of the one signal that would bring them back. The guard
is `!!pages`, not "the messages query hasn't errored": the latter still fires on
the commit *before* the request fails, which was the same trap the post and event
screens fell into.

**On those two, no guard was sufficient and the dismissal moved into the
`queryFn` (#318).** `useQuery` returns a cached post/event *synchronously*, so an
effect gated on `!!data` fired on the first commit of a warm reopen — before the
mount refetch had asked the server anything. Tap a reply push within `gcTime`,
have the refetch 404 (deleted post; cancelled-then-deleted event), and the screen
said the thing was gone while the notification and the badge that would have
explained it were already cleared. A `!notFound && !!data` guard reads as the fix
but isn't: a cached entry carries no error yet on that commit. Dismissing after
the `await` instead means a 404 rejects first and a cached render never dismisses
at all — the same move `CommentThread` made in #307/#308 for its seen-stamp
mirror. It now runs on each successful fetch rather than once per mount, which is
deliberate and is the point rather than a side effect: **the server stamps on
every one of those GETs too**, so mirroring once per mount left the app's own
tray and badge lagging its backend. Nothing in that block may throw — the
server has already stamped by then, and a throw would reject a GET that succeeded
(see `postCache.ts`'s note in the same position).

**Three GETs stamp, so three mirror.** The third is the comment tree, and it is
the one that hides: `PostCommentsView.get` calls `_see_notifications` beside its
own `PostCommentRead` upsert, so opening a thread marks the post's/event's
notifications seen exactly as fetching the post does — but until #318's review
`CommentThread` mirrored only the `· N new` count. A warm reopen whose *detail*
fetch failed while its *comments* fetch succeeded therefore left a push in the
tray and a number on the badge that nothing would clear, the server having
already decided both were read. All three call `mirrorPostSeen` /
`mirrorEventSeen` (`mobile/src/seenMirror.ts`), which is the single place that
answers "what does a seen-stamp imply locally" — the count half stays out of it,
because only the comments GET stamps `PostCommentRead` and clearing that from a
detail fetch would hide comments nobody has been shown.

The same guard governs **`setOnScreenConversation`**, which is a suppression
rather than a dismissal and so easier to overlook. Claiming the thread makes the
foreground handler return `shouldShowList: false` for its pushes (the row above,
and *Show notifications that arrive while the app is foregrounded* in `push.ts`)
— so while the transcript was an error card, a message arriving for that chat
bannered once and was never filed here at all. It claims the thread only while
it can actually show it.

Notifications are matched on the push's own `url`, parsed with the same
`conversationIdFromUrl` the deep link uses — one shape on the wire, with no
second conversation field to fall out of step with it. The activity centre's
sweep keys on `notificationId` instead, which is exactly what separates the two
kinds of push down at tray level: a message push has no `Notification` row and
sends `null`, so opening the bell can never clear a message you haven't read.

**A message for the thread you're looking at is no longer filed.** The handler
returns `shouldShowList: false` when the push's conversation is the one on
screen (tracked by `setOnScreenConversation`, set on **focus** — the thread stays
mounted under its own info screen and must stop claiming pushes once it isn't on
top). The banner is deliberately kept: it's transient, and at worst redundant.

That covers iOS, which honours banner and notification-centre entry
independently. **Android has no such split** —
`NotificationBehaviorRecord.shouldPresentAlert` is `shouldShowBanner ||
shouldShowList`, so anything that banners is posted to the shade whatever the
handler says. Nor can the mark-read effect be relied on to mop it up: that effect
re-runs on the message *count*, and the thread's four-second poll usually adds
the message before the push lands, so the count doesn't change and the effect
doesn't fire. So on Android the **arrival itself** is the trigger —
`configureOnScreenDismissal` registers one `addNotificationReceivedListener` for
the app's lifetime, which dismisses a push whose conversation is the one on
screen. A no-op on iOS, where there's nothing in the tray to dismiss.

**Every path swallows its failures**, like the rest of `push.ts`. The worst
outcome of a failed dismissal is the behaviour we had all along — a notification
that stays put — so none of it may fail loudly at the moment someone is reading a
thread. `conversationIdFromUrl` is **total** for the same reason: the foreground
handler calls it on every arriving push, `data` is untyped JSON off the wire, and
a handler that *rejects* means the notification isn't presented at all.

Three things about the foreground reconcile specifically:

- **It runs on mount as well as on every AppState foreground.** A cold start —
  tapping the icon after the process was killed — emits no AppState change at
  all, and that's the commonest way the app is opened.
- **It reads the tray before fetching anything.** The overwhelmingly common
  foreground has nothing waiting, and it must not add a request to every one of
  them.
- **It dismisses the notifications it looked at, not whatever is in the tray
  afterwards.** The `unread_count` it judges by was fetched before the round
  trip, so a message arriving *during* that window would otherwise be dismissed
  on the strength of a count that predates it — the one way this feature could
  hide something genuinely unread. Holding the identifiers from the first read
  closes that and saves a second trip across the bridge.

It looks only at the first page of conversations, which is safe in the same
direction as everything else here: a thread too far down simply isn't dismissed.

**A reply dismisses on success only.** A failed reply has changed nothing
server-side — the read marker moves inside the send's transaction — so the thread
is still unread, and with no screen in front of anyone (that path runs in the
background by design) the notification is the only remaining trace that something
is waiting. The words are kept in the outbox; the prompt is kept in the tray.

**What none of this covers is reading somewhere else** — the web, or a second
phone. There is no APNs/FCM "unsend"; reaching a phone that isn't running the app
means sending it something, and both silent-delivery paths are best-effort by
construction (iOS budgets and throttles `_contentAvailable` and drops it entirely
after a force-quit; Android may deliver nothing at all from a stopped state).
That half is deliberately parked on **Phase 10b's** background-delivery spike
rather than guessed at, and the foreground reconcile is the cheap 80% of it in
the meantime.

### The app-icon badge (#179)

The home-screen icon carries a number: **unread messages + unread activity**.

**Why the sum.** There are deliberately two counts — the Messages tab badge and
the activity bell — because messaging sits outside the activity centre (see
*Out of scope*). One icon badge is one number, so it has to be a sum, a choice,
or nothing. It sums, and the *same* decision that makes two in-app badges
correct is what makes one summed icon badge honest: because messages are
excluded from the bell, there is nothing counted twice. `badge_count_for`
(`views.py`) adds `unread_message_total` to `unread_notification_total` — the
very functions the two count endpoints serve, so the icon and the app can't
disagree about what's waiting.

**Two halves, because there are exactly two levers.**

- **The server, on every push.** `_message` puts `badge` on every outgoing
  message — not just message pushes, and never omitted, because this is the only
  thing that can reach a phone that isn't running the app, and a kind that
  skipped it would leave the previous number sitting there. Counted at *send*
  time, not enqueue: what belongs on the icon is what's waiting when the push
  lands. `_badge` caches per recipient for the batch — **not** for the group
  case (a group message's twenty rows are twenty different people, so it's
  twenty counts regardless) but for one person holding several rows at once, a
  message and a reaction say. The count runs a query per conversation, the same
  family-scale trade-off `UnreadMessageCountView` makes, so that cache is also
  the only way every push in a drain agrees on the number.
- **The app, whenever it knows better** — `useBadgeCount`, mounted in the root
  layout. It **watches the two count caches** (`['unreadMessages']`,
  `['notificationsUnread']`) rather than setting the badge at each place a count
  changes: every mark-read path in the app already invalidates one of those two
  keys, so subscribing means all of them — and every future one — move the icon
  by construction. The badge is therefore exactly as fresh as the in-app badges
  are. Those observers don't poll — the tab bar and the bell already do, and a
  third poller on the same key would double the traffic to learn what we're
  already being told — but they do fetch on mount and on foreground, so the icon
  is right when the phone is picked up.

  **And it re-asserts on every landed count, not only on a changed one** (#232).
  That distinction is the whole difference between the icon self-correcting and
  sticking, because there are *two* writers: an effect keyed on our count alone
  fires only when **our** number moves, so when the server moved the icon behind
  our back and our counts then land on the value the cache already holds, the
  deps don't change and the server's number stands. `dataUpdatedAt` from both
  `useQuery` results is in the effect's deps for exactly this: it advances on
  every *successful* fetch whether or not the number did, which turns "write
  when our count changes" into "re-assert what we believe, whenever we've just
  confirmed it".

  **Both halves have to be currently good, not just one of them.** A failed
  fetch keeps its last successful `data`, so one count failing while the other
  succeeds still advances the survivor's stamp — and an ungated effect would
  write a sum half of which nobody has checked in a while. The server pushes 3,
  the phone comes back on bad signal, the messages count fails and the activity
  count returns the same 0 as before, and the icon that was *right* gets
  cleared. So both queries' `isError` are in the deps and gate the write, which
  is what keeps "never write a number we haven't earned" true of a partial
  failure and not merely of a cold start. Leaving the icon alone on a failed
  fetch is the decision: the last number the server pushed beats a stale one of
  ours.

  **What the re-assert costs**, since "nothing" would be the wrong answer: both
  keys are polled every 12s while the app is foregrounded (the tab bar and the
  bell), so their stamps advance on that cadence whether or not anything
  happened — roughly ten `setBadgeCountAsync` calls a minute, where before there
  were close to none. `BadgeModule.swift` doesn't compare against the current
  value, so each is a bridge hop plus a `notificationSettings()` read and a
  `setBadgeCount()`. Small beside the two HTTP polls it rides on, and both stop
  dead when the app is backgrounded. The cheaper shape — remember the last
  number written and skip the call when it matches, forgetting it whenever the
  app leaves the foreground, since that's the only window in which the server
  can move the icon — was considered and rejected: it makes the fix depend on
  catching every `AppState` transition, and a badge that quietly stops
  re-asserting itself is the bug being fixed.

**Which means the icon and the in-app badges are the same numbers**, not two
counts that agree by convention: `badge_count_for` is `unread_message_total` +
`unread_notification_total`, and those are the two functions
`GET /messages/unread-count/` and `GET /notifications/unread-count/` serve. If
the Messages tab says 2 and the bell says 1, the icon says 3. And every drop is
a **recount**, not a decrement — reading a thread with three unread in it makes
the server re-add the whole total from scratch — so the number can't drift out
of step no matter how many events it misses.

Every action that changes a count invalidates the key behind it, and **that is
the property the badge depends on**, so it's worth listing:

| Action | Invalidates | Where |
| --- | --- | --- |
| Open a thread (and on re-focus / foreground — #355) | `unreadMessages`, `conversations` — **not** `conversation`, see `invalidateThreadRead` for why | `useMarkThreadRead.ts`'s `invalidateThreadRead`, after the `read/` POST |
| Swipe read / unread in the list | `unreadMessages` | `(tabs)/messages.tsx`'s `rowAction` |
| Block, leave, accept a pending chat | `unreadMessages` | `BlockButton`, `info.tsx`, `PendingChatPanel` |
| Open the activity centre | `notificationsUnread` | `activity.tsx`, after `seen` |
| Click a row in the activity centre | `notificationsUnread` | `activity.tsx`'s `handlePress` |
| **Tap a push** | `notificationsUnread` | `usePushTaps.ts` — addressed implies *seen* (`NotificationAddressedView` sets `seen_at` too), so this drops the count and has to say so |
| **Reply from the lock screen** | `unreadMessages` | `usePushTaps.ts`'s `sendReply`, success path only |
| **Any successful fetch of a post** | `notificationsUnread` | `post/[postId].tsx`'s `queryFn` → `mirrorPostSeen` — that GET marked the post's notifications seen (viewing is seeing, above) |
| **Any successful fetch of an event** | `notificationsUnread` | `events/[eventId].tsx`'s `queryFn` → `mirrorEventSeen` — same |
| **Any successful fetch of a comment tree** | `notificationsUnread` | `CommentThread.tsx`'s `queryFn` → the same two — `PostCommentsView.get` stamps seen as well as `PostCommentRead` |

**Opening a thread also writes the new total straight into `unreadMessages`**,
from `unread_total` on the `read/` answer, before the refetch it triggers. Reading
a message and leaving is the commonest way to use a chat, and iOS may suspend the
app before a second round trip lands, freezing the old number on the icon until
the app is next opened. This shortens that window rather than closing it: an app
suspended before the `read/` answer itself arrives is still corrected on the next
foreground.

**Reply from the lock screen** and the three content-fetch rows are #179's doing
(the third of those, and the "any successful fetch" wording on all three, came
with #318 — see the dismissal section above for why the mirror rides the request
and why the comment tree is one of them). They all previously relied on "the app
refetches on foreground", which was a fine answer while nothing outside the app
showed a count. The lock-screen reply is the sharpest of them: it is the one path that
deals with a message while the app is deliberately *not* in front of anyone, so
the next thing the user sees is the home screen — an icon still claiming the
message they just answered is the most visible possible version of this being
wrong. Both hang off the **success** path, for the same reason the #178
dismissal beside them does: a reply that failed moved no read marker, so the
thread is still unread and the badge is still right.

**Three rules that are easy to get backwards:**

- **`shouldSetBadge` stays `false`.** With a server-sent badge, flipping it
  would apply the push's count while the app is on screen — usually right, and
  wrong in the case that matters most: a push for the thread you're reading,
  counted a tick before you read it. While the app runs, the app owns the number.
- **The app never sets a badge it hasn't earned.** Both counts start unknown at
  launch; treating that as zero would wipe a badge the server had set correctly,
  on every launch. `useBadgeCount` sets nothing until both have landed — and
  sets `0` on `signedOut` (not on `loading`), so a count can't outlive the
  session it belonged to.
- **Badge writes are iOS-only, and that's a decision.** On Android
  `setBadgeCountAsync(0)` doesn't clear a badge: `BadgeHelper` calls
  `notificationManager.cancelAll()` and dismisses *every* notification the app
  has posted — a "clear the badge on foreground" would silently wipe the shade
  this release just taught us to manage precisely. Android badges are also
  launcher-dependent (best-effort through ShortcutBadger) and Expo's push API
  has no Android badge field at all, so the most we could offer there is a
  number we can set and never take back. Android instead gets what its launcher
  derives from the notification shade, which the dismissal work above keeps
  honest.

**The known stale case is the same one as above:** read a thread on the web and
this phone's badge is wrong until the next push or the next foreground. Nothing
in APNs corrects a badge without sending something, so it inherits Phase 10b's
background-delivery question along with everything else in this section. Until
#232 the foreground half of that sentence was aspirational — the refetch fired
but wrote nothing when the number hadn't moved, which is precisely the case a
web-side read produces, so the icon stayed wrong indefinitely. It now holds.

**A refused write is reported rather than discarded** (#233). `setBadgeCountAsync`
resolves to a **boolean**, and `false` is not an error: it is the module saying
iOS declined. `setAppBadge` returns that instead of throwing it away, and warns
in `__DEV__` on the *transition* into refusal — deduped, because level-triggering
means a phone with badges off would otherwise log on every foreground and every
mark-read.

Worth being precise about what `false` means, because a plausible-sounding list
would cost the next investigation an afternoon: `BadgeModule.swift` returns it
when `settings.badgeSetting != .enabled` **and at no other time**. That is the
app's badge *authorisation* — Settings → Notifications → TimeLine → Badges. A
Focus mode changes how notifications are delivered, not that setting, so a phone
in Focus still resolves `true`. A **throw** is a third outcome and is warned
about separately, since it's the one carrying real diagnostic text
(`setBadgeCount()` can throw on iOS 16+; an unlinked module raises
`UnavailabilityError`); it resolves `false` to the caller, because no badge was
set either way. Android resolves **`null`**, which is deliberately not `false`:
there the app never attempts a write, so "was it refused?" has no answer, and a
caller acting on `false` would otherwise read every Android launch as a refusal.

What it deliberately does **not** do is change what the user sees: a refused
write stays a silent no-op, never a retry, a throw, or a nag. It's their phone
and their setting, and the failure mode — an icon holding the last number the
server pushed — is the behaviour we had before any of this existed. The point is
that the *next* investigation can answer "did our write land?" on-device in
seconds, rather than by reading the Expo module's Swift source and asking a
tester to photograph a Settings screen, which is what #234 actually cost.

## Frontend

- **`ActivityCenter`** — the nav bell. Polls `unread-count` for the badge (reusing
  the `NavBadge` look); fetches the list only when the dropdown is **open**.
  Opening fires `seen` (badge clears, items stay); clicking a row fires `addressed`
  then navigates to `url`. Three visual states: unread = bold + accent dot, seen =
  normal weight, addressed = dulled (`opacity-60`). Empty state: "You're all caught
  up." Closes on outside-click / Escape.
- **The list is paginated on both clients** (#134). `GET /api/notifications/`
  pages like every other list here, so rendering `results` and stopping left
  everything older than page one unreachable — while the badge counts *all*
  unread, which is how the count could promise more than the list would ever
  show. The web dropdown follows `next` behind the shared `LoadMoreButton`
  (via `useInfiniteList`, which now takes query options so the list can stay
  `enabled: open`); the app's `activity.tsx` pages on `onEndReached`, like its
  feed. Rows are **deduped by id** on both sides — see
  [feed-and-posts](feed-and-posts.md#pagination), where that now lives for every
  list.
- **Putting the list away drops it back to one page** — the web on close, the
  app when the screen unmounts (`trimToFirstPage`, one in `hooks.js` and one in
  `mobile/src/lists.ts`). The `["notifications"]` cache outlives both, and a
  refetch of an infinite query refetches *every* loaded page in turn, so
  reopening — and the seen-on-open invalidation that follows it — would pay for
  rows nobody is looking at. Only the first page can hold anything new, and
  both clients reopen at the top.

  On the web the trim **cancels the query first**: a "Load more" in flight is
  merged against the pages it saw when it started, so it would put its page
  back after the trim, and cancelling *reverts* to those same pages, so a trim
  that ran first would be undone too. Cancel, then trim. The app needs none of
  this — its trim runs on unmount, by which point there is no live query left
  to land.
- The old **People pending-request** and **Groups invite** nav badges were
  **retired** in `Layout.jsx` (the pages keep their lists; only the badge moved).
- **`NotificationPreferencesSection`** on `/settings` — a toggle per mutable kind,
  optimistic, PATCHing on change. Always-on kinds never appear.

## Out of scope (deferred)

- **Android push** — Phase 10, partly landed. The Expo transport above already
  covers it and `DevicePushToken.platform` needed no schema change, but the
  claim once made here that *only* a `platform` value and an FCM credential were
  outstanding was **wrong**: Android also needs a **notification channel** on
  every push. See "Android notification channels" below. Still outstanding: the
  FCM credential itself.
- **Email / digest** notifications; **@-mentions** (TimeLine has no mention
  feature).
- **Messages in the activity centre** — still deliberately out, and now
  permanently so: messaging keeps its own unread badge, and message *push* rides
  the outbox without a `Notification` row (issue #118, see
  [messaging.md](messaging.md#push-notifications)).

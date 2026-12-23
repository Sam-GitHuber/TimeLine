# Connections & comments

The social graph and the visibility boundary that everything else keys off. A
**connection** is a symmetric, mutually-approved relationship, and it's the
single predicate that decides whose posts, comments, and reactions you see. This
doc is the current-state reference.

**There is no one-directional "follow" in the graph**, and that hasn't changed —
but the app does now have a button saying *Follow* (issue #382), so the sentence
needs saying precisely rather than briefly. That button creates a **notification
subscription** to someone you are *already* symmetrically connected to: it asks
to be told when they post. It grants no access — you could already see those
posts, which is why being connected is the precondition for creating one — and
it never touches the feed, which stays strictly reverse-chronological for
everyone. Nothing in this document's visibility rules reads that table. See
[notifications.md](notifications.md#following-someone-to-hear-when-they-post).

Code: `Connection` / `Comment` models + `connected_user_ids` / `visible_posts` /
comment-tree pruning in `backend/api/views.py`. Frontend: the Connect button,
"Connection requests" inbox, and the comment thread on each post.

## Connections (the relationship)

A connection is stored as a **single** `Connection` row: `requester`, `requestee`,
`status` (`pending` | `accepted`).

- **Private by default, always.** Every connection is a *request* the other person
  approves — no instant connect, no per-account public/private toggle. One
  behaviour, matching the privacy-first mission.
- **Symmetric once accepted.** While `pending`, direction still matters (requester
  asked requestee). Once `accepted`, the row is treated as symmetric and
  visibility checks both endpoints — approving connects **both** accounts (no
  separate "follow back"). One row = one source of truth, so there's no reciprocal
  row to drift out of sync.
- **`connected_user_ids(user)`** collects the *other* party from every accepted row
  where you're either endpoint. This one helper feeds `visible_posts` (so the feed
  and profiles agree) and the comment/reaction pruning.
- **Guardrails live in the DB, not just the API.** A functional unique index —
  `UniqueConstraint(Least("requester_id","requestee_id"), Greatest(...))` — makes
  the *ordered pair of ids* unique, so A↔B and B↔A can't both exist regardless of
  who requested whom. Plus a no-self-connection check. (Postgres-only; Postgres
  runs in dev, test, and prod.)

### Finding people

TimeLine is for people you already know, so you find someone by **name** or by
**their link**, not by browsing.

- **Name search**, `GET /api/users/search/?q=`. Matches a whole first and last
  name, ignoring case, and never a fragment; at most 10 results, not paginated.
  Leaves out anyone who turned off `User.findable_by_name` (Settings → Privacy, on
  by default) and both sides of a block.
- **Invite link and QR code**, `/i/<code>`. Every member has one code
  (`User.invite_code`), made the first time they open "Find people".
  `GET`/`POST /api/invite-link/` reads or resets your own; resetting stops the old
  link and QR code. `GET /api/invites/<code>/` says whose it is, to members only.
  The QR code is just the web address, so any phone camera reads it. It's drawn on
  the device, because an online QR service would see everyone's links.
- **Opening a link never connects anyone.** It shows a name and a Connect button,
  and the other person still approves: links get forwarded and QR codes get
  photographed.
- **Until you're connected, a profile is a name only.** `UserListSerializer`
  withholds the photo and bio. The name is what tells you it's the right person.
  (Someone's photo does appear on their request in your inbox: they chose to
  approach you.)
- **Knowing someone's id isn't enough to open their profile.** `viewable_people`
  in `views.py` is the one rule, used by every `/api/users/<id>/…` endpoint. You
  need a connection or a request (either way), an active group or a chat in
  common, or to have found them by link or name. Anyone else is a 404 that reads
  the same as an id that doesn't exist, as is someone who has blocked you. You can
  still open someone *you* blocked, to unblock them, and their block on you
  doesn't stop you blocking them back.
- **Having found someone lasts a day** (`ProfileAccess`). The server records it
  when it answers a search or an invite link, so clients just open the profile as
  usual. The same row is written when you disconnect from or block a connection,
  or turn down a request, so you can undo it or go on to block them. Nothing you
  can do alone renews it: withdrawing your own request or unblocking doesn't.
  Resetting your link and
  blocking someone both delete it. It says who looked for whom, so expired rows
  are deleted and it isn't in the admin.
- **`GET /api/users/` isn't a directory.** It lists your connections and open
  requests only. `?filter=discover` survives for app version 1.0, whose Discover
  tab still calls it, and returns just the requests.
- **Logged out**, `/i/<code>` doesn't say whose link it is. An iPhone goes on to
  the App Store, once per tab so that coming back doesn't bounce you out again.
  The App Store can't pass the link to a new app, so the page asks people to scan
  or tap again once it's installed.
- **In the iPhone app**, `/i/<code>` (`mobile/src/app/i/[code].tsx`) goes straight
  to that person's profile. Opened while signed out, the link is held in memory
  through login (`useAuthRedirect.ts`), and dropped if it was on screen when a
  session *ended*, since the next person to sign in may be someone else.
- **For iOS to open the app** rather than the website, the app claims the domain
  (`ios.associatedDomains` in `app.json`) and the website has to name the app in
  `/.well-known/apple-app-site-association` (served by the Caddyfile). iOS reads that file when the app is
  installed or updated, so it must be live first.

### Endpoints & button states

- `POST /api/users/<id>/connect/` — send a pending request, **or** accept an
  incoming one (see auto-accept below).
- `DELETE /api/users/<id>/connect/` — cancel a request or disconnect.
- `GET /api/connection-requests/` — your inbox; `POST .../<id>/approve|reject/`,
  guarded so only the requestee can act (else 404, so requests to others aren't
  revealed).
- **Turning a request down** (rejecting it, or removing it from their profile)
  stops that person asking again for 90 days (`RejectedRequest`). You can still
  ask them, which clears it. Withdrawing your own request has no such effect.
  Sending is also limited; see
  [accounts.md](accounts.md#usage-limits).
- **`connection_status`** is annotated per-viewer as none / requested (you asked)
  / **incoming** (they asked you) / connected, driving the Connect / Requested /
  **Approve** / Connected button. The "Approve" state calls the same
  `POST /connect/`, so you can accept from someone's profile, not only the inbox.
- **Reverse-request auto-accept:** if B requests A while A already has a pending
  request to B, the intent is clearly mutual — the second `POST` accepts the
  existing row instead of creating a competing one (which the unique constraint
  would reject anyway).

### Reporting a refused write

The Connect button, the Message button and the disconnect path had no error path
at all until issue #236: nothing rendered `isError`, mobile never alerted, and
`onSuccess` is the only place an invalidation runs — so a rejection left the cache
untouched and the button exactly as it was. Press **Requested** to withdraw after
they've already accepted (or closed their account) and the 400 repainted nothing;
the click read as never having registered, so the natural response was to press it
again. Both clients now report it where the action was taken — inline under the
button on the web, `Alert.alert` on the phone.

Two rules the copy follows, worth keeping when this pattern spreads to the other
surfaces in the same family (#237–#240):

- **The server's own words win where it has any.** `ConnectView` rejects with
  sentences written for a person — "You can't connect with this person." when a
  block bars it — which say more than any fallback could. The exception is the
  block itself, where the server has nothing useful to say and safety needs
  stating outright: see [messaging.md](messaging.md#blocking).
- **The fallback is per state, not generic.** "Couldn't withdraw that request",
  not "something went wrong" — knowing *which* of the four things the button does
  didn't happen is most of the value. It's reached whenever the server didn't
  write anything readable, which is **two** cases, not one: a network failure
  (offline, DNS, the connection dropped — the browser's own "Failed to fetch"),
  and a server error with no DRF body (a 500 rendered as a Django HTML page)
  which leaves `firstErrorMessage` nothing to pull out, so `api.js` synthesizes
  "Request failed (500)". Both clients' `ApiError` therefore carries a
  **`fromServer`** flag, and `serverMessage` gates on it — nothing cruder
  separates the two, since the second case has a message *and* a status.

  **Issue #240 made this the whole web client's rule, not three buttons'.**
  `frontend/src/api.js` now wraps the `fetch` itself and re-raises a network
  failure as an `ApiError` with `status: 0`, `fromServer: false` and a sentence
  of ours ("Couldn't reach the server — check your connection and try again."),
  keeping the original `TypeError` as its `cause` for debugging. Every web site
  that renders a rejection — ~45 of them, across the feed, comments, profiles,
  groups, events, messaging and the auth pages — goes through
  `serverMessage(err, fallback)`. Before that they read `err?.message ||
  fallback`, and since a `TypeError` *has* a message the fallback never ran:
  being offline is the most likely way any write fails, so the sentence written
  for exactly that case was the one that could never appear. Two consequences
  worth knowing: **a status check no longer distinguishes anything** (a network
  failure now carries a numeric status of its own — the web `RsvpBar` sniffed for
  one and had to change), and **`GroupMembersPanel` had no fallback to reach**,
  rendering `actionError.message` bare, so one had to be written. The rule now
  reads in one line: *the server's own words when it wrote any, ours otherwise,
  the browser's never.* Pinned in `frontend/src/offline-writes.test.jsx` and
  `api.test.js`. The mobile client had the same unguarded `fetch` behind ~35
  sites, closed by #243 — see
  [mobile-app.md](mobile-app.md#show-the-servers-words-or-your-own--never-the-runtimes),
  which also records the trap in the *fix*: once offline is an `ApiError` too, an
  `instanceof ApiError` guard stops separating anything. Its *second* unguarded `fetch`, on the token
  refresh path, is guarded as of #245, where the same root cause signed the user
  out rather than mis-wording a message — see
  [accounts.md](accounts.md#only-the-server-may-end-a-session-245).

- **A message is retired only by the server moving to the answer the attempt was
  reaching for** — the request landed and only its response was lost, so the
  message would now sit under the very thing it denies. Any *other* answer leaves
  it standing: a refetch bearing some third status isn't confirmation of your
  attempt, and clearing on any resync is the swallow issue #231 describes. Both
  halves are judged against what was recorded at the attempt, never against when
  the sync arrives, so a refetch landing in the same render batch as the
  rejection can't eat the message before it's painted. This is the discipline
  [events.md](events.md) records for the RSVP, applied to a four-state button;
  the phone doesn't need it, since an `Alert` is dismissed rather than kept.
  On a two-state control the two halves collapse into one comparison — see the
  reaction chips in [reactions.md](reactions.md#frontend) (issue #242), where
  the "answer" is simply whether that emoji is yours.

**Issues #238 and #239 finished the family on the web**, and they're worth
keeping apart because they fail a reader differently. #238 is a write with **no
error path at all** — six of them, across `ConversationThreadView` (single-message
delete, leave, mute), `ConversationInfoView` (mute, leave) and
`PendingChatPanel` (the Decline). Every one had a *sibling mutation in the same
file that already reported* — the edit and the bulk delete, the rename, the
Connect — so these were omissions rather than a house style, and a sweep by file
would have called each file covered.

#239 is the sharper one, because the file **looks** handled: `PeoplePage`'s
requests inbox and `GroupInvitesPage` both destructure `isError`/`error` from
the **query** and render "Couldn't load requests." / "Couldn't load
invitations.", while the `decide` mutation right below has nothing. That message
can never fire in the case that matters — the list arrived fine and it's the
Approve that failed — so the page has an error path that covers the read and
never the write. **A rendered `isError` is evidence of nothing until you check
which observer it came off.** Both now render `decide.isError` above the list,
with a fallback per decision read off `mutation.variables` (approve/reject,
accept/decline), the shape `GroupMembersPanel` settled on.

There was a second way to lose that same message, closed by #310: `PeoplePage`'s
inbox used to `return` on the *query's* `isError` above the branches that render
`decideError`, so a list refetch failing in the same frame as a refused Approve
took the write's own error off screen with it — #231's shape, reached from the
read side. The list's error is a line *under* the rows now, so nothing above it
is unmounted to show it. See *Branch on the data, not the query flags — the
web's seven sites* in `feed-and-posts.md`.

Mute is the one that lied hardest, and it's the reason silence here isn't a
cosmetic bug. Both controls read `muted` straight from the server and
deliberately don't move until the write lands, so a mute that 500'd was
*pixel-identical* to a mute that worked: you believe a noisy group chat is
silenced and your phone buzzes all evening with nothing to suggest the app is at
fault. `ConversationListView` named that exact failure in its own comment and
handled it; the other two panels didn't. Pinned in `messaging.test.jsx`,
`App.test.jsx` and `group-membership-cache.test.jsx`.

**The phone needed the same writes reported and almost none of the
machinery**, which is the one thing worth carrying away from doing it twice. On
the web a rejection is a `<p>` inside the component that made the request, so
every new renderer is a new thing that can be unmounted or covered, and the fix
drags a hold along with it. On the phone the same rejection is an `Alert` —
drawn above the RN tree by the OS, outliving the screen that fired it — so
**there is nothing to hold**. `mobile/src/app/messages/[conversationId]/info.tsx`
(mute, leave), `PendingChatPanel.tsx` (Decline), `app/(tabs)/people.tsx` and
`app/(tabs)/groups.tsx` (both `decide`s) — the five these two issues name — took
an `onError` each and no gating at all. Two more came with them, same surface and
same one-line remedy:

- **#220 §2** — the app's single-message delete, the only mutation on the thread
  screen without the `onError` its siblings had.
- **#261** — the *other* spelling, and the reason the alert is worth having even
  where a renderer already exists. The message edit's error line lives inside
  the composer, and three screen-level `Modal`s (the strand, the lightbox, the
  reactors sheet) are its siblings and all reachable while the PATCH is out —
  so a refusal painted *underneath* an opaque overlay, and the strand's
  `accessibilityViewIsModal` dropped the announcement outright. The line stays
  (it persists beside the text you're still editing, where a dismissed dialog is
  gone); the alert is what makes delivery unconditional.

All seven go through **`serverMessage(err, WENT_WRONG)`**, not the
`err instanceof Error ? err.message` spelling most of the app used at the time —
that spelling was #243's ~35 sites, and adding seven more to a list someone has
to work through later would have been a strange way to fix a reporting bug. #243
has since converted the rest. `WENT_WRONG` moved
from a `const` in the event screen into `mobile/src/api.ts` beside
`serverMessage` when the second file needed it. Pinned in `threadInfo.test.tsx`,
`thread.test.tsx`, `people.test.tsx` and `groups.test.tsx`.

The disconnect and block paths additionally hold their confirmation modal open
until the write lands, so the failure has somewhere to go — see
[messaging.md](messaging.md#blocking) for why that matters most on the block.
**On mobile that hold is a tripwire**: it depends on `onlineManager` being left
unwired to NetInfo, because wiring it makes React Query *pause* an offline
mutation rather than reject it, and a dialog that refuses Cancel while busy would
then never let go. The deferral note in `mobile/src/app/_layout.tsx` names every
component that depends on it — add to that list, don't just add the dependency.
**Every form in the write-hold sweep below joins that list**, which is what turns
the tripwire from sharp into decisive: wired, a form that can't be dismissed
while pending becomes a screen with no way out at all, reached by pressing Save
with no signal.

**Issue #254 made that hold the rule for every dialog that renders its own
rejection**, which is the *unmount* spelling of the same bug: the message is
written into a component that has already been torn down, so nothing renders
anywhere. The four that didn't follow it were `ReportModal` and
`DeleteAccountSection` on both clients, all of which left Escape, the backdrop,
Cancel and (on the phone) `onRequestClose` — the Android hardware back — wired
straight through while the request was open. `ConfirmDeleteDialog.jsx` had
already settled the pattern next door; these just hadn't adopted it. The
invariant is worth stating as a class rather than four instances: **a dialog that
is the only renderer of its own error may not be dismissable while that write is
in flight.** Reporting is the one that matters most — it's the safety path, its
success screen is a whole "Thanks for letting us know" panel, so a silent failure
is indistinguishable from never having pressed Send.

Two things a change here has to keep:

- **Release the flag the moment the write lands, not when the screen goes.** The
  gate exists so a *rejection* has somewhere to render; once the request has
  succeeded there's no rejection left, so holding it any longer only creates a
  second trap. Both `ReportModal`s stay mounted afterwards to show the thanks
  screen, so `submitting` clears alongside `done` or the gate would hold that
  screen shut behind its Done button. Both `DeleteAccountSection`s then do the
  same for a subtler reason: they lean on the screen being torn down, but the
  teardown is *itself* a network round trip — `logout()` on the web,
  `signOut()`'s `unregisterPush`/`logout` on the phone — and those are the one
  part of the flow that can hang. A gate held across them would seal someone into
  a "Deleting…" box with no way out. Both clear the flag right after the delete
  returns and keep the button spent with a separate `done`, so a second press
  can't fire a delete at a session that no longer exists. Pinned in
  `frontend/src/legal-safety.test.jsx`, `mobile/src/__tests__/safety.test.tsx`
  and `mobile/src/__tests__/settings.test.tsx`.
- These four run their request with plain `async`/`await` and `useState`, **not a
  React Query mutation**, so the `onlineManager` tripwire above doesn't reach
  them: an offline `fetch` rejects rather than pausing, and the gate lets go. Move
  one onto a mutation and it joins that list.

**Issue #259 widened it from dialogs to every shape a form takes**, on the web.
The rule was written about dialogs because that's where it was found, but nothing
in it is about being a dialog: an **inline** form that expands in place has no
backdrop and no Escape, and its Cancel unmounts it exactly the way a backdrop
click unmounts a modal. The tell in all nine was the same asymmetry — **Save
disabled while the write was in flight, and Cancel right beside it wasn't**:
`ProfileEditForm`, both write boxes in `CommentThread`, `PostCard`'s
`PostEditor`, `GroupInvitePicker` (whose "Close" is a Cancel by another name),
`PlanEventForm`, `ChangePasswordSection`, and — the two the sweep turned up that
the issue hadn't listed — `GroupFormPage`, where the dismissal is a **navigation**
rather than a collapse, and `PendingChatPanel`, where it's the drawer's chrome
(below). Two of them are worth naming for what silence costs:

- **Change password** leaves you wrong about your own credentials. Fill the three
  fields, press Change password, press Close; the 400 of *"Your old password was
  entered incorrectly"* lands in a section that has already collapsed, and you go
  on believing your password is the new one.
- **Plan an event** is a thing you do once, so "did that work?" isn't a question
  you get a second look at. You find out when nobody turns up.

Two things the gate must *not* copy from Save:

- **Gate on `isPending` alone, never on the submit button's own `canSave`.**
  Several of these compute one condition for both — empty text, unchanged
  fields — and a Cancel wearing it is a Cancel you can't press after clearing the
  box.
- **`isPending` isn't the write when `onSuccess` does more work.** React Query
  holds a mutation in its pending state for the whole of `onSuccess`, so a form
  whose success handler awaits a *second* request keeps the gate shut across it —
  and that request has nothing to report, so the hold is pure trap. That's the
  same "moved the trap rather than removing it" the bullet above records for the
  delete dialogs, and `ProfileEditForm` is where it bites on the web: its
  `onSuccess` awaits `refreshUser()`. It sets a `saved` flag first and its Cancel
  reads `isPending && !saved`, which is the rule stated exactly — *release the
  flag the moment the write lands, not when the screen goes.*

**Issue #258 is the case where the component can't gate its own route**, because
the route belongs to something above it. The messages drawer's Escape, ✕, Back
and nav button are all a level up from the panel doing the writing and can't see
its mutation at all, so the panel declares the write into messaging context and
the chrome reads the flag —
[messaging.md](messaging.md#the-drawer-holds-open-while-a-panel-inside-it-has-a-write-out-257258)
has the shape, including why a gate placed on the *mutation's* success path
instead would refuse the one call that has to work. **#257** is the same family
again with nothing unmounted at all: `stopEditing()` called `reset()`
unconditionally, which detaches the observer from a PATCH still on its way back.
All of these are pinned on the web in `inline-form-holds.test.jsx` and
`messaging.test.jsx`.

**On the phone the same rule needed a mechanism, because the routes out don't
belong to the form** (#256, plus the mobile halves of #257 and #259). A web form
owns its own Cancel; a mobile one is dismissed by things it can't see:

- **Android's hardware back.** `useAndroidBack` is registered per dismissible
  state on the component that owns the open/closed flag ([mobile-app.md](mobile-app.md#android-s-back-button)),
  which is one level *above* the child doing the write. The two could never
  agree, because the pending flag wasn't in scope — that mismatch is the
  structural cause, and it's why every one of these had a correctly-gated Save
  next to an ungated hardware button.
- **The screen's own "← Back"**, two levels above the request in the Settings
  case.
- **iOS's interactive swipe-back**, which has no button at all: the only way to
  decline it is to turn the gesture off for as long as the write is out.

So the child **declares** its write and whichever ancestor owns the routes reads
the count — the shape the web settled on for its drawer in #258.
`mobile/src/writeHold.tsx` holds all of it: `useWriteHold()` in the component
that owns the routes, `<WriteHoldProvider>` around what it covers,
`useHoldOpen(pending)` in the component doing the writing, plus
`useHoldSwipeBack` and `useHoldScreen` for the navigator-owned exits. **A hold
forwards itself to any hold above it**, which is the only reason the Settings
screen learns about a password change declared two levels below it.

Fourteen forms across nine screens: both `CommentThread` write boxes, the poll
edit form, `ProfileEditForm`, `ChangePasswordSection`, `PrivacySection`,
`NotificationPreferencesSection`, the new-chat picker, `GroupForm` (both
screens), `PlanEventForm`, the RSVP bar, a poll vote, the message edit, and
`PendingChatPanel`'s Connect. Three phone-specific things a change here has to
keep:

- **Two Android-back registrations must never *disagree* about one press.** RN
  runs the most recently registered handler first, so two that would do
  different things rank themselves by an accident of hook order — the race
  `CommentThread` already keeps one write box per comment to avoid. Two that
  both decline are harmless. In practice: where a screen already registers for
  the state being held, gate *that* handler and take only `useHoldSwipeBack`;
  `useHoldScreen` is for screens with nothing else registered.
- **A silent decline reads as a broken app.** Every visible control renders
  unavailable (dimmed, `disabled`) as well as declining, so the gate is the
  backstop rather than the whole fix. The one exception is an action-sheet item,
  which can't be disabled.
- **`Alert.alert` is exempt.** It's a native dialog drawn above the RN tree, so
  a write that reports through one survives its own component going — which is
  why the bulk delete and the two photo paths in the message thread stay
  ungated, and why only the three `mutateAsync` writes on the event screen
  needed holding.

**#261 was the *other* spelling** — three screen-level `Modal`s covering the
message edit's error while it stayed mounted (#253's family, not this one) —
and it closed with #238's sweep rather than needing a hold of its own, because
the exemption above is also the remedy: the edit reports through an `Alert` now,
and an overlay can't cover what isn't in the tree. That is the general lesson of
the two halves. **On the web, gating is the only answer, so a new renderer means
a new hold; on the phone, choosing `Alert` means there is nothing to gate.**

### A connection *is* the boundary, so its writes refresh everything it gates

`connected_user_ids` is the one set the feed, profiles, group timelines, comment
trees, the personal calendar and both event lists all check, so a write that
adds or removes an accepted connection changes what a dozen screens are allowed
to show — not just the button that made it. **The four writes that move it
therefore share one helper on each client** — `mobile/src/connectionCache.ts`
and `frontend/src/connectionCache.js`, both exporting
`invalidateConnectionChange`: the Connect button, the Block button (blocking
deletes the `Connection` row outright), the locked `PendingChatPanel`, and
approving from the requests inbox. It holds the relationship keys, the
`visible_posts`-gated content keys (`['feed']`, `['userPosts', id]`,
`['groupPosts']`, `['post']`, `['comments']`), the calendar/event family
(`['personalCalendar']`, `['groupEvents']`, `['groupCalendar']`, `['event']`,
`['eventPhotos']`) and the shared group chats that promote and sever with the
connection.

`['eventPhotos']` and `['event']` joined that family with the album
([events](events.md#6-an-event-carries-an-album-and-anyone-who-can-see-it-may-add-to-it)),
and they're the clearest illustration of why this list is a rule rather than a
habit. An album prunes on the **uploader**, so a connection write changes which
photos it may show *and* the count beside them — and because a card's preview
tiles ride the `event` payload rather than the album's, leaving `['event']` out
would refresh the album while the card next to it kept the old number. The
album shipped with **neither** key listed: connect with someone who had added
photos to an event you can both see, reopen it inside `gcTime`, and their
photos stayed hidden and the count stayed wrong.

Before that each site kept its own list, written from the point of view of the
screen it sits on, and the four had drifted apart (#278 on mobile, #288 on the
web) with the whole calendar/event family missing from every one of them (#285) —
the same shape as #215 / #273 / #275 / #277, which is why the rule now lives in
one file per client rather than being copied per call site. On the phone the
drift isn't a flash: the tabs stay mounted for the session, so a query there
keeps a live observer and never remounts, and `staleTime: 0` buys nothing
without something marking it stale. Block the person who organised a dated event
and it sat on your Calendar tab for the rest of the session, answering a tap with
*Event not available*.

On the web react-router unmounts a route and nothing sets a `staleTime`, so most
of it was a flash while the refetch was already on its way. **Two web cases
weren't**, because the write and the surface it invalidates are on the same
mounted page: approving on `/u/:id` flipped the button to "Connected" over a
timeline that stayed empty until you reloaded (`ProfilePage` mounts `['user',
id]` and `['userPosts', id]`, and only the first was refreshed), and blocking
there left that person's posts rendered — and your Connections list still listing
them — under a button now reading "Unblock".

The messaging keys are the one place it departs from the group-membership
helper, which leaves `['conversations']` / `['unreadMessages']` out as polled
and self-healing. The difference is what's on screen when the write is made: a
group leave only removes access and you make it from the Groups tab, where
connecting *grants* access and the locked `PendingChatPanel` is a screen you're
staring at waiting for it to open. A poll cycle of *"Connect with Dana to join
this chat"* after you already have is the bug, not a slow heal. The polled-key
rule still holds everywhere it isn't beaten by something the user is watching.

Two decisions worth keeping:

- **It doesn't fork on which transition it was**, unlike the group-membership
  helper ([groups.md](groups.md)). Only approving and disconnecting move the
  *accepted* set — sending or withdrawing a request leaves a `pending` row — but
  `connection_status` is a snapshot from a cached row that can change underneath
  an open screen: they accept while you're looking, and the DELETE you think is
  withdrawing a request ends a live connection. Forking on a stale prop would
  under-invalidate in exactly that race.
- **Rejecting an incoming request is the exception**, and keeps the narrow set
  (the inbox, its badge, that person's row). Not because the client reasons its
  way there, but because the *server* guarantees it:
  `ConnectionRequestActionView` 404s unless the row is still pending, so a reject
  that succeeds cannot have ended a connection. That's what made the inbox's
  mutation take the decision as a boolean rather than as an opaque `act`
  function — the same shape both invite inboxes settled on.

Pinned on both clients: `frontend/src/connection-cache.test.jsx` and
`mobile/src/__tests__/connectionCache.test.tsx`. Both mount the gated surfaces
*alongside* the component doing the write rather than seeding them into the
cache — a seeded but unobserved entry refetches on its next mount whatever the
helper does, so it would pass against the broken build.

## Comments (threaded, connection-pruned)

Posts have a **threaded comment tree** — `Comment` model: `post`, `author`,
`parent` (self-FK, null = top-level), `text`, `created_at`, plus `edited_at` /
`deleted_at` (issue #128).

- `POST /api/posts/<id>/comments/` adds a comment/reply on a post you can see
  (`author` from the session, never the body; optional `parent`).
- `GET /api/posts/<id>/comments/` returns the **pruned, nested** visible tree.
- `PATCH`/`DELETE /api/comments/<pk>/` edit or delete **your own** comment —
  including the reply-preserving tombstone and the extra prune it adds to the tree
  builder. That story lives in
  [feed-and-posts.md](feed-and-posts.md#editing--deleting-your-own-comment).

### The connection boundary (the important bit)

**You only ever see comments/replies from people you're connected with.** A comment
from a not-connected author — *and its entire subtree* — is invisible to you.

- **Why prune the whole subtree, not re-parent:** a reply from someone you *are*
  connected with, sitting under a comment from someone you *aren't*, is hidden too.
  This stops strangers being surfaced to you second-hand, and keeps the tree
  readable (you never see a reply whose parent you can't see). The point of the
  whole feature is to stop people "meeting strangers" by reading a thread.
- **How it's done — a per-viewer subtree prune in Python, not SQL.** Expressing
  "hide this node *and everything under it* when its author isn't connected" in one
  SQL query is hard at arbitrary depth. Instead the endpoint loads a post's
  comments in one query, builds the parent→children map, and walks from the roots:
  at each node, if the author isn't connected-or-self, the node **and its subtree
  are skipped** (we don't recurse into it). Cheap at this app's scale, obviously
  correct, and the client receives an already-pruned tree — hidden content never
  leaves the server.
- The visible set is `connected_user_ids | {viewer}`. For **group** posts,
  membership gates *access* to the post but does **not** widen who you see within
  it — you still only see comments from members you're connected with (see
  [groups](groups.md)).
- **Consequence (intended):** two viewers can legitimately see different comment
  trees on the same post. That's the privacy-correct behaviour, not a bug — and the
  same rule governs [reactions](reactions.md), [notification gating](notifications.md)
  (you're never notified of a reply or reaction from someone you can't see), and
  [group events](events.md) (`visible_events` applies this exact gate keyed on the
  event's organiser — with the deliberate **inversion** that a poll/RSVP *count*
  includes people you can't see, while their *names* stay gated).

### The boundary gates writing too (#211)

For a long time the prune was read-only: `POST /posts/<id>/comments/` checked that
`parent` was on the same post and wasn't a tombstone, and nothing else. So a reply
could be aimed at a comment your own tree had pruned away — you addressed someone
invisible to you, and *they* got a reply from a stranger in a conversation they'd
never invited one into. Nothing leaked (you still couldn't read the parent), but
it was the one place the graph gated reading and not writing. **`parent` is now
held to exactly the prune the GET applies.**

Two things that fix depends on, both easy to get subtly wrong:

- **`can_view_comment` had to become ancestor-aware first.** It claimed to mirror
  the pruned tree but only checked the comment's *own* author, and the tree's
  prune is a **subtree** prune — a connected friend's reply sitting under a
  stranger is hidden along with the branch. So the helper said "visible" about
  comments the tree would never show, and the obvious one-line fix
  (`can_view_comment(user, parent)`) would have left the hole half-open.
  `_comment_chain_visible` now walks from the comment up to a root, requiring
  every author on the way to be active and visible; deactivation is checked at
  each level too, since the tree builder drops banned authors *before* walking
  and orphans everything under them. It loads the post's comments in one query
  and climbs in Python — the same trade, for the same reason, as the tree builder
  itself, and `comment_counts_for_posts` already documented this exact trap for a
  naive author-filtered `COUNT`. Because it's the shared helper, comment
  **reactions** and **reports** were closed by the same change; they were open in
  precisely the same way.
- **All the rejections have to be one rejection.** Unknown id, wrong post and
  invisible parent previously answered differently — DRF's *"object does not
  exist"* against our *"only reply to a comment on this post"* — which made the
  endpoint a comment-id existence oracle, and a distinct "you can't see that"
  would have confirmed the existence of the very comment being hidden. They all
  return `PARENT_UNAVAILABLE` (`serializers.py`) now, and **as the same JSON
  shape**: the view raises it inside a list, because `{"parent": "…"}` against
  `{"parent": ["…"]}` separates the cases just as well as the wording would.

  **The tombstone is the fourth case, and it's conditional.** A deleted parent
  answers *"That comment was deleted, so you can't reply to it"* — which is the
  right, more useful sentence while your thread still shows the tombstone, and
  an oracle once it doesn't. The tree builder's *second* prune drops a tombstone
  the moment it stops holding anything up, and that state is reachable: a soft
  delete leaves the tombstone, then its last reply is hard-deleted out from
  under it. So the reply path checks whether this viewer's tree still renders it
  (`build_visible_comment_tree` rooted at the parent) and falls back to
  `PARENT_UNAVAILABLE` when it doesn't. That rule is **not** folded into
  `can_view_comment`: reactions and reports want their own explicit
  deleted-content messages, and it costs a subtree walk only this path needs.

Pinned in `ReplyVisibilityTests` (`backend/api/tests.py`), including the
connected-author-under-a-hidden-parent case that a per-comment check passes, the
tombstone before and after it empties, and the report path — whose only previous
visibility test used a stranger's *own* comment, which the old check caught
anyway.

### Frontend

Collapsible comment thread (accordion) with an inline reply composer on each post.
Replies start **collapsed**, so a busy post opens as a clean list of top-level
comments each with a "Show N replies" control; opening a reply box (or having just
posted a reply) auto-reveals that sub-thread so your own reply is always visible.

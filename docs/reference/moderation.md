# Moderation

How we take things down and put them back, and what we keep. Suspending an account
is in [accounts.md](accounts.md#suspension), who can see what is in
[connections.md](connections.md), and the commands are in
[deploy.md](../deploy.md#handling-reports--deletion-requests-moderation).

## Hiding something

`api/hiding.py` can hide a post, comment, message, event photo, profile photo or
bio, and restore it.

**Hiding moves the text and photos out of the live row** and into `KeptContent` and
`KeptFile`. The alternative was a flag that everything showing content has to check,
and there are many of those: feeds, counts, previews, notifications, photo
addresses. If the content isn't there, none of them can show it.

What's left behind is what a delete would leave, so every version of the app copes:

| | Everyone else | Its author |
|---|---|---|
| Post | Not there | The notice, as its text |
| Comment, message | "Deleted" | The notice, as its text |
| Event photo, profile photo, bio | Not there | The notice, in Settings |

- **The notice** says we removed it and where to write (`SUPPORT_EMAIL`). It doesn't
  give the reason. It's sent as ordinary text so older apps can show it, with
  `is_removed: true` for clients that want to style it. The Settings ones are
  `removed` on the who-am-I payload, and the app doesn't show those yet.
- **Posts** need `hidden_at` checked in `visible_posts` and `feed_posts`, because
  there's no "deleted" state for a post. Comments and messages get `deleted_at` as
  well as `hidden_at`, so whatever leaves out deleted ones leaves these out.
- **Deleting a hidden comment or message** dismisses the notice.
- **Restoring** gives photos new addresses. It's refused if the author has since
  deleted the thing, or set a new bio or profile photo. Reactions and notifications
  don't come back.
- **Kept photos** live under `kept/`, which `media_auth` refuses to everyone.

## Reporting

`POST /api/reports/` takes exactly one of `post`, `comment`, `message`, `person`,
`event`, `event_photo` or `group`, with a `category` and an optional `reason`. The
website offers all of them. The app offers the first three and sends no category
yet. `api/reports.py` does what happens afterwards.

- **You can only report what you can see**, by the same rules as everywhere else.
  You can report someone who has blocked you, and a group you've only been invited
  to.
- **Two categories are urgent**: `child` and `danger`. The website shows the
  emergency number for those.
- **Reporting the same thing again** adds the new words to the open report, and
  makes it urgent if that's what they now say. Once it's closed, it makes a new one.
- **Reporting a person covers their name, bio and profile photo.** A group has no
  `reported_user_number`, as it's nobody's in particular. `group_admins` has the
  accounts that ran it at the time.
- **Limited per day** like other things ([accounts.md](accounts.md#usage-limits)).
  The refusal gives the support address.

### Telling us

`send_pushes --loop` calls `email_new` every minute, because it's the one process
that's always running. An urgent report is emailed straight away, then at most
hourly; others at most every 6 hours. Whatever arrives in between goes in the next
email. One that fails to send is tried again.

The email has the report's number, kind and category. It never has what was
reported, who by or what they wrote, as email isn't private. It goes to active
superusers, or to `SUPPORT_EMAIL` if there are none.

### Closing a report

`resolve_report` records who closed it and why, and tells the reporter whether we
acted. They aren't told what we did or sent the note. It's a `report_answered`
notification, which **is never pushed to a phone**: someone else might see the lock
screen. The person reported isn't told about the report.

### Reports outlive what they're about

A `Report` copies the kind, number, account number and text when it's made, always
from the row and never from the request. The links to the live row and to the
reporter become empty when either is deleted.

If the content is deleted while a report is open, a copy is kept with its photos.
A `pre_delete` receiver does this, so it covers deletes that cascade, such as a
whole account. Two things aren't deletes, so they call `keep_if_reported`
themselves: blanking a comment or message, and changing a person's or group's photo.

## The admin

`api/admin.py` and `accounts/admin.py`. How to get to it is in
[deploy.md](../deploy.md#the-admin-is-private).

- **Buttons do the same as the commands**, by calling the same functions, so there's
  one set of rules and one record (`ModerationAction`). Each needs a reason, and only
  superusers have them. They're in `accounts/admin_actions.py`.
- **Reports** list open and urgent ones first. A report's page has what was reported,
  its photos, whose it is and what we've done about them before.
- **Posts, comments and event photos can't be edited or deleted here**, nor can a bio
  or whether an account is active. Doing that by hand would skip the copy, the notice
  and the record.
- **Private messages** appear only in a report of that message. The page for kept
  content leaves them out, and so do delete confirmations, which in Django otherwise
  preview everything that would go.
- **Photos are drawn into the page**, not linked, because `media_auth` wants a member's
  sign-in and refuses kept photos to everyone.

## How long copies are kept

`delete_old_hidden_content` runs daily and deletes copies older than 37 days: 30 to
appeal and 7 to decide. Deleting an account deletes its copies straight away. Neither
touches a copy that:

- is about something with a report still open, or
- is marked `keep` (`hide_content --keep`, or `keep_content`, which also works on
  things that aren't hidden).

Every hide, restore and keep is recorded in `ModerationAction`, with who and why.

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

## Reports outlive what they're about

A `Report` copies the kind, number, author's account number and text when it's made,
always from the row and never from the request. The links to the live row and to the
reporter become empty when either is deleted.

If the content is deleted while a report is open, a copy is kept with its photos.
A `pre_delete` receiver does this, so it covers deletes that cascade, such as a
whole account. Blanking a comment or message isn't a delete, so those two views call
`keep_if_reported` themselves.

## How long copies are kept

`delete_old_hidden_content` runs daily and deletes copies older than 37 days: 30 to
appeal and 7 to decide. Deleting an account deletes its copies straight away. Neither
touches a copy that:

- is about something with a report still open, or
- is marked `keep` (`hide_content --keep`, or `keep_content`, which also works on
  things that aren't hidden).

Every hide, restore and keep is recorded in `ModerationAction`, with who and why.

# CLAUDE.md

Instructions for Claude Code when working in this repo.

## Current status

**Phases 0–9b and 11 are done.** The app runs on **AWS Lightsail** (London) on
public HTTPS at https://your-timeline.net, and the **iOS app is live on the public
App Store** (as "YourTimeLine", released 2026-11-15; TestFlight still carries
beta builds). Sign-ups stay admin-approved. Shipped: accounts/auth, the
reverse-chronological feed, photos + profiles, the symmetric connection graph +
pruned comment trees, direct + group messaging, groups, emoji reactions, the
unified **notifications / activity centre**, **group events + a planning
calendar**, full productionisation (backups, continuous deploy, security
hardening, uptime monitoring, ToS/privacy + account deletion), the **iPhone app**
(full parity + push), and the **messaging overhaul** that brought messaging up to
the standard of a high-end messenger on both clients. A site-wide **design
system** underpins the frontend (warm-modern "living line" look — see
`docs/design-system.md`).

**Phase 11 (AWS migration) shipped early, on 2026-08-12** — not because the beta
had proven itself but because the home ISP moved the connection behind **CGNAT**,
which makes inbound port-forwarding impossible at any price. It ran on a wiped
home PC until then. `docs/deploy.md` is the runbook and carries the *why*; the
home-server details are in git history.

**How each shipped feature works lives in `docs/reference/`** — one topic doc each
(accounts, feed-and-posts, connections, messaging, groups, reactions,
notifications, events, mobile-app), plus the runbooks `docs/deploy.md`,
`docs/backup-restore.md` and `docs/mobile-release.md`. **Read the relevant one
before changing a feature** — it has the data model, endpoints, and the *why*.
Two that are easy to skip and shouldn't be: `messaging.md` is large and its
*Frontend* / *Mobile* sections are the record of the finished clients, and
`mobile-release.md` is required reading before any app release.

**In progress: Phase 10 (Android).** Because the app is Expo, Android added no
new screens — the work is toolchain, FCM credentials, notification channels, the
back button, and Android-only layout bugs. The app builds and runs; FCM
credentials are in place, and **Play Console distribution is outstanding** (see
the phase doc for the current state — trust it and git over this paragraph).
Then **Phase 10b (notification content)** — an iOS notification service
extension (plus the Android equivalent) so a message push can show the message,
fetched device-side rather than sent through Expo/Apple. It exists to fix the
Reply-with-no-context problem *and* to build most of 9c's milestone 7 early.
**M1, M2, M3 and M5 are done and iOS previews work on a real handset; only M4
(Android) remains**, and it may end in a written decision not to do it.
**E2E encryption (9c) is deliberately scheduled after Android**, at the user's
call: friends are waiting on an Android build. Phases 12–13 (open source/funding
→ short video clips) remain sketches in `docs/phases/`.

## Before doing any work

1. Read `docs/SHARED.md` first — project mission, non-negotiable principles
   (reverse-chronological only, no ads/algorithm, privacy-first), the tech stack,
   repo conventions, and codebase layout. Don't introduce a different
   stack/library without raising it with the user first.
2. For a change to an existing feature, read its `docs/reference/` doc. For new
   work, check `plans/` (local and gitignored, so it may not exist in your
   checkout) and the GitHub issues. The files left in `docs/phases/` are still
   the plans for the work they cover, but don't add new ones.
3. The user is new to web/backend/frontend development and hosting. Explain
   *why*, not just *what*, and prefer well-trodden, boring solutions over
   clever ones. Flag security/privacy implications explicitly since this app
   holds real friends'/family's data — don't let that slide because it's
   "just a small private project."

## While working

- **When you finish or materially change a shipped feature, update its
  `docs/reference/` topic doc** (data model, endpoints, and the *why* of any
  non-obvious decision) — that's the durable reference. Only document what
  someone needs to understand the repo, not everything that was done; git
  history is the changelog.
- **Plan in `plans/` and GitHub issues, not in phases.** Work with several parts
  gets a folder of short plans in the gitignored `plans/`, one file per part;
  confirm it with the user *before* starting. Smaller work is a GitHub issue.
- **This repo and its issues are public.** Never describe an exploitable weakness
  in an issue, PR, commit message or doc; keep it in `plans/`.
- The remaining `docs/phases/` files are mostly sketches: flesh one out and
  confirm it with the user before starting it. When that work ships, move what's
  worth keeping into `docs/reference/` and delete the phase file.
- When a feature spans topics, cross-link the reference docs rather than
  duplicating (e.g. visibility rules live in `connections.md`; messaging/groups
  link to it).
- Keep this file small and stable — it loads into every session's context. It's
  a short pointer to the docs, not a copy of them. Stack details live in
  `docs/SHARED.md`, feature details in `docs/reference/`, plans in `plans/` or
  GitHub issues; only the "Current status" section above changes often.

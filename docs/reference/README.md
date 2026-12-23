# Reference docs

Topic-organised, current-state reference for how TimeLine's features work and
**why** they're built the way they are. Ask about a feature → read its doc here.
These replace the old per-phase docs (`docs/phases/phase-0…7b`), whose durable
content was distilled into these files; the phase-by-phase history lives in git.

| Topic | What's in it |
|---|---|
| [accounts.md](accounts.md) | Identity (no username), auth (JWT httpOnly cookie, CSRF), admin-approval sign-up, ToS/consent, account deletion, password change, reporting, and the security posture (rate-limiting, enumeration) |
| [moderation.md](moderation.md) | Hiding and restoring content, what its author sees, reports that outlive what they're about, and how long copies are kept |
| [feed-and-posts.md](feed-and-posts.md) | The reverse-chronological feed, posts, pagination, photos + the imaging pipeline, profiles, `/settings`, and media storage/auth-gating |
| [connections.md](connections.md) | The symmetric **connection** graph and the connection-boundary comment pruning — the visibility predicate everything keys off |
| [messaging.md](messaging.md) | Direct + group messaging, blocking, the clique invariant, interval-clipped history, and the polling model |
| [groups.md](groups.md) | Private invite-only group timelines, membership/roles, and connection-gated in-group visibility |
| [reactions.md](reactions.md) | Emoji reactions on posts/comments/replies and their per-viewer pruning |
| [notifications.md](notifications.md) | The unified activity centre: the `Notification` model, three read-states, per-type preferences, event generation, and the push-ready payload |
| [events.md](events.md) | Group events + planning calendar: advisory date/time/location/custom polls, the organiser-anchored connection gate (complete counts, gated names), RSVPs, the forward-mirror calendar + month grid, and the five event notification kinds |
| [mobile-app.md](mobile-app.md) | The Expo/React Native app: repo layout, running it, tests + CI, the design translation, the React Native traps that cost real time, and the unbuilt OTA plan |
| [error-boundaries.md](error-boundaries.md) | What a **crash** looks like on each client: where the boundaries are, why the root one can't navigate, why every mobile screen carries its own, and what a boundary doesn't catch |

**Not here (kept as their own topic docs):**

- [`../SHARED.md`](../SHARED.md) — mission, principles, tech stack, roadmap, repo
  conventions, codebase layout. Read this first.
- [`../design-system.md`](../design-system.md) — the "living line" design system.
- [`../mobile-release.md`](../mobile-release.md) — how to build and ship an app
  version (EAS, TestFlight). Read it before any app release.
- [`../deploy.md`](../deploy.md) — the production runbook (AWS Lightsail) **and**
  the "why it's built this way" for ops (Caddy, DNS, continuous deploy, security
  hardening, cost).
- [`../backup-restore.md`](../backup-restore.md) — off-box encrypted backups + the
  tested restore.

**Future work** still lives phase-by-phase in [`../phases/`](../phases/) — those
are forward-looking plans (10 Android → 13 short video clips), not reference. When
one is built, distil it into a topic doc here and delete the plan.

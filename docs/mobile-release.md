# Releasing the phone apps (EAS build → TestFlight / Android)

The repeatable runbook for getting a new version of the app (`mobile/`, the
Expo/React Native app) onto testers' phones, **and** the rationale behind each
step. This is the mobile sibling of [`deploy.md`](deploy.md): where that doc ships
the backend/web app to production, this one ships the phone app to testers.

**iOS is below; [Android has its own section](#android-phase-10).** One codebase,
two quite different distribution stories — Apple's is a single channel
(TestFlight) with a review gate, Android's is a choice of channels with none.

It assumes the app is already built and working — the "how do I put the newest
code on a phone" doc, not "how do I write a feature."

## The one mental model: two kinds of update

An app change ships one of two ways, and knowing which saves you a wasted build:

| Change | Examples | How it ships |
|---|---|---|
| **JS / assets only** | most feature tweaks, copy, logic | **OTA update** — *not set up yet* (see "Follow-on" below) |
| **Native** | app **icon**/splash, a new native module, permissions, SDK bump, `app.json` native config | **new binary**: `eas build` → `eas submit` → TestFlight |

**Adding a native `expo-*` package: pin it to the SDK patch the app is on**,
not the latest. `npx expo install` picks the newest patch of the SDK line, but
iOS links Expo modules as **precompiled XCFrameworks** (on by default locally
*and* on EAS Build), each built against the `expo-modules-core` of its own
release. A module newer than the app's core links fine and then dies at launch
in dyld — `Symbol not found: …ExpoModulesCore…`, before any JS runs, so it
looks like the app simply never opened. Hit with `expo-media-library` (#396).
Find the version published alongside the installed `expo`
(`npm view <pkg> time --json`) and `npm install --save-exact` it; or bump the
whole SDK patch together with `npx expo install --fix`, as its own change.

Until OTA is wired up (a planned follow-on, see
`reference/mobile-app.md`), **every** update goes the binary route below. Once
OTA lands, only *native* changes will need a full rebuild.

An `eas build` is **not a deploy** — it produces a beta binary for TestFlight from
whatever branch you point it at. It never touches `main`, the website, or the home
server. So building from a branch to *verify* a change (e.g. seeing an icon on a
real home screen) is safe and normal.

## iOS: one-time setup — already done, do not redo

Recorded here so a fresh checkout knows the state. None of this needs repeating.
(Android's equivalent is [below](#one-time-setup--already-done-do-not-redo-1).)

- **Apple Developer Program** — enrolled and active, under the operator's
  personal Apple ID. (The address isn't written down here: this repo is public,
  and an Apple ID is a login. It's in the password manager.)
- **EAS project** — `@sam-apples-team/timeline`
  (`projectId b40a5a21-a02d-47fd-94a9-06ee94c2e1a1`, in `app.json`). Logged in via
  `eas login` as `sam-apple`.
- **Bundle identifier** — `net.yourtimeline.app` (iOS **and** Android).
- **App Store Connect app record** — public name **"YourTimeLine"**, bundle id
  `net.yourtimeline.app`, created at appstoreconnect.apple.com. (Public store name
  must be globally unique; "TimeLine" was taken — this is separate from the
  home-screen name, which stays "TimeLine" from `app.json`'s `name`.)
  **ASC App ID `6794099197`.**
- **iOS credentials, stored on EAS servers** — a Distribution Certificate and an
  App Store provisioning profile, generated interactively the first time. EAS
  reuses them, so later builds usually need **no Apple login**.
- **App Store Connect API key** — `[Expo] EAS Submit …`, **Key ID `A2RQD86VPP`**,
  role **App Manager** (least privilege that can submit + manage TestFlight),
  stored on EAS servers. This is what `eas submit` uses — no Apple login on submit.
- **Push (APNs) key** — provisioned by EAS during the first production build, so
  push works in TestFlight builds, not just dev builds.
- **Internal testing group** — **"Family and Friends"** in App Store Connect →
  TestFlight, currently the maintainer only.
- **Export compliance** — `ios.infoPlist.ITSAppUsesNonExemptEncryption: false` in
  `app.json`, so Apple never prompts the "does it use encryption?" question that
  otherwise blocks each build.

## iOS: the release, step by step

The order is **branch → PR → merge → build from `main` → submit → verify**. Build
from merged `main` so the binary's recorded commit matches history.

### 1. Land the change (per the always-branch-never-main rule)

```bash
git checkout -b <branch>
# ...make the change...
git add -A && git commit -m "..."
git push -u origin <branch>
gh pr create ...
```

Wait for CI (the `mobile` job runs `npm ci` + `npm test` in `mobile/`; the
`backend`/`frontend`/security jobs must also pass under branch protection, even for
a mobile-only change). Merge (squash) and delete the branch.

### 2. Build the binary on EAS

> **Interactive-TTY gotcha (important).** Anything that needs an Apple login — the
> **first** production build (creating credentials) or the **first** submit — must
> run in a **real Terminal window**, not through Claude Code's `!` prefix. The `!`
> prefix has no interactive TTY, so EAS runs non-interactively and *fails* the
> credential/login step ("Run this command again in interactive mode"). Once
> credentials exist on EAS, later builds/submits are non-interactive and fine.

> **⚠️ The first build carrying the notification service extension re-enters
> that path.** Phase 10b M3 added a **second** signed target,
> `net.yourtimeline.app.NotificationService`, which needs its own **App ID and
> provisioning profile** at Apple — so the build that first includes it asks for
> an Apple login exactly like the very first one did. Run it in a real Terminal
> and be ready to babysit it. Afterwards the new credentials live on EAS
> alongside the app's and later builds are non-interactive again.
>
> While you're there, three things about that build are worth knowing, because
> each fails late and says something unhelpful:
>
> - It is provisioned from `extra.eas.build.experimental.ios.appExtensions` in
>   `app.json`, **not** from the Xcode project — EAS decides which profiles to
>   fetch before `expo prebuild` has run. If that entry is missing or its bundle
>   identifier is wrong, the build dies ~15 minutes in with *"No profiles for
>   'net.yourtimeline.app.NotificationService' were found"*.
> - The extension's App ID needs the **Keychain Sharing** capability, for the
>   `keychain-access-groups` entitlement declared in that same entry. EAS syncs
>   capabilities from it; if it ever doesn't, the symptom is not a build failure
>   but previews silently never appearing.
> - The extension's version and build number are read at prebuild from the **app
>   config** — the same source Expo's own Info.plist writer uses — so they match
>   whatever `autoIncrement` chose. Not from the app *target*'s
>   `MARKETING_VERSION`/`CURRENT_PROJECT_VERSION` build settings, which look like
>   the obvious source and which nothing reads; copying those is what stamped an
>   extension `1.0` inside an app `1.0.0` during M3. A mismatch is rejected at
>   App Store Connect *validation*, after the upload, in a message that names
>   neither number.

> **⚠️ The first build with invite links needs an Apple login too.** They add the
> **Associated Domains** capability to the app's App ID, so its provisioning
> profile has to be regenerated. Before that build, check that
> `https://your-timeline.net/.well-known/apple-app-site-association` returns JSON
> and not the website's own page: iOS reads it at install, and if it's wrong links
> simply open in Safari with no error (see
> [connections.md](reference/connections.md#finding-people)).

```bash
git checkout main && git pull
cd mobile
eas build --profile production --platform ios
```

- Bumps the iOS **build number** automatically (`production` profile has
  `autoIncrement`; Apple rejects duplicate build numbers).
- **Bump `version` in `app.json` yourself, once per App Store release.** Nothing
  does it for you. Once a version is live on the App Store, Apple accepts no more
  builds under that number, TestFlight included, and says so only at submit, after
  the build. `1.0.1` went to App Review on 2026-12-23, so the next build is `1.1.0`.
- Uploads and builds in EAS's cloud, ~10–15 min. Ends with a green ✔ and an
  `.ipa` URL.
- A *"you have uncommitted changes"* warning is fine if it's only untracked/aside
  files (e.g. a WIP doc) — the committed code is what builds.

### 3. Submit to TestFlight

```bash
eas submit --platform ios --profile production --latest
```

- `--latest` submits the build you just made (no build id needed).
- Uses the stored ASC API key → auto-matches the "YourTimeLine" record → uploads.
- **Then Apple *processes* the build (~10–30 min)** before it appears in
  TestFlight. It shows as *"Processing"* in App Store Connect → YourTimeLine →
  TestFlight. This wait is normal; you can close the terminal — submission
  continues on EAS servers (`Ctrl+C` only stops the local watch).

### 4. Install / verify

Once processing finishes, the build attaches to the **"Family and Friends"** group
(immediately for internal testers — **no Apple review**). Open the **TestFlight**
app on the iPhone (signed in as the same Apple ID) → the new build installs over
the old one.

**Check the keyboard on any build that touched a screen with a text input.** It's
the one class of bug the Jest suite provably cannot see (layout), and it reached
real testers once already (#172). Tap into: a **chat composer**, the **login**
form, **Settings → change password**, and a **modal with a field** (Report, or
Delete account) — the composer should sit directly on the keyboard with no gap,
and a focused field low in a form should scroll into view. On Android, **dock the
keyboard first**: the emulator's Gboard opens in *floating* mode, occupies almost
no height, and hides this entire class of bug — two attempts to reproduce the
original report "passed" for exactly that reason.

## iOS testers: internal vs external

- **Internal** (current): people added as users on the App Store Connect team
  (max 100). Builds are available **minutes after processing, no Apple review**.
  Best for the maintainer + very close family. Downside: internal testers are team
  members, so they get some App Store Connect access.
- **External**: invite by email (up to 10,000) *or* a shareable public link, no
  team membership, in groups. The **first build per group needs Apple "Beta App
  Review"** (~a day), and you must fill in **Test Information** including a
  **demo/review account** and "what to test" notes. This is the path for a wider
  friends-and-family beta *without* handing out console access.

### Going external: friends & family via a public link

The app is login-only and sign-ups are admin-approved, so Apple's reviewer can't
self-register — they need a working demo account. **Because the reviewer logs in
as a real user, the demo account must be isolated from real data**, or the
reviewer would see actual friends'/family's private posts.

1. **Create the isolated review account** (on the box; prints the credentials).
   The command ships in the backend image, so it must be **deployed first** —
   publish a GitHub Release and let the box autodeploy (see `deploy.md`; the box
   deploys on **release**, not on merge to `main`). Then, from the repo checkout on
   the box, using the **prod** compose file:
   ```bash
   cd ~/TimeLine
   docker compose -f docker-compose.prod.yml exec backend python manage.py create_review_account
   ```
   (Without `cd ~/TimeLine` + `-f docker-compose.prod.yml`, Compose reports "no
   configuration file provided: not found".)
   `create_review_account` is **prod-safe**: it only ever touches its two fixed
   sentinel accounts (`appreview@your-timeline.net` + a `review-buddy@example.com`
   companion), so it never wipes real data and re-running rotates the password.
   The account logs straight in (active + no unverified-email block) and is
   connected only to the demo companion, who has a post — so the reviewer can try
   **Report** and **Block** (what App Review checks) without seeing real people.
   *(Do **not** use `seed_demo` on prod — it rebuilds a whole demo world and its
   own docstring says never run it against a real deployment.)*
2. **App Store Connect → your app → TestFlight → Test Information**: set a feedback
   email, contact details, a one-line description, tick **Sign-in required**, and
   paste the review account's **email + password** from step 1.
3. **Create an External group** (TestFlight → External Testing → `+`), attach the
   current build, and **enable the public link** (set a tester cap, e.g. 50).
4. **Submit for Beta App Review.** Approval takes ~a day. Only the *first* build a
   group sees needs review; later builds usually distribute without a new review.
5. **Share the public link.** Anyone who taps it installs via TestFlight — but
   your **admin-approval gate still applies**, so nobody can actually use the app
   until you approve their account in Django admin. That's what makes a public
   link safe here.

Re-run `create_review_account` (and update the App Store Connect fields) whenever
you want to rotate the demo password.

## iOS: the public App Store listing

TestFlight is a beta channel. The App Store listing is a separate thing, and you
fill it in once in App Store Connect → YourTimeLine → **Distribution**. These
decisions were made on 2026-11-12, and each one has a reason:

- **Public, searchable**, in **all countries**, **free**. The admin-approval gate
  is still what keeps strangers out. Installing the app gives nobody an account.
- **Not an EU trader** (Digital Services Act). A trader has their address, phone
  number and email published on every EU storefront. A free project that makes
  no money doesn't need to be a trader, and the operator is one private person.
- **Category:** Social Networking. **Support URL:** `https://your-timeline.net/support`
  (a public page, built for this). **Privacy Policy URL:** `https://your-timeline.net/privacy`.
- **App Privacy ("nutrition label")**: there's **no tracking**, and every data type
  is **linked to the user** and used **only for App Functionality**. The types are
  Name, Email Address, Photos, Emails or Text Messages (in-app messages), Other
  User Content (posts, comments, bio) and User ID. There are no analytics or
  crash SDKs to declare. If one is ever added, this label has to change in the
  same release.
- **App Review sign-in** uses the isolated `create_review_account` account
  described under *Going external* below. It's never a real person's account.
- **Screenshots**: iPhone only (`supportsTablet: false`), at the 6.9" size.
  Take them from the **local `seed_demo` world**, never from production. A
  screenshot of real friends' posts would publish their data.

## Android (Phase 10)

Same codebase, same `eas build`, different distribution. The mental model above
(JS-only vs native) applies unchanged.

### One-time setup — already done, do not redo

- **Package name** — `net.yourtimeline.app`, matching the iOS bundle id.
  **Permanent** once published to Play.
- **Upload keystore** — generated *in the cloud* by EAS on the first Android
  build and stored there. Unlike iOS, this needed no interactive login: EAS
  detected no local `keytool` and made one itself, so the interactive-TTY gotcha
  above does **not** apply to Android builds.
- **Firebase project `timeline-e428d`** — Cloud Messaging only. Analytics
  deliberately off: it's a third-party tracker, which cuts across the
  privacy-first principle in `SHARED.md`.
- **`google-services.json`** — committed at `mobile/google-services.json` and
  referenced by `app.json`'s `android.googleServicesFile`. **Committing it is
  deliberate**: it ships inside every APK, so anyone with the app already has it,
  and keeping it out of the repo would buy no security while costing an
  `app.config.js` to read it from an env var. It cannot send push — that needs
  the service-account key, which is *not* in the repo and never should be.
- **FCM v1 service account key** — uploaded to EAS (dashboard → project →
  Credentials → Android → the application identifier → **Service Credentials**).
  Note it's on the *identifier's own page*, not the list. Rotate by generating a
  new key in Firebase → Project settings → Service accounts and re-uploading;
  delete the downloaded file afterwards, it's a live credential.

Everything Firebase's "Add the Firebase SDK" page tells you to paste into Gradle
is **already handled** by Expo's config plugin — it injects the
`com.google.gms:google-services` classpath, applies the plugin, and copies the
JSON into `android/app/`. Don't hand-edit `mobile/android/`: it's generated and
gitignored, so `expo prebuild` will wipe your changes.

### Two distribution channels, and when to use each

| | EAS internal distribution | Play internal testing |
|---|---|---|
| Cost | free | $25 one-off |
| Install | link/QR → "install unknown apps" warning | normal Play Store install |
| Review | none | none (internal track only) |
| Updates | manual re-install | automatic |
| Blocked by | nothing | **device verification** (see below) |

**Use the APK for the development loop and for testing before Play is set up.**
It is a genuine channel — friends can install and use the app today. The Play
track is what you want for the settled beta, because it's the only option where a
non-technical relative's experience is the ordinary one.

### Build a shareable APK

```bash
cd mobile
eas build --profile preview --platform android
```

- The `preview` profile sets `android.buildType: "apk"`; `distribution:
  "internal"` gives a download page with a link and QR code. Send either.
- **Check what backend it points at.** `mobile/.env` is gitignored, so it is
  **not** uploaded to EAS and the build falls back to `api.ts`'s default,
  `https://your-timeline.net`. That's what you want for a tester — but it means a
  local `.env` pointing at `10.0.2.2` will *not* leak into a shared build, and
  equally that you cannot point a shared build at a local Django.
- Testers still need an account, and **sign-ups remain admin-approved**. Handing
  someone an APK grants them nothing until you approve them in Django admin.
  That's what makes an open install link safe here.

### Play Store (when the device check is done)

```bash
eas build --profile production --platform android   # AAB, not APK
eas submit --platform android --profile production --latest
```

- `production` builds an **AAB**, which is what Play requires; `autoIncrement`
  handles the versionCode.
- **The first upload must be done by hand** in the Play Console — `eas submit`
  can only target an app record that already has a release.
- `eas submit` needs a **Google Play Developer API** service-account key, which
  is a *different* key from the FCM one. Two service accounts, two consoles;
  they get confused constantly.
- **Play App Signing** re-signs with Google's key, so a lost upload key is
  recoverable. Back the upload keystore up anyway:
  `eas credentials --platform android` can export it — store it with the other
  deploy secrets (see [`backup-restore.md`](backup-restore.md)), never the repo.

**Check the permissions in the merged *release* manifest before the first
upload**, not the one `expo prebuild` writes. Play flags sensitive permissions at
review, and three of ours are only *removals* — `RECORD_AUDIO` (from
`microphonePermission: false`), `SYSTEM_ALERT_WINDOW` (from
`android.blockedPermissions`, #220 §3) and `READ_MEDIA_VISUAL_USER_SELECTED`
(also `blockedPermissions`: `expo-media-library` declares it, and saving a photo
needs no read access — see feed-and-posts.md, #396). In
`android/app/src/main/AndroidManifest.xml` all three appear as
`<uses-permission … tools:node="remove"/>`, which reads at a glance exactly like
requesting them. The merged manifest is where they're actually gone. No
`READ_MEDIA_IMAGES`/`_VIDEO`/`_AUDIO` should appear at all.

`mobile/android` is **gitignored and generated**, so it may not exist — and if
you normally build through EAS it won't. Nothing here is on `PATH` by default
either. Full sequence from a clean checkout:

```bash
cd mobile
npx expo prebuild --platform android --no-install   # if android/ isn't there

export ANDROID_HOME=/opt/homebrew/share/android-commandlinetools
export JAVA_HOME="/Applications/Android Studio.app/Contents/jbr/Contents/Home"
export PATH="$JAVA_HOME/bin:$PATH"

cd android && ./gradlew :app:processReleaseMainManifest
grep android.permission \
  app/build/intermediates/merged_manifest/release/processReleaseMainManifest/AndroidManifest.xml
```

**Grep for `android.permission`, not `uses-permission`.** AGP pretty-prints the
merged file and puts `android:name` on its *own line* whenever the element
carries a second attribute — so `grep uses-permission` prints a bare
`<uses-permission` for `READ_EXTERNAL_STORAGE` and `WRITE_EXTERNAL_STORAGE` and
would hide any sensitive permission that arrived with a `maxSdkVersion`,
`usesPermissionFlags` or `tools:` attribute. A check that can't see the thing it
exists to catch is worse than no check.

`SYSTEM_ALERT_WINDOW` ("draw over other apps") is worth knowing about because it
arrives *by default* — it's in Expo's own manifest template, under a literal
"OPTIONAL PERMISSIONS, REMOVE WHATEVER YOU DO NOT NEED" comment
(`@expo/config-plugins`), so it is not attributable to any dependency we chose
and nothing warns you.

**The debug manifest still declares it, and the debug *merged* manifest keeps
it** — verified with `:app:processDebugMainManifest`, not assumed. The debug
build-type manifest is higher priority than `main`, so it wins over the removal
marker. That's the outcome we want: it's React Native's dev overlay (redbox, perf
monitor) and it never reaches Play. Worth re-checking if the block ever moves
from `blockedPermissions` to something hand-written in `main`.

**Device verification** gates a *personal* Play account: Google requires the
**Play Console mobile app on a non-rooted physical Android device** running
Android 10+, signed in as the account owner. An emulator will not do — this is
the one step in the whole phase that needs real hardware, and it takes under a
minute on a borrowed phone. Note the widely-cited "12 testers for 14 days" rule
is *not* relevant: it gates **production** access via **closed** testing, and a
friends-and-family beta lives on the internal track indefinitely.

### Local development build

```bash
cd mobile && npx expo run:android      # dev build onto a running emulator
```

Four things that cost time the first time:

- **The first build downloads the ~2.4 GB Android NDK** (reanimated and worklets
  compile C++ from source) plus whichever Build-Tools the pinned AGP wants —
  budget ~30 minutes and a few GB. Later builds are minutes; JS-only changes
  hot-reload and rebuild nothing.
- **The emulator reaches your Mac at `10.0.2.2`**, never `localhost` — and that
  host must also be in Django's `DJANGO_ALLOWED_HOSTS` or every request comes
  back **400 DisallowedHost**. See the comments in `mobile/.env`.
- **`adb reverse tcp:8081 tcp:8081`** is the reliable way to point the dev client
  at Metro, especially behind a VPN, which otherwise breaks the LAN-IP URL Expo
  prints.
- **Use a Google Play system image** for the AVD. It's required for FCM, and it
  is what makes Android push testable with no phone at all — see
  [`reference/notifications.md`](reference/notifications.md).

## Icon / splash / other asset changes

The app **icon** and **launch (splash) screen** are the brand mark from the web
header (`frontend/src/components/Layout.jsx`): the timeline **spine**
(`--color-spine #DED9CF`) + emerald **now-dot** (`--color-accent #1C8A6A`) on the
warm surface (`#FBFAF7`).

- **Icon** — a single full-bleed **1024×1024 PNG** at
  `mobile/assets/images/icon.png`, referenced by `app.json`'s top-level `icon`.
  There is **no `ios.icon` override** (an earlier stock `expo.icon` bundle was
  removed) — iOS generates every size from the one PNG at build time. iOS masks
  the corners itself, so the PNG is a full square with no rounded corners.
- **Splash** — `mobile/assets/images/splash-icon.png` (the mark, transparent
  background), shown centred on `app.json`'s splash `backgroundColor` (`#fbfaf7`).
- **Android has three more, and they are not interchangeable** — the notification
  icon and the two adaptive-icon layers each have their own geometry rules, and
  using one in another's slot is a bug you only see on a device (#171).
  `node mobile/scripts/generate-icons.mjs` regenerates all three; the rules are in
  *The icons* in [`reference/mobile-app.md`](reference/mobile-app.md), and
  `mobile/src/__tests__/appIcons.test.ts` fails if an asset stops obeying them.
- **Regenerating the iOS icon + splash** — these two are authored artwork, not
  generated: the mark is rendered from SVG to PNG with `@resvg/resvg-js` (a
  scratch script; see the icon commit / PR #136 for the exact geometry: spine +
  dot ratios copied faithfully from the web mark's `viewBox`).
- Icon/splash are **native changes** → they need a full rebuild + resubmit (they
  can't ship OTA).

## Follow-on (planned, not built): OTA continuous deployment

[`reference/mobile-app.md`](reference/mobile-app.md) ("Not built: OTA updates")
plans wiring **EAS Update** so JS-only changes reach
installed phones on merge to `main`, mirroring the web's continuous deploy — with
`runtimeVersion: fingerprint` gating, update code-signing, and native changes kept
as a deliberate rebuild. Until then, use the binary route above for everything.

## Quick reference

| Thing | Value |
|---|---|
| EAS project | `@sam-apples-team/timeline` |
| Bundle id | `net.yourtimeline.app` |
| ASC app name / App ID | YourTimeLine / `6794099197` |
| ASC API key (submit) | `A2RQD86VPP` (App Manager, on EAS) |
| Internal group | Family and Friends |
| Build | `eas build --profile production --platform ios` |
| Submit | `eas submit --platform ios --profile production --latest` |
| Login needed? | iOS: only first-time cred setup — run in a **real Terminal**, not `!`. Android: never (EAS makes the keystore itself) |
| Android package | `net.yourtimeline.app` |
| Firebase project | `timeline-e428d` (Cloud Messaging only) |
| Android APK | `eas build --profile preview --platform android` |
| Android Play build | `eas build --profile production --platform android` (AAB) |

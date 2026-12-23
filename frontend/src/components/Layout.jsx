import { Link, NavLink, Outlet } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import { api, CONVERSATION_LIST_POLL_MS } from "../api.js";
import { useMediaQuery } from "../hooks.js";
import { useMessaging } from "../messaging.jsx";
import { useGroupsDrawer } from "../groups-drawer.jsx";
import MessagesDrawer from "./MessagesDrawer.jsx";
import GroupsDrawer from "./GroupsDrawer.jsx";
import {
  RouteErrorBoundary,
  PanelErrorBoundary,
  NavErrorBoundary,
} from "./ErrorBoundary.jsx";
import NavUserMenu from "./NavUserMenu.jsx";
import ActivityCenter from "./ActivityCenter.jsx";
import NavBadge from "./NavBadge.jsx";

// The app shell: a top nav plus whichever page is active (<Outlet />).
//
// As of Phase 3 the feed, profiles and people list each fetch their own data
// from the real API (via TanStack Query), so Layout no longer owns any posts
// state — it just provides the chrome and the logged-in user's nav links.
export default function Layout() {
  const messaging = useMessaging();
  const groupsDrawer = useGroupsDrawer();

  // The two companion drawers are 400px each, docked to opposite edges. Below
  // 800px there isn't room for both at once (2 × 400px), so they'd overlap in
  // the middle — and below 640px each is full-width, hiding the other entirely.
  // So on a narrow viewport, opening one closes the other; on a wide one (a
  // laptop) both can sit side-by-side. We only close the *other* drawer when a
  // toggle is about to *open* its own, never when it's closing.
  const tooNarrowForBoth = useMediaQuery("(max-width: 799px)");

  // Opening Groups on a narrow viewport closes Messages first — and Messages
  // can now refuse, while a panel inside it has a write out (#258). Take that
  // refusal seriously rather than opening anyway: below 640px the groups drawer
  // is full-width and portalled after this one, so it would sit *on top of* the
  // message the refusal exists to show — swapping a destroyed error for a hidden
  // one, which is the same family's other spelling (#253). The Groups button
  // holds for the length of that request instead.
  function toggleGroups() {
    if (tooNarrowForBoth && !groupsDrawer.isOpen && !messaging.close()) return;
    groupsDrawer.toggle();
  }

  function toggleMessages() {
    if (tooNarrowForBoth && !messaging.isOpen) groupsDrawer.close();
    messaging.toggle();
  }

  // Both holds above are shown, not just enforced. A nav button that quietly
  // does nothing reads as broken — the same reason the drawer's own ✕ is
  // disabled rather than ignored while a write is out (#258).
  const heldByMessagesWrite =
    messaging.isWriting && tooNarrowForBoth && !groupsDrawer.isOpen;

  // Connection requests and group invitations no longer carry their own nav
  // badges: as of Phase 8 they generate notifications and surface in the unified
  // activity centre (the bell), so "someone needs your attention" lives in one
  // place. The People "Requests" tab and the group-invites inbox still hold the
  // action lists — they just don't own a nav badge anymore.

  // Total unread messages, for the nav badge. Polled (no WebSockets yet — see
  // the Phase 5 doc) so it stays roughly current without the user reloading.
  // Shares the ["unreadMessages"] key so opening a thread can refresh it.
  const { data: unreadData } = useQuery({
    queryKey: ["unreadMessages"],
    queryFn: api.getUnreadMessageCount,
    refetchInterval: CONVERSATION_LIST_POLL_MS,
  });
  const unreadMessages = unreadData?.count ?? 0;

  // Nav items collapse to icons on a phone (below `sm`) and expand to labelled
  // pills on wider screens. The base here holds the shared shape; each item adds
  // its icon (shown only on mobile) and text label (shown only from `sm` up).
  const stateClass = (active) =>
    active
      ? "bg-ink/[0.06] text-ink"
      : "text-ink-soft hover:bg-accent-tint hover:text-accent-deep";
  const navItemBase =
    "relative flex items-center gap-1.5 whitespace-nowrap rounded-xl p-2 text-sm font-medium tracking-tight transition sm:px-3 sm:py-1.5";
  const navLinkClass = ({ isActive }) => `${navItemBase} ${stateClass(isActive)}`;

  return (
    <div className="min-h-screen">
      <div className="mx-auto max-w-[640px] border-x border-line bg-surface">
        <header className="sticky top-0 z-10 border-b border-line bg-surface/80 backdrop-blur">
          <nav className="flex items-center justify-between gap-2 px-4 py-3.5 sm:gap-3 sm:px-5">
            <Link
              to="/"
              aria-label="TimeLine home"
              className="flex shrink-0 items-center gap-2 font-display text-xl font-bold -tracking-[0.02em] text-ink"
            >
              <svg
                width="15"
                height="19"
                viewBox="0 0 16 20"
                fill="none"
                aria-hidden="true"
              >
                <line
                  x1="8"
                  y1="2"
                  x2="8"
                  y2="18"
                  stroke="var(--color-spine)"
                  strokeWidth="2"
                  strokeLinecap="round"
                />
                <circle cx="8" cy="6" r="4" fill="var(--color-accent)" />
              </svg>
              {/* The wordmark hides on the narrowest phones so the mark alone
                  keeps the bar from overflowing; it returns from ~360px up. */}
              <span className="hidden min-[360px]:inline">TimeLine</span>
            </Link>
            <div className="flex items-center gap-0.5">
              <NavLink to="/" end aria-label="Feed" className={navLinkClass}>
                <HomeIcon className="h-5 w-5 sm:hidden" />
                <span className="hidden sm:inline">Feed</span>
              </NavLink>
              {/* People is the relationships hub: Find people + a Requests tab.
                  The pending-request signal now lives in the activity centre
                  (Phase 8), not on this link. */}
              <NavLink to="/people" aria-label="People" className={navLinkClass}>
                <PeopleIcon className="h-5 w-5 sm:hidden" />
                <span className="hidden sm:inline">People</span>
              </NavLink>
              {/* Groups is a companion panel too — the mirror of Messages,
                  docked to the left edge. The button toggles the drawer; picking
                  a group navigates the feed column to that group's timeline. */}
              <button
                type="button"
                onClick={toggleGroups}
                disabled={heldByMessagesWrite}
                aria-pressed={groupsDrawer.isOpen}
                aria-label="Groups"
                className={`${navItemBase} ${stateClass(groupsDrawer.isOpen)} disabled:opacity-45`}
              >
                <GroupsIcon className="h-5 w-5 sm:hidden" />
                <span className="hidden sm:inline">Groups</span>
              </button>
              {/* Calendar (Phase 8b): the opt-in aggregate of upcoming events
                  across your groups. Its own route, not merged into the feed. */}
              <NavLink to="/calendar" aria-label="Calendar" className={navLinkClass}>
                <CalendarIcon className="h-5 w-5 sm:hidden" />
                <span className="hidden sm:inline">Calendar</span>
              </NavLink>
              {/* Messages is a companion panel, not a page — the button toggles
                  the drawer so you keep your place in the feed. */}
              <button
                type="button"
                onClick={toggleMessages}
                // Pressing this while the drawer is open is a close, and a close
                // waits for the write inside it (#258).
                disabled={messaging.isOpen && messaging.isWriting}
                aria-pressed={messaging.isOpen}
                aria-label={
                  unreadMessages > 0
                    ? `Messages, ${unreadMessages} unread`
                    : "Messages"
                }
                className={`${navItemBase} ${stateClass(messaging.isOpen)} disabled:opacity-45`}
              >
                <MessagesIcon className="h-5 w-5 sm:hidden" />
                <span className="hidden sm:inline">Messages</span>
                {unreadMessages > 0 && <NavBadge count={unreadMessages} />}
              </button>
              {/* The unified activity centre (Phase 8): one bell for replies,
                  reactions, connection requests and group invites.

                  Boundaried, and it's the piece of chrome that most needs it:
                  it's an infinite list over server notification rows, rendered
                  above `<main>` and so outside the outlet's boundary. Without
                  this a bad notification page blanks the entire app from the
                  nav bar — the exact failure #299 is about. Same for the user
                  menu beside it, one boundary each so one can't take the
                  other. */}
              <NavErrorBoundary>
                <ActivityCenter />
              </NavErrorBoundary>
              {/* Profile, Settings, Admin and Log out — all "about me" — live
                  behind the avatar so they don't crowd the destinations. */}
              <NavErrorBoundary>
                <NavUserMenu />
              </NavErrorBoundary>
            </div>
          </nav>
        </header>

        {/* The boundary that earns its keep (#299). A render error in a page
            stops here instead of unmounting the app, so the header above and
            the footer below stay on screen and you can navigate out of it —
            the difference between a broken page and a broken app. It resets
            itself on navigation, so leaving is the recovery; "Try again"
            re-runs the failed queries for when you'd rather stay. */}
        <main>
          <RouteErrorBoundary>
            <Outlet />
          </RouteErrorBoundary>
        </main>

        {/* A quiet footer with the legal links, so the Terms and Privacy Policy
            are reachable from anywhere in the app (they're also linked from
            sign-up, before login). */}
        <footer className="border-t border-line px-5 py-4 text-center text-xs text-ink-faint">
          <Link to="/terms" className="hover:text-accent-deep hover:underline">
            Terms
          </Link>
          <span className="px-1.5">·</span>
          <Link to="/privacy" className="hover:text-accent-deep hover:underline">
            Privacy
          </Link>
        </footer>
      </div>

      {/* Both companion drawers portal to <body>, so they sit above the column
          and dock to the viewport edges regardless of the centered layout —
          groups on the left, messages on the right.

          One boundary each, and *not* the one around the outlet above: a portal
          escapes the DOM tree but not the React tree, so without these two a
          crash in a drawer would sail past `<main>`'s boundary and land on the
          root one — blanking the app from a panel. Separate boundaries also
          keep them independent of each other and of the page underneath, which
          is the same reasoning as the outlet's, one level down. */}
      <PanelErrorBoundary side="left" isOpen={groupsDrawer.isOpen}>
        <GroupsDrawer />
      </PanelErrorBoundary>
      <PanelErrorBoundary side="right" isOpen={messaging.isOpen}>
        <MessagesDrawer />
      </PanelErrorBoundary>
    </div>
  );
}

// ---- Mobile nav icons ----
// Shown only below `sm`, where the labelled pills collapse to icons. Simple
// stroke glyphs that inherit the item's text colour (so the active/hover states
// carry through). Each is aria-hidden — the accessible name is the item's label.
function HomeIcon(props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M3 10.5 12 3l9 7.5" />
      <path d="M5 9.5V20a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9.5" />
    </svg>
  );
}

function PeopleIcon(props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <circle cx="9" cy="8" r="3.2" />
      <path d="M3.5 20a5.5 5.5 0 0 1 11 0" />
      <path d="M15.5 5.1a3.2 3.2 0 0 1 0 5.8" />
      <path d="M17 14.3a5.5 5.5 0 0 1 3.5 5.7" />
    </svg>
  );
}

function GroupsIcon(props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M12 3 3 8l9 5 9-5-9-5Z" />
      <path d="M3 12.5 12 17.5l9-5" />
      <path d="M3 17 12 22l9-5" />
    </svg>
  );
}

function MessagesIcon(props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M20.5 11.5a7.5 7.5 0 0 1-7.5 7.5 7.9 7.9 0 0 1-3.5-.8L4 20l1.3-4.2A7.5 7.5 0 0 1 4.5 11.5 7.5 7.5 0 0 1 12 4a7.5 7.5 0 0 1 8.5 7.5Z" />
    </svg>
  );
}

function CalendarIcon(props) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.75"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <rect x="3.5" y="5" width="17" height="16" rx="2" />
      <path d="M3.5 9.5h17M8 3.5v3M16 3.5v3" />
    </svg>
  );
}

/**
 * Sends the user to the right place when their auth state changes, and carries
 * an invite link through login.
 *
 * Redirecting from an effect (rather than rendering one tree or the other) is
 * the pattern Expo Router documents: the router owns the URL, so pushing it
 * around keeps deep links working, including from a cold start.
 *
 * **Why the link is held.** Tap a friend's link while signed out and the redirect
 * to /login replaces it, so after logging in you'd land on the feed with no sign
 * of the person you came for.
 *
 * 🔒 It's only held if it was opened while signed out. A link that was on screen
 * when a session *ended* belonged to that person, and the next one to sign in on
 * this phone may be someone else. Memory only, so it doesn't outlive the app.
 */

import { router, usePathname, useRootNavigationState, type Href } from 'expo-router';
import { useEffect, useRef } from 'react';

import { useAuth, useOnLoginScreen } from '@/auth';

/**
 * Make `href` the only screen on the stack. `replace` alone swaps just the top
 * one, which leaves whatever was underneath a swipe away: the login screen under
 * the feed, or the last person's screens under the login.
 */
function startOverAt(href: Href): void {
  if (router.canDismiss()) router.dismissAll();
  router.replace(href);
}

export function useAuthRedirect(): void {
  const { status } = useAuth();
  // Shared with `usePushTaps`, which has to sequence itself against the redirect
  // below — one definition of "on the login screen", not two (#220 §1).
  const onLoginScreen = useOnLoginScreen();
  const pathname = usePathname();
  // The router isn't ready to navigate on the very first render; navigating
  // before it is silently does nothing.
  const navigationState = useRootNavigationState();
  const heldInvite = useRef<string | null>(null);
  const wasSignedIn = useRef(false);

  useEffect(() => {
    if (!navigationState?.key) return;
    if (status === 'loading') return;

    if (status === 'signedOut') {
      if (onLoginScreen) return;
      heldInvite.current =
        !wasSignedIn.current && pathname.startsWith('/i/') ? pathname : null;
      wasSignedIn.current = false;
      startOverAt('/login');
      return;
    }

    wasSignedIn.current = true;
    if (!onLoginScreen) return;
    const invite = heldInvite.current;
    heldInvite.current = null;
    startOverAt('/');
    // Over the feed, so Back from the profile has somewhere to go.
    if (invite) router.push(invite as Href);
  }, [status, onLoginScreen, pathname, navigationState?.key]);
}

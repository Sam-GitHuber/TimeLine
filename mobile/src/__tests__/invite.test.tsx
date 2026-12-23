/**
 * Opening somebody's invite link (`/i/<code>`), and carrying it through login.
 *
 * What's worth pinning: it opens their profile and **connects nobody**, and a
 * link is held for the person who opened it, never for whoever signs in next.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { render, screen, waitFor } from '@testing-library/react-native';
import { router, usePathname } from 'expo-router';

import InviteScreen from '@/app/i/[code]';
import { useAuth, useOnLoginScreen } from '@/auth';
import { useAuthRedirect } from '@/useAuthRedirect';

const mockRedirect = jest.fn();
jest.mock('expo-router', () => ({
  router: {
    push: jest.fn(),
    replace: jest.fn(),
    back: jest.fn(),
    canGoBack: jest.fn(),
    canDismiss: jest.fn(),
    dismissAll: jest.fn(),
  },
  usePathname: jest.fn(),
  useRootNavigationState: () => ({ key: 'root' }),
  useLocalSearchParams: () => ({ code: 'ada-code' }),
  Redirect: ({ href }: { href: string }) => {
    mockRedirect(href);
    return null;
  },
}));
jest.mock('@/auth', () => ({ useAuth: jest.fn(), useOnLoginScreen: jest.fn() }));

const mockFetch = jest.fn();
const push = router.push as jest.Mock;
const replace = router.replace as jest.Mock;

function appState(status: string, pathname: string) {
  (useAuth as jest.Mock).mockReturnValue({ status });
  (usePathname as jest.Mock).mockReturnValue(pathname);
  (useOnLoginScreen as jest.Mock).mockReturnValue(pathname === '/login');
}

function respond(body: unknown, status = 200) {
  mockFetch.mockResolvedValue({
    ok: status < 300,
    status,
    text: async () => JSON.stringify(body),
    json: async () => body,
  });
}

beforeEach(() => {
  jest.clearAllMocks();
  globalThis.fetch = mockFetch as unknown as typeof fetch;
});

describe('the invite screen', () => {
  async function open() {
    const client = new QueryClient({
      defaultOptions: { queries: { retry: false, gcTime: 0 } },
    });
    await render(
      <QueryClientProvider client={client}>
        <InviteScreen />
      </QueryClientProvider>
    );
  }

  it('opens their profile, and connects nobody', async () => {
    appState('signedIn', '/i/ada-code');
    respond({ id: 7, display_name: 'Ada Lovelace', connection_status: 'none' });
    await open();
    await waitFor(() => expect(mockRedirect).toHaveBeenCalledWith('/u/7'));
    expect(mockFetch).toHaveBeenCalledTimes(1);
    expect(String(mockFetch.mock.calls[0][0])).toContain('/api/invites/ada-code/');
    expect(mockFetch.mock.calls[0][1]?.method ?? 'GET').toBe('GET');
  });

  it('says so when the link has been reset', async () => {
    appState('signedIn', '/i/ada-code');
    respond({ detail: 'Not found.' }, 404);
    await open();
    expect(await screen.findByText('This link doesn’t work')).toBeTruthy();
    expect(mockRedirect).not.toHaveBeenCalled();
  });

  it('asks nothing of the server while signed out', async () => {
    appState('signedOut', '/i/ada-code');
    await open();
    expect(mockFetch).not.toHaveBeenCalled();
  });
});

describe('carrying a link through login', () => {
  function Gate() {
    useAuthRedirect();
    return null;
  }

  /** Move the app through these states in order. */
  async function walk(...steps: [status: string, pathname: string][]) {
    appState(...steps[0]);
    const view = await render(<Gate />);
    for (const step of steps.slice(1)) {
      appState(...step);
      await view.rerender(<Gate />);
    }
  }

  it('comes back to a link opened while signed out, from a cold start', async () => {
    await walk(
      ['loading', '/i/ada-code'],
      ['signedOut', '/i/ada-code'],
      ['signedOut', '/login'],
      ['signedIn', '/login']
    );
    expect(replace.mock.calls).toEqual([['/login'], ['/']]);
    expect(push.mock.calls).toEqual([['/i/ada-code']]);
  });

  it('comes back to a link tapped while the login screen is up', async () => {
    await walk(
      ['signedOut', '/login'],
      ['signedOut', '/i/ada-code'],
      ['signedOut', '/login'],
      ['signedIn', '/login']
    );
    expect(push.mock.calls).toEqual([['/i/ada-code']]);
  });

  it('drops a link that was open when somebody’s session ended', async () => {
    await walk(
      ['signedIn', '/i/ada-code'],
      ['signedOut', '/i/ada-code'],
      ['signedOut', '/login'],
      ['signedIn', '/login']
    );
    expect(replace).toHaveBeenLastCalledWith('/');
    expect(push).not.toHaveBeenCalled();
  });

  it('leaves nothing underneath when a session starts or ends', async () => {
    // Otherwise a swipe back from the feed shows the login screen, and one from
    // the login screen shows the last person's.
    const dismissAll = router.dismissAll as jest.Mock;
    (router.canDismiss as jest.Mock).mockReturnValue(true);
    await walk(['signedIn', '/u/7'], ['signedOut', '/u/7']);
    expect(dismissAll).toHaveBeenCalledTimes(1);
    expect(dismissAll.mock.invocationCallOrder[0]).toBeLessThan(
      replace.mock.invocationCallOrder[0]
    );
    (router.canDismiss as jest.Mock).mockReturnValue(false);
  });

  it('opens a held link once, not at every login', async () => {
    await walk(
      ['signedOut', '/i/ada-code'],
      ['signedOut', '/login'],
      ['signedIn', '/login'],
      ['signedIn', '/u/7'],
      ['signedOut', '/u/7'],
      ['signedOut', '/login'],
      ['signedIn', '/login']
    );
    expect(push).toHaveBeenCalledTimes(1);
  });
});

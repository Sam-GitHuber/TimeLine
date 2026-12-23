/**
 * The People hub screen (E1) — its three segments and the request inbox.
 *
 * What's worth pinning: each segment hits the right endpoint, tapping a row opens
 * that person's profile, finding people never offers a list to browse, and approving a request fires the approve
 * endpoint and refreshes the shared count so the badge can't go stale.
 */

import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { fireEvent, render, screen, waitFor } from '@testing-library/react-native';
import { Alert, Share } from 'react-native';

import PeopleScreen from '@/app/(tabs)/people';

const mockPush = jest.fn();
jest.mock('expo-router', () => ({
  // Read `mockPush` lazily through an arrow — the factory is hoisted above the
  // `const mockPush` line, so referencing it directly would capture undefined
  // (the trap the C4 notes describe).
  router: { push: (...args: unknown[]) => mockPush(...args) },
}));

const mockFetch = jest.fn();

function page(results: unknown[]) {
  return { count: results.length, next: null, previous: null, results };
}

function jsonResponse(body: unknown, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    text: async () => (body === null ? '' : JSON.stringify(body)),
    json: async () => body,
  };
}

const ADA = { id: 1, display_name: 'Ada Lovelace', avatar_thumb: null };
const GRACE = {
  id: 2,
  display_name: 'Grace Hopper',
  avatar_thumb: null,
  bio: '',
  connection_status: 'none',
  is_blocked: false,
};
const REQUEST = {
  id: 55,
  requester: { id: 3, display_name: 'Alan Turing', avatar_thumb: null },
  created_at: '2026-07-22T10:00:00Z',
};

/**
 * Route each request to a payload by URL, so segment switches (which fire
 * different endpoints) each get the right data without ordering assumptions.
 */
function routeFetch(url: string) {
  if (url.includes('filter=connected')) return jsonResponse(page([ADA]));
  if (url.includes('users/search')) return jsonResponse({ results: [GRACE] });
  if (url.includes('invite-link')) return jsonResponse({ code: 'my-code' });
  if (url.includes('connection-requests')) return jsonResponse(page([REQUEST]));
  return jsonResponse(null, 204);
}

async function renderPeople() {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { gcTime: 0 },
    },
  });
  const invalidate = jest.spyOn(queryClient, 'invalidateQueries');
  await render(
    <QueryClientProvider client={queryClient}>
      <PeopleScreen />
    </QueryClientProvider>
  );
  return { invalidate };
}

beforeEach(() => {
  mockFetch.mockReset();
  mockFetch.mockImplementation((url: string) => Promise.resolve(routeFetch(url)));
  globalThis.fetch = mockFetch as unknown as typeof fetch;
  mockPush.mockClear();
});

it('opens on Connections and lists people you are connected with', async () => {
  await renderPeople();
  expect(await screen.findByText('Ada Lovelace')).toBeTruthy();
  expect(
    mockFetch.mock.calls.some(([url]) => String(url).includes('filter=connected'))
  ).toBe(true);
});

it('taps a connection row through to their profile', async () => {
  await renderPeople();
  fireEvent.press(await screen.findByText('Ada Lovelace'));
  expect(mockPush).toHaveBeenCalledWith('/u/1');
});

async function openFindPeople() {
  await renderPeople();
  await screen.findByText('Ada Lovelace');
  await fireEvent.press(screen.getByText('Find people'));
}

const searches = () =>
  mockFetch.mock.calls.map(([url]) => String(url)).filter((url) => url.includes('search'));

it('finds someone by full name, with Connect beside them', async () => {
  await openFindPeople();
  await fireEvent.changeText(
    screen.getByLabelText('First and last name'),
    '  Grace   Hopper '
  );
  await fireEvent.press(screen.getByText('Search'));

  expect(await screen.findByText('Grace Hopper')).toBeTruthy();
  expect(screen.getByText('Connect')).toBeTruthy();
  expect(searches()).toEqual([expect.stringContaining('?q=Grace%20Hopper')]);
});

it('searches for what the keyboard submitted, not a letter behind', async () => {
  await openFindPeople();
  const input = screen.getByLabelText('First and last name');
  await fireEvent.changeText(input, 'Grace Hoppe');
  await fireEvent(input, 'submitEditing', { nativeEvent: { text: 'Grace Hopper' } });

  expect(await screen.findByText('Grace Hopper')).toBeTruthy();
  expect(searches()).toEqual([expect.stringContaining('?q=Grace%20Hopper')]);
});

it('asks for both names rather than searching on one', async () => {
  await openFindPeople();
  await fireEvent.changeText(screen.getByLabelText('First and last name'), 'Grace');
  await fireEvent.press(screen.getByText('Search'));

  expect(screen.getByText('Enter their first and last name.')).toBeTruthy();
  expect(searches()).toEqual([]);
});

it('shares your link', async () => {
  const share = jest.spyOn(Share, 'share').mockResolvedValue({ action: 'sharedAction' });
  await openFindPeople();
  expect(await screen.findByLabelText('Your QR code')).toBeTruthy();
  await fireEvent.press(screen.getByText('Share link'));
  expect(share).toHaveBeenCalledWith({
    message: expect.stringMatching(/^https?:\/\/.+\/i\/my-code$/),
  });
  share.mockRestore();
});

it('resets your link only once you confirm', async () => {
  const alert = jest.spyOn(Alert, 'alert').mockImplementation(() => {});
  await openFindPeople();
  await fireEvent.press(await screen.findByText('Reset link'));
  const posts = () =>
    mockFetch.mock.calls.filter(([, init]) => init?.method === 'POST');
  expect(posts()).toEqual([]);

  mockFetch.mockImplementation(async () => jsonResponse({ code: 'new-code' }));
  const buttons = alert.mock.calls[0][2]!;
  buttons.find((button) => button.text === 'Get a new link')!.onPress!();
  expect(await screen.findByText(/\/i\/new-code$/)).toBeTruthy();
  expect(posts()).toHaveLength(1);
  alert.mockRestore();
});

it('shows incoming requests and approves one, refreshing the shared count', async () => {
  const { invalidate } = await renderPeople();
  await screen.findByText('Ada Lovelace');

  fireEvent.press(screen.getByText('Requests'));
  expect(await screen.findByText('Alan Turing')).toBeTruthy();

  fireEvent.press(screen.getByLabelText('Approve Alan Turing'));

  await waitFor(() =>
    expect(
      mockFetch.mock.calls.some(
        ([url, init]) =>
          String(url).includes('/connection-requests/55/approve/') &&
          init.method === 'POST'
      )
    ).toBe(true)
  );
  // The badge/count query is invalidated so it can't linger stale.
  await waitFor(() =>
    expect(invalidate).toHaveBeenCalledWith({ queryKey: ['connectionRequests'] })
  );
});

/**
 * Issue #239 — **the write had no error path, and the list's did not stand in
 * for one.**
 *
 * `onSuccess` is the only place an invalidation runs, so a request the other
 * person had since withdrawn answered 404 and the row stayed exactly where it
 * was. Nothing appeared. It reads as a broken button — and on the approve path
 * you walk away believing you're connected to someone you aren't, wondering
 * later why their posts never reach your feed.
 *
 * The row staying put is asserted on purpose: it is still the right behaviour,
 * and it is what made the silence invisible.
 */
it('says so when approving a request is refused', async () => {
  const alert = jest.spyOn(Alert, 'alert').mockImplementation(() => {});
  await renderPeople();
  await screen.findByText('Ada Lovelace');
  fireEvent.press(screen.getByText('Requests'));
  await screen.findByText('Alan Turing');

  mockFetch.mockImplementation(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    return jsonResponse({ detail: 'That request is no longer pending.' }, 404);
  });
  fireEvent.press(screen.getByLabelText('Approve Alan Turing'));

  await waitFor(() =>
    expect(alert).toHaveBeenCalledWith(
      'Couldn’t approve that request',
      'That request is no longer pending.'
    )
  );
  expect(screen.getByText('Alan Turing')).toBeTruthy();
  alert.mockRestore();
});

it('names the decision when a reject is refused with nothing readable', async () => {
  const alert = jest.spyOn(Alert, 'alert').mockImplementation(() => {});
  await renderPeople();
  await screen.findByText('Ada Lovelace');
  fireEvent.press(screen.getByText('Requests'));
  await screen.findByText('Alan Turing');

  // A 500 with no DRF body: `serverMessage` has nothing of the server's to
  // prefer, so our own sentence has to be the one that shows. Which of the two
  // decisions failed lives in the title (connections.md).
  mockFetch.mockImplementation(async () => {
    await new Promise((resolve) => setTimeout(resolve, 0));
    return jsonResponse(null, 500);
  });
  fireEvent.press(screen.getByLabelText('Reject Alan Turing'));

  await waitFor(() =>
    expect(alert).toHaveBeenCalledWith(
      'Couldn’t reject that request',
      'Something went wrong — try again in a moment.'
    )
  );
  alert.mockRestore();
});

it('offers a retry on a load error and recovers when tapped', async () => {
  // The first connections fetch fails; the retry succeeds. Keyed on the URL so
  // the badge request (which also fires on mount) isn't the one that fails.
  let connectedAttempts = 0;
  mockFetch.mockImplementation((url: string) => {
    if (url.includes('filter=connected')) {
      connectedAttempts += 1;
      if (connectedAttempts === 1) return Promise.reject(new Error('offline'));
    }
    return Promise.resolve(routeFetch(url));
  });

  await renderPeople();

  fireEvent.press(await screen.findByText('Try again'));

  // The retry re-fetches and the connection now renders.
  expect(await screen.findByText('Ada Lovelace')).toBeTruthy();
});

it('rejects a request via the reject endpoint', async () => {
  await renderPeople();
  await screen.findByText('Ada Lovelace');

  fireEvent.press(screen.getByText('Requests'));
  fireEvent.press(await screen.findByLabelText('Reject Alan Turing'));

  await waitFor(() =>
    expect(
      mockFetch.mock.calls.some(
        ([url, init]) =>
          String(url).includes('/connection-requests/55/reject/') &&
          init.method === 'POST'
      )
    ).toBe(true)
  );
});

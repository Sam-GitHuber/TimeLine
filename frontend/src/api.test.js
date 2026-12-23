import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { api } from "./api.js";

// These tests exercise the REAL api module (not a mock) against a stubbed
// fetch + real document.cookie, so the cookie-parsing and CSRF-header wiring
// that every other test mocks away is actually covered. A regression in
// getCookie or the X-CSRFToken header name would break logout/posting in the
// browser while passing all the mocked suites — this is the safety net.

function stubFetch({ ok = true, status = 200, body = "" } = {}) {
  const fn = vi.fn().mockResolvedValue({ ok, status, text: async () => body });
  vi.stubGlobal("fetch", fn);
  return fn;
}

beforeEach(() => {
  // Clear the csrftoken cookie so each test controls it explicitly.
  document.cookie = "csrftoken=; expires=Thu, 01 Jan 1970 00:00:00 GMT; path=/";
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("api CSRF + fetch wiring", () => {
  it("attaches X-CSRFToken (read from the cookie) on mutating requests", async () => {
    document.cookie = "csrftoken=tok-123";
    const fetchMock = stubFetch({ body: JSON.stringify({ detail: "ok" }) });

    await api.logout();

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/auth/logout/");
    expect(opts.method).toBe("POST");
    expect(opts.credentials).toBe("include");
    expect(opts.headers["X-CSRFToken"]).toBe("tok-123");
  });

  it("omits the CSRF header when there is no csrftoken cookie", async () => {
    const fetchMock = stubFetch({ body: "{}" });

    await api.logout();

    const [, opts] = fetchMock.mock.calls[0];
    expect("X-CSRFToken" in opts.headers).toBe(false);
  });

  it("does not attach the CSRF header on GET requests", async () => {
    document.cookie = "csrftoken=tok-123";
    const fetchMock = stubFetch({ body: JSON.stringify({ pk: 1 }) });

    await api.getCurrentUser();

    const [, opts] = fetchMock.mock.calls[0];
    expect(opts.method).toBe("GET");
    expect("X-CSRFToken" in opts.headers).toBe(false);
  });

  it("sends a JSON body + credentials on login", async () => {
    document.cookie = "csrftoken=tok-9";
    const fetchMock = stubFetch({ body: JSON.stringify({ user: {} }) });

    await api.login("a@b.com", "pw");

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/auth/login/");
    expect(opts.credentials).toBe("include");
    expect(opts.headers["Content-Type"]).toBe("application/json");
    expect(opts.headers["X-CSRFToken"]).toBe("tok-9");
    expect(JSON.parse(opts.body)).toEqual({ email: "a@b.com", password: "pw" });
  });

  it("register sends matching password1/password2 and no auth-token handling", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ detail: "pending" }) });

    await api.register("new@b.com", "pw123456", "New", "Member", true, "answer");

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/auth/registration/");
    expect(JSON.parse(opts.body)).toEqual({
      email: "new@b.com",
      password1: "pw123456",
      password2: "pw123456",
      first_name: "New",
      last_name: "Member",
      accept_terms: true,
      altcha: "answer",
    });
  });

  it("verifyEmail POSTs the email + code", async () => {
    document.cookie = "csrftoken=tok-v";
    const fetchMock = stubFetch({ body: JSON.stringify({ detail: "verified" }) });

    await api.verifyEmail("new@b.com", "048213");

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/auth/verify-email/");
    expect(opts.method).toBe("POST");
    expect(opts.headers["X-CSRFToken"]).toBe("tok-v");
    expect(JSON.parse(opts.body)).toEqual({
      email: "new@b.com",
      code: "048213",
    });
  });

  it("resendVerification POSTs just the email", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ detail: "sent" }) });

    await api.resendVerification("new@b.com");

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/auth/resend-verification/");
    expect(opts.method).toBe("POST");
    expect(JSON.parse(opts.body)).toEqual({ email: "new@b.com" });
  });

  it("createPost POSTs the text with a CSRF header", async () => {
    document.cookie = "csrftoken=tok-p";
    const fetchMock = stubFetch({ body: JSON.stringify({ id: 1 }) });

    await api.createPost("hello world");

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/posts/");
    expect(opts.method).toBe("POST");
    expect(opts.headers["X-CSRFToken"]).toBe("tok-p");
    expect(JSON.parse(opts.body)).toEqual({ text: "hello world" });
  });

  it("connect POSTs and disconnect DELETEs the same user URL", async () => {
    document.cookie = "csrftoken=tok-f";
    const fetchMock = stubFetch({ body: "{}" });

    await api.connect(7);
    await api.disconnect(7);

    const [connectUrl, connectOpts] = fetchMock.mock.calls[0];
    const [disconnectUrl, disconnectOpts] = fetchMock.mock.calls[1];
    expect(connectUrl).toContain("/api/users/7/connect/");
    expect(connectOpts.method).toBe("POST");
    expect(disconnectUrl).toContain("/api/users/7/connect/");
    expect(disconnectOpts.method).toBe("DELETE");
  });

  it("addComment POSTs text (and parent for a reply) to the post's comments", async () => {
    document.cookie = "csrftoken=tok-c";
    const fetchMock = stubFetch({ body: "{}" });

    await api.addComment({ postId: 5 }, { text: "top-level" });
    await api.addComment({ postId: 5 }, { text: "a reply", parent: 42 });

    const [topUrl, topOpts] = fetchMock.mock.calls[0];
    expect(topUrl).toContain("/api/posts/5/comments/");
    expect(topOpts.method).toBe("POST");
    expect(JSON.parse(topOpts.body)).toEqual({ text: "top-level" });

    const [, replyOpts] = fetchMock.mock.calls[1];
    expect(JSON.parse(replyOpts.body)).toEqual({ text: "a reply", parent: 42 });
  });

  it("routes a comment thread to the post or the event that owns it", async () => {
    document.cookie = "csrftoken=tok-c";
    const fetchMock = stubFetch({ body: "[]" });

    await api.getComments({ postId: 5 });
    await api.getComments({ eventId: 5 });
    await api.addComment({ eventId: 9 }, { text: "on the event" });

    expect(fetchMock.mock.calls[0][0]).toContain("/api/posts/5/comments/");
    // The same id, a different thread — the two spaces are separate.
    expect(fetchMock.mock.calls[1][0]).toContain("/api/events/5/comments/");
    expect(fetchMock.mock.calls[2][0]).toContain("/api/events/9/comments/");
  });

  it("refuses to build a comment URL with no target", async () => {
    // Both ids arrive as optional props, so "neither was passed" is reachable;
    // left alone it builds `/api/posts/undefined/comments/`, which 404s and
    // surfaces as a mystery "couldn't load comments".
    expect(() => api.getComments({})).toThrow(/postId or an eventId/);
  });

  it("getPage strips the origin from a DRF `next` URL", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ results: [] }) });

    await api.getPage("http://localhost:8000/api/feed/?page=2");

    const [url, opts] = fetchMock.mock.calls[0];
    // Called with the same absolute URL (BASE_URL + path), method GET.
    expect(url).toBe("http://localhost:8000/api/feed/?page=2");
    expect(opts.method ?? "GET").toBe("GET");
  });

  it("getPage rebases a `next` URL whose origin differs from BASE_URL", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ results: [] }) });

    // Behind a proxy / on a separate API domain, DRF builds `next` from a host
    // that isn't BASE_URL. getPage must keep only path+query and rebase onto
    // BASE_URL, not fetch the foreign origin (or a malformed concatenation).
    await api.getPage("https://api.example.com/api/feed/?page=3");

    const [url] = fetchMock.mock.calls[0];
    expect(url).toBe("http://localhost:8000/api/feed/?page=3");
  });

  it("createGroupChat POSTs participant_ids/title/group_id", async () => {
    document.cookie = "csrftoken=tok-g";
    const fetchMock = stubFetch({ body: JSON.stringify({ id: 7 }) });

    await api.createGroupChat({
      participantIds: [1, 2],
      title: "Trip",
      groupId: 3,
    });

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/conversations/");
    expect(opts.method).toBe("POST");
    expect(JSON.parse(opts.body)).toEqual({
      participant_ids: [1, 2],
      title: "Trip",
      group_id: 3,
    });
  });

  it("createGroupChat omits group_id when none is given", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ id: 8 }) });

    await api.createGroupChat({ participantIds: [1, 2] });

    const [, opts] = fetchMock.mock.calls[0];
    expect(JSON.parse(opts.body)).toEqual({
      participant_ids: [1, 2],
      title: "",
    });
  });

  it("addParticipants POSTs user_ids to the conversation's participants endpoint", async () => {
    const fetchMock = stubFetch({ body: "{}" });

    await api.addParticipants(9, [4, 5]);

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/conversations/9/participants/");
    expect(opts.method).toBe("POST");
    expect(JSON.parse(opts.body)).toEqual({ user_ids: [4, 5] });
  });

  it("leaveConversation POSTs to the conversation's leave endpoint", async () => {
    const fetchMock = stubFetch({ body: "{}" });

    await api.leaveConversation(9);

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/conversations/9/leave/");
    expect(opts.method).toBe("POST");
  });

  it("getDisconnectImpact GETs the user's disconnect-impact endpoint", async () => {
    const fetchMock = stubFetch({ body: JSON.stringify({ conversations: [] }) });

    await api.getDisconnectImpact(6);

    const [url, opts] = fetchMock.mock.calls[0];
    expect(url).toContain("/api/users/6/disconnect-impact/");
    expect(opts.method ?? "GET").toBe("GET");
  });

  it("throws with the backend's error message on a non-OK response", async () => {
    stubFetch({
      ok: false,
      status: 400,
      body: JSON.stringify({
        non_field_errors: ["Unable to log in with provided credentials."],
      }),
    });

    await expect(api.login("a@b.com", "wrong")).rejects.toThrow(
      /unable to log in/i
    );
  });

  it("flags the server's own words as such, and its own stand-in as not", async () => {
    stubFetch({
      ok: false,
      status: 403,
      body: JSON.stringify({ detail: "You can’t message this person." }),
    });
    await expect(api.openConversation(2)).rejects.toMatchObject({
      message: "You can’t message this person.",
      status: 403,
      fromServer: true,
    });

    // A 500 rendered as a Django HTML page: nothing for `firstErrorMessage` to
    // pull out, so the message below is ours and must say so.
    stubFetch({ ok: false, status: 500, body: "<html>Server Error</html>" });
    await expect(api.openConversation(2)).rejects.toMatchObject({
      message: "Request failed (500)",
      status: 500,
      fromServer: false,
    });
  });
});

// Issue #240. A network-level failure — offline, DNS, the connection dropped —
// rejects out of `fetch` itself as a bare `TypeError` carrying the *browser's*
// words. Left to propagate it defeats every `serverMessage(err, "our sentence")`
// at a call site, because a `TypeError` has a message and would be shown in
// place of the sentence written for exactly this case. So it's converted here,
// at the one place every request passes through.
describe("api network-failure handling", () => {
  function stubOfflineFetch() {
    const fn = vi.fn().mockRejectedValue(new TypeError("Failed to fetch"));
    vi.stubGlobal("fetch", fn);
    return fn;
  }

  it("turns a fetch rejection into an ApiError with a sentence of ours", async () => {
    stubOfflineFetch();

    await expect(api.createPost({ text: "hi" })).rejects.toMatchObject({
      name: "ApiError",
      // No response ever arrived, so there is no HTTP status to report.
      status: 0,
      // Ours, not the server's — which is what keeps `serverMessage` honest and
      // lets a call site show its own, more specific copy instead.
      fromServer: false,
    });
  });

  it("never lets the browser's own wording reach a caller", async () => {
    stubOfflineFetch();

    const err = await api.createPost({ text: "hi" }).catch((e) => e);

    expect(err.message).not.toMatch(/failed to fetch/i);
    expect(err.message).toMatch(/connection/i);
  });

  it("keeps the original TypeError as the cause", async () => {
    stubOfflineFetch();

    const err = await api.getCurrentUser().catch((e) => e);

    // Unreadable to a user, but the only thing that says *why* the connection
    // died when someone is debugging one of these.
    expect(err.cause).toBeInstanceOf(TypeError);
    expect(err.cause.message).toBe("Failed to fetch");
  });

  it("does not disguise a body we built wrong as a connection problem", async () => {
    // `JSON.stringify` throwing is a bug at the call site, not a dropped
    // connection. Caught by the guard it would tell someone to check a
    // connection that is fine, so the serialization happens outside it.
    const fetchMock = stubFetch({ body: "{}" });
    const circular = {};
    circular.self = circular;

    const err = await api.createPost(circular).catch((e) => e);

    expect(err).toBeInstanceOf(TypeError);
    expect(err.message).not.toMatch(/connection/i);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("still reports a reachable server's rejection as the server's", async () => {
    // The guard wraps `fetch` only. A response that arrives and is refused must
    // keep coming through the existing path, flagged `fromServer`.
    stubFetch({
      ok: false,
      status: 400,
      body: JSON.stringify({ detail: "That poll is closed." }),
    });

    await expect(api.votePoll(12, [201])).rejects.toMatchObject({
      message: "That poll is closed.",
      status: 400,
      fromServer: true,
    });
  });
});

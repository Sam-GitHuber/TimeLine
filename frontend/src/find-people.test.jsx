import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Routes, Route } from "react-router-dom";
import App from "./App.jsx";
import BlockedPeopleSection from "./components/BlockedPeopleSection.jsx";
import FindPeople from "./components/FindPeople.jsx";
import PrivacySection from "./components/PrivacySection.jsx";
import InviteLandingPage from "./pages/InviteLandingPage.jsx";
import InvitePage from "./pages/InvitePage.jsx";
import LoginPage from "./pages/LoginPage.jsx";
import * as invites from "./invites.js";
import { api } from "./api.js";
import { apiError, fakeUser, renderWithAuth, unauthoredError } from "./test-utils.jsx";

vi.mock("./api.js", () => ({
  api: {
    searchPeople: vi.fn(),
    getInviteLink: vi.fn(),
    resetInviteLink: vi.fn(),
    getInvite: vi.fn(),
    connect: vi.fn(),
    setFindableByName: vi.fn(),
    listBlockedUsers: vi.fn(),
    unblockUser: vi.fn(),
  },
}));

const ada = {
  id: 2,
  display_name: "Ada Lovelace",
  avatar_thumb: null,
  bio: "",
  connection_status: "none",
};

beforeEach(() => {
  vi.clearAllMocks();
  vi.restoreAllMocks();
  sessionStorage.clear();
  api.getInviteLink.mockResolvedValue({ code: "first-code" });
});

describe("Find people", () => {
  async function search(user, text) {
    await user.type(
      screen.getByRole("searchbox", { name: "First and last name" }),
      `${text}{Enter}`
    );
  }

  it("searches on submit and connects from the result", async () => {
    const user = userEvent.setup();
    api.searchPeople.mockResolvedValue({ results: [ada] });
    api.connect.mockResolvedValue({});
    renderWithAuth(<FindPeople />);

    await search(user, " Ada   Lovelace ");
    const connect = await screen.findByRole("button", { name: "Connect" });
    // Once, for the whole name: not once per keystroke.
    expect(api.searchPeople).toHaveBeenCalledTimes(1);
    expect(api.searchPeople).toHaveBeenCalledWith("Ada Lovelace");
    await user.click(connect);
    expect(api.connect).toHaveBeenCalledWith(2);
  });

  it("asks for both names instead of searching for one", async () => {
    const user = userEvent.setup();
    renderWithAuth(<FindPeople />);
    await search(user, "Ada");
    expect(screen.getByRole("alert")).toHaveTextContent("first and last name");
    expect(api.searchPeople).not.toHaveBeenCalled();
  });

  it("says when nobody matches, but not on the strength of a failure", async () => {
    const user = userEvent.setup();
    api.searchPeople.mockResolvedValueOnce({ results: [] });
    renderWithAuth(<FindPeople />);
    await search(user, "No Body");
    expect(await screen.findByText(/No one found called No Body/)).toBeVisible();

    api.searchPeople.mockRejectedValue(unauthoredError(500));
    await search(user, "dy");
    expect(await screen.findByRole("alert")).toHaveTextContent(/Couldn’t search/);
    expect(screen.queryByText(/No one found/)).toBeNull();
  });

  it("shows your link as a QR code, and replaces it only once confirmed", async () => {
    const user = userEvent.setup();
    api.resetInviteLink.mockResolvedValue({ code: "second-code" });
    renderWithAuth(<FindPeople />);

    expect(await screen.findByText(/\/i\/first-code$/)).toBeVisible();
    expect(screen.getByTitle("Your QR code")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Reset link" }));
    expect(api.resetInviteLink).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Get a new link" }));
    expect(await screen.findByText(/\/i\/second-code$/)).toBeVisible();
  });
});

describe("opening an invite link while logged in", () => {
  function renderInvite() {
    return renderWithAuth(
      <Routes>
        <Route path="/i/:code" element={<InvitePage />} />
        <Route path="/u/:id" element={<p>full profile</p>} />
      </Routes>,
      { route: "/i/abc" }
    );
  }

  it("shows the name and waits for you to press Connect", async () => {
    const user = userEvent.setup();
    api.getInvite.mockResolvedValue(ada);
    api.connect.mockResolvedValue({});
    renderInvite();

    expect(
      await screen.findByRole("heading", { name: "Ada Lovelace" })
    ).toBeVisible();
    expect(api.connect).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: "Connect" }));
    expect(api.connect).toHaveBeenCalledWith(2);
  });

  it.each([
    ["someone you're connected with", { ...ada, connection_status: "connected" }],
    ["your own link", { ...ada, id: fakeUser.pk }],
  ])("goes to the full profile for %s", async (_label, person) => {
    api.getInvite.mockResolvedValue(person);
    renderInvite();
    expect(await screen.findByText("full profile")).toBeVisible();
  });

  it("explains a link that has been reset", async () => {
    api.getInvite.mockRejectedValue(apiError("Not found.", 404));
    renderInvite();
    expect(await screen.findByText("This link doesn’t work")).toBeVisible();
  });
});

describe("opening an invite link while logged out", () => {
  const loggedOut = { route: "/i/abc", auth: { user: null } };

  it("uses the landing page and never asks who the link belongs to", () => {
    renderWithAuth(<App />, loggedOut);
    expect(screen.getByText("Someone wants to connect with you")).toBeVisible();
    expect(api.getInvite).not.toHaveBeenCalled();
  });

  it("comes back to the link after logging in", async () => {
    const user = userEvent.setup();
    renderWithAuth(
      <Routes>
        <Route path="/i/:code" element={<InviteLandingPage />} />
        <Route path="/login" element={<LoginPage />} />
      </Routes>,
      loggedOut
    );
    await user.click(screen.getByRole("link", { name: "Log in" }));
    await user.type(screen.getByLabelText("Email"), "a@example.com");
    await user.type(screen.getByLabelText("Password"), "pw");
    await user.click(screen.getByRole("button", { name: "Log in" }));
    expect(
      await screen.findByText("Someone wants to connect with you")
    ).toBeVisible();
  });

  it("sends an iPhone to the App Store once, not again on coming back", () => {
    vi.spyOn(invites, "isIPhone").mockReturnValue(true);
    const open = vi.spyOn(invites, "openAppStore").mockImplementation(() => {});
    renderWithAuth(<InviteLandingPage />, loggedOut).unmount();
    renderWithAuth(<InviteLandingPage />, loggedOut);
    expect(open).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("link", { name: "Get the app" })).toHaveAttribute(
      "href",
      invites.APP_STORE_URL
    );
    expect(screen.getByText(/scan the code or tap the link again/)).toBeVisible();
  });

  it("leaves other devices on the page", () => {
    const open = vi.spyOn(invites, "openAppStore").mockImplementation(() => {});
    renderWithAuth(<InviteLandingPage />, loggedOut);
    expect(open).not.toHaveBeenCalled();
    expect(screen.queryByRole("link", { name: "Get the app" })).toBeNull();
  });
});

it("lets you stop people finding you by name", async () => {
  const user = userEvent.setup();
  const refreshUser = vi.fn();
  api.setFindableByName.mockResolvedValue({});
  renderWithAuth(<PrivacySection />, { auth: { refreshUser } });
  await user.click(
    screen.getByRole("checkbox", { name: "People can find me by name" })
  );
  await waitFor(() => expect(refreshUser).toHaveBeenCalled());
  expect(api.setFindableByName).toHaveBeenCalledWith(false);
});

describe("blocked people in Settings", () => {
  const blocked = { results: [{ id: 2, display_name: "Ada Lovelace" }] };

  it("unblocks someone and takes them off the list", async () => {
    const user = userEvent.setup();
    api.listBlockedUsers
      .mockResolvedValueOnce(blocked)
      .mockResolvedValue({ results: [] });
    api.unblockUser.mockResolvedValue({});
    renderWithAuth(<BlockedPeopleSection />);
    expect(await screen.findByText("Ada Lovelace")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Unblock" }));
    expect(
      await screen.findByText("You haven’t blocked anyone.")
    ).toBeInTheDocument();
    expect(api.unblockUser).toHaveBeenCalledWith(2);
  });

  it("keeps them listed and says so when unblocking fails", async () => {
    const user = userEvent.setup();
    api.listBlockedUsers.mockResolvedValue(blocked);
    api.unblockUser.mockRejectedValue(unauthoredError());
    renderWithAuth(<BlockedPeopleSection />);
    await user.click(await screen.findByRole("button", { name: "Unblock" }));
    expect(await screen.findByRole("alert")).toHaveTextContent(
      "they’re still blocked"
    );
    expect(screen.getByText("Ada Lovelace")).toBeInTheDocument();
  });

  it("doesn’t claim nobody is blocked when the list fails to load", async () => {
    api.listBlockedUsers.mockRejectedValue(unauthoredError());
    renderWithAuth(<BlockedPeopleSection />);
    expect(
      await screen.findByText("Couldn’t load who you’ve blocked.")
    ).toBeInTheDocument();
    expect(screen.queryByText("You haven’t blocked anyone.")).toBeNull();
  });
});

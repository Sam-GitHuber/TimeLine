import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { Route, Routes } from "react-router-dom";
import { renderWithAuth, fakeUser } from "./test-utils.jsx";
import GroupActionsMenu from "./components/GroupActionsMenu.jsx";
import { ReportModal } from "./components/ReportModal.jsx";
import EventPhotos from "./components/events/EventPhotos.jsx";
import GroupInvitesPage from "./pages/GroupInvitesPage.jsx";
import ProfilePage from "./pages/ProfilePage.jsx";
import { api } from "./api.js";

vi.mock("./api.js", () => ({
  api: {
    reportContent: vi.fn(),
    getUser: vi.fn(),
    getUserPosts: vi.fn(),
    getEventPhotos: vi.fn(),
    getGroupInvites: vi.fn(),
    getDisconnectImpact: vi.fn(),
    blockUser: vi.fn(),
  },
}));

const ada = {
  id: 9, display_name: "Ada", avatar_thumb: null, bio: "",
  connection_status: "none", is_blocked: false, is_following: false,
};
const page = (results) => ({ count: results.length, next: null, results });

beforeEach(() => {
  vi.resetAllMocks();
  api.reportContent.mockResolvedValue({ id: 1 });
  api.getUser.mockResolvedValue(ada);
  api.getUserPosts.mockResolvedValue(page([]));
  api.getDisconnectImpact.mockResolvedValue({ chats: [] });
  api.blockUser.mockResolvedValue({});
});

async function send(user, choice = "Something else") {
  await user.click(await screen.findByLabelText(choice));
  await user.click(screen.getByRole("button", { name: "Send report" }));
  await screen.findByText(/thanks for letting us know/i);
}

const sent = () => api.reportContent.mock.calls[0][0];

function profile(id) {
  return renderWithAuth(
    <Routes>
      <Route path="/u/:id" element={<ProfilePage />} />
    </Routes>,
    { route: `/u/${id}` },
  );
}

describe("where you can report from", () => {
  it("a profile", async () => {
    const user = userEvent.setup();
    profile(9);
    await user.click(await screen.findByRole("button", { name: "Report" }));
    await send(user);
    expect(sent()).toMatchObject({ personId: 9, category: "other" });
  });

  it("not your own profile", async () => {
    api.getUser.mockResolvedValue({ ...ada, id: fakeUser.pk });
    profile(fakeUser.pk);
    await screen.findByRole("button", { name: "Edit profile" });
    expect(screen.queryByRole("button", { name: "Report" })).toBeNull();
  });

  it("someone else's event photo, and not your own", async () => {
    const user = userEvent.setup();
    const photo = { image: "/a.jpg", thumbnail: "/a.jpg", width: 9, height: 9 };
    api.getEventPhotos.mockResolvedValue(
      page([
        { ...photo, id: 5, uploader: ada },
        { ...photo, id: 6, uploader: { id: fakeUser.pk, display_name: "You" } },
      ]),
    );
    renderWithAuth(<EventPhotos eventId={3} onChange={() => {}} />);
    await user.click((await screen.findAllByRole("button", { name: /photo 1/i }))[0]);
    await user.click(screen.getByRole("button", { name: "Report this photo" }));
    // The arrows choose a reason here, so they mustn't turn the photo behind.
    await user.click(screen.getByLabelText("Something else"));
    await user.keyboard("{ArrowRight}");
    expect(screen.getByText("1 / 2")).toBeInTheDocument();
    await send(user);
    expect(sent().eventPhotoId).toBe(5);
    await user.click(screen.getByRole("button", { name: "Done" }));
    await user.click(screen.getByRole("button", { name: "Next photo" }));
    expect(screen.queryByRole("button", { name: "Report this photo" })).toBeNull();
  });

  it("a group's menu", async () => {
    const user = userEvent.setup();
    const onReport = vi.fn();
    renderWithAuth(<GroupActionsMenu groupId={4} onReport={onReport} />);
    await user.click(screen.getByRole("button", { name: "Group actions" }));
    await user.click(screen.getByRole("menuitem", { name: "Report group" }));
    expect(onReport).toHaveBeenCalled();
  });

  it("a group invitation", async () => {
    const user = userEvent.setup();
    api.getGroupInvites.mockResolvedValue(
      page([{ id: 1, group: { id: 4, name: "Club" }, invited_by: ada }]),
    );
    renderWithAuth(<GroupInvitesPage />);
    await user.click(await screen.findByRole("button", { name: "Report" }));
    await send(user);
    expect(sent().groupId).toBe(4);
  });
});

describe("the report dialog", () => {
  it("says to call 999 when someone may be in danger", async () => {
    const user = userEvent.setup();
    renderWithAuth(<ReportModal personId={9} onClose={() => {}} />);
    expect(screen.queryByText(/999/)).toBeNull();
    await user.click(screen.getByLabelText("A child is at risk"));
    expect(screen.getByText(/999/)).toBeInTheDocument();
    await send(user, "A child is at risk");
    expect(screen.getByText(/look at this today/i)).toBeInTheDocument();
  });

  it("offers to block them, and Escape closes only the question on top", async () => {
    const user = userEvent.setup();
    const onClose = vi.fn();
    renderWithAuth(<ReportModal postId={2} ownerId={9} onClose={onClose} />);
    await send(user);
    await user.click(await screen.findByRole("button", { name: "Block" }));
    const question = await screen.findByRole("dialog", {
      name: "Block confirmation",
    });
    await user.keyboard("{Escape}");
    expect(question).not.toBeInTheDocument();
    expect(onClose).not.toHaveBeenCalled();

    api.getUser.mockResolvedValue({ ...ada, is_blocked: true });
    await user.click(screen.getByRole("button", { name: "Block" }));
    const again = await screen.findByRole("dialog", { name: "Block confirmation" });
    await waitFor(() =>
      expect(within(again).getByRole("button", { name: "Confirm" })).toBeEnabled(),
    );
    await user.click(within(again).getByRole("button", { name: "Confirm" }));
    expect(await screen.findByText("You’ve blocked Ada.")).toBeInTheDocument();
  });
});

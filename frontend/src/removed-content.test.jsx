import { describe, it, expect, vi, beforeEach } from "vitest";
import { screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { renderWithAuth, fakeUser } from "./test-utils.jsx";
import PostCard from "./components/PostCard.jsx";
import CommentThread from "./components/CommentThread.jsx";
import RemovedSection from "./components/RemovedSection.jsx";
import { api } from "./api.js";

vi.mock("./api.js", () => ({ api: { getComments: vi.fn() } }));

const NOTICE = "We removed this. If you think that's a mistake, email us.";
const mine = { id: fakeUser.pk, display_name: "You", avatar_thumb: null };
const when = "2026-07-01T10:00:00Z";

beforeEach(() => vi.clearAllMocks());

describe("something of yours we've removed", () => {
  it("a post shows the notice and can be deleted but not edited", async () => {
    renderWithAuth(
      <PostCard
        post={{
          id: 1, author: mine, text: NOTICE, images: [], group: null,
          reactions: [], created_at: when, edited_at: null, is_removed: true,
        }}
      />,
    );
    expect(screen.getByText(NOTICE)).toHaveClass("italic");
    await userEvent.click(screen.getByRole("button", { name: "Post options" }));
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("a comment does too, with no reply", async () => {
    api.getComments.mockResolvedValue([
      {
        id: 7, author: mine, parent: null, text: NOTICE, created_at: when,
        edited_at: null, deleted_at: null, replies: [], reactions: [],
        is_removed: true,
      },
    ]);
    renderWithAuth(<CommentThread target={{ postId: 1 }} />);
    expect(await screen.findByText(NOTICE)).toHaveClass("italic");
    expect(screen.queryByRole("button", { name: "Reply" })).toBeNull();
    await userEvent.click(
      screen.getByRole("button", { name: "Comment options" }),
    );
    expect(screen.getByRole("button", { name: "Delete" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Edit" })).toBeNull();
  });

  it("settings lists the rest, and nothing when there's nothing", () => {
    const { unmount } = renderWithAuth(<RemovedSection />);
    expect(screen.queryByText("Removed")).toBeNull();
    unmount();
    renderWithAuth(<RemovedSection />, {
      auth: { user: { ...fakeUser, removed: [{ id: 3, text: NOTICE }] } },
    });
    expect(screen.getByText(NOTICE)).toBeInTheDocument();
  });
});

import { useState } from "react";
import { Link, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import Avatar from "../components/Avatar.jsx";
import ConnectButton from "../components/ConnectButton.jsx";
import FollowButton from "../components/FollowButton.jsx";
import MessageButton from "../components/MessageButton.jsx";
import BlockButton from "../components/BlockButton.jsx";
import { ReportModal } from "../components/ReportModal.jsx";
import ProfileEditForm from "../components/ProfileEditForm.jsx";
import Timeline from "../components/Timeline.jsx";
import LoadMoreButton from "../components/LoadMoreButton.jsx";
import { useInfiniteList } from "../hooks.js";
import { api } from "../api.js";
import { useAuth } from "../auth.jsx";
import { serverMessage, waitingMessage } from "../errors.js";

// A single person's page: their details plus their own posts, newest-first.
// Users are identified by numeric id in the URL (there is no username).
export default function ProfilePage() {
  const { id } = useParams();
  const userId = Number(id);
  const { user: me } = useAuth();
  const isSelf = me?.pk === userId;
  // Profile editing happens in place, right here on your own profile (issue
  // #53) — an "Edit profile" button flips the header into the inline editor.
  const [editing, setEditing] = useState(false);
  const [reporting, setReporting] = useState(false);
  // The /u/:id route doesn't remount when you move between profiles, so reset
  // the editor when the subject changes — otherwise editing your own profile
  // then returning to it would silently reopen the form. This is React's
  // "adjust state during render on prop change" pattern (cheaper than an effect,
  // no extra render): https://react.dev/learn/you-might-not-need-an-effect
  const [editingFor, setEditingFor] = useState(userId);
  if (editingFor !== userId) {
    setEditingFor(userId);
    setEditing(false);
    setReporting(false);
  }

  const userQuery = useQuery({
    queryKey: ["user", userId],
    queryFn: () => api.getUser(userId),
  });

  const postsQuery = useInfiniteList(["userPosts", userId], () =>
    api.getUserPosts(userId)
  );

  // Only a real 404 means they don't exist or you can't open their profile (the
  // server doesn't say which). A transient 5xx/network error must
  // not masquerade as that — show a retryable error instead of telling someone
  // a user who exists doesn't.
  if (userQuery.isError && userQuery.error?.status === 404) {
    return (
      <div className="px-6 py-16 text-center">
        <p className="text-lg font-medium text-ink">This profile isn’t available</p>
        <p className="mt-1 text-ink-faint">
          Search for them by name, or ask them for their link.
        </p>
        <Link
          to="/"
          className="mt-4 inline-block font-medium text-accent-deep hover:underline"
        >
          ← Back to the feed
        </Link>
      </div>
    );
  }

  const user = userQuery.data;

  // **The profile we have beats an error about refreshing it.** A failed
  // refetch keeps its data and only flips `status` to 'error', and this app
  // refetches constantly: `main.jsx` builds a bare QueryClient, so `staleTime`
  // is 0 and `refetchOnWindowFocus` is on — coming back to a tab refetches this
  // key. Reading `isError` before the data therefore replaced a fully loaded
  // profile with an error card because one background request lost a packet.
  // So the flags only get a say when there is nothing on screen to keep. The
  // 404 branch above is the exception, and stays above: deleted or out of reach
  // is a real answer about *now*, and it outranks the cached copy.
  if (!user) {
    if (userQuery.isError) {
      return (
        <div className="px-6 py-16 text-center">
          <p className="text-lg font-medium text-red-600">
            {serverMessage(userQuery.error, "Couldn't load this profile.")}
          </p>
          <button
            type="button"
            onClick={() => userQuery.refetch()}
            className="btn btn-ghost btn-sm mt-4"
          >
            Try again
          </button>
        </div>
      );
    }
    return (
      <p className="px-6 py-10 text-center text-ink-faint">
        {waitingMessage(userQuery)}
      </p>
    );
  }

  const posts = postsQuery.items;
  // Private-by-default: unless it's you or a connection, the backend returns no
  // posts, and we show a locked state explaining why.
  const canSeePosts = isSelf || user.connection_status === "connected";

  // **The posts are a second query, and it can fail on its own** (#314). The
  // header above comes from `userQuery`, so it renders fine while this one is
  // errored — and the empty state below then says "*Ada* hasn't posted yet",
  // naming a person, on the strength of a request that never arrived. `!data`
  // rather than a bare `isError` for the usual reason: a failed *page two*
  // must not take page one's posts off screen (#310/#313).
  const postsLoadFailed = postsQuery.isError && !postsQuery.data;

  return (
    <div>
      <section className="border-b border-line px-5 py-7">
        {isSelf && editing ? (
          <ProfileEditForm onDone={() => setEditing(false)} />
        ) : (
        <div className="flex items-start gap-4">
          <Avatar user={user} size="lg" />
          <div className="min-w-0 flex-1">
            <div className="flex items-start justify-between gap-4">
              <h1 className="font-display text-2xl font-bold -tracking-[0.02em] text-ink">
                {user.display_name}
              </h1>
              {/* Your own page gets an inline Edit button. Everyone else's gets
                  the connection/messaging actions — unless you've blocked them,
                  in which case the only action is to unblock. */}
              {isSelf ? (
                <button
                  type="button"
                  onClick={() => setEditing(true)}
                  className="btn btn-ghost btn-sm shrink-0"
                >
                  Edit profile
                </button>
              ) : user.is_blocked ? (
                <BlockButton
                  userId={user.id}
                  displayName={user.display_name}
                  isBlocked
                />
              ) : (
                <div className="flex shrink-0 items-center gap-2">
                  {/* Message and Follow only make sense once connected — and
                      the backend enforces the same rule for both. Follow is
                      deliberately *inside* the connected case rather than a
                      fifth connection state: it isn't a relationship, it's a
                      per-person notification preference about someone you're
                      already connected to (issue #382). */}
                  {user.connection_status === "connected" && (
                    <>
                      <MessageButton userId={user.id} />
                      <FollowButton
                        userId={user.id}
                        displayName={user.display_name}
                        isFollowing={user.is_following}
                      />
                    </>
                  )}
                  <ConnectButton
                    userId={user.id}
                    displayName={user.display_name}
                    connectionStatus={user.connection_status}
                  />
                </div>
              )}
            </div>
            {user.bio && (
              <p className="mt-2 whitespace-pre-wrap break-words text-ink-soft">
                {user.bio}
              </p>
            )}
            {/* Block and Report are quieter, secondary actions — not for your
                own page. "Unblock" is up in the actions row. */}
            {!isSelf && (
              <div className="mt-3 flex items-start gap-4">
                {!user.is_blocked && (
                  <BlockButton
                    userId={user.id}
                    displayName={user.display_name}
                    isBlocked={false}
                  />
                )}
                <button
                  type="button"
                  onClick={() => setReporting(true)}
                  className="text-sm font-medium text-ink-faint transition hover:text-red-600"
                >
                  Report
                </button>
              </div>
            )}
            {reporting && (
              <ReportModal
                personId={user.id}
                ownerId={user.id}
                onClose={() => setReporting(false)}
              />
            )}
            {user.is_blocked && (
              <p className="mt-2 text-sm text-ink-faint">
                You’ve blocked {user.display_name}. They can’t message you or see
                your posts, and you can’t see theirs.
              </p>
            )}
          </div>
        </div>
        )}
      </section>

      {!canSeePosts ? (
        <div className="px-6 py-14 text-center text-ink-faint">
          <p className="font-medium text-ink">
            {user.display_name}’s posts are private.
          </p>
          <p className="mt-1">
            {user.connection_status === "requested"
              ? "Your connection request is waiting for approval."
              : user.connection_status === "incoming"
                ? `${user.display_name} asked to connect — approve to see each other’s posts.`
                : "Connect, and once they approve you’ll see each other’s posts here."}
          </p>
        </div>
      ) : postsLoadFailed ? (
        <div className="px-6 py-14 text-center">
          <p className="font-medium text-red-600">
            {serverMessage(
              postsQuery.error,
              `Couldn’t load ${isSelf ? "your" : `${user.display_name}’s`} posts.`
            )}
          </p>
          <button
            type="button"
            onClick={() => postsQuery.refetch()}
            className="btn btn-ghost btn-sm mt-4"
          >
            Try again
          </button>
        </div>
      ) : !postsQuery.data ? (
        <p className="px-6 py-10 text-center text-ink-faint">
          {waitingMessage(postsQuery)}
        </p>
      ) : posts.length > 0 ? (
        <>
          <Timeline posts={posts} />
          <LoadMoreButton query={postsQuery} />
          {postsQuery.isError && (
            // The partial case, the shape `EventPhotos` set: a timeline that
            // stopped short is indistinguishable from one that ended, so say so
            // below the rows rather than replacing them.
            <p className="px-6 pb-6 text-center text-sm text-red-600">
              Couldn’t load any older posts.
            </p>
          )}
        </>
      ) : (
        <p className="px-6 py-14 text-center text-ink-faint">
          {user.display_name} hasn’t posted yet.
        </p>
      )}
    </div>
  );
}

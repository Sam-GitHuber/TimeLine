import { useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api.js";
import { useAuth } from "../auth.jsx";
import { serverMessage } from "../errors.js";
import Avatar from "../components/Avatar.jsx";
import CommentThread from "../components/CommentThread.jsx";
import ReactionBar from "../components/ReactionBar.jsx";
import { ReportModal } from "../components/ReportModal.jsx";
import DimensionChips from "../components/events/DimensionChips.jsx";
import DimensionEditor from "../components/events/DimensionEditor.jsx";
import EventPhotos from "../components/events/EventPhotos.jsx";
import ManageEventDialog from "../components/events/ManageEventDialog.jsx";
import PollTally from "../components/events/PollTally.jsx";
import RsvpBar from "../components/events/RsvpBar.jsx";
import { formatEventWhen, joinNames } from "../utils.js";

const EDITOR_TITLE = {
  date: { set: "Set the date", poll: "Poll on a date" },
  time: { set: "Set the time", poll: "Poll on a time" },
  location: { set: "Set the place", poll: "Poll on a place" },
  custom: { poll: "Ask the group" },
};

// The event detail page (`/g/:id/events/:eid`) — the deep-link a notification
// opens, and the organiser's control surface. The dimension chip row is the
// heart of it: the organiser lights chips up in any order (Set a value, or open
// a Poll), members see the chips as status and vote/RSVP below.
export default function EventPage() {
  const { id, eid } = useParams();
  const groupId = Number(id);
  const eventId = Number(eid);
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  // `?comment=<id>` — the anchor an "someone replied on your event"
  // notification carries, so the thread opens at the comment that was written
  // rather than at the top of it.
  const [searchParams] = useSearchParams();
  const commentParam = searchParams.get("comment");
  const highlightCommentId = commentParam ? Number(commentParam) : null;

  // Which chip's editor is open: { dimension, mode: "set" | "poll" } or null.
  const [editing, setEditing] = useState(null);
  // The Manage dialog — co-organisers, cancel, delete (#419).
  const [managing, setManaging] = useState(false);
  const [reporting, setReporting] = useState(false);
  const { user } = useAuth();

  const eventQuery = useQuery({
    queryKey: ["event", eventId],
    queryFn: () => api.getEvent(eventId),
    retry: false,
  });

  // What an event write refreshes: the event itself, both of the group's views
  // of it (Upcoming/Past and the month grid) — and the personal `/calendar`,
  // which merges this group's events in with every other group's
  // (`PersonalCalendarView`, events.md). That last key was read by `CalendarPage`
  // and invalidated by *nothing* in `frontend/src`, so setting a date,
  // cancelling or deleting left it stale — a whole surface the write side had
  // never heard of, which is exactly how a key gets missed (#279). Mobile has
  // invalidated all four on every event write since it was built.
  //
  // The album is the fifth key, and it belongs in the same one call for the
  // same reason: adding or removing a photo moves the grid on the event page
  // *and* the previews + "+N" on every timeline entry and calendar card, which
  // ride the event payload. A photo write that named only `['eventPhotos']`
  // would leave the card beside it stating the old count — the shape of #279,
  // one surface further out.
  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["event", eventId] });
    queryClient.invalidateQueries({ queryKey: ["eventPhotos", eventId] });
    queryClient.invalidateQueries({ queryKey: ["groupEvents", groupId] });
    queryClient.invalidateQueries({ queryKey: ["groupCalendar", groupId] });
    queryClient.invalidateQueries({ queryKey: ["personalCalendar"] });
  };
  const closeAndRefresh = () => {
    setEditing(null);
    invalidate();
  };

  // Handed to RsvpBar as `mutateAsync` for the same reason as voting: the guests
  // and note are typed into that component, so a rejection has to reach it to be
  // said out loud (issue #229). Nothing here renders `rsvp.isError`.
  const rsvp = useMutation({
    mutationFn: (body) => api.rsvpEvent(eventId, body),
    onSuccess: invalidate,
  });
  const finalise = useMutation({
    mutationFn: ({ dimension, value, optionId }) =>
      api.finaliseEvent(eventId, { dimension, value, optionId }),
    onSuccess: closeAndRefresh,
  });
  const createPoll = useMutation({
    mutationFn: ({ dimension, question, allowMultiple, options }) =>
      api.createPoll(eventId, { dimension, question, allowMultiple, options }),
    onSuccess: closeAndRefresh,
  });
  // Voting is the one mutation the tally shows optimistically, so it's handed to
  // PollTally as `mutateAsync`: a rejection has to reach the component that put
  // the tick on screen, which rolls it back and states the failure (issue #216).
  const vote = useMutation({
    mutationFn: ({ pollId, optionIds }) => api.votePoll(pollId, optionIds),
    onSuccess: invalidate,
  });
  const editPoll = useMutation({
    mutationFn: ({ pollId, question, allowMultiple, options }) =>
      api.editPoll(pollId, { question, allowMultiple, options }),
    onSuccess: invalidate,
  });
  const closePoll = useMutation({
    mutationFn: (pollId) => api.closePoll(pollId),
    onSuccess: invalidate,
  });
  const reopenPoll = useMutation({
    mutationFn: (pollId) => api.reopenPoll(pollId),
    onSuccess: invalidate,
  });
  const deletePoll = useMutation({
    mutationFn: (pollId) => api.deletePoll(pollId),
    onSuccess: invalidate,
  });
  const cancel = useMutation({
    mutationFn: () => api.cancelEvent(eventId),
    onSuccess: invalidate,
  });
  const remove = useMutation({
    mutationFn: () => api.deleteEvent(eventId),
    onSuccess: () => {
      // The one write that didn't follow the rule its ten siblings share: it
      // named `["groupEvents"]` alone, so the group's Month grid went on
      // painting the deleted event from a stale `["groupCalendar"]` — on the
      // very page this navigate lands you back on (#279). A delete removes the
      // event from every surface a cancel changes, so it invalidates the same
      // set.
      invalidate();
      navigate(`/g/${groupId}`);
    },
  });

  // **A missing event and an unreachable one are different answers**, and one
  // branch on `isError` gave the first for both. Two things follow from that.
  //
  // A *failed refetch* keeps the data the query already has — `query-core`'s
  // error action writes `status`, `error` and `isInvalidated` and never touches
  // `data` — and this page refetches on window focus with a `staleTime` of 0,
  // and again after every RSVP or vote through `invalidate()` above. So one
  // dropped packet replaced a fully rendered event with an error card: the
  // polls, the RSVP bar with your typed guest count, the album, the comments.
  //
  // And with `retry: false` on the query, a 500 or a blip on the *first* load
  // left `isLoading` false with no data, so this told you the event "may have
  // been cancelled" — something the client has no way of knowing. Only a 404
  // says that now. Same split the app took in #311 (issue #310).
  if (eventQuery.error?.status === 404) {
    return (
      <div className="px-6 py-16 text-center">
        <p className="text-lg font-medium text-ink">Event not available</p>
        <p className="mt-1 text-ink-faint">
          It may have been cancelled, or you're not connected to whoever organised
          it.
        </p>
        <Link
          to={`/g/${groupId}`}
          className="mt-4 inline-block font-medium text-accent-deep hover:underline"
        >
          ← Back to the group
        </Link>
      </div>
    );
  }

  const event = eventQuery.data;

  if (!event) {
    if (eventQuery.isError) {
      return (
        <div className="px-6 py-16 text-center">
          <p className="text-lg font-medium text-red-600">
            {serverMessage(eventQuery.error, "Couldn't load this event.")}
          </p>
          <button
            type="button"
            onClick={() => eventQuery.refetch()}
            className="btn btn-ghost btn-sm mt-4"
          >
            Try again
          </button>
        </div>
      );
    }
    return <p className="px-6 py-10 text-center text-ink-faint">Loading…</p>;
  }

  const cancelled = event.status === "cancelled";
  const isMine = event.organiser.id === user?.pk;
  const canRun = event.can_manage || event.can_cancel || event.can_moderate;
  const busy =
    finalise.isPending ||
    createPoll.isPending ||
    vote.isPending ||
    editPoll.isPending ||
    closePoll.isPending ||
    reopenPoll.isPending ||
    deletePoll.isPending;

  // A brand-new event with nothing decided yet: guide the organiser's first move.
  const nothingDecided =
    !event.event_date &&
    !event.start_time &&
    !event.location_name &&
    (event.polls || []).length === 0;

  function onChipAction(dimension, mode, pollId) {
    if (mode === "goto" && pollId) {
      const el = document.getElementById(`poll-${pollId}`);
      if (el) el.scrollIntoView({ behavior: "smooth", block: "center" });
      return;
    }
    setEditing({ dimension, mode });
  }

  return (
    <div className="mx-auto max-w-2xl px-5 py-6">
      <Link
        to={`/g/${groupId}`}
        className="text-sm font-medium text-accent-deep hover:underline"
      >
        ← {event.group.name}
      </Link>

      <header className="mt-3">
        <div className="flex items-center gap-2">
          <h1 className="font-display text-2xl font-bold -tracking-[0.02em] text-ink">
            {event.title}
          </h1>
          {cancelled && <span className="ev-tag ev-tag--off">Cancelled</span>}
          {event.is_past && !cancelled && <span className="ev-tag">Happened</span>}
        </div>
        <div className="mt-1 flex items-center gap-2 text-sm text-ink-faint">
          <Avatar user={event.organiser} size="xs" />
          <span>
            Organised by {event.organiser.display_name}
            {(event.co_organisers ?? []).length > 0 &&
              ` with ${joinNames(event.co_organisers.map((p) => p.display_name))}`}
          </span>
        </div>
        {(canRun || event.event_date || !isMine) && (
          <div className="mt-3 flex flex-wrap gap-2">
            {/* One door to running the event (#419): co-organisers, cancel and
                delete. Shown to anyone who can do at least one of them — the
                organiser, a co-organiser, a group admin. */}
            {canRun && (
              <button
                type="button"
                onClick={() => setManaging(true)}
                className="btn btn-ghost btn-sm"
              >
                Manage event
              </button>
            )}
            {/* "Add to my calendar" (#418): a plain download link, not a
                fetch — the auth cookie rides along like any page view, and a
                real link is what lets iPhone Safari offer its own "Add to
                Calendar" sheet. Only once there's a date to put in a calendar.
                A cancelled event still offers it: re-importing marks the copy
                someone already added as cancelled. */}
            {event.event_date && (
              <a
                href={api.eventIcsUrl(event.id)}
                download
                className="btn btn-ghost btn-sm"
              >
                {cancelled ? "Mark cancelled in my calendar" : "Add to my calendar"}
              </a>
            )}
            {!isMine && (
              <button
                type="button"
                onClick={() => setReporting(true)}
                className="btn btn-ghost btn-sm"
              >
                Report
              </button>
            )}
          </div>
        )}
        {event.event_date && (
          <p className="mt-2 font-mono text-ink-soft">{formatEventWhen(event)}</p>
        )}
        {event.description && (
          <p className="mt-3 whitespace-pre-wrap break-words text-ink-soft">
            {event.description}
          </p>
        )}
        {event.location_name && (
          <p className="mt-2 text-sm text-ink-soft">
            {event.location_name}
            {event.location_url && (
              <>
                {" · "}
                <a
                  href={event.location_url}
                  target="_blank"
                  rel="noopener noreferrer"
                  className="text-accent-deep hover:underline"
                >
                  link
                </a>
              </>
            )}
          </p>
        )}
      </header>

      {/* The decisions: the chip row is the control surface for the organiser. */}
      {!cancelled && (
        <section className="mt-5">
          {event.can_manage && nothingDecided && !editing && (
            <p className="ev-hint">
              Nothing's set yet. Start with a date — set it now, or open a poll and
              let the group pick.
            </p>
          )}
          <DimensionChips
            event={event}
            canManage={event.can_manage}
            onAction={onChipAction}
            busy={busy}
          />

          {editing && (
            <div className="mt-3">
              <p className="mb-2 text-sm font-semibold text-ink">
                {EDITOR_TITLE[editing.dimension]?.[editing.mode]}
              </p>
              {/* Handed down as `mutateAsync` so the editor can report its own
                  rejection. This page used to render it — but only inside this
                  `{editing && …}` block, and the tally's Set/Pin finalises with
                  the editor *closed*, so on that path the paragraph wasn't
                  mounted and the failure had nowhere to appear (#237). Each
                  caller now says it beside the button that was pressed.

                  Keyed on the chip it belongs to, as mobile already keys its
                  copy: one instance is otherwise re-propped from chip to chip,
                  so a rejection from the Date editor would still be sitting
                  under the Where form you switched to. The chip row is held
                  while a write is in flight (`busy` above) so the switch can't
                  happen mid-request in the first place — the key is what keeps
                  a *settled* message from outliving the form it belongs to. */}
              <DimensionEditor
                key={`${editing.dimension}:${editing.mode}`}
                dimension={editing.dimension}
                mode={editing.mode}
                busy={busy}
                onSet={(dimension, value) =>
                  finalise.mutateAsync({ dimension, value })
                }
                onPoll={(body) => createPoll.mutateAsync(body)}
                onCancel={() => setEditing(null)}
              />
            </div>
          )}

          {event.can_manage && !editing && (
            <button
              type="button"
              disabled={busy}
              onClick={() => setEditing({ dimension: "custom", mode: "poll" })}
              className="mt-3 text-sm font-medium text-accent-deep hover:underline"
            >
              + Ask the group something else
            </button>
          )}
        </section>
      )}

      {(event.polls || []).length > 0 && (
        <section className="mt-6 space-y-4 border-t border-line pt-5">
          <h2 className="font-display text-base font-semibold text-ink">Polls</h2>
          {event.polls.map((poll) => (
            <div key={poll.id} id={`poll-${poll.id}`}>
              <PollTally
                poll={poll}
                canManage={event.can_manage}
                busy={busy}
                onVote={(optionIds) =>
                  vote.mutateAsync({ pollId: poll.id, optionIds })
                }
                // All `mutateAsync`, for the reason `onVote` and `onEdit` already
                // were: the tally is where these were pressed, so it's where the
                // rejection has to be said (#237).
                onFinalise={(dimension, opts) =>
                  finalise.mutateAsync({ dimension, ...opts })
                }
                onEdit={(payload) => editPoll.mutateAsync({ pollId: poll.id, ...payload })}
                onClose={() => closePoll.mutateAsync(poll.id)}
                onReopen={() => reopenPoll.mutateAsync(poll.id)}
                onDelete={() => deletePoll.mutateAsync(poll.id)}
              />
            </div>
          ))}
        </section>
      )}

      {!cancelled && (
        <section className="mt-6 border-t border-line pt-5">
          <h2 className="mb-3 font-display text-base font-semibold text-ink">
            Are you going?
          </h2>
          {/* The handover warning (#419), organiser only. A count and never
              names: you aren't connected to these people, which is the whole
              reason they can't see the event. */}
          {(event.unreachable_rsvp_count ?? 0) > 0 && (
            <p className="mb-3 text-sm text-red-600">
              {event.unreachable_rsvp_count === 1
                ? "1 person who replied can't see this event any more — they aren't connected to you."
                : `${event.unreachable_rsvp_count} people who replied can't see this event any more — they aren't connected to you.`}
            </p>
          )}
          <RsvpBar
            event={event}
            onRsvp={(b) => rsvp.mutateAsync(b)}
            busy={rsvp.isPending}
          />
        </section>
      )}

      {/* The album. Above the reactions and the thread because it's the thing
          people come back to a past event for, and — unlike them — anyone who
          can see the event may add to it, whoever organised it. Kept on a
          cancelled event too: a day that turned into something else is still a
          day people photographed. */}
      <EventPhotos eventId={event.id} onChange={invalidate} />

      {/* Reactions and the conversation, the same pair a post carries — an
          event is authored content, and "are we still on for Saturday?" used to
          have nowhere to go but the group timeline, detached from the plan it
          was about. Below the RSVP because deciding whether you're going is the
          page's job; talking about it is what happens next.

          The reaction chips are pruned to your connections, unlike the RSVP and
          poll counts above them, which are complete — see events.md. */}
      <section className="mt-6 border-t border-line pt-5">
        <ReactionBar
          eventId={event.id}
          reactions={event.reactions}
          trailing={
            event.comment_count > 0 ? (
              <span className="text-sm text-ink-faint">
                {event.comment_count}{" "}
                {event.comment_count === 1 ? "comment" : "comments"}
              </span>
            ) : null
          }
        />
        <div className="mt-4">
          <CommentThread
            // Remount when the deep-link target changes so the highlight
            // re-arms — the same key trick `PostCard` uses.
            key={highlightCommentId ?? "thread"}
            target={{ eventId: event.id, groupId }}
            highlightCommentId={highlightCommentId}
          />
        </div>
      </section>

      {reporting && (
        <ReportModal
          eventId={event.id}
          ownerId={event.organiser.id}
          onClose={() => setReporting(false)}
        />
      )}

      {managing && (
        <ManageEventDialog
          event={event}
          onClose={() => setManaging(false)}
          onChanged={invalidate}
          onCancelEvent={() => cancel.mutateAsync()}
          onDeleteEvent={() => remove.mutateAsync()}
        />
      )}
    </div>
  );
}

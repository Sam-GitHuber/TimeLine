import { useEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api.js";
import { useAuth } from "../auth.jsx";
import { serverMessage } from "../errors.js";
import BlockButton from "./BlockButton.jsx";
import { useEscapeLayer, useScrollLock } from "./modalLayer.js";

// Values are the server's (`Report.Category`).
const CATEGORIES = [
  ["child", "A child is at risk"],
  ["danger", "A threat, or someone in danger"],
  ["abuse", "Bullying, harassment or hate"],
  ["sexual", "Sexual or violent content"],
  ["fake", "Spam, a scam or a fake account"],
  ["other", "Something else"],
];
const URGENT = ["child", "danger"];

const TARGETS = {
  postId: "post",
  commentId: "comment",
  messageId: "message",
  personId: "person",
  eventId: "event",
  eventPhotoId: "photo",
  groupId: "group",
};

// The report dialog. Pass exactly one of the ids in `TARGETS`. `ownerId` is the
// person it belongs to, who we offer to block afterwards.
export function ReportModal({ ownerId = null, onClose, ...target }) {
  const { user } = useAuth();
  const dialogRef = useRef(null);
  const [category, setCategory] = useState("");
  const [reason, setReason] = useState("");
  const [error, setError] = useState(null);
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(false);

  // Escape closes, but not while the report is in flight (issue #254): the
  // rejection is rendered in this dialog, so closing it would hide that the
  // report didn't send.
  useEscapeLayer(onClose, !submitting);
  useScrollLock();
  useEffect(() => {
    dialogRef.current?.focus();
  }, []);

  async function handleSubmit(event) {
    event.preventDefault();
    if (submitting || !category) return;
    setError(null);
    setSubmitting(true);
    try {
      await api.reportContent({ ...target, category, reason: reason.trim() });
      setDone(true);
    } catch (err) {
      setError(serverMessage(err, "Couldn’t send the report."));
    }
    setSubmitting(false);
  }

  const name = TARGETS[Object.keys(TARGETS).find((id) => target[id] != null)];
  const stop = (event) => event.stopPropagation();

  return createPortal(
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-ink/40 px-4 backdrop-blur-sm"
      onClick={submitting ? undefined : onClose}
    >
      <div
        ref={dialogRef}
        role="dialog"
        aria-modal="true"
        aria-label={`Report ${name}`}
        tabIndex={-1}
        onClick={stop}
        className="max-h-[90vh] w-full max-w-sm overflow-y-auto rounded-2xl border border-line bg-raised p-5 shadow-xl outline-none"
      >
        {done ? (
          <>
            <h2 className="font-display text-lg font-semibold text-ink">
              Thanks for letting us know
            </h2>
            <p className="mt-2 text-sm text-ink-soft">
              {URGENT.includes(category)
                ? "We aim to look at this today."
                : "We aim to look at this within two days."}{" "}
              We’ll tell you what we decide in your notifications.
            </p>
            {ownerId != null && ownerId !== user?.pk && (
              <BlockToo personId={ownerId} />
            )}
            <div className="mt-4 flex justify-end">
              <button
                type="button"
                onClick={onClose}
                className="btn btn-primary btn-sm"
              >
                Done
              </button>
            </div>
          </>
        ) : (
          <form onSubmit={handleSubmit}>
            <h2 className="font-display text-lg font-semibold text-ink">
              Report this {name}
            </h2>
            <p className="mt-2 text-sm text-ink-soft">
              This goes to the site owner. We won’t tell them it was you.
            </p>
            {/* 🔒 A report is the only way a private message reaches us, so say
                that it does. */}
            {name === "message" && (
              <p className="mt-2 text-sm text-ink-soft">
                A copy of this message is sent with your report. It’s the only
                way the site owner can see it — they can’t read your
                conversations otherwise.
              </p>
            )}
            <fieldset className="mt-3">
              <legend className="text-sm font-medium text-ink">
                What’s wrong?
              </legend>
              {CATEGORIES.map(([value, label]) => (
                <label
                  key={value}
                  className="mt-2 flex items-center gap-2 text-sm text-ink"
                >
                  <input
                    type="radio"
                    name="category"
                    value={value}
                    checked={category === value}
                    onChange={() => setCategory(value)}
                    className="accent-accent"
                  />
                  {label}
                </label>
              ))}
            </fieldset>
            {URGENT.includes(category) && (
              <p role="status" className="mt-3 text-sm font-medium text-ink">
                If someone is in danger right now, call 999 or your local
                emergency number first.
              </p>
            )}
            <textarea
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              rows={3}
              maxLength={1000}
              aria-label="More details"
              placeholder="Anything else we should know? (optional)"
              className="mt-3 w-full resize-none rounded-xl border border-line-strong bg-surface px-3 py-2 text-sm text-ink transition placeholder:text-ink-faint focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent-tint"
            />
            {error && (
              <p role="alert" className="mt-2 text-sm text-red-600">
                {error}
              </p>
            )}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={onClose}
                disabled={submitting}
                className="btn btn-ghost btn-sm"
              >
                Cancel
              </button>
              <button
                type="submit"
                disabled={submitting || !category}
                className="btn btn-primary btn-sm"
              >
                {submitting ? "Sending…" : "Send report"}
              </button>
            </div>
          </form>
        )}
      </div>
    </div>,
    document.body
  );
}

// Asks the server who they are and whether they're blocked already, and shows
// nothing if it can't say.
function BlockToo({ personId }) {
  const { data: person } = useQuery({
    queryKey: ["user", personId],
    queryFn: () => api.getUser(personId),
  });
  if (!person) return null;
  return (
    <div className="mt-4 flex items-center justify-between gap-3 rounded-xl border border-line bg-surface px-3 py-2">
      <p className="text-sm text-ink-soft">
        {person.is_blocked
          ? `You’ve blocked ${person.display_name}.`
          : `You can block ${person.display_name} too. They won’t be told.`}
      </p>
      <BlockButton
        userId={person.id}
        displayName={person.display_name}
        isBlocked={person.is_blocked}
      />
    </div>
  );
}

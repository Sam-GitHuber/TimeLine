import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { QRCodeSVG } from "qrcode.react";
import Avatar from "./Avatar.jsx";
import ConnectButton from "./ConnectButton.jsx";
import { api } from "../api.js";
import { serverMessage } from "../errors.js";
import { inviteUrl } from "../invites.js";

// The People hub's "Find people" tab: look someone up by their full name, or
// share your own link / QR code. There is deliberately no list to browse; this is
// for finding people you already know (docs/reference/connections.md).
export default function FindPeople() {
  return (
    <div className="space-y-8 px-5 py-6">
      <NameSearch />
      <MyInviteLink />
    </div>
  );
}

function NameSearch() {
  const [text, setText] = useState("");
  // What was last *submitted*. Searching on each keystroke would spend the rate
  // limit on half-typed names that can't match anything.
  const [name, setName] = useState("");
  const [needsBoth, setNeedsBoth] = useState(false);

  // Under ["users"] so the connection invalidations repaint the buttons.
  const query = useQuery({
    queryKey: ["users", "search", name],
    queryFn: () => api.searchPeople(name),
    enabled: name !== "",
  });
  const people = query.data?.results;

  function handleSubmit(event) {
    event.preventDefault();
    const words = text.trim().split(/\s+/);
    setNeedsBoth(words.length < 2);
    if (words.length < 2) return;
    const next = words.join(" ");
    if (next === name) query.refetch();
    else setName(next);
  }

  return (
    <section>
      <h2 className="font-display font-semibold text-ink">Search by name</h2>
      <form onSubmit={handleSubmit} className="mt-3 flex gap-2">
        <input
          type="search"
          value={text}
          onChange={(e) => setText(e.target.value)}
          aria-label="First and last name"
          placeholder="First and last name"
          autoComplete="off"
          className="min-w-0 flex-1 rounded-xl border border-line-strong bg-raised px-3 py-2 text-ink transition focus:border-accent focus:outline-none focus:ring-2 focus:ring-accent-tint"
        />
        <button
          type="submit"
          disabled={!text.trim() || query.isFetching}
          className="btn btn-primary btn-sm"
        >
          Search
        </button>
      </form>
      {needsBoth && (
        <p role="alert" className="mt-2 text-sm text-red-600">
          Enter their first and last name.
        </p>
      )}
      {query.isError && (
        <p role="alert" className="mt-2 text-sm text-red-600">
          {serverMessage(query.error, "Couldn’t search just now.")}
        </p>
      )}
      {people?.length === 0 && !query.isError && (
        <p className="mt-3 text-sm text-ink-soft">
          No one found called {name}. Check the spelling, or ask them for their
          link.
        </p>
      )}
      {people?.length > 0 && (
        <ul className="mt-3">
          {people.map((person) => (
            <li
              key={person.id}
              className="flex items-center gap-3 border-b border-line py-3"
            >
              <Avatar user={person} size="md" />
              <span className="min-w-0 flex-1 truncate font-semibold text-ink">
                {person.display_name}
              </span>
              <ConnectButton
                userId={person.id}
                displayName={person.display_name}
                connectionStatus={person.connection_status}
              />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function MyInviteLink() {
  const queryClient = useQueryClient();
  const [copied, setCopied] = useState(null);
  const [confirming, setConfirming] = useState(false);

  const query = useQuery({
    queryKey: ["inviteLink"],
    queryFn: api.getInviteLink,
  });
  const reset = useMutation({
    mutationFn: api.resetInviteLink,
    onSuccess: (data) => {
      queryClient.setQueryData(["inviteLink"], data);
      setConfirming(false);
      setCopied(null);
    },
  });

  const url = query.data ? inviteUrl(query.data.code) : null;

  async function copy() {
    try {
      await navigator.clipboard.writeText(url);
      setCopied("Link copied.");
    } catch {
      setCopied("Couldn’t copy. Select the link above instead.");
    }
  }

  return (
    <section>
      <h2 className="font-display font-semibold text-ink">Your link</h2>
      <p className="mt-1 text-sm text-ink-soft">
        Anyone with a phone camera can scan this. They’ll see your name and can
        ask to connect; you choose whether to approve.
      </p>
      {!url ? (
        <p className="mt-4 text-sm text-ink-faint">
          {query.isError
            ? serverMessage(query.error, "Couldn’t load your link.")
            : "Loading your link…"}
        </p>
      ) : (
        <div className="mt-4 flex flex-col items-center gap-4 rounded-2xl border border-line bg-raised p-6">
          {/* Drawn in the browser: an online QR service would see every link.
              Black on white with a quiet margin is what cameras read best. */}
          <QRCodeSVG
            value={url}
            size={200}
            level="M"
            marginSize={4}
            title="Your QR code"
          />
          <p className="max-w-full break-all text-center text-sm text-ink-soft">
            {url}
          </p>
          <button type="button" onClick={copy} className="btn btn-primary btn-sm">
            Copy link
          </button>
          <p role="status" className="text-sm text-ink-soft empty:hidden">
            {copied}
          </p>
          {confirming ? (
            <div className="text-center">
              <p className="text-sm text-ink">
                Your current link and QR code will stop working.
              </p>
              <div className="mt-2 flex justify-center gap-2">
                <button
                  type="button"
                  onClick={() => setConfirming(false)}
                  disabled={reset.isPending}
                  className="btn btn-ghost btn-sm"
                >
                  Cancel
                </button>
                <button
                  type="button"
                  onClick={() => reset.mutate()}
                  disabled={reset.isPending}
                  className="btn btn-primary btn-sm"
                >
                  Get a new link
                </button>
              </div>
              {reset.isError && (
                <p role="alert" className="mt-2 text-sm text-red-600">
                  {serverMessage(reset.error, "Couldn’t reset your link.")}
                </p>
              )}
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setConfirming(true)}
              className="text-sm text-ink-faint hover:text-ink hover:underline"
            >
              Reset link
            </button>
          )}
        </div>
      )}
    </section>
  );
}

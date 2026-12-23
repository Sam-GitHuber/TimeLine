import { useQuery } from "@tanstack/react-query";
import BlockButton from "./BlockButton.jsx";
import { api } from "../api.js";
import { serverMessage } from "../errors.js";

// Who you've blocked, on the settings page. Blocking someone takes them out of
// search and every people list, so this is the way back to an Unblock button.
export default function BlockedPeopleSection() {
  // Under ["users"] so blocking or unblocking anywhere refreshes it.
  const query = useQuery({
    queryKey: ["users", "blocked"],
    queryFn: api.listBlockedUsers,
  });
  const people = query.data?.results;

  return (
    <section className="mt-10 border-t border-line pt-6">
      <h2 className="font-display text-lg font-semibold -tracking-[0.01em] text-ink">
        Blocked people
      </h2>
      <p className="mt-1 max-w-sm text-sm text-ink-soft">
        They can’t message you or connect with you. Unblocking someone doesn’t
        reconnect you.
      </p>
      {!people ? (
        <p className="mt-4 text-sm text-ink-faint">
          {query.isError
            ? serverMessage(query.error, "Couldn’t load who you’ve blocked.")
            : "Loading…"}
        </p>
      ) : people.length === 0 ? (
        <p className="mt-4 text-sm text-ink-faint">
          You haven’t blocked anyone.
        </p>
      ) : (
        <ul className="mt-2 max-w-sm">
          {people.map((person) => (
            <li
              key={person.id}
              className="flex items-center justify-between gap-4 border-b border-line py-3"
            >
              <span className="min-w-0 truncate text-sm text-ink">
                {person.display_name}
              </span>
              <BlockButton
                userId={person.id}
                displayName={person.display_name}
                isBlocked
              />
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

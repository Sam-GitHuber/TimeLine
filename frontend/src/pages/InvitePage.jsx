import { Link, Navigate, useParams } from "react-router-dom";
import { useQuery } from "@tanstack/react-query";
import Avatar from "../components/Avatar.jsx";
import ConnectButton from "../components/ConnectButton.jsx";
import { api } from "../api.js";
import { useAuth } from "../auth.jsx";
import { serverMessage, waitingMessage } from "../errors.js";

// `/i/<code>` for a logged-in member: the name of whoever shared the link, and a
// Connect button. Opening it connects nobody. You ask, and they approve.
export default function InvitePage() {
  const { code } = useParams();
  const { user: me } = useAuth();
  // Under ["users"] so the connection invalidations repaint the button.
  const query = useQuery({
    queryKey: ["users", "invite", code],
    queryFn: () => api.getInvite(code),
  });
  const person = query.data;

  if (query.isError && query.error?.status === 404) {
    return (
      <div className="px-6 py-16 text-center">
        <p className="text-lg font-medium text-ink">This link doesn’t work</p>
        <p className="mt-1 text-ink-faint">
          It may have been reset. Ask them for a new one.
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

  if (!person) {
    if (query.isError) {
      return (
        <div className="px-6 py-16 text-center">
          <p className="text-lg font-medium text-red-600">
            {serverMessage(query.error, "Couldn’t open this link.")}
          </p>
          <button
            type="button"
            onClick={() => query.refetch()}
            className="btn btn-ghost btn-sm mt-4"
          >
            Try again
          </button>
        </div>
      );
    }
    return (
      <p className="px-6 py-10 text-center text-ink-faint">
        {waitingMessage(query)}
      </p>
    );
  }

  // Your own link, or someone you already know: their full profile is better.
  if (person.id === me?.pk || person.connection_status === "connected") {
    return <Navigate to={`/u/${person.id}`} replace />;
  }

  return (
    <section className="flex flex-col items-center px-6 py-14 text-center">
      <Avatar user={person} size="lg" />
      <h1 className="mt-4 font-display text-2xl font-bold -tracking-[0.02em] text-ink">
        {person.display_name}
      </h1>
      <p className="mt-2 mb-5 max-w-sm text-ink-faint">
        {person.connection_status === "requested"
          ? "Your connection request is waiting for approval."
          : person.connection_status === "incoming"
            ? `${person.display_name} asked to connect. Approve to see each other’s posts.`
            : "Connect, and once they approve you’ll see each other’s posts."}
      </p>
      <ConnectButton
        userId={person.id}
        displayName={person.display_name}
        connectionStatus={person.connection_status}
      />
    </section>
  );
}

import { useAuth } from "../auth.jsx";

// Things of yours we've taken down that have nowhere else to say so: a profile
// photo, a bio, an event photo. A removed post, comment or message carries its
// notice where it was. See docs/reference/moderation.md.
export default function RemovedSection() {
  const { user } = useAuth();
  const removed = user?.removed ?? [];
  if (removed.length === 0) return null;

  return (
    <section className="mb-10 rounded-2xl border border-line-strong bg-surface p-5">
      <h2 className="font-display text-lg font-semibold -tracking-[0.01em] text-ink">
        Removed
      </h2>
      <ul className="mt-2 space-y-2 text-sm text-ink-soft">
        {removed.map((item) => (
          <li key={item.id}>{item.text}</li>
        ))}
      </ul>
    </section>
  );
}

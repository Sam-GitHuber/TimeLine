import { useEffect } from "react";
import { Link, useLocation, useParams } from "react-router-dom";
import { AuthShell } from "./LoginPage.jsx";
import * as invites from "../invites.js";

// What a logged-out visitor sees at `/i/<code>`: someone scanned a member's QR
// code or tapped their link. It doesn't say *whose* link it is, because names are
// for members only.
//
// On an iPhone with the app, a version that handles invite links opens instead of
// this page. So an iPhone landing here most likely doesn't have it, and goes
// straight to the App Store. The page stays behind as the way back, since the App
// Store can't hand the link on to a freshly installed app.
export default function InviteLandingPage() {
  const { code } = useParams();
  const location = useLocation();
  const onIPhone = invites.isIPhone();

  useEffect(() => {
    if (!onIPhone) return;
    // Once per link per tab: coming *back* here must not bounce you out again,
    // or the log-in button below could never be pressed.
    const key = `invite-app-store:${code}`;
    try {
      if (sessionStorage.getItem(key)) return;
      sessionStorage.setItem(key, "1");
    } catch {
      // No storage means no way to tell a return visit apart, so leave it to
      // the App Store button.
      return;
    }
    invites.openAppStore();
  }, [onIPhone, code]);

  return (
    <AuthShell title="Someone wants to connect with you">
      {onIPhone && (
        <>
          <a href={invites.APP_STORE_URL} className="btn btn-primary btn-block">
            Get the app
          </a>
          <p className="mt-3 mb-6 text-center text-sm text-ink-soft">
            Once it’s installed, scan the code or tap the link again.
          </p>
        </>
      )}
      <p className="text-center text-sm text-ink-soft">
        {onIPhone ? "Or carry on here:" : "Log in to see who it is."}
      </p>
      <Link
        to="/login"
        state={{ from: location }}
        className={`btn btn-block mt-3 ${onIPhone ? "btn-ghost" : "btn-primary"}`}
      >
        Log in
      </Link>
      <p className="mt-4 text-center text-sm text-ink-faint">
        No account?{" "}
        <Link to="/signup" className="font-medium text-accent-deep hover:underline">
          Sign up
        </Link>
        , then open the link again.
      </p>
    </AuthShell>
  );
}

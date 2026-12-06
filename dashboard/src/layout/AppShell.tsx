import { useState, type ReactNode } from "react";
import { Link, NavLink } from "react-router-dom";
import { useAuth } from "../auth/AuthContext";

export function AppShell({ children }: { children: ReactNode }) {
  return (
    <div className="app-shell">
      <header className="app-header">
        <Link to="/" className="app-title">
          Pulse
        </Link>
        <nav className="app-nav" aria-label="Main">
          <NavLink to="/" end className="app-nav-link">
            Fleet
          </NavLink>
          <NavLink to="/alerts" className="app-nav-link">
            Alerts
          </NavLink>
          <NavLink to="/rules" className="app-nav-link">
            Alert rules
          </NavLink>
        </nav>
        <SignedInUser />
      </header>
      <main className="app-content">{children}</main>
    </div>
  );
}

/** Who is signed in, and the Sign out button (DASH-11). Nothing when the API
 * has sign-in switched off. */
function SignedInUser() {
  const { state, signOut } = useAuth();
  const [signingOut, setSigningOut] = useState(false);

  if (state.status !== "signed-in") return null;

  async function handleSignOut() {
    setSigningOut(true);
    await signOut();
  }

  return (
    <div className="app-user">
      <span className="app-user-name">
        Signed in as <strong>{state.session.username}</strong>
      </span>
      <button type="button" className="button button--ghost" onClick={handleSignOut} disabled={signingOut}>
        {signingOut ? "Signing out…" : "Sign out"}
      </button>
    </div>
  );
}

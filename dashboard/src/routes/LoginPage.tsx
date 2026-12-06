import { useState, type FormEvent } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { ApiError } from "../api/client";
import { useAuth } from "../auth/AuthContext";
import type { SignInRedirectState } from "../auth/RequireAuth";

const REASON_TEXT = {
  expired: "Your session has ended. Sign in again to continue.",
  "signed-out": "You've signed out.",
} as const;

/** The sign-in page (DASH-11). After signing in it returns to the page the
 * user was sent here from. */
export function LoginPage() {
  const { state, signIn } = useAuth();
  const location = useLocation();
  const redirect = (location.state ?? {}) as SignInRedirectState;
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);

  if (state.status === "checking") {
    return <p className="page-status auth-checking">Loading…</p>;
  }
  if (state.status === "signed-in" || state.status === "not-required") {
    const from = redirect.from && redirect.from.pathname !== "/login" ? redirect.from : { pathname: "/" };
    return <Navigate to={from} replace />;
  }

  async function handleSubmit(event: FormEvent) {
    event.preventDefault();
    setError(null);
    setSubmitting(true);
    try {
      await signIn(username.trim(), password);
    } catch (e) {
      setError(e instanceof ApiError ? e.message : "Sign-in failed.");
      setPassword("");
    } finally {
      setSubmitting(false);
    }
  }

  const notice = state.status === "signed-out" && state.reason ? REASON_TEXT[state.reason] : null;

  return (
    <div className="login-page">
      <form className="login-form" onSubmit={handleSubmit} aria-labelledby="login-title">
        <h1 id="login-title">
          Sign in to <span className="login-brand">Pulse</span>
        </h1>
        {notice && <p className="login-notice">{notice}</p>}
        <label className="login-field">
          Username
          <input
            name="username"
            autoComplete="username"
            autoFocus
            required
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </label>
        <label className="login-field">
          Password
          <input
            name="password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        {error && (
          <p className="login-error" role="alert">
            {error}
          </p>
        )}
        <button type="submit" className="button button--primary login-submit" disabled={submitting}>
          {submitting ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </div>
  );
}

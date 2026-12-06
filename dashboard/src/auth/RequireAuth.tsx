import type { ReactNode } from "react";
import { Navigate, useLocation } from "react-router-dom";
import { useAuth } from "./AuthContext";

/** What the sign-in page is told when it's sent there: where to go back to,
 * and why the user is signed out. */
export interface SignInRedirectState {
  from?: { pathname: string; search?: string; hash?: string };
  reason?: "expired" | "signed-out";
}

/** Renders its children only when no sign-in stands in the way; otherwise
 * sends the user to /login, remembering the page they wanted. */
export function RequireAuth({ children }: { children: ReactNode }) {
  const { state } = useAuth();
  const location = useLocation();

  if (state.status === "checking") {
    return <p className="page-status auth-checking">Loading…</p>;
  }
  if (state.status === "signed-out") {
    const redirect: SignInRedirectState = {
      from: { pathname: location.pathname, search: location.search, hash: location.hash },
      reason: state.reason,
    };
    return <Navigate to="/login" replace state={redirect} />;
  }
  return <>{children}</>;
}

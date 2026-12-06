import { createContext, useCallback, useContext, useEffect, useMemo, useState, type ReactNode } from "react";
import {
  fetchSession,
  onUnauthorized,
  signIn as apiSignIn,
  signOut as apiSignOut,
  type SessionInfo,
} from "../api/client";

/** Where the dashboard stands with the API's sign-in (DASH-11). */
export type AuthState =
  /** Asking the API who we are. */
  | { status: "checking" }
  | { status: "signed-in"; session: SessionInfo }
  /** `reason` says why, for the sign-in page: the session ran out or was
   * revoked ("expired"), or the user pressed Sign out ("signed-out"). */
  | { status: "signed-out"; reason?: "expired" | "signed-out" }
  /** The API has sign-in switched off: nothing to sign in to. */
  | { status: "not-required" }
  /** The session check itself failed (e.g. the API is down). The pages show
   * their own errors; a later 401 still leads to the sign-in page. */
  | { status: "unknown" };

export interface AuthContextValue {
  state: AuthState;
  /** Throws an ApiError whose message is ready to show. */
  signIn: (username: string, password: string) => Promise<void>;
  signOut: () => Promise<void>;
}

const AuthContext = createContext<AuthContextValue | null>(null);

export function AuthProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AuthState>({ status: "checking" });

  useEffect(() => {
    let cancelled = false;
    fetchSession().then(
      (check) => {
        if (cancelled) return;
        if (check.kind === "signed-in") setState({ status: "signed-in", session: check.session });
        else if (check.kind === "signed-out") setState({ status: "signed-out" });
        else setState({ status: "not-required" });
      },
      () => {
        if (!cancelled) setState({ status: "unknown" });
      },
    );
    return () => {
      cancelled = true;
    };
  }, []);

  // Any data request answered 401 means the session is gone: expired,
  // revoked, or the API started requiring sign-in.
  useEffect(
    () =>
      onUnauthorized(() =>
        setState((current) =>
          current.status === "signed-out"
            ? current
            : { status: "signed-out", reason: current.status === "signed-in" ? "expired" : undefined },
        ),
      ),
    [],
  );

  const signIn = useCallback(async (username: string, password: string) => {
    const session = await apiSignIn(username, password);
    setState({ status: "signed-in", session });
  }, []);

  const signOut = useCallback(async () => {
    try {
      await apiSignOut();
    } catch {
      // Signed out of the dashboard either way. If the API couldn't be told
      // (it's down), its cookie lives on until it expires; there's nothing
      // more the page can do about that.
    }
    setState({ status: "signed-out", reason: "signed-out" });
  }, []);

  const value = useMemo(() => ({ state, signIn, signOut }), [state, signIn, signOut]);
  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth(): AuthContextValue {
  const value = useContext(AuthContext);
  if (value === null) {
    throw new Error("useAuth must be used inside <AuthProvider>");
  }
  return value;
}

import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { App } from "./App";
import { ApiError, fetchSession, onUnauthorized, signIn, signOut, type SessionCheck } from "./api/client";

// This file is a routing and sign-in smoke test; each page's own
// data-fetching states are covered by its own test file.
vi.mock("./api/client", async (importOriginal) => ({
  ...(await importOriginal<typeof import("./api/client")>()),
  fetchLatestMetrics: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchMetricHistory: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchMetricAnomalies: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchHostSummary: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchHosts: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchRules: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchAlerts: vi.fn().mockReturnValue(new Promise(() => {})),
  fetchSession: vi.fn(),
  onUnauthorized: vi.fn(),
  signIn: vi.fn(),
  signOut: vi.fn(),
}));

const SESSION = { username: "admin", expires_at: 1800000000 };
let unauthorized: () => void = () => {};

beforeEach(() => {
  vi.mocked(fetchSession).mockReset().mockResolvedValue({ kind: "signed-in", session: SESSION });
  vi.mocked(onUnauthorized)
    .mockReset()
    .mockImplementation((listener) => {
      unauthorized = listener;
      return () => {};
    });
  vi.mocked(signIn).mockReset();
  vi.mocked(signOut).mockReset().mockResolvedValue(undefined);
});

function Where() {
  const location = useLocation();
  return <output data-testid="location">{location.pathname + location.search}</output>;
}

function renderAt(path: string, session?: SessionCheck) {
  if (session) vi.mocked(fetchSession).mockResolvedValue(session);
  return render(
    <MemoryRouter initialEntries={[path]}>
      <App />
      <Where />
    </MemoryRouter>,
  );
}

const location = () => screen.getByTestId("location").textContent;

describe("App routing", () => {
  it("renders the fleet overview at /", async () => {
    renderAt("/");

    expect(await screen.findByRole("heading", { name: /fleet overview/i })).toBeInTheDocument();
  });

  it("renders a host page with the hostname taken from the URL", async () => {
    renderAt("/hosts/web-1");

    expect(await screen.findByRole("heading", { name: "web-1" })).toBeInTheDocument();
  });

  it("shows a Pulse link in the header that points back to the overview", async () => {
    renderAt("/hosts/web-1");

    expect(await screen.findByRole("link", { name: "Pulse" })).toHaveAttribute("href", "/");
  });

  it("renders the alert rules page at /rules", async () => {
    renderAt("/rules");

    expect(await screen.findByRole("heading", { name: "Alert rules" })).toBeInTheDocument();
  });

  it("renders the alert history at /alerts", async () => {
    renderAt("/alerts");

    expect(await screen.findByRole("heading", { name: "Alerts" })).toBeInTheDocument();
  });

  it("has header links to the fleet, the alerts, and the rules, marking the current one", async () => {
    renderAt("/rules");

    const nav = await screen.findByRole("navigation", { name: "Main" });
    expect(within(nav).getByRole("link", { name: "Fleet" })).toHaveAttribute("href", "/");
    expect(within(nav).getByRole("link", { name: "Alerts" })).toHaveAttribute("href", "/alerts");
    expect(within(nav).getByRole("link", { name: "Alert rules" })).toHaveAttribute("aria-current", "page");
    expect(within(nav).getByRole("link", { name: "Fleet" })).not.toHaveAttribute("aria-current");
    expect(within(nav).getByRole("link", { name: "Alerts" })).not.toHaveAttribute("aria-current");
  });
});

describe("Sign-in (DASH-11)", () => {
  it("shows nothing but a loading line while the session is being checked", () => {
    vi.mocked(fetchSession).mockReturnValue(new Promise(() => {}));
    renderAt("/rules");

    expect(screen.getByText("Loading…")).toBeInTheDocument();
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();
  });

  it("shows who is signed in, with a Sign out button", async () => {
    renderAt("/");

    expect(await screen.findByText("admin")).toBeInTheDocument();
    expect(screen.getByText(/signed in as/i)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sign out" })).toBeInTheDocument();
  });

  it("sends a signed-out visitor to /login, then back to the page they wanted", async () => {
    vi.mocked(signIn).mockResolvedValue(SESSION);
    renderAt("/alerts?state=firing", { kind: "signed-out" });

    expect(await screen.findByRole("heading", { name: /sign in to pulse/i })).toBeInTheDocument();
    expect(location()).toBe("/login");
    expect(screen.queryByRole("navigation", { name: "Main" })).not.toBeInTheDocument();

    fireEvent.change(screen.getByLabelText("Username"), { target: { value: "  admin " } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pulse-demo" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(signIn).toHaveBeenCalledWith("admin", "pulse-demo");
    expect(await screen.findByRole("heading", { name: "Alerts" })).toBeInTheDocument();
    expect(location()).toBe("/alerts?state=firing");
    expect(screen.getByText("admin")).toBeInTheDocument();
  });

  it("goes to the fleet after signing in from /login itself", async () => {
    vi.mocked(signIn).mockResolvedValue(SESSION);
    renderAt("/login", { kind: "signed-out" });

    fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "admin" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("heading", { name: /fleet overview/i })).toBeInTheDocument();
    expect(location()).toBe("/");
  });

  it("shows the API's reason when sign-in fails, and clears the password", async () => {
    vi.mocked(signIn).mockRejectedValue(new ApiError("Wrong username or password.", 401));
    renderAt("/", { kind: "signed-out" });

    fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "admin" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "nope" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Wrong username or password.");
    expect(screen.getByLabelText("Password")).toHaveValue("");
    expect(screen.getByLabelText("Username")).toHaveValue("admin");
    expect(location()).toBe("/login");
  });

  it("disables the button while signing in", async () => {
    vi.mocked(signIn).mockReturnValue(new Promise(() => {}));
    renderAt("/", { kind: "signed-out" });

    fireEvent.change(await screen.findByLabelText("Username"), { target: { value: "admin" } });
    fireEvent.change(screen.getByLabelText("Password"), { target: { value: "pw" } });
    fireEvent.click(screen.getByRole("button", { name: "Sign in" }));

    expect(screen.getByRole("button", { name: "Signing in…" })).toBeDisabled();
  });

  it("sends a signed-in user away from /login", async () => {
    renderAt("/login");

    expect(await screen.findByRole("heading", { name: /fleet overview/i })).toBeInTheDocument();
    expect(location()).toBe("/");
  });

  it("skips sign-in entirely when the API has it switched off", async () => {
    renderAt("/rules", { kind: "not-required" });

    expect(await screen.findByRole("heading", { name: "Alert rules" })).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Sign out" })).not.toBeInTheDocument();
  });

  it("shows the pages when the session check fails, leaving errors to them", async () => {
    vi.mocked(fetchSession).mockRejectedValue(new ApiError("Could not reach the ingestion API.", 0));
    renderAt("/rules");

    expect(await screen.findByRole("heading", { name: "Alert rules" })).toBeInTheDocument();
  });

  it("returns to /login, saying why, when a request finds the session has ended", async () => {
    renderAt("/rules");
    await screen.findByRole("heading", { name: "Alert rules" });

    act(() => unauthorized());

    expect(await screen.findByRole("heading", { name: /sign in to pulse/i })).toBeInTheDocument();
    expect(screen.getByText("Your session has ended. Sign in again to continue.")).toBeInTheDocument();
    expect(location()).toBe("/login");
  });

  it("goes to /login without an 'ended' notice when the API starts requiring sign-in", async () => {
    renderAt("/rules", { kind: "not-required" });
    await screen.findByRole("heading", { name: "Alert rules" });

    act(() => unauthorized());

    expect(await screen.findByRole("heading", { name: /sign in to pulse/i })).toBeInTheDocument();
    expect(screen.queryByText(/session has ended/i)).not.toBeInTheDocument();
  });

  it("signs out from the header", async () => {
    renderAt("/rules");

    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));

    expect(signOut).toHaveBeenCalled();
    expect(await screen.findByText("You've signed out.")).toBeInTheDocument();
    expect(location()).toBe("/login");
  });

  it("still signs out of the dashboard when the API can't be reached", async () => {
    vi.mocked(signOut).mockRejectedValue(new ApiError("Could not reach the ingestion API.", 0));
    renderAt("/rules");

    fireEvent.click(await screen.findByRole("button", { name: "Sign out" }));

    await waitFor(() => expect(location()).toBe("/login"));
  });
});

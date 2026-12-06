import type {
  AlertHistoryResponse,
  AlertRule,
  AlertRuleInput,
  AlertRulesResponse,
  AlertState,
  AnomaliesResponse,
  FleetHost,
  FleetHostsResponse,
  HistoryResponse,
  HostSummary,
  LatestMetric,
  LatestMetricsResponse,
} from "./types";

const DEFAULT_API_BASE_URL = "http://localhost:8000";

export function apiBaseUrl(): string {
  return import.meta.env.VITE_API_BASE_URL ?? DEFAULT_API_BASE_URL;
}

export class HostNotFoundError extends Error {
  constructor(host: string) {
    super(`Unknown host: ${host}`);
    this.name = "HostNotFoundError";
  }
}

export class ApiError extends Error {
  status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

/** One field-level problem from a 422, e.g. `{field: "threshold", message: "..."}`. */
export interface FieldError {
  field: string;
  message: string;
}

/** The API rejected a rule (422). `errors` lists each field it objected to. */
export class RuleValidationError extends ApiError {
  errors: FieldError[];

  constructor(errors: FieldError[]) {
    super("The API rejected this rule.", 422);
    this.name = "RuleValidationError";
    this.errors = errors;
  }
}

// --- sessions (DASH-11) ---

type UnauthorizedListener = () => void;
const unauthorizedListeners = new Set<UnauthorizedListener>();

/** Call `listener` whenever an API request comes back 401, i.e. the session
 * has expired or was signed out elsewhere. Returns an unsubscribe function. */
export function onUnauthorized(listener: UnauthorizedListener): () => void {
  unauthorizedListeners.add(listener);
  return () => {
    unauthorizedListeners.delete(listener);
  };
}

/** fetch() against the API. `credentials: "include"` sends the session cookie
 * even when the dashboard runs on its own origin (the Vite dev server). */
function rawApiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  return fetch(`${apiBaseUrl()}${path}`, { ...init, credentials: "include" });
}

/** rawApiFetch for the data endpoints: a 401 tells the onUnauthorized
 * listeners, which send the user to the sign-in page. */
async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const response = await rawApiFetch(path, init);
  if (response.status === 401) {
    unauthorizedListeners.forEach((listener) => listener());
  }
  return response;
}

export interface SessionInfo {
  username: string;
  /** Unix epoch seconds. */
  expires_at: number;
}

export type SessionCheck =
  | { kind: "signed-in"; session: SessionInfo }
  | { kind: "signed-out" }
  /** The API has sign-in switched off (or predates it): no sign-in needed. */
  | { kind: "not-required" };

/** Who is signed in, according to the session cookie. */
export async function fetchSession(): Promise<SessionCheck> {
  let response: Response;
  try {
    response = await rawApiFetch("/auth/session");
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (response.status === 401) return { kind: "signed-out" };
  if (response.status === 404) return { kind: "not-required" };
  if (!response.ok) {
    throw new ApiError(`Request failed with status ${response.status}`, response.status);
  }
  const body = (await response.json()) as { username: string | null; expires_at: number | null };
  if (body.username === null || body.expires_at === null) return { kind: "not-required" };
  return { kind: "signed-in", session: { username: body.username, expires_at: body.expires_at } };
}

function retryAfterText(response: Response): string {
  const seconds = Number(response.headers?.get("Retry-After"));
  if (!Number.isFinite(seconds) || seconds <= 0) return "Try again in a few minutes.";
  if (seconds < 90) return `Try again in ${Math.ceil(seconds)} seconds.`;
  return `Try again in ${Math.ceil(seconds / 60)} minutes.`;
}

/** Sign in; the API sets the session cookie. Throws an ApiError whose message
 * is ready to show under the form. */
export async function signIn(username: string, password: string): Promise<SessionInfo> {
  let response: Response;
  try {
    response = await rawApiFetch("/auth/login", jsonBody("POST", { username, password }));
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (response.ok) return (await response.json()) as SessionInfo;
  switch (response.status) {
    case 401:
      throw new ApiError("Wrong username or password.", 401);
    case 422:
      throw new ApiError("Enter a username and a password.", 422);
    case 429:
      throw new ApiError(`Too many sign-in attempts. ${retryAfterText(response)}`, 429);
    case 503:
      throw new ApiError(
        "Sign-in isn't set up on the server. Set PULSE_ADMIN_PASSWORD_HASH for the API.",
        503,
      );
    default:
      throw new ApiError(`Sign-in failed (status ${response.status}).`, response.status);
  }
}

/** Sign out: the API revokes the session and clears the cookie. */
export async function signOut(): Promise<void> {
  let response: Response;
  try {
    response = await rawApiFetch("/auth/logout", { method: "POST" });
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (!response.ok) {
    throw new ApiError(`Sign-out failed (status ${response.status}).`, response.status);
  }
}

// --- data endpoints ---

async function getJson<T>(path: string, host: string): Promise<T> {
  let response: Response;
  try {
    response = await apiFetch(path);
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }

  if (response.status === 404) {
    throw new HostNotFoundError(host);
  }
  if (!response.ok) {
    throw new ApiError(`Request failed with status ${response.status}`, response.status);
  }
  return (await response.json()) as T;
}

export async function fetchHosts(): Promise<FleetHost[]> {
  let response: Response;
  try {
    response = await apiFetch("/hosts");
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (!response.ok) {
    throw new ApiError(`Request failed with status ${response.status}`, response.status);
  }
  const data = (await response.json()) as FleetHostsResponse;
  return data.hosts;
}

export async function fetchHostSummary(host: string): Promise<HostSummary> {
  return getJson<HostSummary>(`/hosts/${encodeURIComponent(host)}`, host);
}

export async function fetchLatestMetrics(host: string): Promise<LatestMetric[]> {
  const data = await getJson<LatestMetricsResponse>(
    `/hosts/${encodeURIComponent(host)}/metrics/latest`,
    host,
  );
  return data.metrics;
}

export async function fetchMetricHistory(
  host: string,
  name: string,
  start?: number,
  end?: number,
): Promise<HistoryResponse> {
  const params = new URLSearchParams();
  if (start !== undefined) params.set("start", String(start));
  if (end !== undefined) params.set("end", String(end));
  const query = params.toString() ? `?${params.toString()}` : "";

  return getJson<HistoryResponse>(
    `/hosts/${encodeURIComponent(host)}/metrics/${encodeURIComponent(name)}${query}`,
    host,
  );
}

export interface AnomalyOptions {
  /** Seconds of trailing samples each baseline covers (the API's default is 1h). */
  window?: number;
  /** Flag samples at least this many standard deviations off (default 3). */
  sigma?: number;
}

/** The runs of samples at least `sigma` from their rolling baseline (DASH-10). */
export async function fetchMetricAnomalies(
  host: string,
  name: string,
  start?: number,
  end?: number,
  { window, sigma }: AnomalyOptions = {},
): Promise<AnomaliesResponse> {
  const params = new URLSearchParams();
  if (start !== undefined) params.set("start", String(start));
  if (end !== undefined) params.set("end", String(end));
  if (window !== undefined) params.set("window", String(window));
  if (sigma !== undefined) params.set("sigma", String(sigma));
  const query = params.toString() ? `?${params.toString()}` : "";

  return getJson<AnomaliesResponse>(
    `/hosts/${encodeURIComponent(host)}/metrics/${encodeURIComponent(name)}/anomalies${query}`,
    host,
  );
}

// FastAPI's 422 body: {"detail": [{"loc": ["body", "threshold"], "msg": "..."}, ...]}.
// The field is the top-level one after "body", so a nested problem like
// ["body", "tag_filter", "core"] is reported against the tag_filter field.
async function fieldErrors(response: Response): Promise<FieldError[]> {
  try {
    const body = (await response.json()) as { detail?: unknown };
    if (!Array.isArray(body.detail)) return [];
    return body.detail.map((item: { loc?: unknown[]; msg?: string }) => {
      const loc = (item.loc ?? []).filter((part) => typeof part === "string" && part !== "body");
      return { field: String(loc[0] ?? "rule"), message: item.msg ?? "Invalid value" };
    });
  } catch {
    return [];
  }
}

async function ruleRequest(path: string, init?: RequestInit): Promise<Response> {
  let response: Response;
  try {
    response = await apiFetch(path, init);
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (response.status === 422) {
    throw new RuleValidationError(await fieldErrors(response));
  }
  if (response.status === 404) {
    throw new ApiError("This rule no longer exists. It may have been deleted elsewhere.", 404);
  }
  if (!response.ok) {
    throw new ApiError(`Request failed with status ${response.status}`, response.status);
  }
  return response;
}

function jsonBody(method: string, body: unknown): RequestInit {
  return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
}

export async function fetchRules(): Promise<AlertRule[]> {
  const data = (await (await ruleRequest("/rules")).json()) as AlertRulesResponse;
  return data.rules;
}

export async function createRule(rule: AlertRuleInput): Promise<AlertRule> {
  return (await (await ruleRequest("/rules", jsonBody("POST", rule))).json()) as AlertRule;
}

export async function updateRule(id: number, rule: AlertRuleInput): Promise<AlertRule> {
  return (await (await ruleRequest(`/rules/${id}`, jsonBody("PUT", rule))).json()) as AlertRule;
}

export async function deleteRule(id: number): Promise<void> {
  await ruleRequest(`/rules/${id}`, { method: "DELETE" });
}

export interface AlertFilters {
  host?: string;
  state?: AlertState;
  limit?: number;
}

export async function fetchAlerts(filters: AlertFilters = {}): Promise<AlertHistoryResponse> {
  const params = new URLSearchParams();
  if (filters.host) params.set("host", filters.host);
  if (filters.state) params.set("state", filters.state);
  if (filters.limit !== undefined) params.set("limit", String(filters.limit));
  const query = params.toString() ? `?${params.toString()}` : "";

  let response: Response;
  try {
    response = await apiFetch(`/alerts${query}`);
  } catch {
    throw new ApiError("Could not reach the ingestion API.", 0);
  }
  if (!response.ok) {
    throw new ApiError(`Request failed with status ${response.status}`, response.status);
  }
  return (await response.json()) as AlertHistoryResponse;
}

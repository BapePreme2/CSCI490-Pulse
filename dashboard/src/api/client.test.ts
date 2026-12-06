import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ApiError,
  HostNotFoundError,
  RuleValidationError,
  createRule,
  deleteRule,
  fetchAlerts,
  fetchHostSummary,
  fetchHosts,
  fetchLatestMetrics,
  fetchMetricAnomalies,
  fetchMetricHistory,
  fetchRules,
  fetchSession,
  onUnauthorized,
  signIn,
  signOut,
  updateRule,
} from "./client";
import type { AlertRuleInput } from "./types";

afterEach(() => {
  vi.unstubAllGlobals();
});

// Every request sends the session cookie, even cross-origin in dev (DASH-11).
const WITH_COOKIE = { credentials: "include" };

function mockFetch(response: Partial<Response>) {
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, status: 200, json: async () => ({}), ...response });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

describe("fetchLatestMetrics", () => {
  it("returns the metrics array on success", async () => {
    mockFetch({
      json: async () => ({
        host: "web-1",
        metrics: [{ name: "cpu.usage", unit: "percent", tags: {}, value: 1, timestamp: 1 }],
      }),
    });

    const metrics = await fetchLatestMetrics("web-1");

    expect(metrics).toHaveLength(1);
    expect(metrics[0].name).toBe("cpu.usage");
  });

  it("requests the expected URL, escaping the hostname", async () => {
    const fetchMock = mockFetch({ json: async () => ({ host: "a/b", metrics: [] }) });

    await fetchLatestMetrics("a/b");

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/hosts/a%2Fb/metrics/latest", WITH_COOKIE);
  });

  it("throws HostNotFoundError on a 404", async () => {
    mockFetch({ ok: false, status: 404 });

    await expect(fetchLatestMetrics("nope")).rejects.toThrow(HostNotFoundError);
  });

  it("throws ApiError on other non-2xx statuses", async () => {
    mockFetch({ ok: false, status: 503 });

    await expect(fetchLatestMetrics("web-1")).rejects.toThrow(ApiError);
  });

  it("throws ApiError when the network request itself fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));

    await expect(fetchLatestMetrics("web-1")).rejects.toThrow(ApiError);
  });
});

describe("fetchMetricAnomalies", () => {
  const empty = { host: "web-1", name: "cpu.usage", start: 0, end: 0, window_seconds: 3600, min_samples: 30, sigma: 3, series: [] };

  it("asks for the range, window and sigma given", async () => {
    const fetchMock = mockFetch({ json: async () => empty });

    const response = await fetchMetricAnomalies("web 1", "cpu.usage", 100, 200, { window: 600, sigma: 2.5 });

    expect(response).toEqual(empty);
    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost:8000/hosts/web%201/metrics/cpu.usage/anomalies?start=100&end=200&window=600&sigma=2.5",
      WITH_COOKIE,
    );
  });

  it("leaves the API's defaults alone when nothing is given", async () => {
    const fetchMock = mockFetch({ json: async () => empty });

    await fetchMetricAnomalies("web-1", "cpu.usage");

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/hosts/web-1/metrics/cpu.usage/anomalies", WITH_COOKIE);
  });

  it("throws HostNotFoundError for an unknown host", async () => {
    mockFetch({ ok: false, status: 404 });

    await expect(fetchMetricAnomalies("nope", "cpu.usage")).rejects.toBeInstanceOf(HostNotFoundError);
  });
});

describe("fetchMetricHistory", () => {
  it("returns the response on success", async () => {
    mockFetch({
      json: async () => ({
        host: "web-1",
        name: "cpu.usage",
        start: 0,
        end: 100,
        series: [{ unit: "percent", tags: {}, points: [{ timestamp: 50, value: 12.5 }] }],
      }),
    });

    const history = await fetchMetricHistory("web-1", "cpu.usage");

    expect(history.series).toHaveLength(1);
    expect(history.series[0].points[0].value).toBe(12.5);
  });

  it("omits start/end from the query string when not given", async () => {
    const fetchMock = mockFetch({ json: async () => ({ host: "web-1", name: "cpu.usage", start: 0, end: 0, series: [] }) });

    await fetchMetricHistory("web-1", "cpu.usage");

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/hosts/web-1/metrics/cpu.usage", WITH_COOKIE);
  });

  it("includes start/end and escapes the metric name when given", async () => {
    const fetchMock = mockFetch({ json: async () => ({ host: "web-1", name: "cpu.usage", start: 1, end: 2, series: [] }) });

    await fetchMetricHistory("web-1", "cpu/usage", 1, 2);

    expect(fetchMock).toHaveBeenCalledWith(
      "http://localhost:8000/hosts/web-1/metrics/cpu%2Fusage?start=1&end=2",
      WITH_COOKIE,
    );
  });

  it("throws HostNotFoundError on a 404", async () => {
    mockFetch({ ok: false, status: 404 });

    await expect(fetchMetricHistory("nope", "cpu.usage")).rejects.toThrow(HostNotFoundError);
  });

  it("throws ApiError on other non-2xx statuses", async () => {
    mockFetch({ ok: false, status: 400 });

    await expect(fetchMetricHistory("web-1", "cpu.usage")).rejects.toThrow(ApiError);
  });
});

describe("fetchHosts", () => {
  it("returns the hosts array on success", async () => {
    mockFetch({
      json: async () => ({
        hosts: [
          { hostname: "web-1", first_seen_at: 1, last_seen_at: 2, cpu_usage: 10, memory_percent: 50 },
        ],
      }),
    });

    const hosts = await fetchHosts();

    expect(hosts).toEqual([
      { hostname: "web-1", first_seen_at: 1, last_seen_at: 2, cpu_usage: 10, memory_percent: 50 },
    ]);
  });

  it("requests /hosts", async () => {
    const fetchMock = mockFetch({ json: async () => ({ hosts: [] }) });

    await fetchHosts();

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/hosts", WITH_COOKIE);
  });

  it("throws ApiError on a non-2xx status (no per-host 404 case exists here)", async () => {
    mockFetch({ ok: false, status: 503 });

    await expect(fetchHosts()).rejects.toThrow(ApiError);
  });

  it("throws ApiError when the network request itself fails", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));

    await expect(fetchHosts()).rejects.toThrow(ApiError);
  });
});

describe("fetchHostSummary", () => {
  it("returns the summary on success", async () => {
    mockFetch({
      json: async () => ({
        hostname: "web-1", first_seen_at: 1, last_seen_at: 2, status: "online", cpu_usage: 10, memory_percent: 50,
      }),
    });

    const summary = await fetchHostSummary("web-1");

    expect(summary.status).toBe("online");
  });

  it("requests /hosts/{host}, escaping the hostname", async () => {
    const fetchMock = mockFetch({
      json: async () => ({ hostname: "a/b", first_seen_at: 0, last_seen_at: 0, status: "online", cpu_usage: null, memory_percent: null }),
    });

    await fetchHostSummary("a/b");

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/hosts/a%2Fb", WITH_COOKIE);
  });

  it("throws HostNotFoundError on a 404", async () => {
    mockFetch({ ok: false, status: 404 });

    await expect(fetchHostSummary("nope")).rejects.toThrow(HostNotFoundError);
  });

  it("throws ApiError on other non-2xx statuses", async () => {
    mockFetch({ ok: false, status: 503 });

    await expect(fetchHostSummary("web-1")).rejects.toThrow(ApiError);
  });
});

const RULE_INPUT: AlertRuleInput = {
  name: "High CPU",
  metric_name: "cpu.usage",
  operator: ">",
  threshold: 80,
  duration_seconds: 300,
  host: null,
  tag_filter: { core: null },
  enabled: true,
  kind: "threshold",
  baseline_seconds: null,
};

describe("alert rule requests", () => {
  it("fetchRules returns the rules array", async () => {
    const fetchMock = mockFetch({ json: async () => ({ rules: [{ ...RULE_INPUT, id: 1 }] }) });

    const rules = await fetchRules();

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/rules", WITH_COOKIE);
    expect(rules.map((r) => r.id)).toEqual([1]);
  });

  it("createRule POSTs the rule as JSON and returns the stored rule", async () => {
    const fetchMock = mockFetch({ status: 201, json: async () => ({ ...RULE_INPUT, id: 7 }) });

    const created = await createRule(RULE_INPUT);

    expect(created.id).toBe(7);
    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/rules", {
      credentials: "include",
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(RULE_INPUT),
    });
  });

  it("updateRule PUTs to the rule's own URL", async () => {
    const fetchMock = mockFetch({ json: async () => ({ ...RULE_INPUT, id: 7 }) });

    await updateRule(7, RULE_INPUT);

    expect(fetchMock.mock.calls[0][0]).toBe("http://localhost:8000/rules/7");
    expect(fetchMock.mock.calls[0][1].method).toBe("PUT");
  });

  it("deleteRule sends DELETE and doesn't try to parse the empty 204 body", async () => {
    const json = vi.fn();
    const fetchMock = mockFetch({ status: 204, json });

    await deleteRule(7);

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/rules/7", {
      method: "DELETE",
      credentials: "include",
    });
    expect(json).not.toHaveBeenCalled();
  });

  it("turns a 422 into a RuleValidationError listing each top-level field", async () => {
    mockFetch({
      ok: false,
      status: 422,
      json: async () => ({
        detail: [
          { loc: ["body", "threshold"], msg: "Input should be a finite number" },
          { loc: ["body", "tag_filter", "core"], msg: "bad tag" },
          { loc: ["body", "host"], msg: "Unknown host: ghost (it has never reported)" },
        ],
      }),
    });

    const error = await createRule(RULE_INPUT).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(RuleValidationError);
    expect((error as RuleValidationError).errors).toEqual([
      { field: "threshold", message: "Input should be a finite number" },
      { field: "tag_filter", message: "bad tag" },
      { field: "host", message: "Unknown host: ghost (it has never reported)" },
    ]);
  });

  it("still throws RuleValidationError when a 422 body is unreadable", async () => {
    mockFetch({ ok: false, status: 422, json: async () => { throw new SyntaxError("not json"); } });

    const error = await createRule(RULE_INPUT).catch((e: unknown) => e);

    expect(error).toBeInstanceOf(RuleValidationError);
    expect((error as RuleValidationError).errors).toEqual([]);
  });

  it("explains a 404 as a rule that no longer exists", async () => {
    mockFetch({ ok: false, status: 404 });

    await expect(updateRule(9, RULE_INPUT)).rejects.toThrow("This rule no longer exists");
  });

  it("throws ApiError on other failures and when the API is unreachable", async () => {
    mockFetch({ ok: false, status: 503 });
    await expect(fetchRules()).rejects.toThrow(ApiError);

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    await expect(deleteRule(1)).rejects.toThrow("Could not reach the ingestion API.");
  });
});

describe("fetchAlerts", () => {
  it("returns the whole response, since the page needs has_more and firing_count too", async () => {
    const body = { alerts: [], has_more: true, firing_count: 2 };
    mockFetch({ json: async () => body });

    expect(await fetchAlerts()).toEqual(body);
  });

  it("requests /alerts with no query string when there are no filters", async () => {
    const fetchMock = mockFetch({ json: async () => ({ alerts: [], has_more: false, firing_count: 0 }) });

    await fetchAlerts();

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/alerts", WITH_COOKIE);
  });

  it("sends the filters and limit, escaping the host", async () => {
    const fetchMock = mockFetch({ json: async () => ({ alerts: [], has_more: false, firing_count: 0 }) });

    await fetchAlerts({ host: "a b&c", state: "firing", limit: 200 });

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/alerts?host=a+b%26c&state=firing&limit=200", WITH_COOKIE);
  });

  it("throws ApiError on a non-2xx status and when the API is unreachable", async () => {
    mockFetch({ ok: false, status: 503 });
    await expect(fetchAlerts()).rejects.toThrow(ApiError);

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Failed to fetch")));
    await expect(fetchAlerts()).rejects.toThrow("Could not reach the ingestion API.");
  });
});

describe("sessions (DASH-11)", () => {
  function headers(values: Record<string, string>) {
    return { get: (name: string) => values[name] ?? null } as unknown as Headers;
  }

  it("fetchSession reports the signed-in user", async () => {
    const fetchMock = mockFetch({ json: async () => ({ username: "admin", expires_at: 1800000000 }) });

    expect(await fetchSession()).toEqual({
      kind: "signed-in",
      session: { username: "admin", expires_at: 1800000000 },
    });
    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/auth/session", WITH_COOKIE);
  });

  it("fetchSession reports signed-out on a 401", async () => {
    mockFetch({ ok: false, status: 401 });

    expect(await fetchSession()).toEqual({ kind: "signed-out" });
  });

  it("fetchSession says no sign-in is needed when the API has it switched off", async () => {
    mockFetch({ json: async () => ({ username: null, expires_at: null }) });

    expect(await fetchSession()).toEqual({ kind: "not-required" });
  });

  it("fetchSession says no sign-in is needed for an API without sign-in endpoints", async () => {
    mockFetch({ ok: false, status: 404 });

    expect(await fetchSession()).toEqual({ kind: "not-required" });
  });

  it("fetchSession throws ApiError on other failures", async () => {
    mockFetch({ ok: false, status: 503 });
    await expect(fetchSession()).rejects.toMatchObject({ status: 503 });

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    await expect(fetchSession()).rejects.toMatchObject({ status: 0 });
  });

  it("fetchSession's 401 does not count as an expired session", async () => {
    mockFetch({ ok: false, status: 401 });
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);

    await fetchSession();

    expect(listener).not.toHaveBeenCalled();
    unsubscribe();
  });

  it("signIn posts the credentials with the cookie and returns the session", async () => {
    const fetchMock = mockFetch({ json: async () => ({ username: "admin", expires_at: 1800000000 }) });

    expect(await signIn("admin", "pw")).toEqual({ username: "admin", expires_at: 1800000000 });
    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: "admin", password: "pw" }),
      credentials: "include",
    });
  });

  it.each([
    [401, {}, "Wrong username or password."],
    [422, {}, "Enter a username and a password."],
    [429, { "Retry-After": "30" }, "Too many sign-in attempts. Try again in 30 seconds."],
    [429, { "Retry-After": "600" }, "Too many sign-in attempts. Try again in 10 minutes."],
    [429, {}, "Too many sign-in attempts. Try again in a few minutes."],
    [503, {}, "Sign-in isn't set up on the server. Set PULSE_ADMIN_PASSWORD_HASH for the API."],
    [500, {}, "Sign-in failed (status 500)."],
  ])("signIn explains a %i", async (status, values, message) => {
    mockFetch({ ok: false, status, headers: headers(values) });

    const error = await signIn("admin", "pw").catch((e: unknown) => e);

    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).message).toBe(message);
    expect((error as ApiError).status).toBe(status);
  });

  it("signIn explains an unreachable API", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));

    await expect(signIn("admin", "pw")).rejects.toThrow("Could not reach the ingestion API.");
  });

  it("signOut posts to the logout endpoint with the cookie", async () => {
    const fetchMock = mockFetch({ status: 204 });

    await signOut();

    expect(fetchMock).toHaveBeenCalledWith("http://localhost:8000/auth/logout", {
      method: "POST",
      credentials: "include",
    });
  });

  it("signOut throws when the API can't sign out", async () => {
    mockFetch({ ok: false, status: 500 });
    await expect(signOut()).rejects.toBeInstanceOf(ApiError);

    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("network down")));
    await expect(signOut()).rejects.toMatchObject({ status: 0 });
  });

  it("a 401 from a data endpoint tells the onUnauthorized listeners, until they unsubscribe", async () => {
    mockFetch({ ok: false, status: 401 });
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);

    await expect(fetchHosts()).rejects.toMatchObject({ status: 401 });
    await expect(fetchRules()).rejects.toMatchObject({ status: 401 });
    expect(listener).toHaveBeenCalledTimes(2);

    unsubscribe();
    await expect(fetchAlerts()).rejects.toMatchObject({ status: 401 });
    expect(listener).toHaveBeenCalledTimes(2);
  });

  it("other failures don't tell the onUnauthorized listeners", async () => {
    mockFetch({ ok: false, status: 503 });
    const listener = vi.fn();
    const unsubscribe = onUnauthorized(listener);

    await expect(fetchHosts()).rejects.toMatchObject({ status: 503 });

    expect(listener).not.toHaveBeenCalled();
    unsubscribe();
  });
});

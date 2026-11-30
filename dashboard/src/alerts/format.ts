import type { Alert } from "../api/types";

/** What happened to an alert, as the API's notifications tell it apart:
 * a "not evaluated" resolve is not a recovery. */
export type AlertOutcome = "firing" | "recovered" | "not_evaluated";

export function alertOutcome(alert: Pick<Alert, "state" | "resolve_reason">): AlertOutcome {
  if (alert.state === "firing") return "firing";
  return alert.resolve_reason === "recovered" ? "recovered" : "not_evaluated";
}

export const OUTCOME_LABELS: Record<AlertOutcome, string> = {
  firing: "Firing",
  recovered: "Resolved",
  not_evaluated: "No longer evaluated",
};

/** Whole seconds it fired: until it resolved, or until `now` while it still
 * is. `now` defaults to the real current time but is overridable for tests. */
export function firingSeconds(
  alert: Pick<Alert, "fired_at" | "resolved_at">,
  now: number = Date.now() / 1000,
): number {
  return Math.max(0, Math.round((alert.resolved_at ?? now) - alert.fired_at));
}

/** How long a host-down alert's host went without reporting: up to now while
 * it fires; once it recovered, until the report that ended the silence (the
 * last check measured `last_value` seconds since that report); and at least
 * the last check's silence once it's no longer evaluated. Whole seconds. */
export function silenceSeconds(
  alert: Pick<Alert, "state" | "resolve_reason" | "pending_since" | "resolved_at" | "last_value">,
  now: number = Date.now() / 1000,
): number {
  const outcome = alertOutcome(alert);
  if (outcome === "firing") return Math.max(0, Math.round(now - alert.pending_since));
  if (outcome === "recovered") {
    return Math.max(0, Math.round((alert.resolved_at ?? now) - alert.last_value - alert.pending_since));
  }
  return Math.round(alert.last_value);
}

/** "cpu.usage{core=0}", the way the API's notifications name a series, or
 * just the metric name when it has no tags. */
export function describeSeries(alert: Pick<Alert, "metric_name" | "tags">): string {
  const tags = Object.keys(alert.tags)
    .sort()
    .map((key) => `${key}=${alert.tags[key]}`)
    .join(",");
  return tags ? `${alert.metric_name}{${tags}}` : alert.metric_name;
}

/** 95 -> "95 percent", 37.123456 -> "37.1235 percent" (6 significant digits). */
export function formatAlertValue(value: number, unit: string): string {
  return `${formatNumber(value)} ${unit}`;
}

/** An anomaly alert's last baseline, "22.4 ± 6.1 percent", or null for a
 * threshold alert. */
export function formatBaseline(
  alert: Pick<Alert, "kind" | "unit" | "last_baseline_mean" | "last_baseline_stddev">,
): string | null {
  if (alert.kind !== "anomaly" || alert.last_baseline_mean === null || alert.last_baseline_stddev === null) {
    return null;
  }
  return `${formatNumber(alert.last_baseline_mean)} ± ${formatNumber(alert.last_baseline_stddev)} ${alert.unit}`;
}

function formatNumber(value: number): string {
  return Number.isInteger(value) ? String(value) : String(Number(value.toPrecision(6)));
}

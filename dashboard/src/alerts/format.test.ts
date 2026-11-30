import { describe, expect, it } from "vitest";
import { alertOutcome, describeSeries, firingSeconds, formatAlertValue, silenceSeconds } from "./format";

describe("alertOutcome", () => {
  it("tells firing, recovered, and no-longer-evaluated apart", () => {
    expect(alertOutcome({ state: "firing", resolve_reason: null })).toBe("firing");
    expect(alertOutcome({ state: "resolved", resolve_reason: "recovered" })).toBe("recovered");
    expect(alertOutcome({ state: "resolved", resolve_reason: "not_evaluated" })).toBe("not_evaluated");
  });
});

describe("firingSeconds", () => {
  it("measures a resolved alert from firing to resolving", () => {
    expect(firingSeconds({ fired_at: 1000, resolved_at: 1425.4 }, 99999)).toBe(425);
  });

  it("measures a firing alert up to now", () => {
    expect(firingSeconds({ fired_at: 1000, resolved_at: null }, 1300)).toBe(300);
  });

  it("never goes negative when the browser's clock is behind the API's", () => {
    expect(firingSeconds({ fired_at: 1000, resolved_at: null }, 990)).toBe(0);
  });
});

describe("silenceSeconds", () => {
  // The host last reported at 1000; the alert fired at 1120.
  const silent = { state: "firing", resolve_reason: null, pending_since: 1000, resolved_at: null, last_value: 120 } as const;

  it("measures a firing alert's silence up to now", () => {
    expect(silenceSeconds(silent, 1300.4)).toBe(300);
  });

  it("never goes negative when the browser's clock is behind the API's", () => {
    expect(silenceSeconds(silent, 990)).toBe(0);
  });

  it("ends a recovered alert's silence at the report that ended it", () => {
    // Resolved at 1500 by a check that found the host reported 5s before.
    expect(silenceSeconds({ ...silent, state: "resolved", resolve_reason: "recovered", resolved_at: 1500, last_value: 5 })).toBe(
      495,
    );
  });

  it("gives a no-longer-evaluated alert the silence its last check saw", () => {
    expect(
      silenceSeconds({ ...silent, state: "resolved", resolve_reason: "not_evaluated", resolved_at: 1500, last_value: 450 }),
    ).toBe(450);
  });
});

describe("describeSeries", () => {
  it("names the series with its tags sorted, like the notifications do", () => {
    expect(describeSeries({ metric_name: "disk.usage", tags: { mount: "/", environment: "demo" } })).toBe(
      "disk.usage{environment=demo,mount=/}",
    );
  });

  it("is just the metric name without tags", () => {
    expect(describeSeries({ metric_name: "memory.used", tags: {} })).toBe("memory.used");
  });
});

describe("formatAlertValue", () => {
  it.each([
    [95, "percent", "95 percent"],
    [93.25, "percent", "93.25 percent"],
    [37.123456789, "percent", "37.1235 percent"],
    [16000000000, "bytes", "16000000000 bytes"],
  ])("formats %d %s as %s", (value, unit, expected) => {
    expect(formatAlertValue(value, unit)).toBe(expected);
  });
});

import { describe, expect, it } from "vitest";
import { describeCondition, describeTagFilter, formatDuration } from "./format";

describe("formatDuration", () => {
  it.each([
    [0, "0s"],
    [45, "45s"],
    [60, "1m"],
    [90, "1m 30s"],
    [300, "5m"],
    [3600, "1h"],
    [5400, "1h 30m"],
    [3661, "1h 1m 1s"],
    [86400, "24h"],
  ])("formats %i seconds as %s", (seconds, expected) => {
    expect(formatDuration(seconds)).toBe(expected);
  });
});

const THRESHOLD = { kind: "threshold", baseline_seconds: null } as const;

describe("describeCondition", () => {
  it("includes the sustained duration", () => {
    expect(describeCondition({ ...THRESHOLD, metric_name: "cpu.usage", operator: ">", threshold: 80, duration_seconds: 300 })).toBe(
      "cpu.usage > 80 for 5m",
    );
  });

  it("omits the duration for a rule that fires on the first sample", () => {
    expect(describeCondition({ ...THRESHOLD, metric_name: "disk.free", operator: "<", threshold: 2.5, duration_seconds: 0 })).toBe(
      "disk.free < 2.5",
    );
  });
});

describe("describeCondition for anomaly rules", () => {
  it("reads as sigma above or below the baseline over its window", () => {
    expect(
      describeCondition({
        kind: "anomaly",
        baseline_seconds: 3600,
        metric_name: "cpu.usage",
        operator: ">",
        threshold: 3,
        duration_seconds: 60,
      }),
    ).toBe("cpu.usage > baseline + 3σ (1h window) for 1m");
    expect(
      describeCondition({
        kind: "anomaly",
        baseline_seconds: 900,
        metric_name: "network.bytes_recv",
        operator: "<=",
        threshold: -2.5,
        duration_seconds: 0,
      }),
    ).toBe("network.bytes_recv <= baseline - 2.5σ (15m window)");
  });
});

describe("describeCondition for host-down rules", () => {
  it("reads as how long without a report, like the notifications", () => {
    const rule = { kind: "host_down", baseline_seconds: null, metric_name: "host.silence", operator: ">=", duration_seconds: 0 } as const;

    expect(describeCondition({ ...rule, threshold: 90 })).toBe("no report for 1m 30s");
    expect(describeCondition({ ...rule, threshold: 3600 })).toBe("no report for 1h");
    expect(describeCondition({ ...rule, threshold: 90.5 })).toBe("no report for 1m 31s");
  });
});

describe("describeTagFilter", () => {
  it("is empty for no filter", () => {
    expect(describeTagFilter({})).toBe("");
  });

  it("describes required values and absent tags", () => {
    expect(describeTagFilter({ core: null, mount: "/" })).toBe("no core tag, mount = /");
  });
});

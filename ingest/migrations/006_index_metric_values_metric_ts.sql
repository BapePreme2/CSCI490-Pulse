-- OPS-06: the rule evaluator's access pattern. Every cycle it asks, for each
-- enabled rule, for one metric's recent samples across every host. The
-- natural-key index (host_id, metric_id, ts, tags) leads with host_id, so it
-- can't answer that for a fleet-wide rule, and before this index the
-- evaluator read all of metric_values every 10 seconds: its cost grew with
-- total history, not with the size of the fleet. This index turns it into a
-- range scan of each rule's metric over its window. See
-- docs/ops-06-load-test.md for the measurements.
CREATE INDEX metric_values_metric_ts_idx ON metric_values (metric_id, ts);

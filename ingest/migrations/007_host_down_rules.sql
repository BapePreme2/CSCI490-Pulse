-- Host-down rules (ALERT-06): fire when a host stops reporting. The value a
-- host-down rule watches isn't a sample an agent sends; the evaluator works
-- it out each cycle as the seconds since the API last heard from the host
-- (hosts.last_seen_at, the API's own clock, the same timestamp that marks a
-- host offline on the dashboard). Calling that value `host.silence` lets a
-- host-down rule keep the shape of a threshold rule: "host.silence >= 120"
-- fires once a host has been silent for two minutes, and an alert stores
-- the silence as its value like any other.
--
-- So a host-down rule is always metric host.silence, operator >=, a
-- threshold in seconds, and no duration of its own (the threshold already
-- is one). The threshold starts at 30, the silence that marks a host
-- offline (STALE_AFTER_SECONDS): a healthy host reporting every 10 seconds
-- would look briefly "down" between reports under anything much shorter.
-- It has no tag filter, since it watches hosts, not series.
ALTER TABLE alert_rules
    DROP CONSTRAINT alert_rules_kind_check,
    ADD CONSTRAINT alert_rules_kind_check CHECK (kind IN ('threshold', 'anomaly', 'host_down')),
    DROP CONSTRAINT alert_rules_check,
    ADD CONSTRAINT alert_rules_check CHECK (
        (kind = 'threshold' AND baseline_seconds IS NULL)
     OR (kind = 'anomaly' AND baseline_seconds IS NOT NULL
         AND ((operator IN ('>', '>=') AND threshold > 0) OR (operator IN ('<', '<=') AND threshold < 0)))
     OR (kind = 'host_down' AND baseline_seconds IS NULL
         AND metric_name = 'host.silence' AND operator = '>='
         AND threshold BETWEEN 30 AND 86400 AND duration_seconds = 0
         AND tag_filter = '{}'::jsonb)
    );

ALTER TABLE alerts
    DROP CONSTRAINT alerts_kind_check,
    ADD CONSTRAINT alerts_kind_check CHECK (kind IN ('threshold', 'anomaly', 'host_down'));

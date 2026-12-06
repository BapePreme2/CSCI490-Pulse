from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

MAX_TAGS = 20
MAX_TAG_LEN = 200
MAX_RULE_DURATION_SECONDS = 86400

# The same bounds as the baseline endpoint's `window` (pulse_ingest.anomaly).
DEFAULT_BASELINE_SECONDS = 3600
MIN_BASELINE_SECONDS = 60
MAX_BASELINE_SECONDS = 86400

# Host-down rules (ALERT-06) watch the seconds since a host last reported,
# which the evaluator works out itself (see migrations/007_host_down_rules.sql).
HOST_DOWN_METRIC = "host.silence"
HOST_DOWN_OPERATOR = ">="
# The silence that marks a host offline, store.STALE_AFTER_SECONDS (not
# imported: store imports this module).
MIN_HOST_DOWN_SECONDS = 30

Operator = Literal[">", ">=", "<", "<="]
RuleKind = Literal["threshold", "anomaly", "host_down"]


def _reject_nul(value: str) -> str:
    # Postgres text columns cannot store NUL characters.
    if "\x00" in value:
        raise ValueError("NUL characters are not allowed")
    return value


class MetricIn(BaseModel):
    """One sample, mirroring the agent's `Metric.to_dict()` output."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    value: float = Field(allow_inf_nan=False)
    unit: str = Field(min_length=1, max_length=32)
    tags: dict[str, str] = Field(default_factory=dict)
    timestamp: float = Field(gt=0, description="Unix epoch seconds")

    @field_validator("name", "unit")
    @classmethod
    def _check_text(cls, value: str) -> str:
        return _reject_nul(value)

    @field_validator("tags")
    @classmethod
    def _check_tags(cls, tags: dict[str, str]) -> dict[str, str]:
        if len(tags) > MAX_TAGS:
            raise ValueError(f"at most {MAX_TAGS} tags per metric")
        for key, val in tags.items():
            if not key or len(key) > MAX_TAG_LEN or len(val) > MAX_TAG_LEN:
                raise ValueError(f"tag keys/values must be 1-{MAX_TAG_LEN} chars")
            _reject_nul(key)
            _reject_nul(val)
        return tags


class MetricBatch(BaseModel):
    """Body of `POST /metrics`: one agent flush."""

    model_config = ConfigDict(extra="forbid")

    host: str = Field(min_length=1, max_length=255)
    metrics: list[MetricIn] = Field(min_length=1, max_length=5000)

    @field_validator("host")
    @classmethod
    def _check_host(cls, value: str) -> str:
        return _reject_nul(value)


class AlertRuleIn(BaseModel):
    """An alert rule: `metric_name operator threshold` held for `duration_seconds`.

    A `threshold` rule compares each sample's value with `threshold`. An
    `anomaly` rule compares how many standard deviations each sample is from
    the series' rolling baseline over the trailing `baseline_seconds`:
    `>` with threshold 3 is "more than 3 sigma above", `<` with -3 "more than
    3 sigma below". A `host_down` rule fires once a host has been silent for
    `threshold` seconds; it takes only a name, threshold, host, and enabled,
    and fills in the rest (host.silence >= threshold, no duration or filter).

    Mirrors the `alert_rules` table, except `host` is a hostname (None means
    fleet-wide) rather than a `hosts.id`.
    """

    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=200)
    metric_name: str = Field(min_length=1, max_length=200)
    operator: Operator
    threshold: float = Field(allow_inf_nan=False)
    duration_seconds: int = Field(ge=0, le=MAX_RULE_DURATION_SECONDS)
    host: str | None = Field(default=None, min_length=1, max_length=255)
    tag_filter: dict[str, str | None] = Field(default_factory=dict)
    enabled: bool = True
    kind: RuleKind = "threshold"
    # Anomaly rules only; defaults to DEFAULT_BASELINE_SECONDS for them.
    baseline_seconds: int | None = Field(default=None, ge=MIN_BASELINE_SECONDS, le=MAX_BASELINE_SECONDS)

    @field_validator("name", "metric_name", "host")
    @classmethod
    def _check_text(cls, value: str | None) -> str | None:
        return value if value is None else _reject_nul(value)

    @field_validator("tag_filter")
    @classmethod
    def _check_tag_filter(cls, tags: dict[str, str | None]) -> dict[str, str | None]:
        if len(tags) > MAX_TAGS:
            raise ValueError(f"at most {MAX_TAGS} tags in a filter")
        if "host" in tags:
            # The write path strips the `host` tag before storing samples, so
            # a filter on it would silently never match anything.
            raise ValueError("filter on a host with the `host` field, not a tag")
        for key, val in tags.items():
            if not key or len(key) > MAX_TAG_LEN or (val is not None and len(val) > MAX_TAG_LEN):
                raise ValueError(f"tag keys/values must be 1-{MAX_TAG_LEN} chars")
            _reject_nul(key)
            if val is not None:
                _reject_nul(val)
        return tags

    @model_validator(mode="before")
    @classmethod
    def _host_down_defaults(cls, data):
        # Every host-down rule watches the same value the same way, so a
        # client needn't send what it can't choose. Sent anyway (the
        # dashboard sends a rule back whole when editing it), they must
        # match; see _check_kind.
        if isinstance(data, dict) and data.get("kind") == "host_down":
            data = {"metric_name": HOST_DOWN_METRIC, "operator": HOST_DOWN_OPERATOR, "duration_seconds": 0, **data}
        return data

    @model_validator(mode="after")
    def _check_kind(self) -> AlertRuleIn:
        if self.kind != "anomaly" and self.baseline_seconds is not None:
            raise ValueError("baseline_seconds only applies to anomaly rules")
        if self.kind == "threshold":
            return self
        if self.kind == "host_down":
            if self.metric_name != HOST_DOWN_METRIC:
                raise ValueError(f"a host_down rule always watches {HOST_DOWN_METRIC}; leave metric_name out")
            if self.operator != HOST_DOWN_OPERATOR:
                raise ValueError(f"a host_down rule always uses {HOST_DOWN_OPERATOR}; leave operator out")
            if self.duration_seconds != 0:
                raise ValueError(
                    "a host_down rule has no duration_seconds: its threshold is how long the host must be silent"
                )
            if self.tag_filter:
                raise ValueError("a host_down rule watches hosts, not series, so it takes no tag_filter")
            if not MIN_HOST_DOWN_SECONDS <= self.threshold <= MAX_RULE_DURATION_SECONDS:
                raise ValueError(
                    f"a host_down rule's threshold is seconds of silence, "
                    f"{MIN_HOST_DOWN_SECONDS}-{MAX_RULE_DURATION_SECONDS}"
                )
            return self
        if self.baseline_seconds is None:
            self.baseline_seconds = DEFAULT_BASELINE_SECONDS
        # A deviation "above" is positive and "below" negative; the other way
        # round ("> baseline - 2 sigma") is true nearly all the time.
        if self.operator in (">", ">=") and self.threshold <= 0:
            raise ValueError("an anomaly rule with > or >= needs a positive threshold (sigma above the baseline)")
        if self.operator in ("<", "<=") and self.threshold >= 0:
            raise ValueError("an anomaly rule with < or <= needs a negative threshold (sigma below the baseline)")
        return self


class LoginIn(BaseModel):
    """Dashboard sign-in (SEC-03): the admin's username and password."""

    model_config = ConfigDict(extra="forbid")

    username: str = Field(min_length=1, max_length=128)
    # Bounded so a huge "password" can't be used to make each scrypt check
    # slower, and so the form never posts something unreasonable.
    password: str = Field(min_length=1, max_length=1024)

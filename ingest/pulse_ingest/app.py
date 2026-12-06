from __future__ import annotations

import logging
import math
import os
import time
from collections.abc import Iterable
from contextlib import asynccontextmanager
from typing import Literal

import psycopg
from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from psycopg_pool import PoolTimeout

from pulse_ingest import __version__
from pulse_ingest.alerts import DEFAULT_INTERVAL_SECONDS, AlertTracker, RuleEvaluator
from pulse_ingest.anomaly import (
    DEFAULT_SIGMA,
    DEFAULT_WINDOW_SECONDS,
    MAX_SIGMA,
    MAX_WINDOW_SECONDS,
    MIN_BASELINE_SAMPLES,
    MIN_WINDOW_SECONDS,
    Anomaly,
    BaselinePoint,
    find_anomalies,
    rolling_baseline,
)
from pulse_ingest.auth import (
    SESSION_COOKIE,
    DashboardAuth,
    LoginRateLimiter,
    Session,
    extract_bearer_token,
    is_valid_key,
    load_api_keys,
)
from pulse_ingest.migrate import database_url
from pulse_ingest.notify import SLACK_ENV_VAR, Channel, EmailChannel, EmailConfig, Notifier, SlackChannel, SlackConfig
from pulse_ingest.retention import Pruner, RetentionConfig, describe_time
from pulse_ingest.schemas import AlertRuleIn, LoginIn, MetricBatch
from pulse_ingest.store import (
    Alert,
    AlertRule,
    HistorySeries,
    HostSummary,
    PostgresMetricStore,
    Store,
    UnknownHostError,
)

# uvicorn configures only its own loggers (uvicorn/uvicorn.access/uvicorn.error);
# the root logger otherwise has no handler and a default level of WARNING, so
# this app's own INFO-level logs (e.g. new-host registration) would be silently
# dropped under a plain `uvicorn pulse_ingest.app:app` without this. A no-op if
# something else already configured the root logger's handlers.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")

logger = logging.getLogger(__name__)

# Agents authenticate with an API key, on these paths only.
AGENT_PATHS = {"/metrics"}
# Reachable without a session even when dashboard sign-in is on (SEC-04).
# Every other path, including FastAPI's /docs and /openapi.json and paths
# that don't exist, needs one: an allowlist, so a new endpoint is protected
# by default.
PUBLIC_PATHS = {"/health", "/auth/login", "/auth/logout", "/auth/session"}

DEFAULT_HISTORY_RANGE_SECONDS = 3600
MAX_HISTORY_RANGE_SECONDS = 30 * 24 * 3600

DEFAULT_ALERT_LIMIT = 100
MAX_ALERT_LIMIT = 1000


def _alert_interval() -> float:
    return float(os.environ.get("PULSE_ALERT_INTERVAL_SECONDS", DEFAULT_INTERVAL_SECONDS))


def _notifier() -> Notifier | None:
    channels: list[Channel] = []
    email = EmailConfig.from_env()
    if email is None:
        logger.info("Email notifications off (PULSE_SMTP_HOST not set)")
    else:
        logger.info(
            "Email notifications on: alerts go to %s via %s:%d (%s)",
            ", ".join(email.recipients), email.host, email.port, email.security,
        )
        channels.append(EmailChannel(email))
    slack = SlackConfig.from_env()
    if slack is None:
        logger.info("Slack notifications off (%s not set)", SLACK_ENV_VAR)
    else:
        # Only the host: the rest of the URL is the webhook's secret.
        logger.info("Slack notifications on: alerts post to the webhook at %s", slack.host)
        channels.append(SlackChannel(slack))
    return Notifier(channels) if channels else None


def _pruner(store: PostgresMetricStore) -> Pruner | None:
    retention = RetentionConfig.from_env()
    if not retention.enabled:
        logger.info("Sample pruning off (PULSE_RETENTION_DAYS=0): metric samples are kept forever")
        return None
    pruner = Pruner(store, retention)
    logger.info(
        "Sample pruning on: keeping %d days of samples, pruned nightly at %s (next %s)",
        retention.days, retention.prune_at.strftime("%H:%M"), describe_time(pruner.next_run),
    )
    return pruner


def _default_cors_origins() -> list[str]:
    raw = os.environ.get("PULSE_CORS_ORIGINS", "http://localhost:5173")
    return [origin.strip() for origin in raw.split(",") if origin.strip()]


def create_app(
    api_keys: Iterable[str] | None = None,
    store: Store | None = None,
    cors_origins: Iterable[str] | None = None,
    dashboard_auth: DashboardAuth | None = None,
    login_limiter: LoginRateLimiter | None = None,
) -> FastAPI:
    keys = frozenset(api_keys) if api_keys is not None else load_api_keys()
    if not keys:
        logger.warning("No API keys configured (PULSE_API_KEYS); all agent requests will be rejected")

    auth = dashboard_auth if dashboard_auth is not None else DashboardAuth.from_env()
    if auth.configured:
        logger.info("Dashboard login on for user %r", auth.username)
    else:
        logger.warning(
            "Dashboard login off: no PULSE_ADMIN_PASSWORD_HASH or PULSE_ADMIN_PASSWORD set, so the "
            "dashboard and rule endpoints are open to anyone who can reach the API"
        )
    limiter = login_limiter if login_limiter is not None else LoginRateLimiter.from_env()

    origins = list(cors_origins) if cors_origins is not None else _default_cors_origins()

    owned_store = PostgresMetricStore(database_url()) if store is None else None
    store = store or owned_store

    # Rule evaluation runs only against the app's own Postgres store, i.e. in
    # a real deployment; API tests that inject a fake store don't start it.
    # Run a single API process: each one would evaluate every rule.
    notifier = _notifier() if owned_store else None
    evaluator = (
        RuleEvaluator(owned_store, AlertTracker(owned_store, notifier), interval=_alert_interval())
        if owned_store
        else None
    )
    # Retention (STORE-04), likewise only for the app's own store.
    pruner = _pruner(owned_store) if owned_store else None

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if owned_store:
            owned_store.open()
        if notifier:
            notifier.start()
        if evaluator:
            evaluator.start()
        if pruner:
            pruner.start()
        try:
            yield
        finally:
            if pruner:
                pruner.stop()
            # Evaluator before the notifier, so its last notifications are
            # queued before the notifier drains and stops.
            if evaluator:
                evaluator.stop()
            if notifier:
                notifier.stop()
            if owned_store:
                owned_store.close()

    app = FastAPI(title="Pulse Ingest", version=__version__, lifespan=lifespan)

    @app.middleware("http")
    async def authenticate(request: Request, call_next):
        path = request.url.path.rstrip("/")
        if path in AGENT_PATHS:
            token = extract_bearer_token(request.headers.get("authorization"))
            if token is None or not is_valid_key(token, keys):
                return JSONResponse(
                    {"detail": "Invalid or missing API key"},
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    headers={"WWW-Authenticate": "Bearer"},
                )
        elif auth.configured and path not in PUBLIC_PATHS:
            # Dashboard endpoints (SEC-04): a valid session cookie, checked
            # before the request reaches any handler or reads its body.
            if auth.verify(request.cookies.get(SESSION_COOKIE)) is None:
                return JSONResponse({"detail": "Sign in required"}, status_code=status.HTTP_401_UNAUTHORIZED)
        return await call_next(request)

    # Added after the auth middleware above so it wraps outermost: Starlette's
    # add_middleware() inserts at the front of the middleware list, so the
    # *last* middleware added ends up outermost. CORS must be outermost so it
    # can directly answer a browser's preflight OPTIONS request before that
    # request ever reaches authenticate, and so it wraps every response,
    # including 401/404/503 ones, so the browser's JS is allowed to read
    # error bodies too. Credentials are allowed so the dashboard's session
    # cookie travels with its requests when it runs on its own origin in dev.
    app.add_middleware(
        CORSMiddleware,
        allow_origins=origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    # --- dashboard sign-in (SEC-03). A session is a signed token in an
    # HttpOnly cookie, so the dashboard's JavaScript never handles it.

    @app.post("/auth/login")
    def login(credentials: LoginIn, request: Request, response: Response) -> dict:
        if not auth.configured:
            raise HTTPException(
                status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Dashboard login is not set up on the server (PULSE_ADMIN_PASSWORD_HASH)",
            )
        # Behind a reverse proxy this is the real client only if uvicorn
        # runs with --proxy-headers (see the README).
        client = request.client.host if request.client else "unknown"
        wait = limiter.retry_after(client)
        if wait is not None:
            # Checked before the password, so a locked-out client can't keep
            # guessing, or keep the API busy hashing.
            logger.warning("Dashboard sign-in from %s refused: too many failed attempts", client)
            raise HTTPException(
                status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed sign-in attempts; try again later",
                headers={"Retry-After": str(math.ceil(wait))},
            )
        if not auth.authenticate(credentials.username, credentials.password):
            limiter.record_failure(client)
            logger.warning("Failed dashboard sign-in for user %r from %s", credentials.username[:64], client)
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Wrong username or password")
        limiter.reset(client)
        token, session = auth.issue(credentials.username)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=int(auth.ttl_seconds),
            path="/",
            secure=auth.secure_cookie(request.url.scheme),
            httponly=True,
            samesite="lax",
        )
        logger.info("Dashboard sign-in: %s from %s", session.username, client)
        return _session_dict(session)

    @app.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    def logout(request: Request) -> Response:
        if auth.revoke(request.cookies.get(SESSION_COOKIE)):
            logger.info("Dashboard sign-out")
        response = Response(status_code=status.HTTP_204_NO_CONTENT)
        response.delete_cookie(
            SESSION_COOKIE,
            path="/",
            secure=auth.secure_cookie(request.url.scheme),
            httponly=True,
            samesite="lax",
        )
        return response

    @app.get("/auth/session")
    def current_session(request: Request) -> dict:
        # With sign-in switched off there is no one to be, and nothing to
        # sign in to: say so, so the dashboard skips its sign-in page.
        if not auth.configured:
            return {"username": None, "expires_at": None}
        session = auth.verify(request.cookies.get(SESSION_COOKIE))
        if session is None:
            raise HTTPException(status.HTTP_401_UNAUTHORIZED, detail="Not signed in")
        return _session_dict(session)

    @app.post("/metrics", status_code=status.HTTP_202_ACCEPTED)
    def ingest_metrics(batch: MetricBatch) -> dict[str, int | bool]:
        try:
            result = store.write_batch(batch)
        except (psycopg.OperationalError, PoolTimeout):
            logger.exception("Database unavailable while storing batch from %s", batch.host)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable"
            )
        if result.new_host:
            logger.info("New host registered: %s", batch.host)
        return {"accepted": len(batch.metrics), "stored": result.stored, "new_host": result.new_host}

    @app.get("/hosts")
    def hosts() -> dict:
        try:
            summaries = store.list_hosts()
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        return {"hosts": [_host_summary_dict(h) for h in summaries]}

    @app.get("/hosts/{host}")
    def host_summary(host: str) -> dict:
        try:
            summary = store.get_host_summary(host)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if summary is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown host: {host}")
        return _host_summary_dict(summary)

    @app.get("/hosts/{host}/metrics/latest")
    def latest_metrics(host: str) -> dict:
        try:
            known = store.host_exists(host)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if not known:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown host: {host}")

        try:
            metrics = store.get_latest(host)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        return {
            "host": host,
            "metrics": [
                {"name": m.name, "unit": m.unit, "tags": m.tags, "value": m.value, "timestamp": m.timestamp}
                for m in metrics
            ],
        }

    @app.get("/hosts/{host}/metrics/{name}")
    def metric_history(
        host: str,
        name: str,
        start: float | None = Query(None, description="Unix epoch seconds; defaults to end - 1h"),
        end: float | None = Query(None, description="Unix epoch seconds; defaults to now"),
    ) -> dict:
        try:
            known = store.host_exists(host)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if not known:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown host: {host}")

        start, end = _time_range(start, end)
        try:
            series = store.get_history(host, name, start, end)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        return {
            "host": host,
            "name": name,
            "start": start,
            "end": end,
            "series": [
                {
                    "unit": s.unit,
                    "tags": s.tags,
                    "points": [{"timestamp": p.timestamp, "value": p.value} for p in s.points],
                }
                for s in series
            ],
        }

    @app.get("/hosts/{host}/metrics/{name}/baseline")
    def metric_baseline(
        host: str,
        name: str,
        start: float | None = Query(None, description="Unix epoch seconds; defaults to end - 1h"),
        end: float | None = Query(None, description="Unix epoch seconds; defaults to now"),
        window: int = Query(
            DEFAULT_WINDOW_SECONDS,
            ge=MIN_WINDOW_SECONDS,
            le=MAX_WINDOW_SECONDS,
            description="Seconds of trailing samples each baseline covers",
        ),
    ) -> dict:
        start, end, baselines = _baselines(host, name, start, end, window)
        return {
            "host": host,
            "name": name,
            "start": start,
            "end": end,
            "window_seconds": window,
            "min_samples": MIN_BASELINE_SAMPLES,
            "series": [
                {"unit": s.unit, "tags": s.tags, "points": [_baseline_dict(p) for p in points]}
                for s, points in baselines
            ],
        }

    # --- anomaly markers (DASH-10): the runs of samples at least `sigma`
    # from their own baseline, for the dashboard to mark on its charts.

    @app.get("/hosts/{host}/metrics/{name}/anomalies")
    def metric_anomalies(
        host: str,
        name: str,
        start: float | None = Query(None, description="Unix epoch seconds; defaults to end - 1h"),
        end: float | None = Query(None, description="Unix epoch seconds; defaults to now"),
        window: int = Query(
            DEFAULT_WINDOW_SECONDS,
            ge=MIN_WINDOW_SECONDS,
            le=MAX_WINDOW_SECONDS,
            description="Seconds of trailing samples each baseline covers",
        ),
        sigma: float = Query(
            DEFAULT_SIGMA,
            gt=0,
            le=MAX_SIGMA,
            description="Flag samples at least this many standard deviations from their baseline",
        ),
    ) -> dict:
        start, end, baselines = _baselines(host, name, start, end, window)
        result = []
        for s, points in baselines:
            anomalies = find_anomalies(points, sigma)
            if anomalies:
                result.append({"unit": s.unit, "tags": s.tags, "anomalies": [_anomaly_dict(a) for a in anomalies]})
        return {
            "host": host,
            "name": name,
            "start": start,
            "end": end,
            "window_seconds": window,
            "min_samples": MIN_BASELINE_SAMPLES,
            "sigma": sigma,
            "series": result,
        }

    def _baselines(
        host: str, name: str, start: float | None, end: float | None, window: int
    ) -> tuple[float, float, list[tuple[HistorySeries, list[BaselinePoint]]]]:
        """The range, and each series' samples in it with their rolling
        baselines. 404 for an unknown host; a series that only reported
        before the range is left out."""
        try:
            known = store.host_exists(host)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if not known:
            raise HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown host: {host}")

        start, end = _time_range(start, end)
        # Reach one window further back, so the first sample in the range
        # already has a full window behind it.
        try:
            series = store.get_history(host, name, start - window, end)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()

        result = []
        for s in series:
            points = rolling_baseline(s.points, window, start=start)
            if points:
                result.append((s, points))
        return start, end, result

    # --- alert rules (ALERT-05). Like the read endpoints, these take no API
    # key: the dashboard is the client, signed in with a session cookie when
    # sign-in is on (checked in the authenticate middleware, SEC-04).

    @app.get("/rules")
    def list_rules() -> dict:
        try:
            rules = store.list_rules()
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        return {"rules": [_rule_dict(r) for r in rules]}

    @app.get("/rules/{rule_id}")
    def get_rule(rule_id: int) -> dict:
        try:
            rule = store.get_rule(rule_id)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if rule is None:
            raise _rule_not_found(rule_id)
        return _rule_dict(rule)

    @app.post("/rules", status_code=status.HTTP_201_CREATED)
    def create_rule(rule: AlertRuleIn) -> dict:
        try:
            created = store.create_rule(rule)
        except UnknownHostError as exc:
            raise _unknown_rule_host(exc)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        logger.info("Alert rule %d created: %s", created.id, created.name)
        return _rule_dict(created)

    @app.put("/rules/{rule_id}")
    def update_rule(rule_id: int, rule: AlertRuleIn) -> dict:
        try:
            updated = store.update_rule(rule_id, rule)
        except UnknownHostError as exc:
            raise _unknown_rule_host(exc)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if updated is None:
            raise _rule_not_found(rule_id)
        logger.info("Alert rule %d updated: %s", updated.id, updated.name)
        return _rule_dict(updated)

    @app.delete("/rules/{rule_id}", status_code=status.HTTP_204_NO_CONTENT)
    def delete_rule(rule_id: int) -> Response:
        try:
            deleted = store.delete_rule(rule_id)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        if not deleted:
            raise _rule_not_found(rule_id)
        logger.info("Alert rule %d deleted", rule_id)
        return Response(status_code=status.HTTP_204_NO_CONTENT)

    # --- alert history (DASH-09). A session, not an API key, like the
    # endpoints above.

    @app.get("/alerts")
    def alert_history(
        host: str | None = Query(None, description="Only this host's alerts"),
        state: Literal["firing", "resolved"] | None = Query(None, description="Only alerts in this state"),
        limit: int = Query(DEFAULT_ALERT_LIMIT, ge=1, le=MAX_ALERT_LIMIT),
    ) -> dict:
        try:
            history = store.list_alerts(host, state, limit)
        except (psycopg.OperationalError, PoolTimeout):
            raise _database_unavailable()
        return {
            "alerts": [_alert_dict(a) for a in history.alerts],
            "has_more": history.has_more,
            "firing_count": history.firing_count,
        }

    return app


def _session_dict(session: Session) -> dict:
    return {"username": session.username, "expires_at": session.expires_at}


def _time_range(start: float | None, end: float | None) -> tuple[float, float]:
    """A read endpoint's [start, end]: the last hour by default, at most 30 days."""
    end = end if end is not None else time.time()
    start = start if start is not None else end - DEFAULT_HISTORY_RANGE_SECONDS
    if start >= end:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail="start must be before end")
    if end - start > MAX_HISTORY_RANGE_SECONDS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            detail=f"range cannot exceed {MAX_HISTORY_RANGE_SECONDS} seconds",
        )
    return start, end


def _baseline_dict(p: BaselinePoint) -> dict:
    return {"timestamp": p.timestamp, "value": p.value, "samples": p.samples, "mean": p.mean, "stddev": p.stddev}


def _anomaly_dict(a: Anomaly) -> dict:
    return {
        "start": a.start,
        "end": a.end,
        "direction": a.direction,
        "points": [
            {
                "timestamp": p.timestamp,
                "value": p.value,
                "mean": p.mean,
                "spread": p.spread,
                # JSON has no infinity: null is "any change from a baseline
                # that was constantly 0", in the run's direction.
                "deviation": p.deviation if math.isfinite(p.deviation) else None,
            }
            for p in a.points
        ],
    }


def _rule_not_found(rule_id: int) -> HTTPException:
    return HTTPException(status.HTTP_404_NOT_FOUND, detail=f"Unknown rule: {rule_id}")


def _unknown_rule_host(exc: UnknownHostError) -> HTTPException:
    # 422 like any other invalid field, located at ("body", "host") so a
    # form can show it next to the host picker.
    # Plain 422: Starlette renamed this constant, and the new name doesn't
    # exist in every version pyproject.toml allows.
    return HTTPException(
        422,
        detail=[{"loc": ["body", "host"], "msg": f"{exc} (it has never reported)", "type": "unknown_host"}],
    )


def _rule_dict(r: AlertRule) -> dict:
    return {
        "id": r.id,
        "name": r.name,
        "metric_name": r.metric_name,
        "operator": r.operator,
        "threshold": r.threshold,
        "duration_seconds": r.duration_seconds,
        "host": r.host,
        "tag_filter": r.tag_filter,
        "enabled": r.enabled,
        "kind": r.kind,
        "baseline_seconds": r.baseline_seconds,
        "created_at": r.created_at,
        "updated_at": r.updated_at,
    }


def _alert_dict(a: Alert) -> dict:
    return {
        "id": a.id,
        "rule_id": a.rule_id,
        "rule_name": a.rule_name,
        "host": a.hostname,
        "metric_name": a.metric_name,
        "unit": a.unit,
        "tags": a.tags,
        "operator": a.operator,
        "threshold": a.threshold,
        "duration_seconds": a.duration_seconds,
        "state": a.state,
        "pending_since": a.pending_since,
        "fired_at": a.fired_at,
        "resolved_at": a.resolved_at,
        "resolve_reason": a.resolve_reason,
        "last_value": a.last_value,
        "last_evaluated_at": a.last_evaluated_at,
        "kind": a.kind,
        "baseline_seconds": a.baseline_seconds,
        "last_baseline_mean": a.last_baseline_mean,
        "last_baseline_stddev": a.last_baseline_stddev,
    }


def _database_unavailable() -> HTTPException:
    logger.exception("Database unavailable")
    return HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")


def _host_summary_dict(h: HostSummary) -> dict:
    return {
        "hostname": h.hostname,
        "first_seen_at": h.first_seen_at,
        "last_seen_at": h.last_seen_at,
        "status": h.status,
        "cpu_usage": h.cpu_usage,
        "memory_percent": h.memory_percent,
    }


app = create_app()

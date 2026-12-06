"""SEC-04: with dashboard sign-in on, every dashboard endpoint needs a
session; sign-in attempts are rate-limited; the cookie's Secure flag follows
the configured mode."""

import json
import logging
import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from pulse_ingest.app import AGENT_PATHS, PUBLIC_PATHS, create_app
from pulse_ingest.auth import SESSION_COOKIE, DashboardAuth, LoginRateLimiter, hash_password
from tests.fakes import FakeStore

PASSWORD = "correct horse battery staple"
PASSWORD_HASH = hash_password(PASSWORD, n=2**4, r=1, p=1)
API_KEY = "agent-key"
BATCH = {
    "host": "web-1",
    "metrics": [{"name": "cpu.usage", "value": 1.0, "unit": "percent", "timestamp": 1789419042.5}],
}


class Clock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_auth(**kwargs):
    kwargs.setdefault("password_hash", PASSWORD_HASH)
    return DashboardAuth(username="admin", secret=b"s" * 32, **kwargs)


def make_client(auth=None, limiter=None, base_url="http://testserver", origins=("http://localhost:5173",)):
    app = create_app(
        api_keys={API_KEY},
        store=FakeStore(hosts={"web-1": {"latest": []}}),
        cors_origins=list(origins),
        dashboard_auth=auth if auth is not None else make_auth(),
        login_limiter=limiter,
    )
    return TestClient(app, base_url=base_url)


def sign_in(client, password=PASSWORD):
    return client.post("/auth/login", json={"username": "admin", "password": password})


def concrete(path):
    """A route path with its parameters filled in."""
    return re.sub(r"\{[^}]+\}", lambda m: "1" if "id" in m.group(0) else "web-1", path)


def dashboard_routes():
    """Every (method, path) the app serves outside the agent and public
    paths, including FastAPI's docs: found by walking the routes, so a new
    endpoint is covered automatically."""
    app = create_app(api_keys={API_KEY}, store=FakeStore(), dashboard_auth=make_auth())
    found = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None or path in AGENT_PATHS or path in PUBLIC_PATHS:
            continue
        methods = route.methods if isinstance(route, APIRoute) else getattr(route, "methods", None) or {"GET"}
        found += [(method, concrete(path)) for method in sorted(methods) if method != "HEAD"]
    return found


DASHBOARD_ROUTES = dashboard_routes()


def test_the_route_walk_finds_the_dashboard_endpoints():
    paths = {path for _, path in DASHBOARD_ROUTES}

    assert {"/hosts", "/hosts/web-1", "/rules", "/rules/1", "/alerts", "/docs", "/openapi.json"} <= paths
    assert ("DELETE", "/rules/1") in DASHBOARD_ROUTES
    assert ("PUT", "/rules/1") in DASHBOARD_ROUTES


# --- sessions required ---


@pytest.mark.parametrize("method, path", DASHBOARD_ROUTES)
def test_every_dashboard_endpoint_needs_a_session(method, path):
    response = make_client().request(method, path, json={})

    assert response.status_code == 401
    assert response.json() == {"detail": "Sign in required"}


@pytest.mark.parametrize("method, path", DASHBOARD_ROUTES)
def test_every_dashboard_endpoint_works_with_a_session(method, path):
    client = make_client()
    sign_in(client)

    response = client.request(method, path, json={})

    assert response.status_code != 401


@pytest.mark.parametrize("path", ["/hosts/", "/rules/1/", "/nope", "/", "//hosts"])
def test_odd_and_unknown_paths_need_a_session_too(path):
    assert make_client().get(path).status_code == 401


@pytest.mark.parametrize("method, path", DASHBOARD_ROUTES)
def test_every_dashboard_endpoint_is_open_when_sign_in_is_off(method, path):
    client = make_client(auth=make_auth(password_hash=None))

    assert client.request(method, path, json={}).status_code != 401


def test_public_paths_need_no_session():
    client = make_client()

    assert client.get("/health").status_code == 200
    assert client.get("/auth/session").status_code == 401  # answered by the endpoint itself
    assert client.get("/auth/session").json() == {"detail": "Not signed in"}
    assert client.post("/auth/logout").status_code == 204
    assert sign_in(client, "wrong").status_code == 401


def test_agents_still_use_their_api_key_and_need_no_session():
    client = make_client()

    ok = client.post("/metrics", json=BATCH, headers={"Authorization": f"Bearer {API_KEY}"})
    no_key = client.post("/metrics", json=BATCH)

    assert ok.status_code == 202
    assert no_key.status_code == 401
    assert no_key.headers["www-authenticate"] == "Bearer"


def test_a_session_is_no_substitute_for_the_agent_api_key():
    client = make_client()
    sign_in(client)

    assert client.post("/metrics", json=BATCH).status_code == 401


def test_an_api_key_is_no_substitute_for_a_session():
    response = make_client().get("/hosts", headers={"Authorization": f"Bearer {API_KEY}"})

    assert response.status_code == 401


def test_an_expired_or_revoked_session_is_refused():
    clock = Clock(now=1_800_000_000.0)
    auth = make_auth(ttl_seconds=60, clock=clock)
    client = make_client(auth=auth)
    sign_in(client)
    assert client.get("/hosts").status_code == 200

    clock.now += 61
    assert client.get("/hosts").status_code == 401

    clock.now -= 61
    client.post("/auth/logout")
    client.cookies.clear()
    sign_in(client)
    token = client.cookies.get(SESSION_COOKIE)
    auth.revoke(token)
    assert client.get("/hosts").status_code == 401


def test_a_forged_cookie_is_refused():
    client = make_client()
    client.cookies.set(SESSION_COOKIE, "v1.eyJ1IjoiYWRtaW4ifQ.forged")

    assert client.get("/hosts").status_code == 401


def test_the_dashboard_can_read_a_401_cross_origin():
    response = make_client().get("/hosts", headers={"Origin": "http://localhost:5173"})

    assert response.status_code == 401
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"
    assert response.headers["access-control-allow-credentials"] == "true"


def test_a_refused_request_never_reaches_the_handler():
    store = FakeStore()
    client = TestClient(create_app(api_keys={API_KEY}, store=store, dashboard_auth=make_auth()))

    client.post("/rules", json={"name": "x", "metric_name": "cpu.usage", "operator": ">", "threshold": 1})

    assert store.list_rules() == []


@pytest.mark.parametrize(
    "content_type", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x"]
)
def test_json_endpoints_refuse_what_a_cross_site_form_could_send(content_type):
    # Part of the CSRF defence: an HTML form can't send application/json.
    client = make_client()
    sign_in(client)
    rule = {"name": "x", "metric_name": "cpu.usage", "operator": ">", "threshold": 80, "duration_seconds": 0}

    refused = client.post("/rules", content=json.dumps(rule), headers={"Content-Type": content_type})
    accepted = client.post("/rules", json=rule)

    assert refused.status_code == 422
    assert accepted.status_code == 201


def test_startup_warns_that_endpoints_are_open_without_a_password(caplog):
    with caplog.at_level(logging.WARNING):
        create_app(api_keys={API_KEY}, store=FakeStore(), dashboard_auth=make_auth(password_hash=None))

    assert "open to anyone who can reach the API" in caplog.text


# --- rate limiting ---


def test_limiter_allows_up_to_the_limit_then_refuses_until_the_window_passes():
    clock = Clock()
    limiter = LoginRateLimiter(max_failures=3, window_seconds=60, clock=clock)

    for _ in range(3):
        assert limiter.retry_after("a") is None
        limiter.record_failure("a")
        clock.now += 10

    assert limiter.retry_after("a") == pytest.approx(30)  # first failure at 1000, now 1030
    clock.now += 29
    assert limiter.retry_after("a") == pytest.approx(1)
    clock.now += 1
    assert limiter.retry_after("a") is None  # the first failure aged out


def test_limiter_tracks_each_client_separately_and_resets_on_success():
    limiter = LoginRateLimiter(max_failures=2, window_seconds=60, clock=Clock())
    limiter.record_failure("a")
    limiter.record_failure("a")
    limiter.record_failure("b")

    assert limiter.retry_after("a") is not None
    assert limiter.retry_after("b") is None

    limiter.reset("a")
    assert limiter.retry_after("a") is None


def test_limiter_never_says_to_wait_less_than_a_second():
    clock = Clock()
    limiter = LoginRateLimiter(max_failures=1, window_seconds=60, clock=clock)
    limiter.record_failure("a")
    clock.now += 59.9

    assert limiter.retry_after("a") == 1.0


def test_limiter_memory_is_bounded():
    clock = Clock()
    limiter = LoginRateLimiter(max_failures=2, window_seconds=60, clock=clock, max_clients=100)

    for i in range(1000):
        limiter.record_failure(f"10.0.{i // 256}.{i % 256}")
        clock.now += 0.01

    assert len(limiter._failures) <= 100
    # The newest clients are the ones kept.
    assert "10.0.3.231" in limiter._failures


def test_limiter_forgets_clients_whose_failures_aged_out():
    clock = Clock()
    limiter = LoginRateLimiter(max_failures=2, window_seconds=60, clock=clock)
    limiter.record_failure("a")
    clock.now += 61

    assert limiter.retry_after("a") is None
    assert "a" not in limiter._failures


@pytest.mark.parametrize("kwargs", [{"max_failures": 0}, {"window_seconds": 0}])
def test_limiter_rejects_nonsense_settings(kwargs):
    with pytest.raises(ValueError):
        LoginRateLimiter(**kwargs)


def test_limiter_from_env(monkeypatch):
    assert LoginRateLimiter.from_env().max_failures == 5
    assert LoginRateLimiter.from_env().window_seconds == 900

    monkeypatch.setenv("PULSE_LOGIN_MAX_FAILURES", "10")
    monkeypatch.setenv("PULSE_LOGIN_WINDOW_MINUTES", "1.5")
    limiter = LoginRateLimiter.from_env()
    assert (limiter.max_failures, limiter.window_seconds) == (10, 90)

    monkeypatch.setenv("PULSE_LOGIN_MAX_FAILURES", "lots")
    with pytest.raises(ValueError, match="PULSE_LOGIN_MAX_FAILURES"):
        LoginRateLimiter.from_env()
    monkeypatch.setenv("PULSE_LOGIN_MAX_FAILURES", "5")
    monkeypatch.setenv("PULSE_LOGIN_WINDOW_MINUTES", "soon")
    with pytest.raises(ValueError, match="PULSE_LOGIN_WINDOW_MINUTES"):
        LoginRateLimiter.from_env()


def test_sign_in_is_refused_with_429_after_too_many_failures(caplog):
    clock = Clock()
    client = make_client(limiter=LoginRateLimiter(max_failures=3, window_seconds=600, clock=clock))

    assert [sign_in(client, "wrong").status_code for _ in range(3)] == [401, 401, 401]
    with caplog.at_level(logging.WARNING):
        refused = sign_in(client, "wrong")
        right_but_refused = sign_in(client)

    assert refused.status_code == 429
    assert refused.headers["retry-after"] == "600"
    assert refused.json()["detail"] == "Too many failed sign-in attempts; try again later"
    # Even the right password is refused while locked out, and sets no cookie.
    assert right_but_refused.status_code == 429
    assert "set-cookie" not in right_but_refused.headers
    assert "too many failed attempts" in caplog.text

    clock.now += 600
    assert sign_in(client).status_code == 200


def test_a_successful_sign_in_clears_the_failure_count():
    client = make_client(limiter=LoginRateLimiter(max_failures=3, window_seconds=600, clock=Clock()))
    sign_in(client, "wrong")
    sign_in(client, "wrong")

    assert sign_in(client).status_code == 200
    assert [sign_in(client, "wrong").status_code for _ in range(3)] == [401, 401, 401]


def test_malformed_sign_ins_do_not_count_as_failures():
    client = make_client(limiter=LoginRateLimiter(max_failures=1, window_seconds=600, clock=Clock()))

    assert client.post("/auth/login", json={"username": "admin"}).status_code == 422
    assert sign_in(client).status_code == 200


def test_failed_sign_ins_log_the_client_address(caplog):
    with caplog.at_level(logging.WARNING):
        sign_in(make_client(), "wrong")

    assert "Failed dashboard sign-in for user 'admin' from testclient" in caplog.text


# --- secure cookies ---


def cookie_after_sign_in(auth, base_url):
    response = sign_in(make_client(auth=auth, base_url=base_url))
    assert response.status_code == 200
    return response.headers["set-cookie"]


def test_auto_mode_marks_the_cookie_secure_only_over_https():
    assert "Secure" not in cookie_after_sign_in(make_auth(), "http://testserver")
    assert "Secure" in cookie_after_sign_in(make_auth(), "https://testserver")


def test_auto_mode_follows_x_forwarded_proto_behind_a_proxy():
    # What uvicorn --proxy-headers does: the scheme comes from the proxy.
    from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

    app = create_app(api_keys={API_KEY}, store=FakeStore(), dashboard_auth=make_auth())
    client = TestClient(ProxyHeadersMiddleware(app, trusted_hosts="*"))

    response = client.post(
        "/auth/login",
        json={"username": "admin", "password": PASSWORD},
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-For": "203.0.113.9"},
    )

    assert "Secure" in response.headers["set-cookie"]


def test_always_and_never_modes():
    assert "Secure" in cookie_after_sign_in(make_auth(cookie_secure="always"), "http://testserver")
    assert "Secure" not in cookie_after_sign_in(make_auth(cookie_secure="never"), "https://testserver")


def test_sign_out_clears_the_cookie_with_the_same_flags():
    client = make_client(auth=make_auth(cookie_secure="always"))
    sign_in(client)

    cookie = client.post("/auth/logout").headers["set-cookie"]

    assert "Max-Age=0" in cookie and "Secure" in cookie and "HttpOnly" in cookie


def test_cookie_secure_rejects_unknown_modes():
    with pytest.raises(ValueError, match="cookie_secure"):
        make_auth(cookie_secure="sometimes")


@pytest.mark.parametrize(
    "value, mode",
    [("", "auto"), ("auto", "auto"), ("true", "always"), ("1", "always"), ("FALSE", "never"), ("no", "never")],
)
def test_cookie_secure_from_env(monkeypatch, value, mode):
    monkeypatch.setenv("PULSE_COOKIE_SECURE", value)

    assert DashboardAuth.from_env().cookie_secure == mode


def test_cookie_secure_from_env_rejects_nonsense(monkeypatch):
    monkeypatch.setenv("PULSE_COOKIE_SECURE", "maybe")

    with pytest.raises(ValueError, match="PULSE_COOKIE_SECURE"):
        DashboardAuth.from_env()

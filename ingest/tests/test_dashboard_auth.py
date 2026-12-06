import logging

import pytest
from fastapi.testclient import TestClient

from pulse_ingest import auth as auth_module
from pulse_ingest.app import create_app
from pulse_ingest.auth import (
    DEFAULT_SESSION_TTL_SECONDS,
    SESSION_COOKIE,
    DashboardAuth,
    hash_password,
    is_password_hash,
    verify_password,
)
from tests.fakes import FakeStore

# Cheap scrypt parameters keep the suite fast; verify_password reads the cost
# from the hash, so these exercise exactly the same code path.
FAST = {"n": 2**4, "r": 1, "p": 1}
PASSWORD = "correct horse battery staple"
PASSWORD_HASH = hash_password(PASSWORD, **FAST)


class Clock:
    def __init__(self, now=1_800_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


def make_auth(clock=None, password_hash=PASSWORD_HASH, secret=b"s" * 32, **kwargs):
    return DashboardAuth(
        username="admin", password_hash=password_hash, secret=secret, clock=clock or Clock(), **kwargs
    )


def make_client(dashboard_auth):
    return TestClient(create_app(api_keys={"k"}, store=FakeStore(), dashboard_auth=dashboard_auth))


def sign_in(client, username="admin", password=PASSWORD):
    return client.post("/auth/login", json={"username": username, "password": password})


# --- password hashing ---


def test_hash_round_trip():
    encoded = hash_password("s3cret!", **FAST)

    assert encoded.startswith("scrypt$16$1$1$")
    assert verify_password("s3cret!", encoded)
    assert not verify_password("s3cret", encoded)
    assert not verify_password("", encoded)


def test_default_cost_parameters_are_encoded_in_the_hash():
    encoded = hash_password("pw")

    assert encoded.startswith(f"scrypt${auth_module.SCRYPT_N}${auth_module.SCRYPT_R}${auth_module.SCRYPT_P}$")
    assert verify_password("pw", encoded)


def test_same_password_gets_a_different_salt_each_time():
    assert hash_password("pw", **FAST) != hash_password("pw", **FAST)


def test_non_ascii_passwords():
    encoded = hash_password("pässwörd ✓", **FAST)

    assert verify_password("pässwörd ✓", encoded)
    assert not verify_password("passwort", encoded)


@pytest.mark.parametrize(
    "encoded",
    [
        "",
        "plaintext",
        "bcrypt$16$1$1$c2FsdA$ZGlnZXN0",
        "scrypt$15$1$1$c2FsdA$ZGlnZXN0",  # n not a power of two
        "scrypt$16$0$1$c2FsdA$ZGlnZXN0",
        "scrypt$x$1$1$c2FsdA$ZGlnZXN0",
        "scrypt$16$1$1$$ZGlnZXN0",
        "scrypt$16$1$1$c2FsdA$!!!",
        "scrypt$16$1$1$c2FsdA",
    ],
)
def test_malformed_hashes_never_verify_and_are_not_hashes(encoded):
    assert not is_password_hash(encoded)
    assert not verify_password("anything", encoded)


# --- credentials ---


def test_authenticate():
    auth = make_auth()

    assert auth.configured
    assert auth.authenticate("admin", PASSWORD)
    assert not auth.authenticate("admin", "wrong")
    assert not auth.authenticate("root", PASSWORD)
    assert not auth.authenticate("Admin", PASSWORD)


def test_without_a_password_nobody_can_sign_in():
    auth = make_auth(password_hash=None)

    assert not auth.configured
    assert not auth.authenticate("admin", "")
    assert not auth.authenticate("admin", "anything")


def test_rejects_a_password_hash_that_is_not_one():
    with pytest.raises(ValueError, match="password hash"):
        make_auth(password_hash="hunter2")


@pytest.mark.parametrize("ttl", [0, -1, 31 * 24 * 3600])
def test_rejects_an_unreasonable_session_lifetime(ttl):
    with pytest.raises(ValueError, match="ttl_seconds"):
        make_auth(ttl_seconds=ttl)


# --- sessions ---


def test_issued_token_verifies_until_it_expires():
    clock = Clock()
    auth = make_auth(clock, ttl_seconds=3600)

    token, session = auth.issue("admin")

    assert session.username == "admin"
    assert session.issued_at == clock.now
    assert session.expires_at == clock.now + 3600
    assert auth.verify(token) == session

    clock.now += 3599
    assert auth.verify(token) == session
    clock.now += 1
    assert auth.verify(token) is None


def test_each_token_is_unique():
    auth = make_auth()

    first, a = auth.issue("admin")
    second, b = auth.issue("admin")

    assert first != second
    assert a.token_id != b.token_id


@pytest.mark.parametrize("token", [None, "", "garbage", "v1.", "v1..sig", "v2.e30.sig", "...."])
def test_junk_tokens_do_not_verify(token):
    assert make_auth().verify(token) is None


def test_a_tampered_token_does_not_verify():
    auth = make_auth()
    token, _ = auth.issue("admin")
    version, payload, signature = token.split(".")

    # Re-sign nothing: swap in a payload claiming a later expiry.
    forged_payload = auth_module._b64encode(
        b'{"u":"admin","iat":1800000000.0,"exp":9999999999.0,"jti":"x"}'
    )

    assert auth.verify(f"{version}.{forged_payload}.{signature}") is None
    assert auth.verify(f"{version}.{payload}.{signature[:-2]}AA") is None
    assert auth.verify(f"{version}.{payload}") is None


def test_a_token_signed_with_another_secret_does_not_verify():
    token, _ = make_auth(secret=b"a" * 32).issue("admin")

    assert make_auth(secret=b"b" * 32).verify(token) is None
    assert make_auth(secret=b"a" * 32).verify(token) is not None


def test_changing_the_password_signs_everyone_out():
    token, _ = make_auth().issue("admin")

    assert make_auth(password_hash=hash_password("a new password", **FAST)).verify(token) is None


def test_a_token_for_another_username_does_not_verify():
    auth = make_auth()
    token, _ = auth.issue("someone-else")

    assert auth.verify(token) is None


def test_no_session_verifies_once_login_is_switched_off():
    token, _ = make_auth().issue("admin")

    assert make_auth(password_hash=None).verify(token) is None


def test_revoked_token_stops_verifying_but_others_keep_working():
    auth = make_auth()
    first, _ = auth.issue("admin")
    second, _ = auth.issue("admin")

    assert auth.revoke(first)

    assert auth.verify(first) is None
    assert auth.verify(second) is not None
    assert not auth.revoke(first)  # already gone
    assert not auth.revoke("garbage")


def test_revocations_are_forgotten_once_the_token_would_have_expired():
    clock = Clock()
    auth = make_auth(clock, ttl_seconds=60)
    old, _ = auth.issue("admin")
    auth.revoke(old)

    clock.now += 61
    fresh, session = auth.issue("admin")
    auth.revoke(fresh)

    assert list(auth._revoked) == [session.token_id]


# --- configuration from the environment ---


@pytest.fixture
def clean_env(monkeypatch):
    for name in (
        "PULSE_ADMIN_USERNAME",
        "PULSE_ADMIN_PASSWORD",
        "PULSE_ADMIN_PASSWORD_HASH",
        "PULSE_SESSION_SECRET",
        "PULSE_SESSION_TTL_HOURS",
    ):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_from_env_defaults_to_login_off(clean_env):
    auth = DashboardAuth.from_env()

    assert not auth.configured
    assert auth.username == "admin"
    assert auth.ttl_seconds == DEFAULT_SESSION_TTL_SECONDS


def test_from_env_with_a_password_hash(clean_env):
    clean_env.setenv("PULSE_ADMIN_USERNAME", "cameron")
    clean_env.setenv("PULSE_ADMIN_PASSWORD_HASH", PASSWORD_HASH)
    clean_env.setenv("PULSE_SESSION_TTL_HOURS", "2")

    auth = DashboardAuth.from_env()

    assert auth.username == "cameron"
    assert auth.authenticate("cameron", PASSWORD)
    assert auth.ttl_seconds == 7200


def test_from_env_with_a_plain_password(clean_env):
    clean_env.setenv("PULSE_ADMIN_PASSWORD", "demo-password")

    auth = DashboardAuth.from_env()

    assert auth.authenticate("admin", "demo-password")
    assert not auth.authenticate("admin", PASSWORD)


def test_from_env_prefers_the_hash_and_says_so(clean_env, caplog):
    clean_env.setenv("PULSE_ADMIN_PASSWORD_HASH", PASSWORD_HASH)
    clean_env.setenv("PULSE_ADMIN_PASSWORD", "demo-password")

    with caplog.at_level(logging.WARNING):
        auth = DashboardAuth.from_env()

    assert auth.authenticate("admin", PASSWORD)
    assert not auth.authenticate("admin", "demo-password")
    assert "using the hash" in caplog.text


def test_from_env_sessions_survive_a_restart_with_a_fixed_secret(clean_env):
    clean_env.setenv("PULSE_ADMIN_PASSWORD_HASH", PASSWORD_HASH)
    clean_env.setenv("PULSE_SESSION_SECRET", "a long random string")
    token, _ = DashboardAuth.from_env().issue("admin")

    assert DashboardAuth.from_env().verify(token) is not None


def test_from_env_without_a_secret_sessions_end_on_restart(clean_env, caplog):
    clean_env.setenv("PULSE_ADMIN_PASSWORD_HASH", PASSWORD_HASH)

    with caplog.at_level(logging.WARNING):
        token, _ = DashboardAuth.from_env().issue("admin")

    assert DashboardAuth.from_env().verify(token) is None
    assert "PULSE_SESSION_SECRET not set" in caplog.text


def test_from_env_rejects_a_bad_hash(clean_env):
    clean_env.setenv("PULSE_ADMIN_PASSWORD_HASH", "hunter2")

    with pytest.raises(ValueError, match="hash-password"):
        DashboardAuth.from_env()


def test_from_env_rejects_a_bad_lifetime(clean_env):
    clean_env.setenv("PULSE_SESSION_TTL_HOURS", "soon")

    with pytest.raises(ValueError, match="PULSE_SESSION_TTL_HOURS"):
        DashboardAuth.from_env()


# --- the hash-password command ---


def test_hash_password_command_reads_stdin(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("a good password\n"))

    assert auth_module.main(["hash-password"]) == 0

    assert verify_password("a good password", capsys.readouterr().out.strip())


def test_hash_password_command_rejects_short_passwords(monkeypatch, capsys):
    monkeypatch.setattr("sys.stdin", __import__("io").StringIO("short\n"))

    assert auth_module.main(["hash-password"]) == 1
    assert "8 characters" in capsys.readouterr().err


def test_hash_password_command_usage(capsys):
    assert auth_module.main([]) == 2
    assert "usage" in capsys.readouterr().err


# --- the endpoints ---


def test_sign_in_sets_an_httponly_session_cookie():
    client = make_client(make_auth(ttl_seconds=3600))

    response = sign_in(client)

    assert response.status_code == 200
    body = response.json()
    assert body["username"] == "admin"
    assert body["expires_at"] == pytest.approx(1_800_000_000.0 + 3600)
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f"{SESSION_COOKIE}=v1.")
    assert "HttpOnly" in cookie
    assert "SameSite=lax" in cookie
    assert "Max-Age=3600" in cookie
    assert "Path=/" in cookie


def test_session_endpoint_reports_who_is_signed_in():
    client = make_client(make_auth())

    assert client.get("/auth/session").status_code == 401
    sign_in(client)  # the test client keeps cookies, like a browser

    response = client.get("/auth/session")

    assert response.status_code == 200
    assert response.json()["username"] == "admin"


@pytest.mark.parametrize(
    "username, password",
    [("admin", "wrong"), ("root", PASSWORD), ("admin", PASSWORD.upper())],
)
def test_wrong_credentials_get_401_and_no_cookie(username, password, caplog):
    client = make_client(make_auth())

    with caplog.at_level(logging.WARNING):
        response = sign_in(client, username, password)

    assert response.status_code == 401
    assert response.json()["detail"] == "Wrong username or password"
    assert "set-cookie" not in response.headers
    assert client.get("/auth/session").status_code == 401
    assert "Failed dashboard sign-in" in caplog.text
    assert password not in caplog.text


def test_session_endpoint_says_when_sign_in_is_off():
    client = make_client(make_auth(password_hash=None))

    response = client.get("/auth/session")

    assert response.status_code == 200
    assert response.json() == {"username": None, "expires_at": None}


def test_sign_in_is_503_when_no_password_is_configured():
    client = make_client(make_auth(password_hash=None))

    response = sign_in(client, password="anything")

    assert response.status_code == 503
    assert "not set up" in response.json()["detail"]


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"username": "admin"},
        {"password": PASSWORD},
        {"username": "", "password": PASSWORD},
        {"username": "admin", "password": ""},
        {"username": "admin", "password": "x" * 1025},
        {"username": "admin", "password": PASSWORD, "remember": True},
    ],
)
def test_malformed_sign_in_requests_get_422(body):
    client = make_client(make_auth())

    assert client.post("/auth/login", json=body).status_code == 422


def test_sign_out_clears_the_cookie_and_revokes_the_session():
    auth = make_auth()
    client = make_client(auth)
    sign_in(client)
    token = client.cookies.get(SESSION_COOKIE)

    response = client.post("/auth/logout")

    assert response.status_code == 204
    cookie = response.headers["set-cookie"]
    assert cookie.startswith(f'{SESSION_COOKIE}="";')
    assert "Max-Age=0" in cookie
    assert "HttpOnly" in cookie
    assert client.get("/auth/session").status_code == 401
    # Even a copy of the old cookie no longer works.
    assert auth.verify(token) is None
    stolen = make_client(auth)
    stolen.cookies.set(SESSION_COOKIE, token)
    assert stolen.get("/auth/session").status_code == 401


def test_sign_out_without_a_session_is_harmless():
    response = make_client(make_auth()).post("/auth/logout")

    assert response.status_code == 204


def test_expired_session_is_401():
    clock = Clock()
    client = make_client(make_auth(clock, ttl_seconds=60))
    sign_in(client)

    clock.now += 61

    assert client.get("/auth/session").status_code == 401


def test_cors_lets_the_dashboard_send_its_cookie():
    client = TestClient(
        create_app(
            api_keys={"k"}, store=FakeStore(), cors_origins=["http://localhost:5173"], dashboard_auth=make_auth()
        )
    )

    response = client.options(
        "/auth/login",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type",
        },
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-credentials"] == "true"
    assert response.headers["access-control-allow-origin"] == "http://localhost:5173"

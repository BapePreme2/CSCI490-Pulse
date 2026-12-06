"""Authentication: agent API keys, and the dashboard's login and sessions.

Agents authenticate every request with a bearer API key (`PULSE_API_KEYS`).
People using the dashboard sign in once with a username and password and get
a session cookie; see `DashboardAuth`.

Run `python -m pulse_ingest.auth hash-password` to produce a value for
`PULSE_ADMIN_PASSWORD_HASH`.
"""

from __future__ import annotations

import base64
import binascii
import getpass
import hashlib
import hmac
import json
import logging
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

logger = logging.getLogger(__name__)


# --- agent API keys ---


def load_api_keys() -> frozenset[str]:
    """Valid agent API keys from $PULSE_API_KEYS (comma-separated)."""
    raw = os.environ.get("PULSE_API_KEYS", "")
    return frozenset(key.strip() for key in raw.split(",") if key.strip())


def extract_bearer_token(header: str | None) -> str | None:
    if not header:
        return None
    scheme, _, token = header.partition(" ")
    token = token.strip()
    if scheme.lower() != "bearer" or not token:
        return None
    return token


def is_valid_key(token: str, valid_keys: Iterable[str]) -> bool:
    """Constant-time comparison against every configured key."""
    candidate = token.encode()
    matched = False
    for key in valid_keys:
        if secrets.compare_digest(candidate, key.encode()):
            matched = True
    return matched


# --- dashboard passwords ---

# scrypt (in the standard library, memory-hard, so a stolen hash is slow to
# brute-force on GPUs). These cost parameters take ~16 MB and tens of
# milliseconds per check: fine for a login form, expensive for an attacker.
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
_SCRYPT_DKLEN = 32
_SCRYPT_MAXMEM = 64 * 1024 * 1024


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    """An encoded scrypt hash: `scrypt$<n>$<r>$<p>$<salt>$<digest>`."""
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(
        password.encode(), salt=salt, n=n, r=r, p=p, dklen=_SCRYPT_DKLEN, maxmem=_SCRYPT_MAXMEM
    )
    return f"scrypt${n}${r}${p}${_b64encode(salt)}${_b64encode(digest)}"


def _parse_password_hash(encoded: str) -> tuple[int, int, int, bytes, bytes]:
    try:
        scheme, n, r, p, salt, digest = encoded.split("$")
        if scheme != "scrypt":
            raise ValueError(f"unsupported scheme {scheme!r}")
        parsed = int(n), int(r), int(p), _b64decode(salt), _b64decode(digest)
    except (ValueError, binascii.Error) as exc:
        raise ValueError(f"not a Pulse password hash: {exc}") from None
    n_, r_, p_, salt_, digest_ = parsed
    if n_ < 2 or n_ & (n_ - 1) or r_ < 1 or p_ < 1 or not salt_ or not digest_:
        raise ValueError("not a Pulse password hash: bad parameters")
    return parsed


def is_password_hash(encoded: str) -> bool:
    try:
        _parse_password_hash(encoded)
    except ValueError:
        return False
    return True


def verify_password(password: str, encoded: str) -> bool:
    """Whether `password` matches `encoded`; False (never an error) for a
    malformed hash."""
    try:
        n, r, p, salt, expected = _parse_password_hash(encoded)
        actual = hashlib.scrypt(
            password.encode(), salt=salt, n=n, r=r, p=p, dklen=len(expected), maxmem=_SCRYPT_MAXMEM
        )
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)


# --- dashboard sessions ---

SESSION_COOKIE = "pulse_session"
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_SESSION_TTL_SECONDS = 12 * 3600
MAX_SESSION_TTL_SECONDS = 30 * 24 * 3600

_TOKEN_VERSION = "v1"


@dataclass(frozen=True)
class Session:
    username: str
    issued_at: float
    expires_at: float
    token_id: str


class DashboardAuth:
    """The dashboard's single admin account and its sessions.

    A session is a signed token (HMAC-SHA256) kept in an HttpOnly cookie. It
    carries the username and an expiry, so checking it needs no database. The
    signing key is derived from both the session secret and the password
    hash, so changing the password signs everyone out. Signing out revokes the
    token in this process's memory until it would have expired anyway (the API
    runs as a single process; see app.create_app).

    With no password configured, nobody can sign in (`configured` is False).
    """

    def __init__(
        self,
        username: str = DEFAULT_ADMIN_USERNAME,
        password_hash: str | None = None,
        secret: bytes | None = None,
        ttl_seconds: float = DEFAULT_SESSION_TTL_SECONDS,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if password_hash is not None and not is_password_hash(password_hash):
            raise ValueError("password_hash is not a Pulse password hash (see hash_password)")
        if not 0 < ttl_seconds <= MAX_SESSION_TTL_SECONDS:
            raise ValueError(f"ttl_seconds must be between 0 and {MAX_SESSION_TTL_SECONDS}")
        self.username = username
        self.ttl_seconds = ttl_seconds
        self._password_hash = password_hash
        self._clock = clock
        secret = secret if secret is not None else secrets.token_bytes(32)
        # Bound to the password hash: a new password invalidates old sessions.
        self._signing_key = hmac.new(secret, (password_hash or "").encode(), hashlib.sha256).digest()
        self._revoked: dict[str, float] = {}
        self._lock = threading.Lock()

    @classmethod
    def from_env(cls) -> DashboardAuth:
        """Configured from the environment:

        - `PULSE_ADMIN_USERNAME` (default `admin`)
        - `PULSE_ADMIN_PASSWORD_HASH`, from `python -m pulse_ingest.auth
          hash-password`; or `PULSE_ADMIN_PASSWORD` in plain text, hashed at
          startup (handy for local demos; the hash wins if both are set)
        - `PULSE_SESSION_SECRET`, any long random string; without it each
          start picks a new one, which signs everyone out on restart
        - `PULSE_SESSION_TTL_HOURS` (default 12)
        """
        username = os.environ.get("PULSE_ADMIN_USERNAME", "").strip() or DEFAULT_ADMIN_USERNAME
        password_hash = os.environ.get("PULSE_ADMIN_PASSWORD_HASH", "").strip() or None
        password = os.environ.get("PULSE_ADMIN_PASSWORD", "")
        if password_hash is not None:
            if not is_password_hash(password_hash):
                raise ValueError(
                    "PULSE_ADMIN_PASSWORD_HASH is not a Pulse password hash; "
                    "make one with: python -m pulse_ingest.auth hash-password"
                )
            if password:
                logger.warning("Both PULSE_ADMIN_PASSWORD_HASH and PULSE_ADMIN_PASSWORD are set; using the hash")
        elif password:
            password_hash = hash_password(password)

        raw_secret = os.environ.get("PULSE_SESSION_SECRET", "")
        secret = raw_secret.encode() if raw_secret else None
        if password_hash is not None and secret is None:
            logger.warning("PULSE_SESSION_SECRET not set; dashboard sessions end whenever the API restarts")

        raw_ttl = os.environ.get("PULSE_SESSION_TTL_HOURS", "").strip()
        try:
            ttl = float(raw_ttl) * 3600 if raw_ttl else DEFAULT_SESSION_TTL_SECONDS
        except ValueError:
            raise ValueError(f"PULSE_SESSION_TTL_HOURS must be a number of hours, not {raw_ttl!r}") from None

        return cls(username=username, password_hash=password_hash, secret=secret, ttl_seconds=ttl)

    @property
    def configured(self) -> bool:
        return self._password_hash is not None

    def authenticate(self, username: str, password: str) -> bool:
        """Whether these are the admin's credentials. Always does the full
        password check, so timing doesn't reveal whether the username was
        right."""
        if self._password_hash is None:
            return False
        username_ok = hmac.compare_digest(username.encode(), self.username.encode())
        password_ok = verify_password(password, self._password_hash)
        return username_ok and password_ok

    def issue(self, username: str) -> tuple[str, Session]:
        """A new session token for `username` and what it says."""
        now = self._clock()
        session = Session(
            username=username, issued_at=now, expires_at=now + self.ttl_seconds, token_id=secrets.token_urlsafe(12)
        )
        payload = json.dumps(
            {"u": session.username, "iat": session.issued_at, "exp": session.expires_at, "jti": session.token_id},
            separators=(",", ":"),
        ).encode()
        body = f"{_TOKEN_VERSION}.{_b64encode(payload)}"
        return f"{body}.{self._sign(body)}", session

    def verify(self, token: str | None) -> Session | None:
        """The session a token stands for, or None if it is missing,
        malformed, forged, expired, revoked, or not the current admin's."""
        if not token or not self.configured:
            return None
        body, _, signature = token.rpartition(".")
        version, _, encoded = body.partition(".")
        if version != _TOKEN_VERSION or not encoded:
            return None
        if not hmac.compare_digest(signature.encode(), self._sign(body).encode()):
            return None
        try:
            claims = json.loads(_b64decode(encoded))
            session = Session(
                username=str(claims["u"]),
                issued_at=float(claims["iat"]),
                expires_at=float(claims["exp"]),
                token_id=str(claims["jti"]),
            )
        except (ValueError, binascii.Error, KeyError, TypeError):
            return None
        if session.expires_at <= self._clock() or session.username != self.username:
            return None
        with self._lock:
            if session.token_id in self._revoked:
                return None
        return session

    def revoke(self, token: str | None) -> bool:
        """Sign a token out. Returns whether it was a live session."""
        session = self.verify(token)
        if session is None:
            return False
        now = self._clock()
        with self._lock:
            # Forget revocations of tokens that have expired by now anyway.
            for token_id, expires_at in list(self._revoked.items()):
                if expires_at <= now:
                    del self._revoked[token_id]
            self._revoked[session.token_id] = session.expires_at
        return True

    def _sign(self, body: str) -> str:
        return _b64encode(hmac.new(self._signing_key, body.encode(), hashlib.sha256).digest())


# --- command line ---


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args != ["hash-password"]:
        print("usage: python -m pulse_ingest.auth hash-password", file=sys.stderr)
        return 2
    if sys.stdin.isatty():
        password = getpass.getpass("New dashboard password: ")
        if getpass.getpass("Again: ") != password:
            print("The passwords didn't match.", file=sys.stderr)
            return 1
    else:
        password = sys.stdin.readline().rstrip("\n")
    if len(password) < 8:
        print("Use at least 8 characters.", file=sys.stderr)
        return 1
    print(hash_password(password))
    return 0


if __name__ == "__main__":
    sys.exit(main())

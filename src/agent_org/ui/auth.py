"""Optional single-admin session authentication and public-origin configuration.

When ``ORG_ADMIN_PASSWORD`` is unset, Agent Org stays in local loopback mode with no
login screen. Setting ``ORG_PUBLIC_ORIGIN`` (for example ``https://tigernaxo.com``)
requires ``ORG_ADMIN_PASSWORD`` so a public instance cannot start unprotected.
"""

import hmac
import os
import secrets
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from http.cookies import CookieError, SimpleCookie
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

COOKIE_NAME = "org_session"
SESSION_TTL_SECONDS = 7 * 24 * 3600
_MAX_SESSIONS = 64
_MAX_FAILURES = 5
_LOCKOUT_SECONDS = 60.0
_MAX_TRACKED_CLIENTS = 256


def load_dotenv(path: Path) -> None:
    """Populate unset environment variables from a local .env file."""
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        os.environ.setdefault(key, value)


def normalize_public_origin(value: str | None) -> str | None:
    raw = (value or "").strip().rstrip("/")
    if not raw:
        return None
    parsed = urlsplit(raw)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.path or parsed.query or parsed.fragment:
        raise ValueError("ORG_PUBLIC_ORIGIN must be an origin such as https://example.com")
    return f"{parsed.scheme}://{parsed.netloc.lower()}"


def normalize_base_path(value: str | None) -> str:
    raw = (value or "").strip().strip("/")
    if not raw:
        return ""
    if any(char in raw for char in ("?", "#", "\\", " ")):
        raise ValueError("ORG_BASE_PATH must be a clean URL path prefix such as /ai")
    return f"/{raw}"


def _constant_eq(left: str, right: str) -> bool:
    return hmac.compare_digest(
        sha256(left.encode("utf-8")).digest(),
        sha256(right.encode("utf-8")).digest(),
    )


@dataclass(frozen=True)
class WebConfig:
    public_origin: str | None = None
    base_path: str = ""
    admin_user: str = "admin"
    admin_password: str | None = None

    @property
    def auth_enabled(self) -> bool:
        return bool(self.admin_password)

    @property
    def public_host(self) -> str | None:
        return urlsplit(self.public_origin).netloc.lower() if self.public_origin else None

    @property
    def cookie_path(self) -> str:
        return f"{self.base_path}/" if self.base_path else "/"

    @property
    def secure_cookie_default(self) -> bool:
        return bool(self.public_origin and self.public_origin.startswith("https://"))

    @classmethod
    def from_env(cls) -> "WebConfig":
        public_origin = normalize_public_origin(os.environ.get("ORG_PUBLIC_ORIGIN"))
        base_path = normalize_base_path(os.environ.get("ORG_BASE_PATH"))
        admin_user = (os.environ.get("ORG_ADMIN_USER") or "admin").strip() or "admin"
        password = os.environ.get("ORG_ADMIN_PASSWORD") or ""
        if public_origin and not password:
            raise ValueError(
                "ORG_PUBLIC_ORIGIN requires ORG_ADMIN_PASSWORD to protect the web UI"
            )
        return cls(
            public_origin=public_origin,
            base_path=base_path,
            admin_user=admin_user,
            admin_password=password or None,
        )


class AuthManager:
    """In-memory session store and login rate limiter for the web UI."""

    def __init__(self, config: WebConfig, verify: Callable[[str, str], bool] | None = None) -> None:
        self.config = config
        self.verify = verify
        self._lock = Lock()
        self._sessions: dict[str, tuple[float, str]] = {}
        self._failures: dict[str, tuple[int, float]] = {}

    @property
    def enabled(self) -> bool:
        return self.config.auth_enabled

    def extract_session(self, cookie_header: str | None) -> str | None:
        if not cookie_header:
            return None
        cookie = SimpleCookie()
        try:
            cookie.load(cookie_header)
        except CookieError:
            return None
        morsel = cookie.get(COOKIE_NAME)
        return morsel.value if morsel is not None and morsel.value else None

    def is_authenticated(self, cookie_header: str | None) -> bool:
        return not self.enabled or self.principal(cookie_header) is not None

    def principal(self, cookie_header: str | None) -> str | None:
        session_id = self.extract_session(cookie_header)
        if not session_id:
            return None
        with self._lock:
            session = self._sessions.get(session_id)
            if session and session[0] > monotonic():
                return session[1]
            self._sessions.pop(session_id, None)
            return None

    def invalidate(self, username: str) -> None:
        with self._lock:
            self._sessions = {k: v for k, v in self._sessions.items() if v[1] != username}

    def login(self, username: str, password: str, client_key: str) -> tuple[str | None, bool]:
        """Return ``(session_id, rate_limited)``."""
        if not self.enabled or self.config.admin_password is None:
            return None, False
        now = monotonic()
        with self._lock:
            count, locked_until = self._failures.get(client_key, (0, 0.0))
            if locked_until > now:
                return None, True
            if locked_until and locked_until <= now:
                count = 0
            valid = _constant_eq(username, self.config.admin_user) and _constant_eq(
                password, self.config.admin_password
            )
            if self.verify and not _constant_eq(username, self.config.admin_user):
                valid = self.verify(username, password)
            if not valid:
                count += 1
                if len(self._failures) >= _MAX_TRACKED_CLIENTS and client_key not in self._failures:
                    self._failures.clear()
                self._failures[client_key] = (
                    count,
                    now + _LOCKOUT_SECONDS if count >= _MAX_FAILURES else 0.0,
                )
                return None, count >= _MAX_FAILURES
            self._failures.pop(client_key, None)
            return self._issue(username, now), False

    def oidc_session(self, username: str) -> str:
        if not self.enabled or username == self.config.admin_user:
            raise PermissionError
        with self._lock:
            return self._issue(username, monotonic())

    def _issue(self, username: str, now: float) -> str:
        self._prune(now)
        if len(self._sessions) >= _MAX_SESSIONS:
            oldest = min(self._sessions, key=self._sessions.__getitem__)
            self._sessions.pop(oldest, None)
        session_id = secrets.token_urlsafe(32)
        self._sessions[session_id] = (now + SESSION_TTL_SECONDS, username)
        return session_id

    def logout(self, cookie_header: str | None) -> None:
        session_id = self.extract_session(cookie_header)
        if not session_id:
            return
        with self._lock:
            self._sessions.pop(session_id, None)

    def cookie_header(self, session_id: str | None, *, secure: bool) -> str:
        parts = [
            f"{COOKIE_NAME}={session_id or ''}",
            f"Path={self.config.cookie_path}",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={SESSION_TTL_SECONDS if session_id else 0}",
        ]
        if secure or self.config.secure_cookie_default:
            parts.append("Secure")
        return "; ".join(parts)

    def _prune(self, now: float) -> None:
        expired = [key for key, (deadline, _) in self._sessions.items() if deadline <= now]
        for key in expired:
            self._sessions.pop(key, None)

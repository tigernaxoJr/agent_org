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
from pathlib import Path
from threading import Lock
from time import monotonic
from urllib.parse import urlsplit

from agent_org.api.http import LOOPBACK_HOST

COOKIE_NAME = "org_session"
DEVICE_COOKIE = "org_device"
SESSION_TTL_SECONDS = 7 * 24 * 3600
_DEVICE_TTL_SECONDS = 365 * 24 * 3600
_MAX_SESSIONS_PER_USER = 64
_WINDOW_SECONDS = 60.0
_MAX_FAILURES = 5
_MAX_SHARED_FAILURES = 20
_MAX_TRACKED = 10_000
# Published in .env.example and k8s/secret.example.yaml, so everybody knows it.
EXAMPLE_PASSWORD = "change-me-to-a-long-random-password"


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

    def origins(self, host: str) -> set[str]:
        """The origins a request with this Host may come from; none when the Host is not ours."""
        host = host.lower()
        public = {self.public_origin} if self.public_origin else set()
        if LOOPBACK_HOST.fullmatch(host):
            return public | {f"http://{host}"}
        return public if host == self.public_host else set()

    def local_path(self, target: str) -> str:
        """The path as this program knows it: some proxies strip ORG_BASE_PATH, others keep it."""
        # ponytail: a base path named like one of our own folders (/api, /css) needs a proxy that keeps it.
        base = self.base_path
        return "/" + target[len(base):].lstrip("/") if base and target.startswith(f"{base}/") else target

    def client_address(self, peer: str, forwarded: list[str]) -> str:
        """Whom to count a failed sign-in for.

        A proxy appends the address it saw, so everything before the last entry is the visitor's
        own text. Without a public origin there is no proxy and the whole header is.
        """
        last = ",".join(forwarded).rpartition(",")[2].strip()
        return last[:64] if self.public_origin and last else peer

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
        if public_origin and password == EXAMPLE_PASSWORD:
            raise ValueError(
                "ORG_ADMIN_PASSWORD is still the published example. Choose your own long random password"
            )
        return cls(
            public_origin=public_origin,
            base_path=base_path,
            admin_user=admin_user,
            admin_password=password or None,
        )


def cookie_value(header: str | None, name: str) -> str | None:
    """One cookie, no matter how malformed those of other programs on the same host are."""
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name and value:
            return value
    return None


class AuthManager:
    """In-memory session store and login rate limiter for the web UI."""

    def __init__(self, config: WebConfig, verify: Callable[[str, str], bool] | None = None) -> None:
        self.config = config
        self.verify = verify
        self._lock = Lock()
        self._sessions: dict[str, tuple[float, str]] = {}
        # Oldest window first, because every window lasts equally long.
        self._attempts: dict[tuple[str, ...], tuple[int, float]] = {}
        self._device_key = secrets.token_bytes(32)

    @property
    def enabled(self) -> bool:
        return self.config.auth_enabled

    def extract_session(self, cookie_header: str | None) -> str | None:
        return cookie_value(cookie_header, COOKIE_NAME)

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

    def login(
        self, username: str, password: str, client: str, cookie_header: str | None = None,
    ) -> tuple[str | None, bool]:
        """Return ``(session_id, rate_limited)``."""
        if not self.enabled or self.config.admin_password is None:
            return None, False
        name = username[:64]
        device = cookie_value(cookie_header, DEVICE_COOKIE) or ""
        # A browser that signed in before is counted alone: strangers who share its address or
        # guess at its account cannot lock it out.
        limits: dict[tuple[str, ...], int] = (
            {("device", name): _MAX_FAILURES}
            if _constant_eq(device, self._device(username))
            else {
                ("pair", client, name): _MAX_FAILURES,
                ("client", client): _MAX_SHARED_FAILURES,
                ("user", name): _MAX_SHARED_FAILURES,
            }
        )
        with self._lock:
            now = monotonic()
            while self._attempts:
                oldest = next(iter(self._attempts))
                if self._attempts[oldest][1] > now and len(self._attempts) < _MAX_TRACKED:
                    break
                del self._attempts[oldest]
            if any(self._attempts.get(key, (0, 0.0))[0] >= limit for key, limit in limits.items()):
                return None, True
            # Counted before the slow check below, so parallel guesses cannot get past the limit.
            for key in limits:
                count, until = self._attempts.get(key, (0, now + _WINDOW_SECONDS))
                self._attempts[key] = (count + 1, until)
            limited = any(self._attempts[key][0] >= limit for key, limit in limits.items())
        is_admin = _constant_eq(username, self.config.admin_user)
        if self.verify and not is_admin:
            valid = self.verify(username, password)
        else:
            valid = _constant_eq(password, self.config.admin_password) and is_admin
        with self._lock:
            if not valid:
                return None, limited
            # Only this attempt is taken back: signing in to one account must not clear guesses at another.
            for key in limits:
                if key in self._attempts:
                    count, until = self._attempts[key]
                    self._attempts[key] = (count - 1, until)
            return self._issue(username, monotonic()), False

    def _device(self, username: str) -> str:
        return hmac.new(self._device_key, username.encode("utf-8"), sha256).hexdigest()

    def oidc_session(self, username: str) -> str:
        if not self.enabled or username == self.config.admin_user:
            raise PermissionError
        with self._lock:
            return self._issue(username, monotonic())

    def _issue(self, username: str, now: float) -> str:
        self._prune(now)
        own = [key for key, session in self._sessions.items() if session[1] == username]
        if len(own) >= _MAX_SESSIONS_PER_USER:
            del self._sessions[min(own, key=self._sessions.__getitem__)]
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
        return self._cookie(COOKIE_NAME, session_id or "", SESSION_TTL_SECONDS if session_id else 0, secure)

    def device_header(self, username: str, *, secure: bool) -> str:
        """Lets this browser keep its own count of failed sign-ins after signing out."""
        return self._cookie(DEVICE_COOKIE, self._device(username), _DEVICE_TTL_SECONDS, secure)

    def _cookie(self, name: str, value: str, age: int, secure: bool) -> str:
        parts = [
            f"{name}={value}",
            f"Path={self.config.cookie_path}",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={age}",
        ]
        if secure or self.config.secure_cookie_default:
            parts.append("Secure")
        return "; ".join(parts)

    def _prune(self, now: float) -> None:
        expired = [key for key, (deadline, _) in self._sessions.items() if deadline <= now]
        for key in expired:
            self._sessions.pop(key, None)

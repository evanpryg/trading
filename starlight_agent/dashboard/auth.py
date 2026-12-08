"""Dashboard authentication: token login -> HMAC-signed session cookie + CSRF token.

* The only credential is settings.dashboard_token (>= 16 chars). Without it the worker never serves.
* A session is stateless: ``<sid>.<issued>.<expires>.<hmac>`` signed with a key derived from the token,
  so rotating the token invalidates every session. Logout revokes the sid in memory.
* The CSRF token is derived from the sid (HMAC) and returned at login and by GET /api/session; every
  mutating request must echo it in the X-Starlight-CSRF header.
* Login attempts are rate limited per client IP (5/min).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass

from ..core.ratelimit import TokenBucket

MIN_TOKEN_LEN = 16
SESSION_TTL_SEC = 12 * 3600
COOKIE_NAME = "sl_session"
CSRF_HEADER = "x-starlight-csrf"
LOGIN_RATE_PER_MIN = 5


def token_problem(token: str | None) -> str | None:
    """None when the token is usable, else an Indonesian reason (never includes the token)."""
    if not token:
        return "STARLIGHT_DASHBOARD_TOKEN belum diisi di .env"
    if len(token) < MIN_TOKEN_LEN:
        return f"STARLIGHT_DASHBOARD_TOKEN terlalu pendek (minimal {MIN_TOKEN_LEN} karakter)"
    return None


@dataclass(frozen=True)
class Session:
    sid: str
    issued: int
    expires: int
    csrf: str


class Authenticator:
    def __init__(self, token: str, *, ttl_sec: int = SESSION_TTL_SEC, login_rate_per_min: int = LOGIN_RATE_PER_MIN):
        problem = token_problem(token)
        if problem:
            raise ValueError(problem)
        self._token = token.encode("utf-8")
        self._key = hmac.new(self._token, b"starlight-dashboard-session-v1", hashlib.sha256).digest()
        self.ttl_sec = ttl_sec
        self._revoked: dict[str, int] = {}
        self._lock = threading.Lock()
        self.login_limiter = TokenBucket(rate_per_minute=login_rate_per_min, burst=login_rate_per_min)

    # ------------------------------------------------------------- token
    def check_token(self, submitted: str | None) -> bool:
        if not submitted or not isinstance(submitted, str):
            return False
        # compare fixed-length digests so the comparison time does not depend on the length either
        a = hashlib.sha256(submitted.encode("utf-8")).digest()
        b = hashlib.sha256(self._token).digest()
        return hmac.compare_digest(a, b)

    def allow_login_attempt(self, client_ip: str) -> bool:
        return self.login_limiter.allow(client_ip or "unknown")

    # ------------------------------------------------------------- sessions
    def _sign(self, payload: str) -> str:
        return hmac.new(self._key, payload.encode("ascii"), hashlib.sha256).hexdigest()

    def csrf_for(self, sid: str) -> str:
        return hmac.new(self._key, f"csrf:{sid}".encode("ascii"), hashlib.sha256).hexdigest()[:40]

    def issue(self, now: float | None = None) -> tuple[str, Session]:
        now_i = int(now if now is not None else time.time())
        sid = secrets.token_urlsafe(18).replace(".", "_")
        payload = f"{sid}.{now_i}.{now_i + self.ttl_sec}"
        cookie = f"{payload}.{self._sign(payload)}"
        return cookie, Session(sid=sid, issued=now_i, expires=now_i + self.ttl_sec, csrf=self.csrf_for(sid))

    def verify(self, cookie: str | None, now: float | None = None) -> Session | None:
        if not cookie or len(cookie) > 300:
            return None
        parts = cookie.split(".")
        if len(parts) != 4:
            return None
        sid, issued_s, expires_s, sig = parts
        payload = f"{sid}.{issued_s}.{expires_s}"
        try:
            expected = self._sign(payload)
        except UnicodeEncodeError:
            return None
        if not hmac.compare_digest(expected.encode("ascii"), sig.encode("ascii", "replace")):
            return None
        try:
            issued, expires = int(issued_s), int(expires_s)
        except ValueError:
            return None
        now_i = int(now if now is not None else time.time())
        if expires <= now_i or issued > now_i + 60 or expires - issued > self.ttl_sec:
            return None
        with self._lock:
            if sid in self._revoked:
                return None
        return Session(sid=sid, issued=issued, expires=expires, csrf=self.csrf_for(sid))

    def check_csrf(self, session: Session, header_value: str | None) -> bool:
        if not header_value:
            return False
        return hmac.compare_digest(session.csrf.encode("ascii"), header_value.encode("ascii", "replace"))

    def revoke(self, session: Session) -> None:
        with self._lock:
            now = int(time.time())
            # forget revocations whose session would have expired anyway
            for sid, exp in list(self._revoked.items()):
                if exp <= now:
                    del self._revoked[sid]
            self._revoked[session.sid] = session.expires

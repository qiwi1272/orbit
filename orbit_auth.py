"""In-memory pairing and request authorization for orbitd."""
from __future__ import annotations

from collections import deque
import hmac
import re
import secrets
import time


class HTTPError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def is_loopback(address: str) -> bool:
    # Only trust the actual TCP peer. Never consult forwarding headers.
    return address in ("127.0.0.1", "::1")


def session_cookie(header: str) -> str | None:
    values = []
    for field in header.split(";"):
        name, sep, value = field.strip().partition("=")
        if name == "orbit_session" and sep:
            values.append(value)
    return values[0] if len(values) == 1 else None


class Identity:
    def __init__(self, role: str, token: str | None = None):
        self.role = role
        self.token = token
        self.expires_at = int(time.time()) + 86400 if token else None


class Auth:
    def __init__(self, *, required: bool, observer_token: bool, tls: bool):
        self.required = required
        self.tls = tls
        self.controller_token = secrets.token_urlsafe(32) if required else None
        self.observer_token = secrets.token_urlsafe(32) if required and observer_token else None
        # Give orbit-ctl a loopback-only bearer, never the LAN pairing secret.
        self.local_token = secrets.token_urlsafe(24) if required else None
        self._sessions: dict[str, Identity] = {}
        self._failures: dict[str, deque] = {}
        self._next_cleanup = 0.0

    def _pairing_role(self, token: str) -> str | None:
        if not isinstance(token, str) or not token.isascii():
            return None
        if self.controller_token and hmac.compare_digest(token, self.controller_token):
            return "controller"
        if self.observer_token and hmac.compare_digest(token, self.observer_token):
            return "observer"
        return None

    def pair(self, peer: str, token: str) -> Identity:
        now = time.monotonic()
        if now >= self._next_cleanup:
            self._next_cleanup = now + 60
            self._failures = {ip: q for ip, q in self._failures.items() if q and q[-1] > now - 60}
            cutoff = time.time()
            self._sessions = {k: v for k, v in self._sessions.items() if v.expires_at > cutoff}
        failures = self._failures.setdefault(peer, deque())
        while failures and failures[0] <= now - 60:
            failures.popleft()
        if len(failures) >= 5:
            raise HTTPError(429, "rate_limited", "Too many pairing attempts. Try again later.")
        role = self._pairing_role(token)
        if not role:
            failures.append(now)
            raise HTTPError(401, "auth_required", "Invalid pairing token.")
        del self._failures[peer]
        key = secrets.token_urlsafe(24)
        identity = self._sessions[key] = Identity(role, key)
        return identity

    def cookie(self, token: str | None) -> str:
        value = f"orbit_session={token or ''}; HttpOnly; SameSite=Strict; Path=/"
        if self.tls:
            value += "; Secure"
        if not token:
            value += "; Max-Age=0"
        return value

    def logout(self, identity: Identity, headers: dict[str, str]) -> set[Identity]:
        # A bearer takes precedence for authentication, but logout also clears
        # the browser cookie. Revoke both when they identify distinct sessions.
        revoked = set()
        for key in (identity.token, session_cookie(headers.get("cookie", ""))):
            if key and key in self._sessions:
                revoked.add(self._sessions.pop(key))
        return revoked

    def check_origin(self, headers: dict[str, str]) -> None:
        origin = headers.get("origin")
        scheme = "https" if self.tls else "http"
        if origin is not None and origin.lower() != f"{scheme}://{headers['host'].lower()}":
            raise HTTPError(403, "forbidden", "Origin does not match this server.")

    def authenticate(self, peer: str, headers: dict[str, str]) -> Identity:
        if not self.required and is_loopback(peer):
            # An arbitrary DNS name resolving to 127.0.0.1 must not gain control.
            if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?",
                                headers["host"].lower()):
                raise HTTPError(403, "forbidden", "Expected a loopback Host.")
            return Identity("controller")

        if "authorization" in headers:
            scheme, _, token = headers["authorization"].partition(" ")
            if scheme.lower() != "bearer":
                raise HTTPError(401, "auth_required", "Expected a bearer token.")
            if is_loopback(peer) and self.local_token and hmac.compare_digest(token, self.local_token):
                return Identity("controller")
            role = self._pairing_role(token)
            if role:
                return Identity(role)
        else:
            token = session_cookie(headers.get("cookie", ""))
        if token:
            identity = self._sessions.get(token)
            if identity and identity.expires_at > time.time():
                return identity
        raise HTTPError(401, "auth_required", "Pairing required.")

    @staticmethod
    def authorize(identity: Identity, peer: str, *, mutation: bool, host_only: bool) -> None:
        if host_only and not is_loopback(peer):
            raise HTTPError(403, "loopback_only", "This operation requires a loopback connection.")
        if (mutation or host_only) and identity.role != "controller":
            raise HTTPError(403, "forbidden", "Observer connections are read-only.")

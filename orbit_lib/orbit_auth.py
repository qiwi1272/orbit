"""In-memory pairing and request authorization for orbitd."""
from __future__ import annotations

from collections import deque
import hmac
import ipaddress
import re
import secrets
import time


_LOOPBACK = ("127.0.0.1", "::1")
_PAIR_WINDOW = 60
_PEER_LIMIT = 5
_GLOBAL_LIMIT = 20
_MAX_FAILURE_PEERS = 1024


class HTTPError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status = status
        self.code = code


def normalize_peer(address: str) -> str:
    if not isinstance(address, str):
        return address
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def is_loopback(address: str) -> bool:
    # Only trust the actual TCP peer. Never consult forwarding headers.
    return normalize_peer(address) in _LOOPBACK


def session_cookie(header: str) -> str | None:
    values = []
    for field in header.split(";"):
        name, sep, value = field.strip().partition("=")
        if name == "orbit_session" and sep:
            values.append(value)
    return values[0] if len(values) == 1 else None


class Identity:
    def __init__(self, role: str, token: str | None = None, *, peer: str | None = None,
                 session_id: int | None = None, group_id: int | None = None,
                 project_id: int | None = None):
        self.role = role
        self.token = token
        self.expires_at = int(time.time()) + 86400 if token and role != "worker" else None
        if peer is not None:
            peer = normalize_peer(peer)
        self.peer = None if role == "worker" or peer in _LOOPBACK else peer
        self.session_id = session_id
        self.group_id = group_id
        self.project_id = project_id


class Auth:
    def __init__(self, *, required: bool, observer_token: bool, tls: bool):
        self.required = required
        self.tls = tls
        self.controller_token = secrets.token_urlsafe(32) if required else None
        self.observer_token = secrets.token_urlsafe(32) if required and observer_token else None
        # Give orbit-ctl a loopback-only bearer, never the LAN pairing secret.
        self.local_token = secrets.token_urlsafe(24) if required else None
        self._sessions: dict[str, Identity] = {}
        self._worker_tokens: dict[str, Identity] = {}
        self._failures: dict[str, deque[float]] = {}
        self._global_failures: deque[float] = deque()
        self._next_cleanup = 0.0

    def _pairing_role(self, token: str) -> str | None:
        if not isinstance(token, str) or not token.isascii():
            return None
        if self.controller_token and hmac.compare_digest(token, self.controller_token):
            return "controller"
        if self.observer_token and hmac.compare_digest(token, self.observer_token):
            return "observer"
        return None

    def _prune_failures(self, now: float) -> None:
        cutoff = now - _PAIR_WINDOW
        while self._global_failures and self._global_failures[0] <= cutoff:
            self._global_failures.popleft()
        # The global limit also bounds how many peers can fail in one window.
        for ip, failures in list(self._failures.items()):
            while failures and failures[0] <= cutoff:
                failures.popleft()
            if not failures:
                del self._failures[ip]

    def pair(self, peer: str, token: str) -> Identity:
        peer = normalize_peer(peer)
        now = time.monotonic()
        if now >= self._next_cleanup:
            self._next_cleanup = now + 60
            cutoff = time.time()
            self._sessions = {k: v for k, v in self._sessions.items() if v.expires_at > cutoff}
        self._prune_failures(now)
        if (len(self._global_failures) >= _GLOBAL_LIMIT
                or len(self._failures.get(peer, ())) >= _PEER_LIMIT):
            raise HTTPError(429, "rate_limited", "Too many pairing attempts. Try again later.")
        role = self._pairing_role(token)
        if not role:
            self._global_failures.append(now)
            if peer not in self._failures and len(self._failures) >= _MAX_FAILURE_PEERS:
                oldest = min(self._failures, key=lambda ip: self._failures[ip][-1])
                del self._failures[oldest]
            self._failures.setdefault(peer, deque()).append(now)
            raise HTTPError(401, "auth_required", "Invalid pairing token.")
        key = secrets.token_urlsafe(24)
        identity = self._sessions[key] = Identity(role, key, peer=peer)
        return identity

    def revoke_all_sessions(self) -> set[Identity]:
        revoked = set(self._sessions.values())
        self._sessions.clear()
        return revoked

    def issue_worker_token(self, session_id: int, group_id: int | None, project_id: int | None) -> str:
        self.revoke_worker_token(session_id)
        token = secrets.token_urlsafe(24)
        self._worker_tokens[token] = Identity("worker", token, session_id=session_id,
                                              group_id=group_id, project_id=project_id)
        return token

    def revoke_worker_token(self, session_id: int) -> bool:
        for token, identity in self._worker_tokens.items():
            if identity.session_id == session_id:
                del self._worker_tokens[token]
                return True
        return False

    def revoke_all_worker_tokens(self) -> int:
        count = len(self._worker_tokens)
        self._worker_tokens.clear()
        return count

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
        peer = normalize_peer(peer)
        loopback = peer in _LOOPBACK
        # An explicit bearer (even a revoked worker token) must never fall
        # through to the implicit loopback controller.
        if "authorization" in headers:
            scheme, _, token = headers["authorization"].partition(" ")
            if scheme.lower() != "bearer" or not token.isascii():
                raise HTTPError(401, "auth_required", "Expected a bearer token.")
            worker = self._worker_tokens.get(token)
            if worker is not None:
                if not loopback:
                    raise HTTPError(401, "auth_required", "Pairing required.")
                return worker
            if loopback and self.local_token and hmac.compare_digest(token, self.local_token):
                return Identity("controller")
            role = self._pairing_role(token)
            if role:
                return Identity(role)
        elif not self.required and loopback:
            # An arbitrary DNS name resolving to 127.0.0.1 must not gain control.
            if not re.fullmatch(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]+)?",
                                headers["host"].lower()):
                raise HTTPError(403, "forbidden", "Expected a loopback Host.")
            return Identity("controller")
        else:
            token = session_cookie(headers.get("cookie", ""))
        if token:
            identity = self._sessions.get(token)
            if (identity and identity.expires_at > time.time()
                    and ((identity.peer is None and loopback) or identity.peer == peer)):
                return identity
        raise HTTPError(401, "auth_required", "Pairing required.")

    @staticmethod
    def authorize(identity: Identity, peer: str, *, mutation: bool, host_only: bool) -> None:
        if host_only and not is_loopback(peer):
            raise HTTPError(403, "loopback_only", "This operation requires a loopback connection.")
        if (mutation or host_only) and identity.role != "controller":
            raise HTTPError(403, "forbidden", "This operation requires a controller.")

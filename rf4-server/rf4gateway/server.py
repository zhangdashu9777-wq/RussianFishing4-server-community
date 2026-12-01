"""Session grants, revocation, device authorization and single-use tickets."""
from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import secrets
import threading
import time

SESSION_TTL = 900
MAX_SESSION_AGE = 18 * 3600
TICKET_TTL = 30


def digest(value: str) -> str:
    return hashlib.sha256(value.encode("ascii")).hexdigest()


@dataclass
class Session:
    userid: int
    device: str
    created: float
    expires: float


class Grants:
    """In-memory grants disappear on gateway restart and support immediate logout."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.RLock()
        self.sessions: dict[str, Session] = {}
        self.tickets: dict[str, tuple[str, str, float]] = {}
        self.attempts = defaultdict(deque)

    def _prune(self):
        now = self.clock()
        self.sessions = {key: s for key, s in self.sessions.items() if s.expires > now}
        self.tickets = {key: t for key, t in self.tickets.items()
                        if t[2] > now and t[0] in self.sessions}
        for key in list(self.attempts):
            while self.attempts[key] and self.attempts[key][0] <= now - 60:
                self.attempts[key].popleft()
            if not self.attempts[key]:
                del self.attempts[key]

    def allow_attempt(self, device: str) -> bool:
        with self.lock:
            self._prune()
            if len(self.attempts[device]) >= 10:
                return False
            self.attempts[device].append(self.clock())
            return True

    def create(self, userid: int, device: str) -> str:
        with self.lock:
            self._prune()
            if len(self.sessions) >= 512:
                raise ValueError("session capacity reached")
            # A new login on the same device replaces that device's old grants.
            self.sessions = {key: s for key, s in self.sessions.items() if s.device != device}
            secret = secrets.token_urlsafe(32)
            now = self.clock()
            self.sessions[digest(secret)] = Session(userid, device, now, now + SESSION_TTL)
            return secret

    def get(self, key: str, device: str) -> Session | None:
        with self.lock:
            self._prune()
            session = self.sessions.get(key)
            return session if session and session.device == device else None

    def renew(self, key: str, device: str) -> bool:
        with self.lock:
            session = self.get(key, device)
            if session is None:
                return False
            session.expires = min(self.clock() + SESSION_TTL, session.created + MAX_SESSION_AGE)
            return session.expires > self.clock()

    def revoke(self, key: str, device: str):
        with self.lock:
            if self.get(key, device):
                del self.sessions[key]

    def revoke_device(self, device: str):
        with self.lock:
            self.sessions = {key: s for key, s in self.sessions.items() if s.device != device}
            self._prune()

    def ticket(self, key: str, device: str, channel: str) -> str | None:
        with self.lock:
            if channel not in ("api", "game") or not self.get(key, device):
                return None
            if len(self.tickets) >= 2048:
                return None
            secret = secrets.token_urlsafe(32)
            self.tickets[digest(secret)] = (key, channel, self.clock() + TICKET_TTL)
            return secret

    def consume(self, secret: str, device: str, channel: str) -> tuple[str, Session] | None:
        with self.lock:
            self._prune()
            key = digest(secret)
            ticket = self.tickets.get(key)
            if not ticket or ticket[1] != channel:
                return None
            session = self.get(ticket[0], device)
            if session is None:
                return None
            del self.tickets[key]
            return ticket[0], session


class Devices:
    def __init__(self, path: Path, enrolled=False):
        self.path = path
        self.enrolled = enrolled

    def allows(self, fingerprint: str) -> bool:
        # Re-read a small administrator-owned file so revocation also closes
        # existing streams. Missing or malformed configuration denies access.
        try:
            raw = self.path.read_bytes()
            if len(raw) > 65536:
                return False
            devices = json.loads(raw)
            if not isinstance(devices, dict):
                return False
            if fingerprint in devices:
                return devices[fingerprint] is True
            if self.enrolled:
                from rf4state import gatewaydevices
                return gatewaydevices.allowed(fingerprint)
            return False
        except (OSError, ValueError, AttributeError):
            return False

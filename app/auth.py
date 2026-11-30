"""Shared-password access with revocable, SQLite-backed browser sessions."""

import hashlib
import json
import math
import secrets
import threading
import time
from collections import deque

from werkzeug.security import check_password_hash, generate_password_hash

from app.database import Database

COOKIE_NAME = "barque_session"
SESSION_SECONDS = 7 * 24 * 3600


class RateLimitError(PermissionError):
    """Raised when login failures exceed the sliding-window threshold."""

    def __init__(self, message: str, retry_after: int = 60):
        super().__init__(message)
        self.retry_after = max(1, int(retry_after))


class Authentication:
    def __init__(self, database: Database, initial_password: str | None = None):
        if not initial_password:
            raise ValueError("请在 docker-compose.yml 中配置 BARQUE_PASSWORD")
        if not 6 <= len(initial_password) <= 256:
            raise ValueError("BARQUE_PASSWORD 长度须为 6–256 个字符")
        self.database = database
        self.failures = deque(maxlen=10)
        self.lock = threading.Lock()
        self._session_cache: dict[str, float] = {}
        with database.connect() as connection:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, expires_at REAL NOT NULL)"
            )
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute("SELECT value FROM state WHERE key = 'access'").fetchone()
            current_hash = json.loads(row[0]).get("password_hash") if row else None
            # Compose is authoritative; keep sessions only while its password is unchanged.
            if not current_hash or not check_password_hash(current_hash, initial_password):
                current_hash = generate_password_hash(initial_password)
                database._write_state(connection, "access", {"password_hash": current_hash})
                connection.execute("DELETE FROM sessions")
        self._password_hash = current_hash

    def login(self, password) -> str | None:
        with self.lock:
            now = time.time()
            while self.failures and self.failures[0] < now - 60:
                self.failures.popleft()
            if len(self.failures) >= 10:
                retry_after = max(1, math.ceil(self.failures[0] + 60 - now))
                raise RateLimitError("尝试次数过多，请一分钟后重试", retry_after=retry_after)
            self.failures.append(now)
        if (
            not isinstance(password, str)
            or len(password) > 256
            or not check_password_hash(self._password_hash, password)
        ):
            return None
        with self.database.connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            token = self._create_session(connection)
        with self.lock:
            self.failures.clear()
        return token

    def _cache_session(self, digest: str, expires_at: float) -> None:
        with self.lock:
            if len(self._session_cache) >= 1024:
                self._session_cache.clear()
            self._session_cache[digest] = expires_at

    def _create_session(self, connection) -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        expires_at = now + SESSION_SECONDS
        digest = self.token_hash(token)
        connection.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        connection.execute("INSERT INTO sessions VALUES (?, ?)", (digest, expires_at))
        self._cache_session(digest, expires_at)
        return token

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def authenticated(self, token: str | None) -> bool:
        if not token or len(token) > 128:
            return False
        digest = self.token_hash(token)
        now = time.time()
        with self.lock:
            cached = self._session_cache.get(digest)
            if cached is not None:
                if cached > now:
                    return True
                self._session_cache.pop(digest, None)
                return False
        with self.database.connect() as connection:
            row = connection.execute(
                "SELECT expires_at FROM sessions WHERE token_hash = ? AND expires_at > ?",
                (digest, now),
            ).fetchone()
        if row is None:
            return False
        self._cache_session(digest, float(row[0]))
        return True

    def logout(self, token: str | None):
        if not token:
            return
        digest = self.token_hash(token)
        with self.lock:
            self._session_cache.pop(digest, None)
        with self.database.connect() as connection:
            connection.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))

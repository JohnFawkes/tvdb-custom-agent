"""Users of a multi-user (hosted) agent.

Each user signs in with Plex and gets a private provider URL,
``PUBLIC_URL/u/<token>``. Plex sends a provider nothing that identifies the
server or account (no token, no server id), so the URL is the only thing
that tells one user's requests from another's: it is a secret.

Tokens are derived from the server secret, the user id and a per-user nonce,
so the database alone cannot be used to rebuild anyone's URL; it stores only
a hash of each token, for lookups. Rotating a URL changes the nonce.
MDBList keys are stored encrypted with a key derived from the same secret.
Each user can also keep their own per-show episode order overrides.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from .config import Features, Settings

log = logging.getLogger(__name__)

TOKEN_LENGTH = 32  # characters of base64url (192 bits)
SECRET_FILE = "secret.key"
DB_FILE = "users.db"
SCHEMA_VERSION = 2
MAX_OVERRIDES = 2000  # per user


def _derive(master: bytes, purpose: str) -> bytes:
    return hmac.new(master, purpose.encode(), hashlib.sha256).digest()


def load_secret(settings: Settings) -> str:
    """SECRET_KEY, or one generated once and kept in DATA_DIR/secret.key."""
    if settings.multi_user.secret_key:
        return settings.multi_user.secret_key
    path = Path(settings.data_dir) / SECRET_FILE
    if path.is_file():
        value = path.read_text(encoding="utf-8").strip()
        if value:
            return value
    path.parent.mkdir(parents=True, exist_ok=True)
    value = secrets.token_urlsafe(48)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(value + "\n")
    log.info("Generated %s; keep it (with users.db) or every user's URL changes", path)
    return value


class Keyring:
    """Everything derived from the server secret."""

    def __init__(self, secret: str) -> None:
        master = secret.encode("utf-8")
        self._token_key = _derive(master, "user-url-token")
        self._fernet = Fernet(base64.urlsafe_b64encode(_derive(master, "fernet")))
        self.plex_client_id = _derive(master, "plex-client-id").hex()[:32]

    def user_token(self, user_id: int, nonce: str) -> str:
        digest = hmac.new(self._token_key, f"{user_id}:{nonce}".encode(), hashlib.sha256).digest()
        return base64.urlsafe_b64encode(digest).decode().rstrip("=")[:TOKEN_LENGTH]

    @staticmethod
    def token_hash(token: str) -> str:
        return hashlib.sha256(token.encode()).hexdigest()

    def encrypt(self, value: str | dict) -> str:
        raw = value if isinstance(value, str) else json.dumps(value, separators=(",", ":"))
        return self._fernet.encrypt(raw.encode()).decode()

    def decrypt(self, token: str | None, max_age: float | None = None) -> str | None:
        if not token:
            return None
        try:
            ttl = int(max_age) if max_age is not None else None
            return self._fernet.decrypt(token.encode(), ttl=ttl).decode()
        except (InvalidToken, ValueError):
            return None

    def decrypt_json(self, token: str | None, max_age: float | None = None) -> dict | None:
        raw = self.decrypt(token, max_age)
        if raw is None:
            return None
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None


@dataclass
class User:
    id: int
    plex_id: int
    username: str
    token: str  # the secret part of the user's provider URL
    session_version: int
    mdblist_key: str | None
    choices: dict[str, bool]  # features the user turned on/off; missing = on
    disabled: bool
    created_at: float
    last_seen: float | None
    requests: int
    overrides: dict[int, str] = field(default_factory=dict)  # TVDB series id -> episode order

    def features(self, offered: Features) -> Features:
        """What this user's requests get: the server's features minus the
        ones the user turned off. Rotten Tomatoes also needs the user's key."""
        feats = offered.limited_to(self.choices)
        if not self.mdblist_key and feats.mdblist:
            feats = feats.limited_to({"mdblist": False})
        return feats


class UserStore:
    def __init__(self, data_dir: str | os.PathLike, keyring: Keyring) -> None:
        self.keyring = keyring
        self.path = Path(data_dir) / DB_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._migrate()
        self._pending: dict[int, list[float]] = {}  # user id -> [requests, last seen] not yet saved
        self._flushed_at = time.monotonic()

    def _migrate(self) -> None:
        version = self._db.execute("PRAGMA user_version").fetchone()[0]
        if version >= SCHEMA_VERSION:
            return
        with self._lock:
            if version < 1:
                self._create_v1()
            if version < 2:
                self._db.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS overrides (
                        user_id INTEGER NOT NULL,
                        series_id INTEGER NOT NULL,
                        episode_order TEXT NOT NULL,
                        title TEXT,
                        updated_at REAL NOT NULL,
                        PRIMARY KEY (user_id, series_id)
                    );
                    PRAGMA user_version = 2;
                    """
                )

    def _create_v1(self) -> None:
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                plex_id INTEGER NOT NULL UNIQUE,
                username TEXT NOT NULL,
                nonce TEXT NOT NULL,
                token_hash TEXT NOT NULL UNIQUE,
                session_version INTEGER NOT NULL DEFAULT 1,
                mdblist_key TEXT,
                choices TEXT NOT NULL DEFAULT '{}',
                disabled INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL,
                last_seen REAL,
                requests INTEGER NOT NULL DEFAULT 0
            );
            PRAGMA user_version = 1;
            """
            )

    def close(self) -> None:
        self.flush(force=True)
        self._db.close()

    # --------------------------------------------------------------- rows
    def _user(self, row: sqlite3.Row | None, with_overrides: bool = True) -> User | None:
        if row is None:
            return None
        overrides: dict[int, str] = {}
        if with_overrides:
            with self._lock:
                found = self._db.execute(
                    "SELECT series_id, episode_order FROM overrides WHERE user_id = ?", (row["id"],)
                ).fetchall()
            overrides = {r["series_id"]: r["episode_order"] for r in found}
        try:
            choices = json.loads(row["choices"] or "{}")
        except ValueError:
            choices = {}
        mdblist_key = self.keyring.decrypt(row["mdblist_key"]) if row["mdblist_key"] else None
        if row["mdblist_key"] and mdblist_key is None:
            log.warning("User %s: stored MDBList key can't be decrypted (was SECRET_KEY changed?)", row["id"])
        return User(
            id=row["id"],
            plex_id=row["plex_id"],
            username=row["username"],
            token=self.keyring.user_token(row["id"], row["nonce"]),
            session_version=row["session_version"],
            mdblist_key=mdblist_key,
            choices={k: bool(v) for k, v in choices.items() if k in Features.names()},
            disabled=bool(row["disabled"]),
            created_at=row["created_at"],
            last_seen=row["last_seen"],
            requests=row["requests"],
            overrides=overrides,
        )

    def _one(self, sql: str, *args: Any) -> User | None:
        with self._lock:
            row = self._db.execute(sql, args).fetchone()
        return self._user(row)

    def _write(self, sql: str, *args: Any) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # ------------------------------------------------------------ lookups
    def get(self, user_id: int) -> User | None:
        return self._one("SELECT * FROM users WHERE id = ?", user_id)

    def by_plex_id(self, plex_id: int) -> User | None:
        return self._one("SELECT * FROM users WHERE plex_id = ?", plex_id)

    def by_token(self, token: str) -> User | None:
        """Looked up on every provider request (an indexed read), so changes
        made by another process take effect at once."""
        user = self._one("SELECT * FROM users WHERE token_hash = ?", self.keyring.token_hash(token))
        if user is None or not hmac.compare_digest(user.token, token):
            return None
        return user

    def count(self) -> int:
        with self._lock:
            return self._db.execute("SELECT COUNT(*) FROM users").fetchone()[0]

    def all(self) -> list[User]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM users ORDER BY id").fetchall()
        return [u for u in (self._user(r) for r in rows) if u is not None]

    # ------------------------------------------------------------ changes
    def create(self, plex_id: int, username: str) -> User:
        nonce = secrets.token_hex(8)
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO users (plex_id, username, nonce, token_hash, created_at) VALUES (?, ?, ?, '', ?)",
                (int(plex_id), username, nonce, time.time()),
            )
            user_id = cur.lastrowid
            token = self.keyring.user_token(user_id, nonce)
            self._db.execute("UPDATE users SET token_hash = ? WHERE id = ?", (self.keyring.token_hash(token), user_id))
        user = self.get(user_id)
        assert user is not None
        return user

    def set_username(self, user_id: int, username: str) -> None:
        self._write("UPDATE users SET username = ? WHERE id = ?", username, user_id)

    def set_choices(self, user_id: int, choices: dict[str, bool]) -> None:
        clean = {k: bool(v) for k, v in choices.items() if k in Features.names()}
        self._write("UPDATE users SET choices = ? WHERE id = ?", json.dumps(clean, sort_keys=True), user_id)

    def set_mdblist_key(self, user_id: int, api_key: str | None) -> None:
        stored = self.keyring.encrypt(api_key) if api_key else None
        self._write("UPDATE users SET mdblist_key = ? WHERE id = ?", stored, user_id)

    def rotate_token(self, user_id: int) -> User | None:
        nonce = secrets.token_hex(8)
        token = self.keyring.user_token(user_id, nonce)
        self._write("UPDATE users SET nonce = ?, token_hash = ? WHERE id = ?", nonce, self.keyring.token_hash(token), user_id)
        return self.get(user_id)

    def end_sessions(self, user_id: int) -> None:
        self._write("UPDATE users SET session_version = session_version + 1 WHERE id = ?", user_id)

    def set_disabled(self, user_id: int, disabled: bool) -> bool:
        return self._write("UPDATE users SET disabled = ? WHERE id = ?", int(disabled), user_id) > 0

    def delete(self, user_id: int) -> bool:
        self._pending.pop(user_id, None)
        self._write("DELETE FROM overrides WHERE user_id = ?", user_id)
        return self._write("DELETE FROM users WHERE id = ?", user_id) > 0

    # ---------------------------------------------------------- overrides
    def override_list(self, user_id: int) -> list[dict]:
        with self._lock:
            rows = self._db.execute(
                "SELECT series_id, episode_order, title, updated_at FROM overrides WHERE user_id = ? ORDER BY title, series_id",
                (user_id,),
            ).fetchall()
        return [{"seriesId": r["series_id"], "order": r["episode_order"], "title": r["title"], "updatedAt": r["updated_at"]}
                for r in rows]

    def set_override(self, user_id: int, series_id: int, order: str, title: str | None) -> None:
        with self._lock:
            exists = self._db.execute(
                "SELECT 1 FROM overrides WHERE user_id = ? AND series_id = ?", (user_id, series_id)
            ).fetchone()
            count = self._db.execute("SELECT COUNT(*) FROM overrides WHERE user_id = ?", (user_id,)).fetchone()[0]
            if not exists and count >= MAX_OVERRIDES:
                raise ValueError(f"you already have {MAX_OVERRIDES} overrides; remove some first")
            self._db.execute(
                "INSERT INTO overrides (user_id, series_id, episode_order, title, updated_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT (user_id, series_id) DO UPDATE SET episode_order = excluded.episode_order, "
                "title = excluded.title, updated_at = excluded.updated_at",
                (user_id, int(series_id), order, title, time.time()),
            )

    def delete_override(self, user_id: int, series_id: int) -> bool:
        return self._write("DELETE FROM overrides WHERE user_id = ? AND series_id = ?", user_id, series_id) > 0

    # -------------------------------------------------------------- usage
    def seen(self, user_id: int) -> None:
        """Count a provider request; saved at most once a minute."""
        entry = self._pending.setdefault(user_id, [0, 0.0])
        entry[0] += 1
        entry[1] = time.time()
        self.flush()

    def flush(self, force: bool = False) -> None:
        if not self._pending or (not force and time.monotonic() - self._flushed_at < 60):
            return
        pending, self._pending = self._pending, {}
        self._flushed_at = time.monotonic()
        with self._lock:
            self._db.executemany(
                "UPDATE users SET requests = requests + ?, last_seen = ? WHERE id = ?",
                [(int(n), seen, uid) for uid, (n, seen) in pending.items()],
            )

    def usage(self, user: User) -> tuple[int, float | None]:
        """Requests and last-seen time including counts not saved yet."""
        n, seen = self._pending.get(user.id, [0, 0.0])
        return user.requests + int(n), (seen or user.last_seen)

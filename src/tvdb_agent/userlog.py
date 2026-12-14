"""Per-user logs for multi-user (hosted) mode.

Lines logged while the agent works for a user are kept in that user's own
log: requests to their agent URL, and what they do on their account page.
These lines don't go to the console. Users read their own log in full on
/account. The admin page shows the same lines redacted: titles, names and
file names from the user's library become placeholders. Request paths, TVDB
ids, years, scores, status codes and errors stay, which is enough to see what
went wrong. Users' warnings and errors still reach the console, redacted and
tagged with the user id.

Log calls mark what is private with ``private(value)``. Outside multi-user
mode a ``Private`` value prints exactly like the value it wraps.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import sys
import threading
import time
from collections.abc import Mapping
from contextlib import contextmanager
from contextvars import ContextVar, Token
from pathlib import Path
from typing import Any, Iterator

DB_FILE = "logs.db"
FLUSH_LINES = 200  # save once this many lines wait...
FLUSH_SECONDS = 5.0  # ...or once the oldest has waited this long
PRUNE_SECONDS = 3600.0  # drop expired lines at most this often
MAX_TEXT = 2000  # characters kept of one line

_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s'\"<>]*[^\s'\"<>:,.;)\]]", re.IGNORECASE)
# Match fields that hold what a user named things in their library.
PRIVATE_FIELDS = frozenset({"title", "parentTitle", "grandparentTitle", "originalTitle", "filename", "path"})
_PRIVATE_PARAM = re.compile(r"(?i)((?:^|[?&])(?:q|query|title|parenttitle|grandparenttitle|originaltitle|filename|path)=)[^&]*")


class _Placeholder:
    __slots__ = ("kind",)

    def __init__(self, kind: str) -> None:
        self.kind = kind

    def __str__(self) -> str:
        return f"<{self.kind}>"

    __repr__ = __str__


class Private:
    """A log argument naming something in a user's library. It prints as the
    value; the redacted copy prints ``shown`` or a ``<kind>`` placeholder."""

    __slots__ = ("value", "kind", "shown")

    def __init__(self, value: Any, kind: str = "title", shown: Any = None) -> None:
        self.value = value
        self.kind = kind
        self.shown = shown

    def __str__(self) -> str:
        return str(self.value)

    def __repr__(self) -> str:
        return repr(self.value)

    def redacted(self) -> Any:
        return self.shown if self.shown is not None else _Placeholder(self.kind)


def private(value: Any, kind: str = "title", shown: Any = None) -> Private:
    return Private(value, kind, shown)


def scrub_urls(text: Any) -> str:
    """``text`` with any URL replaced by ``<url>``: a server address or an
    agent URL is private."""
    return _URL.sub("<url>", str(text))


def private_error(exc: Any) -> Private:
    """An error message whose redacted copy has its URLs taken out."""
    return Private(exc, "error", scrub_urls(exc))


def scrub_query(query: str) -> str:
    """A URL query string with its title-like values redacted."""
    return _PRIVATE_PARAM.sub(r"\1<title>", query)


def private_query(query: str) -> Private:
    """A URL query string whose title-like values are redacted."""
    return Private(query, "query", scrub_query(query))


def private_fields(body: Mapping) -> Private:
    """A match request body whose title and file name fields are redacted."""
    shown = {k: (_Placeholder(k) if k in PRIVATE_FIELDS and v not in (None, "") else v) for k, v in body.items()}
    return Private(dict(body), "request", shown)


def _redact(value: Any) -> Any:
    return value.redacted() if isinstance(value, Private) else value


def render(record: logging.LogRecord, redacted: bool = False) -> str:
    """The record's message, with private arguments redacted if asked."""
    msg = str(record.msg)
    args = record.args
    if args and redacted:
        if isinstance(args, Mapping):
            args = {k: _redact(v) for k, v in args.items()}
        else:
            args = tuple(_redact(a) for a in args)
    try:
        text = msg % args if args else msg
    except (TypeError, ValueError, KeyError):
        text = f"{msg} {args!r}"
    if record.exc_info and record.exc_info[1] is not None:
        exc = record.exc_info[1]
        text += f" ({type(exc).__name__}{'' if redacted else f': {exc}'})"
    return text[:MAX_TEXT]


# --------------------------------------------------------------- binding
# (store, user id) while handling a user's request; store is None when
# per-user logs are turned off.
_bound: ContextVar[tuple["UserLogStore | None", int] | None] = ContextVar("tvdb_agent_user_log", default=None)


def bind(store: "UserLogStore | None", user_id: int) -> Token:
    """Lines logged from here on (in this request) belong to ``user_id``."""
    install()
    return _bound.set((store, user_id))


def unbind(token: Token) -> None:
    _bound.reset(token)


def current_user() -> int | None:
    bound = _bound.get()
    return bound[1] if bound else None


@contextmanager
def server_line() -> Iterator[None]:
    """Log a line as the server's, not the current user's (for example about
    an account that is being deleted)."""
    token = _bound.set(None)
    try:
        yield
    finally:
        _bound.reset(token)


class UserLogHandler(logging.Handler):
    """Keeps lines logged while handling a user's request in their log."""

    def emit(self, record: logging.LogRecord) -> None:
        bound = _bound.get()
        if bound is None or bound[0] is None:
            return
        store, user_id = bound
        try:
            store.add(user_id, record.levelname, render(record), render(record, redacted=True), record.created)
        except Exception:
            self.handleError(record)


_handler: UserLogHandler | None = None


def install(logger_name: str = "tvdb_agent") -> None:
    """Add the handler (once) and let INFO lines through to it."""
    global _handler
    logger = logging.getLogger(logger_name)
    if _handler is None:
        _handler = UserLogHandler(logging.INFO)
    if _handler not in logger.handlers:
        logger.addHandler(_handler)
    if logger.getEffectiveLevel() > logging.INFO:
        logger.setLevel(logging.INFO)


class ConsoleFilter(logging.Filter):
    """For console handlers in multi-user mode: keep users' routine lines off
    the console, and redact and tag the warnings and errors that remain. With
    LOG_LEVEL=DEBUG every line of theirs is shown, redacted."""

    def __init__(self, show_all: bool = False) -> None:
        super().__init__()
        self.min_level = logging.DEBUG if show_all else logging.WARNING

    def filter(self, record: logging.LogRecord) -> bool:
        bound = _bound.get()
        if bound is None:
            return True
        if record.levelno < self.min_level:
            return False
        if not getattr(record, "tvdb_redacted", False):  # handlers may share the record
            record.msg = f"[user {bound[1]}] {render(record, redacted=True)}"
            record.args = None
            record.exc_info = record.exc_text = None
            record.tvdb_redacted = True
        return True


def configure_console(level: int) -> None:
    """Multi-user mode: the console handlers show ``level`` and up, minus
    users' routine lines (see ``ConsoleFilter``)."""
    for handler in logging.getLogger().handlers:
        handler.setLevel(level)
        handler.addFilter(ConsoleFilter(show_all=level <= logging.DEBUG))


# ----------------------------------------------------------------- store
class UserLogStore:
    """The last ``max_lines`` lines of each user, for at most ``max_days``,
    in DATA_DIR/logs.db. Lines are saved in batches."""

    def __init__(self, data_dir: str | os.PathLike, max_lines: int = 1000, max_days: float = 30) -> None:
        self.max_lines = max_lines
        self.max_age = max_days * 86400
        self.path = Path(data_dir) / DB_FILE
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._db = sqlite3.connect(self.path, check_same_thread=False, isolation_level=None)
        try:
            os.chmod(self.path, 0o600)
        except OSError:
            pass
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.executescript(
            """
            CREATE TABLE IF NOT EXISTS lines (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                time REAL NOT NULL,
                level TEXT NOT NULL,
                text TEXT NOT NULL,
                redacted TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS lines_by_user ON lines (user_id, id);
            """
        )
        self._pending: list[tuple[int, float, str, str, str]] = []
        self._first_pending = 0.0
        self._pruned_at = 0.0
        self._failed = False

    def add(self, user_id: int, level: str, text: str, redacted: str, when: float | None = None) -> None:
        with self._lock:
            if not self._pending:
                self._first_pending = time.monotonic()
            self._pending.append((user_id, when or time.time(), level, text, redacted))
            due = len(self._pending) >= FLUSH_LINES or time.monotonic() - self._first_pending >= FLUSH_SECONDS
        if due:
            self.flush()

    def flush(self) -> None:
        with self._lock:
            pending, self._pending = self._pending, []
            now = time.time()
            prune = now - self._pruned_at >= PRUNE_SECONDS
            if not pending and not prune:
                return
            try:
                self._db.execute("BEGIN")
                self._db.executemany(
                    "INSERT INTO lines (user_id, time, level, text, redacted) VALUES (?, ?, ?, ?, ?)", pending
                )
                for user_id in {p[0] for p in pending}:
                    self._db.execute(
                        "DELETE FROM lines WHERE user_id = ? AND id <= "
                        "(SELECT id FROM lines WHERE user_id = ? ORDER BY id DESC LIMIT 1 OFFSET ?)",
                        (user_id, user_id, self.max_lines),
                    )
                if prune:
                    self._db.execute("DELETE FROM lines WHERE time < ?", (now - self.max_age,))
                    self._pruned_at = now
                self._db.execute("COMMIT")
                self._failed = False
            except sqlite3.Error as exc:
                try:
                    self._db.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                if not self._failed:  # not through logging: this runs inside a log handler
                    print(f"tvdb_agent: could not save user logs to {self.path}: {exc}", file=sys.stderr)
                    self._failed = True

    def lines(self, user_id: int, redacted: bool = False, limit: int | None = None) -> list[dict]:
        """The user's lines, oldest first."""
        self.flush()
        column = "redacted" if redacted else "text"
        with self._lock:
            rows = self._db.execute(
                f"SELECT time, level, {column} FROM lines WHERE user_id = ? AND time >= ? ORDER BY id DESC LIMIT ?",
                (user_id, time.time() - self.max_age, limit or self.max_lines),
            ).fetchall()
        return [{"time": t, "level": level, "text": text} for t, level, text in reversed(rows)]

    def delete_user(self, user_id: int) -> None:
        with self._lock:
            self._pending = [p for p in self._pending if p[0] != user_id]
            self._db.execute("DELETE FROM lines WHERE user_id = ?", (user_id,))

    def close(self) -> None:
        self.flush()
        with self._lock:
            self._db.close()

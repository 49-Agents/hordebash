"""Private SQLite store for the Hordebash fleet."""

from __future__ import annotations

import fcntl
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from . import FLEET_SCHEMA_VERSION
from .schema import apply_schema
from ..paths import STATE_DIR

FLEET_SIGNATURE = "hordebash-fleet"
LEGACY_STATE_PATH = STATE_DIR + "/state.sqlite3"
_SQLITE_HEADER = b"SQLite format 3\x00"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _refuse(message: str) -> None:
    raise RuntimeError(f"refusing fleet store: {message}")


def _read_meta(path: str, *, immutable: bool) -> dict[str, str] | None:
    """Read fleet_meta from an existing file without modifying it; None if unreadable."""
    query = "?mode=ro&immutable=1" if immutable else "?mode=ro"
    try:
        conn = sqlite3.connect(Path(path).as_uri() + query, uri=True)
    except sqlite3.Error:
        return None
    try:
        rows = conn.execute("SELECT key, value FROM fleet_meta").fetchall()
    except sqlite3.DatabaseError:
        return None
    finally:
        conn.close()
    return {str(key): str(value) for key, value in rows}


def _validate_existing(path: str) -> None:
    """Check that an existing file is a compatible fleet store, creating nothing."""
    try:
        with open(path, "rb") as handle:
            header = handle.read(len(_SQLITE_HEADER))
    except OSError as exc:
        _refuse(f"{path}: cannot read existing file ({exc})")
    if header != _SQLITE_HEADER:
        _refuse(f"{path}: not a SQLite database")

    # The immutable read touches nothing. A WAL can hold the only committed copy
    # of the schema while another process has the store open, so consult it only
    # when a non-empty WAL sidecar exists.
    meta = _read_meta(path, immutable=True)
    if (meta is None or meta.get("signature") != FLEET_SIGNATURE) and os.path.exists(path + "-wal"):
        try:
            wal_size = os.path.getsize(path + "-wal")
        except OSError:
            wal_size = 0
        if wal_size > 0:
            meta = _read_meta(path, immutable=False)

    if meta is None:
        _refuse(f"{path}: not an hordebash-fleet store")
    if meta.get("signature") != FLEET_SIGNATURE:
        _refuse(f"{path}: not an hordebash-fleet store")
    raw_version = meta.get("schema_version")
    if raw_version is not None:
        try:
            version = int(raw_version)
        except ValueError:
            _refuse(f"{path}: invalid fleet schema_version {raw_version!r}")
        if version > FLEET_SCHEMA_VERSION:
            _refuse(
                f"{path}: fleet schema version {version} is newer than supported "
                f"{FLEET_SCHEMA_VERSION}"
            )


def _ensure_private_parent(parent: str) -> None:
    """Create missing parent directories with mode 0700, regardless of umask."""
    if os.path.isdir(parent):
        return
    missing: list[str] = []
    current = parent
    while current and not os.path.exists(current):
        missing.append(current)
        ancestor = os.path.dirname(current)
        if ancestor == current:
            break
        current = ancestor
    for directory in reversed(missing):
        os.mkdir(directory, 0o700)
        os.chmod(directory, 0o700)


def open_fleet_store(db_path: str) -> sqlite3.Connection:
    """Open (creating if needed) the private fleet store, refusing foreign databases."""
    if not isinstance(db_path, (str, os.PathLike)):
        raise TypeError("db_path must be a path string")
    expanded = os.path.expanduser(os.fspath(db_path))
    path = os.path.realpath(expanded)
    legacy = os.path.realpath(os.path.expanduser(LEGACY_STATE_PATH))
    if path == legacy:
        _refuse(f"{path}: the legacy Hordebash state database is never a fleet store")
    if os.path.basename(expanded) == "state.sqlite3" or os.path.basename(path) == "state.sqlite3":
        _refuse(f"{path}: a state.sqlite3 file is never a fleet store")

    exists = os.path.exists(path)
    if exists:
        _validate_existing(path)

    parent = os.path.dirname(path) or "."
    _ensure_private_parent(parent)
    if not exists:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600)
        os.close(fd)
    os.chmod(path, 0o600)

    conn = sqlite3.connect(path, timeout=5.0)
    try:
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS fleet_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        conn.execute(
            "INSERT OR IGNORE INTO fleet_meta(key, value) VALUES (?, ?)",
            ("signature", FLEET_SIGNATURE),
        )
        conn.execute(
            "INSERT OR IGNORE INTO fleet_meta(key, value) VALUES (?, ?)",
            ("schema_version", str(FLEET_SCHEMA_VERSION)),
        )
        conn.execute(
            "INSERT OR IGNORE INTO fleet_meta(key, value) VALUES (?, ?)",
            ("installation_id", str(uuid.uuid4())),
        )
        conn.execute(
            "INSERT OR IGNORE INTO fleet_meta(key, value) VALUES (?, ?)",
            ("created_at", _now()),
        )
        apply_schema(conn)
        conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def connect_open_store(db_path: str) -> sqlite3.Connection:
    """Another connection to a store this process already opened with open_fleet_store.

    It reads no file directly: closing a plain file handle on the database would drop this process's
    SQLite locks (POSIX advisory locks are per process) and corrupt concurrent access.
    """
    conn = sqlite3.connect(os.path.realpath(os.path.expanduser(os.fspath(db_path))), timeout=5.0)
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


class _WriterLock:
    """Exclusive, non-blocking cross-process writer lock for a fleet store."""

    def __init__(self, path: str, fd: int) -> None:
        self.path = path
        self._fd: int | None = fd

    def close(self) -> None:
        fd, self._fd = self._fd, None
        if fd is None:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)

    def __enter__(self) -> "_WriterLock":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def __del__(self) -> None:
        try:
            self.close()
        except Exception:
            pass


def acquire_writer_lock(db_path: str) -> _WriterLock:
    """Take the exclusive writer lock `<db_path>.lock`; fail clearly if already held."""
    lock_path = f"{os.path.realpath(os.path.expanduser(os.fspath(db_path)))}.lock"
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        os.close(fd)
        raise RuntimeError(
            f"fleet store is already locked by another writer: {lock_path} ({exc})"
        ) from exc
    return _WriterLock(lock_path, fd)

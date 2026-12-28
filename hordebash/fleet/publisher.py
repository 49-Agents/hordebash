"""Read-only snapshot publishing loop for the Hordebash fleet viewer."""

from __future__ import annotations

import json
import logging
import os
import signal
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import activity, snapshot, usage

DEFAULT_INTERVAL_S = 5.0
POLL_INTERVAL_S = 0.5
FAILURE_BACKOFF_S = 30.0
FAILURE_BACKOFF_THRESHOLD = 3

LOGGER = logging.getLogger("hordebash.fleet.publisher")


def _resolve_path(path: str | os.PathLike[str]) -> Path:
    return Path(os.path.realpath(os.path.expanduser(os.fspath(path))))


def _empty_snapshot(generation: int, obs_iso: str, pub_iso: str) -> dict[str, Any]:
    return {
        "schema": snapshot.SCHEMA_VERSION,
        "generation": generation,
        "observed_at": obs_iso,
        "published_at": pub_iso,
        "complete": True,
        "runs": [],
        "sessions": [],
        "accounts": [],
        "events": [],
    }


def _read_previous_generation(out_dir: Path) -> int:
    target = out_dir / "snapshot.json"
    if not target.exists():
        return 0
    raw = target.read_text(encoding="utf-8")
    parsed = json.loads(raw)
    if not isinstance(parsed, dict) or type(parsed.get("generation")) is not int or parsed["generation"] < 0:
        raise ValueError("invalid_existing_snapshot")
    return parsed["generation"]


def _probe_db_state(resolved_db: Path) -> tuple[bool, int | None, int | None]:
    """Return (exists, db_mtime_ns, wal_size_bytes) without touching the store."""
    try:
        db_stat = resolved_db.stat()
    except OSError:
        return (False, None, None)
    wal_path = Path(f"{resolved_db}-wal")
    try:
        wal_size: int | None = wal_path.stat().st_size
    except OSError:
        wal_size = None
    return (True, db_stat.st_mtime_ns, wal_size)


def _resolve_times(now: datetime | str | None) -> tuple[datetime, str, str]:
    if now is None:
        obs_dt = datetime.now(timezone.utc)
        obs_iso = snapshot._fmt_utc(obs_dt)
        pub_iso = snapshot._fmt_utc(datetime.now(timezone.utc))
        return obs_dt, obs_iso, pub_iso
    obs_dt = snapshot._parse_utc(now)
    if obs_dt is None:
        raise ValueError("invalid_timestamp")
    iso = snapshot._fmt_utc(obs_dt)
    return obs_dt, iso, iso


def run_once(
    db_path: str | os.PathLike[str],
    out_dir: str | os.PathLike[str],
    now: datetime | str | None = None,
    reader: usage.Reader | None = None,
    show_emails: bool = False,
) -> int:
    """Build one safe snapshot from db_path (read-only) and publish atomically into out_dir."""
    resolved_db = _resolve_path(db_path)
    resolved_out = Path(os.path.expanduser(os.fspath(out_dir)))

    try:
        obs_dt, obs_iso, pub_iso = _resolve_times(now)
    except ValueError:
        LOGGER.warning("snapshot publish skipped: code=invalid_timestamp")
        raise ValueError("invalid_timestamp") from None

    try:
        prev_gen = _read_previous_generation(resolved_out)
    except (OSError, json.JSONDecodeError, ValueError):
        LOGGER.warning("snapshot publish failed: code=invalid_existing_snapshot")
        raise ValueError("invalid_existing_snapshot") from None

    next_gen = prev_gen + 1

    if not resolved_db.exists():
        doc: Any = _empty_snapshot(next_gen, obs_iso, pub_iso)
    else:
        uri = f"{resolved_db.as_uri()}?mode=ro"
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(uri, uri=True, timeout=5.0)
            doc = snapshot.build_from_store(conn, now=obs_dt, activity=activity.read(conn, datetime.now(timezone.utc)),
                                            samples=reader.rows(conn, obs_dt) if reader else None,
                                            emails=dict(reader.emails) if reader and show_emails else None)
        except sqlite3.Error:
            LOGGER.warning("snapshot publish failed: code=store_read_error")
            raise RuntimeError("store_read_error") from None
        except ValueError:
            LOGGER.warning("snapshot publish failed: code=invalid_snapshot")
            raise ValueError("invalid_snapshot") from None
        finally:
            if conn is not None:
                conn.close()

        if now is None:
            pub_iso = snapshot._fmt_utc(datetime.now(timezone.utc))

    if not isinstance(doc, dict):
        LOGGER.warning("snapshot publish failed: code=invalid_snapshot")
        raise ValueError("invalid_snapshot")

    candidate = dict(doc)
    candidate["generation"] = next_gen
    candidate["observed_at"] = obs_iso
    candidate["published_at"] = pub_iso

    try:
        snapshot.publish(candidate, resolved_out)
    except (ValueError, TypeError):
        LOGGER.warning("snapshot publish failed: code=invalid_snapshot")
        raise ValueError("invalid_snapshot") from None
    except OSError:
        LOGGER.warning("snapshot publish failed: code=publish_io_error")
        raise RuntimeError("publish_io_error") from None

    return next_gen


def run_forever(
    db_path: str | os.PathLike[str],
    out_dir: str | os.PathLike[str],
    interval: float = DEFAULT_INTERVAL_S,
    stop_event: threading.Event | None = None,
    reader: usage.Reader | None = None,
    show_emails: bool = False,
) -> None:
    """Periodically publish snapshots, waking early on db mtime or WAL size changes."""
    if interval <= 0:
        raise ValueError("interval must be positive")

    resolved_db = _resolve_path(db_path)
    owns_stop = stop_event is None
    stop = stop_event if stop_event is not None else threading.Event()

    previous_sigterm = None
    if owns_stop and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            stop.set()

        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    consecutive_failures = 0
    try:
        while not stop.is_set():
            baseline_state = _probe_db_state(resolved_db)
            try:
                run_once(db_path, out_dir, reader=reader, show_emails=show_emails)
                consecutive_failures = 0
                wait_seconds = float(interval)
            except (OSError, RuntimeError, ValueError, sqlite3.Error):
                consecutive_failures += 1
                if consecutive_failures >= FAILURE_BACKOFF_THRESHOLD:
                    wait_seconds = max(float(interval), FAILURE_BACKOFF_S)
                else:
                    wait_seconds = float(interval)

            deadline = time.monotonic() + wait_seconds
            while not stop.is_set():
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                step = min(POLL_INTERVAL_S, remaining)
                if stop.wait(step):
                    return
                if _probe_db_state(resolved_db) != baseline_state:
                    break
    finally:
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)

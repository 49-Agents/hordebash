"""Fleet links, private mail, timed inbox claims, coalesced wakes, and questions."""

from __future__ import annotations

import hashlib
import json
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Iterator

from .errors import (
    CLAIM_EXPIRED,
    CLOSED,
    FORBIDDEN,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    NOT_BOUND,
    FleetError,
)
from .sessions import (
    _check_receipt,
    _input_digest,
    _new_id,
    _now,
    _record_event,
    _require_non_empty_str,
    _store_receipt,
    _write_tx,
)

LINK_PURPOSES: tuple[str, ...] = ("parent", "review", "publication", "escalation")
_MESSAGE_KINDS: tuple[str, ...] = ("message", "cancellation")

_CREDENTIAL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"sk-[A-Za-z0-9_-]{16,}"),
    re.compile(r"eyJ[A-Za-z0-9_-]{20,}\."),
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY"),
    re.compile(r"https?://\S*[?&](?:token|code)=", re.IGNORECASE),
)

_MESSAGE_PRIORITY_ORDER = (
    "CASE m.kind "
    "WHEN 'cancellation' THEN 0 "
    "WHEN 'question' THEN 1 "
    "WHEN 'answer' THEN 1 "
    "ELSE 2 END ASC, m.seq ASC"
)


def _reject_credentials(text: str, field: str) -> None:
    """Reject credential-like content without echoing or logging the body."""
    for pattern in _CREDENTIAL_PATTERNS:
        if pattern.search(text):
            raise FleetError(
                INVALID_ARGUMENT,
                f"{field} contains disallowed credential-like content",
            )


def _parse_ts(value: str) -> datetime:
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@contextmanager
def _maybe_write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    with _write_tx(conn):
        yield


@contextmanager
def _read_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
    finally:
        if conn.in_transaction:
            conn.rollback()


def _require_session(
    conn: sqlite3.Connection,
    session_id: str,
    *,
    error_code: str = NOT_BOUND,
) -> tuple[str, str, str, str]:
    row = conn.execute(
        "SELECT id, display_id, run_id, state FROM sessions WHERE id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise FleetError(error_code, "caller session is not bound")
    return str(row[0]), str(row[1]), str(row[2]), str(row[3])


def _require_open_run(conn: sqlite3.Connection, run_id: str) -> None:
    row = conn.execute("SELECT phase FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None or row[0] != "open":
        raise FleetError(CLOSED, "run is not open")


def _bump_recipient_wake(conn: sqlite3.Connection, recipient_id: str) -> int:
    row = conn.execute(
        "INSERT INTO recipient_state(session_id, generation, high_water, last_hint_at, hint_pending) "
        "VALUES (?, 1, 0, NULL, 1) "
        "ON CONFLICT(session_id) DO UPDATE SET "
        "generation = generation + 1, "
        "hint_pending = 1 "
        "RETURNING generation",
        (recipient_id,),
    ).fetchone()
    return int(row[0])


def _has_available_mail(conn: sqlite3.Connection, recipient_id: str, now_iso: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM messages m "
        "WHERE m.recipient_id = ? "
        "AND m.handled_at IS NULL "
        "AND NOT EXISTS ("
        "    SELECT 1 FROM claim_items ci "
        "    JOIN claims c ON c.id = ci.claim_id "
        "    WHERE ci.message_id = m.id AND c.expires_at > ?"
        ") "
        "LIMIT 1",
        (recipient_id, now_iso),
    ).fetchone()
    return row is not None


def _refresh_recipient_state(
    conn: sqlite3.Connection,
    recipient_id: str,
    now_iso: str,
    *,
    min_high_water: int | None = None,
) -> int:
    has_available = 1 if _has_available_mail(conn, recipient_id, now_iso) else 0
    hw = 0 if min_high_water is None else int(min_high_water)
    row = conn.execute(
        "INSERT INTO recipient_state(session_id, generation, high_water, last_hint_at, hint_pending) "
        "VALUES (?, 0, ?, NULL, ?) "
        "ON CONFLICT(session_id) DO UPDATE SET "
        "high_water = MAX(high_water, excluded.high_water), "
        "hint_pending = excluded.hint_pending "
        "RETURNING generation",
        (recipient_id, hw, has_available),
    ).fetchone()
    return int(row[0])


def _format_link(row: tuple[Any, ...], *, viewer_id: str | None = None) -> dict[str, Any]:
    link_id, run_id, a_id, b_id, purpose, created_at = row
    item: dict[str, Any] = {
        "id": link_id,
        "run_id": run_id,
        "a_session_id": a_id,
        "b_session_id": b_id,
        "purpose": purpose,
        "created_at": created_at,
    }
    if viewer_id is not None:
        item["peer_id"] = b_id if a_id == viewer_id else a_id
    return item


def _format_message(row: tuple[Any, ...]) -> dict[str, Any]:
    (
        msg_id,
        seq,
        link_id,
        sender_id,
        recipient_id,
        kind,
        body,
        reply_to,
        created_at,
        handled_at,
        disposition,
    ) = row
    return {
        "id": msg_id,
        "seq": int(seq),
        "link_id": link_id,
        "sender_id": sender_id,
        "recipient_id": recipient_id,
        "kind": kind,
        "body": body,
        "reply_to": reply_to,
        "created_at": created_at,
        "handled_at": handled_at,
        "disposition": disposition,
    }


def ensure_link(
    conn: sqlite3.Connection,
    run_id: str,
    a: str,
    b: str,
    purpose: str,
) -> dict[str, Any]:
    """Idempotently ensure an unordered link between two sessions in the same run."""
    _require_non_empty_str(run_id, "run_id")
    _require_non_empty_str(a, "a")
    _require_non_empty_str(b, "b")
    if purpose not in LINK_PURPOSES:
        raise FleetError(INVALID_ARGUMENT, f"purpose must be one of {LINK_PURPOSES}: {purpose!r}")
    if a == b:
        raise FleetError(INVALID_ARGUMENT, "link endpoints must be distinct sessions")

    a_id, b_id = (a, b) if a < b else (b, a)

    with _maybe_write_tx(conn):
        run_row = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
        if run_row is None:
            raise FleetError(INVALID_ARGUMENT, f"unknown run_id: {run_id!r}")

        rows = conn.execute(
            "SELECT id, run_id FROM sessions WHERE id IN (?, ?)",
            (a_id, b_id),
        ).fetchall()
        if len(rows) != 2:
            raise FleetError(NOT_BOUND, "both link endpoints must be bound sessions")
        if any(row[1] != run_id for row in rows):
            raise FleetError(FORBIDDEN, "forbidden")

        existing = conn.execute(
            "SELECT id, run_id, a_session_id, b_session_id, purpose, created_at "
            "FROM links WHERE run_id = ? AND a_session_id = ? AND b_session_id = ? AND purpose = ?",
            (run_id, a_id, b_id, purpose),
        ).fetchone()
        if existing is not None:
            return _format_link(existing)

        link_id = _new_id()
        now = _now()
        conn.execute(
            "INSERT INTO links(id, run_id, a_session_id, b_session_id, purpose, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (link_id, run_id, a_id, b_id, purpose, now),
        )
        return {
            "id": link_id,
            "run_id": run_id,
            "a_session_id": a_id,
            "b_session_id": b_id,
            "purpose": purpose,
            "created_at": now,
        }


def links_for(conn: sqlite3.Connection, session_id: str) -> list[dict[str, Any]]:
    """Return all links where session_id is an endpoint."""
    _require_non_empty_str(session_id, "session_id")
    with _read_tx(conn):
        _require_session(conn, session_id)
        rows = conn.execute(
            "SELECT id, run_id, a_session_id, b_session_id, purpose, created_at "
            "FROM links WHERE a_session_id = ? OR b_session_id = ? "
            "ORDER BY created_at ASC, id ASC",
            (session_id, session_id),
        ).fetchall()
        return [_format_link(row, viewer_id=session_id) for row in rows]


def send(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    link_id: str,
    body: str,
    reply_id: str | None = None,
    kind: str = "message",
) -> dict[str, Any]:
    """Send a private message on an endpoint link, bumping the recipient wake generation."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "link_id": link_id,
            "body": body,
            "reply_id": reply_id,
            "kind": kind,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="send",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(link_id, "link_id")
        _require_non_empty_str(body, "body")
        _reject_credentials(body, "body")
        if kind not in _MESSAGE_KINDS:
            raise FleetError(INVALID_ARGUMENT, f"kind must be one of {_MESSAGE_KINDS}: {kind!r}")
        if reply_id is not None:
            _require_non_empty_str(reply_id, "reply_id")

        _c_id, _c_disp, c_run_id, c_state = _require_session(conn, caller_id)
        _require_open_run(conn, c_run_id)
        if c_state in ("cancelled", "completed"):
            raise FleetError(CLOSED, "caller session is closed")

        link = conn.execute(
            "SELECT id, run_id, a_session_id, b_session_id FROM links WHERE id = ?",
            (link_id,),
        ).fetchone()
        if link is None or link[1] != c_run_id or caller_id not in (link[2], link[3]):
            raise FleetError(FORBIDDEN, "forbidden")
        recipient_id = str(link[3] if caller_id == link[2] else link[2])

        target_seq: int | None = None
        if reply_id is not None:
            target = conn.execute(
                "SELECT id, seq, link_id, recipient_id, handled_at FROM messages WHERE id = ?",
                (reply_id,),
            ).fetchone()
            if target is None:
                raise FleetError(INVALID_ARGUMENT, "reply target message not found")
            if target[3] != caller_id:
                raise FleetError(FORBIDDEN, "forbidden")
            if target[2] != link_id:
                raise FleetError(INVALID_ARGUMENT, "reply target belongs to a different link")
            if target[4] is not None:
                raise FleetError(INVALID_ARGUMENT, "reply target is already handled")
            target_seq = int(target[1])

        now = _now()
        msg_id = _new_id()
        cur = conn.execute(
            "INSERT INTO messages(id, run_id, link_id, sender_id, recipient_id, kind, body, reply_to, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (msg_id, c_run_id, link_id, caller_id, recipient_id, kind, body, reply_id, now),
        )
        seq = int(cur.lastrowid)

        recipient_gen = _bump_recipient_wake(conn, recipient_id)
        if reply_id is not None:
            conn.execute(
                "UPDATE messages SET handled_at = ?, disposition = 'replied', revision = revision + 1 "
                "WHERE id = ? AND handled_at IS NULL",
                (now, reply_id),
            )
            _refresh_recipient_state(conn, caller_id, now, min_high_water=target_seq)

        result = {
            "message": {
                "id": msg_id,
                "seq": seq,
                "link_id": link_id,
                "sender_id": caller_id,
                "recipient_id": recipient_id,
                "kind": kind,
                "body": body,
                "reply_to": reply_id,
                "created_at": now,
                "handled_at": None,
                "disposition": None,
            },
            "sequence": seq,
            "queued_wake": {
                "recipient_id": recipient_id,
                "generation": recipient_gen,
                "hint_pending": True,
            },
            "consumed_id": reply_id,
            "receipt": {
                "request_id": request_id,
                "operation": "send",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="send",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def inbox_next(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    message_id: str | None = None,
    limit: int = 20,
    claim_seconds: int | float = 900,
) -> dict[str, Any]:
    """Claim unhandled, non-live-claimed messages for caller_id with priority ordering."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "message_id": message_id,
            "limit": limit,
            "claim_seconds": claim_seconds,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="inbox_next",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        if message_id is not None:
            _require_non_empty_str(message_id, "message_id")
        if type(limit) is not int or limit < 1 or limit > 100:
            raise FleetError(INVALID_ARGUMENT, "limit must be an integer between 1 and 100")
        if isinstance(claim_seconds, bool) or not isinstance(claim_seconds, (int, float)) or claim_seconds <= 0:
            raise FleetError(INVALID_ARGUMENT, "claim_seconds must be a positive number")

        _require_session(conn, caller_id)
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()

        if message_id is not None:
            owner_row = conn.execute(
                "SELECT recipient_id FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
            if owner_row is not None and owner_row[0] != caller_id:
                raise FleetError(FORBIDDEN, "forbidden")
            rows = conn.execute(
                "SELECT m.id, m.seq, m.link_id, m.sender_id, m.recipient_id, m.kind, "
                "m.body, m.reply_to, m.created_at, m.handled_at, m.disposition "
                "FROM messages m "
                "WHERE m.id = ? AND m.recipient_id = ? AND m.handled_at IS NULL "
                "AND NOT EXISTS ("
                "    SELECT 1 FROM claim_items ci "
                "    JOIN claims c ON c.id = ci.claim_id "
                "    WHERE ci.message_id = m.id AND c.expires_at > ?"
                ")",
                (message_id, caller_id, now),
            ).fetchall()
            claimed_rows = rows
        else:
            rows = conn.execute(
                "SELECT m.id, m.seq, m.link_id, m.sender_id, m.recipient_id, m.kind, "
                "m.body, m.reply_to, m.created_at, m.handled_at, m.disposition "
                "FROM messages m "
                "WHERE m.recipient_id = ? AND m.handled_at IS NULL "
                "AND NOT EXISTS ("
                "    SELECT 1 FROM claim_items ci "
                "    JOIN claims c ON c.id = ci.claim_id "
                "    WHERE ci.message_id = m.id AND c.expires_at > ?"
                ") "
                f"ORDER BY {_MESSAGE_PRIORITY_ORDER} "
                "LIMIT ?",
                (caller_id, now, limit + 1),
            ).fetchall()
            claimed_rows = rows[:limit]

        raw_token: str | None = None
        expires_at: str | None = None
        max_seq: int | None = None

        if claimed_rows:
            raw_token = secrets.token_urlsafe(32)
            token_hash = _hash_token(raw_token)
            expires_at = (now_dt + timedelta(seconds=float(claim_seconds))).isoformat()
            claim_id = _new_id()

            state_row = conn.execute(
                "SELECT generation FROM recipient_state WHERE session_id = ?",
                (caller_id,),
            ).fetchone()
            claim_gen = int(state_row[0]) if state_row is not None else 0

            conn.execute(
                "INSERT INTO claims(id, recipient_id, token_hash, expires_at, generation, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (claim_id, caller_id, token_hash, expires_at, claim_gen, now),
            )
            conn.executemany(
                "INSERT INTO claim_items(claim_id, message_id) VALUES (?, ?)",
                [(claim_id, row[0]) for row in claimed_rows],
            )
            max_seq = max(int(row[1]) for row in claimed_rows)

        generation = _refresh_recipient_state(conn, caller_id, now, min_high_water=max_seq)
        more = (
            _has_available_mail(conn, caller_id, now)
            if message_id is not None
            else len(rows) > limit
        )

        messages = [_format_message(row) for row in claimed_rows]
        result = {
            "claim": raw_token,
            "claim_token": raw_token,
            "expiry": expires_at,
            "expires_at": expires_at,
            "messages": messages,
            "generation": generation,
            "more": more,
            "receipt": {
                "request_id": request_id,
                "operation": "inbox_next",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="inbox_next",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def inbox_ack(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    claim_token: str,
    ids: list[str] | tuple[str, ...],
    dispositions: dict[str, str],
) -> dict[str, Any]:
    """Acknowledge exact message IDs belonging to a live claim."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    ids_list = list(ids) if isinstance(ids, (list, tuple)) else ids
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "claim_token": claim_token,
            "ids": ids_list,
            "dispositions": dispositions,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="inbox_ack",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(claim_token, "claim_token")
        if not isinstance(ids_list, list) or not ids_list:
            raise FleetError(INVALID_ARGUMENT, "ids must be a non-empty list of message IDs")
        seen: set[str] = set()
        for mid in ids_list:
            _require_non_empty_str(mid, "ids[]")
            if mid in seen:
                raise FleetError(INVALID_ARGUMENT, "ids must not contain duplicates")
            seen.add(mid)
        if not isinstance(dispositions, dict):
            raise FleetError(INVALID_ARGUMENT, "dispositions must be a dict")
        for key, val in dispositions.items():
            _require_non_empty_str(key, "dispositions key")
            _require_non_empty_str(val, f"dispositions[{key!r}]")
        for mid in ids_list:
            if mid not in dispositions:
                raise FleetError(INVALID_ARGUMENT, f"missing disposition for message {mid!r}")

        _require_session(conn, caller_id)
        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()

        claim = conn.execute(
            "SELECT id, recipient_id, expires_at FROM claims WHERE token_hash = ?",
            (_hash_token(claim_token),),
        ).fetchone()
        if claim is None:
            raise FleetError(INVALID_ARGUMENT, "unknown claim token")
        claim_id, claim_recipient, expires_at = str(claim[0]), str(claim[1]), str(claim[2])
        if claim_recipient != caller_id:
            raise FleetError(FORBIDDEN, "forbidden")
        if _parse_ts(expires_at) <= now_dt:
            raise FleetError(CLAIM_EXPIRED, "claim has expired")

        claimed_ids = {
            str(row[0])
            for row in conn.execute(
                "SELECT message_id FROM claim_items WHERE claim_id = ?",
                (claim_id,),
            ).fetchall()
        }
        max_seq = 0
        for mid in ids_list:
            if mid not in claimed_ids:
                raise FleetError(INVALID_ARGUMENT, f"message {mid!r} is not in this claim")
            msg_row = conn.execute(
                "SELECT seq, handled_at FROM messages WHERE id = ? AND recipient_id = ?",
                (mid, caller_id),
            ).fetchone()
            if msg_row is None or msg_row[1] is not None:
                raise FleetError(INVALID_ARGUMENT, f"message {mid!r} is already handled")
            max_seq = max(max_seq, int(msg_row[0]))

        for mid in ids_list:
            conn.execute(
                "UPDATE messages SET handled_at = ?, disposition = ?, revision = revision + 1 "
                "WHERE id = ? AND recipient_id = ? AND handled_at IS NULL",
                (now, dispositions[mid], mid, caller_id),
            )

        generation = _refresh_recipient_state(conn, caller_id, now, min_high_water=max_seq)
        remaining_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM messages WHERE recipient_id = ? AND handled_at IS NULL",
                (caller_id,),
            ).fetchone()[0]
        )

        result = {
            "handled_ids": list(ids_list),
            "remaining_count": remaining_count,
            "generation": generation,
            "receipt": {
                "request_id": request_id,
                "operation": "inbox_ack",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="inbox_ack",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def wait_ready(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    observed_generation: int,
) -> dict[str, Any]:
    """Check in one read transaction whether mail is ready or generation advanced."""
    _require_non_empty_str(caller_id, "caller_id")
    if type(observed_generation) is not int or observed_generation < 0:
        raise FleetError(INVALID_ARGUMENT, "observed_generation must be a non-negative integer")

    with _read_tx(conn):
        _require_session(conn, caller_id)
        now = _now()
        gen_row = conn.execute(
            "SELECT generation FROM recipient_state WHERE session_id = ?",
            (caller_id,),
        ).fetchone()
        generation = int(gen_row[0]) if gen_row is not None else 0

        available_count = int(
            conn.execute(
                "SELECT COUNT(*) FROM messages m "
                "WHERE m.recipient_id = ? AND m.handled_at IS NULL "
                "AND NOT EXISTS ("
                "    SELECT 1 FROM claim_items ci "
                "    JOIN claims c ON c.id = ci.claim_id "
                "    WHERE ci.message_id = m.id AND c.expires_at > ?"
                ")",
                (caller_id, now),
            ).fetchone()[0]
        )

        ready = (generation > observed_generation) or (available_count > 0)
        return {
            "status": "ready" if ready else "timeout",
            "ready": ready,
            "timed_out": not ready,
            "disconnected": False,
            "available": available_count,
            "available_count": available_count,
            "generation": generation,
        }


def wait(
    conn_factory: Callable[[], sqlite3.Connection],
    *,
    caller_id: str,
    observed_generation: int,
    timeout: int | float = 50,
    poll_interval: float = 0.5,
) -> dict[str, Any]:
    """Poll wait_ready up to timeout (<= 50s) using fresh connections from conn_factory."""
    _require_non_empty_str(caller_id, "caller_id")
    if type(observed_generation) is not int or observed_generation < 0:
        raise FleetError(INVALID_ARGUMENT, "observed_generation must be a non-negative integer")
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout < 0 or timeout > 50:
        raise FleetError(INVALID_ARGUMENT, "timeout must be between 0 and 50 seconds")
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, (int, float)) or poll_interval <= 0:
        raise FleetError(INVALID_ARGUMENT, "poll_interval must be positive")

    deadline = time.monotonic() + float(timeout)
    while True:
        conn = conn_factory()
        try:
            res = wait_ready(conn, caller_id=caller_id, observed_generation=observed_generation)
        finally:
            conn.close()
        if res["ready"]:
            return res
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return res
        time.sleep(min(float(poll_interval), remaining))


def pending_hints(conn: sqlite3.Connection, grace_seconds: int | float) -> list[dict[str, Any]]:
    """Return recipients with pending unconsumed hints older than grace_seconds."""
    if isinstance(grace_seconds, bool) or not isinstance(grace_seconds, (int, float)) or grace_seconds < 0:
        raise FleetError(INVALID_ARGUMENT, "grace_seconds must be a non-negative number")

    now_dt = datetime.now(timezone.utc)
    now_iso = now_dt.isoformat()
    cutoff_iso = (now_dt - timedelta(seconds=float(grace_seconds))).isoformat()

    with _read_tx(conn):
        rows = conn.execute(
            "SELECT rs.session_id, rs.generation, rs.high_water, rs.last_hint_at, rs.hint_pending "
            "FROM recipient_state rs "
            "JOIN sessions s ON s.id = rs.session_id "
            "WHERE s.state NOT IN ('cancelled', 'completed') "
            "AND ("
            "    rs.hint_pending = 1 "
            "    OR EXISTS ("
            "        SELECT 1 FROM messages m "
            "        WHERE m.recipient_id = rs.session_id "
            "        AND m.handled_at IS NULL "
            "        AND NOT EXISTS ("
            "            SELECT 1 FROM claim_items ci "
            "            JOIN claims c ON c.id = ci.claim_id "
            "            WHERE ci.message_id = m.id AND c.expires_at > ?"
            "        )"
            "    )"
            ") "
            "AND (rs.last_hint_at IS NULL OR rs.last_hint_at <= ?) "
            "ORDER BY COALESCE(rs.last_hint_at, '') ASC, rs.session_id ASC",
            (now_iso, cutoff_iso),
        ).fetchall()
        return [
            {
                "session_id": str(row[0]),
                "generation": int(row[1]),
                "high_water": int(row[2]),
                "last_hint_at": row[3],
                "hint_pending": True,
            }
            for row in rows
        ]


def mark_hint_sent(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Record that a wake hint was sent to session_id; hint_pending remains 1 while mail is available."""
    _require_non_empty_str(session_id, "session_id")
    with _write_tx(conn):
        _require_session(conn, session_id)
        now = _now()
        still_pending = 1 if _has_available_mail(conn, session_id, now) else 0
        row = conn.execute(
            "INSERT INTO recipient_state(session_id, generation, high_water, last_hint_at, hint_pending) "
            "VALUES (?, 0, 0, ?, ?) "
            "ON CONFLICT(session_id) DO UPDATE SET "
            "last_hint_at = excluded.last_hint_at, "
            "hint_pending = excluded.hint_pending "
            "RETURNING generation",
            (session_id, now, still_pending),
        ).fetchone()
        return {
            "session_id": session_id,
            "last_hint_at": now,
            "hint_pending": bool(still_pending),
            "generation": int(row[0]),
        }


def ask(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    link_id: str,
    subject_ref: str,
    question: str,
    affected_task_refs: list[str] | tuple[str, ...] | None = None,
    evidence: str | None = None,
) -> dict[str, Any]:
    """Create a question message and open question record addressed to the link peer."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    refs_list = list(affected_task_refs) if affected_task_refs is not None else []
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "link_id": link_id,
            "subject_ref": subject_ref,
            "question": question,
            "affected_task_refs": refs_list,
            "evidence": evidence,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="ask",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(link_id, "link_id")
        _require_non_empty_str(subject_ref, "subject_ref")
        _require_non_empty_str(question, "question")
        _reject_credentials(question, "question")
        if affected_task_refs is not None:
            if not isinstance(affected_task_refs, (list, tuple)):
                raise FleetError(INVALID_ARGUMENT, "affected_task_refs must be a list of strings")
            for ref in refs_list:
                _require_non_empty_str(ref, "affected_task_refs[]")
        if evidence is not None:
            if not isinstance(evidence, str):
                raise FleetError(INVALID_ARGUMENT, "evidence must be a string")
            _reject_credentials(evidence, "evidence")

        _c_id, c_disp, c_run_id, c_state = _require_session(conn, caller_id)
        _require_open_run(conn, c_run_id)
        if c_state in ("cancelled", "completed"):
            raise FleetError(CLOSED, "caller session is closed")

        link = conn.execute(
            "SELECT id, run_id, a_session_id, b_session_id FROM links WHERE id = ?",
            (link_id,),
        ).fetchone()
        if link is None or link[1] != c_run_id or caller_id not in (link[2], link[3]):
            raise FleetError(FORBIDDEN, "forbidden")
        addressee_id = str(link[3] if caller_id == link[2] else link[2])
        _a_id, a_disp, _a_run_id, _a_state = _require_session(conn, addressee_id)

        now = _now()
        msg_id = _new_id()
        question_id = _new_id()

        cur = conn.execute(
            "INSERT INTO messages(id, run_id, link_id, sender_id, recipient_id, kind, body, reply_to, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'question', ?, NULL, ?)",
            (msg_id, c_run_id, link_id, caller_id, addressee_id, question, now),
        )
        seq = int(cur.lastrowid)

        conn.execute(
            "INSERT INTO questions(id, run_id, link_id, message_id, asker_id, addressee_id, "
            "subject_ref, affected_task_refs_json, evidence, state, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'open', ?, ?, 1)",
            (
                question_id,
                c_run_id,
                link_id,
                msg_id,
                caller_id,
                addressee_id,
                subject_ref,
                json.dumps(refs_list, separators=(",", ":")),
                evidence,
                now,
                now,
            ),
        )
        addressee_gen = _bump_recipient_wake(conn, addressee_id)
        _record_event(
            conn,
            at=now,
            run_id=c_run_id,
            action="question_asked",
            subjects=[c_disp, a_disp],
            data={
                "question_id": question_id,
                "link_id": link_id,
                "message_seq": seq,
                "affected_count": len(refs_list),
            },
        )

        result = {
            "open_question": {
                "id": question_id,
                "message_id": msg_id,
                "seq": seq,
                "link_id": link_id,
                "asker_id": caller_id,
                "addressee_id": addressee_id,
                "subject_ref": subject_ref,
                "state": "open",
                "revision": 1,
            },
            "addressee": addressee_id,
            "affected_work": list(refs_list),
            "queued_wake": {
                "recipient_id": addressee_id,
                "generation": addressee_gen,
                "hint_pending": True,
            },
            "receipt": {
                "request_id": request_id,
                "operation": "ask",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="ask",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def answer(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    question_id: str,
    reply: str,
    evidence: str | None = None,
    revision: int | None = None,
    plan_revision_required: bool = False,
) -> dict[str, Any]:
    """Answer an open question as the addressee, close it, and wake the asker."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "question_id": question_id,
            "reply": reply,
            "evidence": evidence,
            "revision": revision,
            "plan_revision_required": plan_revision_required,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="answer",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(question_id, "question_id")
        _require_non_empty_str(reply, "reply")
        _reject_credentials(reply, "reply")
        if evidence is not None:
            if not isinstance(evidence, str):
                raise FleetError(INVALID_ARGUMENT, "evidence must be a string")
            _reject_credentials(evidence, "evidence")
        if not isinstance(plan_revision_required, bool):
            raise FleetError(INVALID_ARGUMENT, "plan_revision_required must be a boolean")
        if revision is not None and (type(revision) is not int or revision < 0):
            raise FleetError(INVALID_ARGUMENT, "revision must be a non-negative integer")

        _c_id, c_disp, c_run_id, c_state = _require_session(conn, caller_id)

        q_row = conn.execute(
            "SELECT id, run_id, link_id, message_id, asker_id, addressee_id, state, revision "
            "FROM questions WHERE id = ?",
            (question_id,),
        ).fetchone()
        if q_row is None or q_row[1] != c_run_id or q_row[5] != caller_id:
            raise FleetError(FORBIDDEN, "forbidden")

        q_id, q_run_id, link_id, q_msg_id, asker_id, _addressee_id, q_state, q_rev = (
            str(q_row[0]),
            str(q_row[1]),
            str(q_row[2]),
            str(q_row[3]),
            str(q_row[4]),
            str(q_row[5]),
            str(q_row[6]),
            int(q_row[7]),
        )
        _require_open_run(conn, q_run_id)
        if c_state in ("cancelled", "completed"):
            raise FleetError(CLOSED, "caller session is closed")
        if q_state != "open":
            raise FleetError(CLOSED, "question is already answered")
        if revision is not None and q_rev != revision:
            raise FleetError(
                INVALID_ARGUMENT,
                f"stale revision {revision}; current revision is {q_rev}",
                details={"current_revision": q_rev},
            )

        _asker_id, asker_disp, _asker_run, _asker_state = _require_session(conn, asker_id)

        now = _now()
        answer_msg_id = _new_id()
        cur = conn.execute(
            "INSERT INTO messages(id, run_id, link_id, sender_id, recipient_id, kind, body, reply_to, created_at) "
            "VALUES (?, ?, ?, ?, ?, 'answer', ?, ?, ?)",
            (answer_msg_id, q_run_id, link_id, caller_id, asker_id, reply, q_msg_id, now),
        )
        answer_seq = int(cur.lastrowid)

        q_msg_row = conn.execute(
            "SELECT seq, handled_at FROM messages WHERE id = ?",
            (q_msg_id,),
        ).fetchone()
        q_msg_seq = int(q_msg_row[0]) if q_msg_row is not None else None
        if q_msg_row is not None and q_msg_row[1] is None:
            conn.execute(
                "UPDATE messages SET handled_at = ?, disposition = 'answered', revision = revision + 1 "
                "WHERE id = ? AND handled_at IS NULL",
                (now, q_msg_id),
            )

        new_rev = q_rev + 1
        conn.execute(
            "UPDATE questions SET state = 'answered', answer_message_id = ?, "
            "answer_evidence = ?, plan_revision_required = ?, answered_at = ?, "
            "updated_at = ?, revision = ? WHERE id = ? AND state = 'open'",
            (
                answer_msg_id,
                evidence,
                1 if plan_revision_required else 0,
                now,
                now,
                new_rev,
                q_id,
            ),
        )

        asker_gen = _bump_recipient_wake(conn, asker_id)
        _refresh_recipient_state(conn, caller_id, now, min_high_water=q_msg_seq)
        _record_event(
            conn,
            at=now,
            run_id=q_run_id,
            action="question_answered",
            subjects=[c_disp, asker_disp],
            data={
                "question_id": q_id,
                "link_id": link_id,
                "message_seq": answer_seq,
                "plan_revision_required": plan_revision_required,
                "revision": new_rev,
            },
        )

        result = {
            "disposition": "answered",
            "delivered_answer": {
                "question_id": q_id,
                "message_id": answer_msg_id,
                "seq": answer_seq,
                "link_id": link_id,
                "sender_id": caller_id,
                "recipient_id": asker_id,
                "reply_to": q_msg_id,
                "state": "answered",
                "revision": new_rev,
            },
            "plan_revision_required": plan_revision_required,
            "queued_wake": {
                "recipient_id": asker_id,
                "generation": asker_gen,
                "hint_pending": True,
            },
            "receipt": {
                "request_id": request_id,
                "operation": "answer",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="answer",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def thread(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    link_id: str,
    before: int | str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    """Read private messages on an endpoint link without claiming them."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(link_id, "link_id")
    if type(limit) is not int or limit < 1 or limit > 200:
        raise FleetError(INVALID_ARGUMENT, "limit must be an integer between 1 and 200")

    with _read_tx(conn):
        _c_id, _c_disp, c_run_id, _c_state = _require_session(conn, caller_id)
        link = conn.execute(
            "SELECT id, run_id, a_session_id, b_session_id FROM links WHERE id = ?",
            (link_id,),
        ).fetchone()
        if link is None or link[1] != c_run_id or caller_id not in (link[2], link[3]):
            raise FleetError(FORBIDDEN, "forbidden")

        before_seq: int | None = None
        if before is not None:
            if type(before) is int:
                before_seq = before
            elif isinstance(before, str) and before.strip():
                if before.isdigit():
                    before_seq = int(before)
                else:
                    msg_row = conn.execute(
                        "SELECT seq FROM messages WHERE id = ? AND link_id = ?",
                        (before, link_id),
                    ).fetchone()
                    if msg_row is None:
                        raise FleetError(INVALID_ARGUMENT, "unknown before cursor")
                    before_seq = int(msg_row[0])
            else:
                raise FleetError(INVALID_ARGUMENT, "before must be a message id or sequence")

        if before_seq is None:
            rows = conn.execute(
                "SELECT id, seq, link_id, sender_id, recipient_id, kind, body, reply_to, "
                "created_at, handled_at, disposition "
                "FROM messages WHERE link_id = ? "
                "ORDER BY seq DESC LIMIT ?",
                (link_id, limit + 1),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, seq, link_id, sender_id, recipient_id, kind, body, reply_to, "
                "created_at, handled_at, disposition "
                "FROM messages WHERE link_id = ? AND seq < ? "
                "ORDER BY seq DESC LIMIT ?",
                (link_id, before_seq, limit + 1),
            ).fetchall()

        has_more = len(rows) > limit
        page_rows = list(reversed(rows[:limit]))
        messages = [_format_message(row) for row in page_rows]
        dispositions = {
            msg["id"]: msg["disposition"]
            for msg in messages
            if msg["disposition"] is not None
        }
        next_cursor = str(messages[0]["seq"]) if has_more and messages else None

        return {
            "messages": messages,
            "rounds": [],
            "dispositions": dispositions,
            "more": has_more,
            "next_cursor": next_cursor,
        }

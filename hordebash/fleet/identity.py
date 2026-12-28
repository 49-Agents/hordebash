"""Attempt credentials, binding issuance, resolution, and fencing."""

from __future__ import annotations

import hashlib
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Any

from .errors import CLOSED, INVALID_ARGUMENT, NOT_BOUND, FleetError
from .sessions import _new_id, _now, _record_event, _require_non_empty_str, _write_tx


def _hash_secret(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def _ensure_private_dir(directory: Path) -> None:
    """Create missing directories with mode 0700 and enforce 0700 on target."""
    if not directory.exists():
        missing: list[Path] = []
        current = directory
        while not current.exists():
            missing.append(current)
            parent = current.parent
            if parent == current:
                break
            current = parent
        for part in reversed(missing):
            os.mkdir(part, 0o700)
            os.chmod(part, 0o700)
    else:
        if not directory.is_dir():
            raise FleetError(INVALID_ARGUMENT, "bindings directory path is not a directory")
        os.chmod(directory, 0o700)


def issue_binding(
    conn: sqlite3.Connection,
    session_id: str,
    client: str,
) -> tuple[str, str]:
    """Issue a new binding credential for *session_id* and bump its binding generation."""
    _require_non_empty_str(session_id, "session_id")
    _require_non_empty_str(client, "client")

    secret = secrets.token_urlsafe(32)
    secret_hash = _hash_secret(secret)

    with _write_tx(conn):
        row = conn.execute(
            "SELECT id, display_id, run_id, binding_generation, state, revision "
            "FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise FleetError(NOT_BOUND, "session is not bound")
        s_id, display_id, run_id, binding_generation, state, revision = row
        if state in ("cancelled", "completed"):
            raise FleetError(CLOSED, "session is closed")

        new_generation = binding_generation + 1
        new_revision = revision + 1
        now = _now()
        binding_id = _new_id()

        conn.execute(
            "UPDATE sessions SET binding_generation = ?, updated_at = ?, revision = ? "
            "WHERE id = ? AND revision = ?",
            (new_generation, now, new_revision, s_id, revision),
        )
        conn.execute(
            "INSERT INTO bindings(id, session_id, generation, secret_hash, client, created_at, revoked_at) "
            "VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (binding_id, s_id, new_generation, secret_hash, client, now),
        )
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="session_bound",
            subjects=[display_id],
            data={
                "binding_id": binding_id,
                "client": client,
                "generation": new_generation,
            },
        )

    return binding_id, secret


def fence(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Bump *session_id*'s binding generation and revoke all of its bindings."""
    _require_non_empty_str(session_id, "session_id")

    with _write_tx(conn):
        row = conn.execute(
            "SELECT id, display_id, run_id, binding_generation, revision "
            "FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            raise FleetError(NOT_BOUND, "session is not bound")
        s_id, display_id, run_id, binding_generation, revision = row

        new_generation = binding_generation + 1
        new_revision = revision + 1
        now = _now()

        conn.execute(
            "UPDATE sessions SET binding_generation = ?, updated_at = ?, revision = ? "
            "WHERE id = ? AND revision = ?",
            (new_generation, now, new_revision, s_id, revision),
        )
        cur = conn.execute(
            "UPDATE bindings SET revoked_at = ? WHERE session_id = ? AND revoked_at IS NULL",
            (now, s_id),
        )
        revoked_count = cur.rowcount
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="binding_fenced",
            subjects=[display_id],
            data={
                "generation": new_generation,
                "revoked_count": revoked_count,
            },
        )

    return {
        "session_id": s_id,
        "display_id": display_id,
        "generation": new_generation,
        "revoked_count": revoked_count,
        "revision": new_revision,
    }


def resolve(conn: sqlite3.Connection, secret: str) -> dict[str, Any] | None:
    """Resolve a bearer *secret* to its active session and binding, or None if unknown.

    Raises ``FleetError(NOT_BOUND, ..., details={"reason": "fenced"})`` when the
    binding has been revoked or its generation no longer matches the session's
    current ``binding_generation``.
    """
    if not isinstance(secret, str) or not secret:
        return None
    secret_hash = _hash_secret(secret)

    row = conn.execute(
        "SELECT b.id, b.session_id, b.generation, b.client, b.created_at, b.revoked_at, "
        "s.display_id, s.run_id, s.parent_id, s.role, s.name, s.can_start, "
        "s.backend, s.model, s.effort, s.model_source, s.state, "
        "s.binding_generation, s.revision "
        "FROM bindings b "
        "JOIN sessions s ON s.id = b.session_id "
        "WHERE b.secret_hash = ?",
        (secret_hash,),
    ).fetchone()
    if row is None:
        return None

    (
        binding_id,
        session_id,
        b_generation,
        client,
        created_at,
        revoked_at,
        display_id,
        run_id,
        parent_id,
        role,
        name,
        can_start,
        backend,
        model,
        effort,
        model_source,
        state,
        s_binding_generation,
        revision,
    ) = row

    if revoked_at is not None or b_generation != s_binding_generation:
        raise FleetError(
            NOT_BOUND,
            "binding has been fenced",
            details={"reason": "fenced"},
        )

    return {
        "session": {
            "id": session_id,
            "display_id": display_id,
            "run_id": run_id,
            "parent_id": parent_id,
            "role": role,
            "name": name,
            "can_start": bool(can_start),
            "backend": backend,
            "model": model,
            "effort": effort,
            "model_source": model_source,
            "state": state,
            "binding_generation": s_binding_generation,
            "revision": revision,
        },
        "binding": {
            "id": binding_id,
            "session_id": session_id,
            "generation": b_generation,
            "client": client,
            "created_at": created_at,
            "revoked_at": revoked_at,
        },
    }


def write_secret_file(
    directory: str | os.PathLike[str],
    binding_id: str,
    secret: str,
) -> Path:
    """Write *secret* to a 0600 file inside a 0700 *directory* and return its path."""
    _require_non_empty_str(binding_id, "binding_id")
    _require_non_empty_str(secret, "secret")
    if (
        binding_id in (".", "..")
        or "/" in binding_id
        or "\\" in binding_id
        or "\x00" in binding_id
    ):
        raise FleetError(INVALID_ARGUMENT, "binding_id contains invalid path characters")

    dir_path = Path(os.path.expanduser(os.fspath(directory))).resolve()
    _ensure_private_dir(dir_path)

    file_path = dir_path / binding_id
    fd = os.open(file_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(file_path, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(secret.encode("utf-8"))
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        raise
    return file_path

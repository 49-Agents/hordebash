"""Fleet session tree, start authority, start switches, and idempotency receipts."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Iterator

from . import models
from .errors import (
    CLOSED,
    FORBIDDEN,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    MODEL_UNAVAILABLE,
    NOT_BOUND,
    START_DISABLED,
    FleetError,
)

_RUN_MODES = ("build", "plan")
_CHILD_ROLES = ("planner", "worker")
_KNOWN_BACKENDS = frozenset(entry.backend for entry in models.CATALOG)
_CATALOG_BY_PAIR = {(entry.backend, entry.model): entry for entry in models.CATALOG}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _new_id() -> str:
    return uuid.uuid4().hex


def _require_non_empty_str(value: Any, field: str, *, max_length: int | None = None) -> str:
    if not isinstance(value, str) or not value.strip():
        raise FleetError(INVALID_ARGUMENT, f"{field} must be a non-empty string")
    if max_length is not None and len(value) > max_length:
        raise FleetError(INVALID_ARGUMENT, f"{field} exceeds maximum length of {max_length}")
    return value


def _input_digest(inputs: dict[str, Any]) -> str:
    try:
        canonical = json.dumps(inputs, sort_keys=True, separators=(",", ":"))
    except TypeError as exc:
        raise FleetError(INVALID_ARGUMENT, "request inputs must be JSON-serializable") from exc
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@contextmanager
def _write_tx(conn: sqlite3.Connection) -> Iterator[None]:
    if conn.in_transaction:
        raise RuntimeError("write transaction called while a transaction is already open")
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    else:
        if conn.in_transaction:
            conn.commit()


def _next_display_id(conn: sqlite3.Connection, prefix: str) -> str:
    row = conn.execute(
        "INSERT INTO counters(name, value) VALUES (?, 1) "
        "ON CONFLICT(name) DO UPDATE SET value = value + 1 "
        "RETURNING value",
        (prefix,),
    ).fetchone()
    return f"{prefix}{row[0]:02d}"


def _check_receipt(
    conn: sqlite3.Connection,
    *,
    session_id: str | None,
    request_id: str,
    operation: str,
    digest: str,
) -> dict[str, Any] | None:
    if session_id is None:
        row = conn.execute(
            "SELECT operation, input_digest, result_json "
            "FROM receipts WHERE session_id IS NULL AND request_id = ?",
            (request_id,),
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT operation, input_digest, result_json "
            "FROM receipts WHERE session_id = ? AND request_id = ?",
            (session_id, request_id),
        ).fetchone()
    if row is None:
        return None
    stored_op, stored_digest, result_json = row
    if stored_op != operation or stored_digest != digest:
        raise FleetError(
            IDEMPOTENCY_CONFLICT,
            "request_id was already used with different inputs",
        )
    return json.loads(result_json)


def _store_receipt(
    conn: sqlite3.Connection,
    *,
    session_id: str | None,
    request_id: str,
    operation: str,
    digest: str,
    result: dict[str, Any],
    created_at: str,
) -> None:
    conn.execute(
        "INSERT INTO receipts(id, session_id, request_id, operation, input_digest, result_json, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (
            _new_id(),
            session_id,
            request_id,
            operation,
            digest,
            json.dumps(result, separators=(",", ":")),
            created_at,
        ),
    )


def _record_event(
    conn: sqlite3.Connection,
    *,
    at: str,
    run_id: str,
    action: str,
    subjects: list[str],
    data: dict[str, Any],
) -> None:
    conn.execute(
        "INSERT INTO events(at, run_id, action, subjects, data) VALUES (?, ?, ?, ?, ?)",
        (
            at,
            run_id,
            action,
            json.dumps(subjects, separators=(",", ":")),
            json.dumps(data, sort_keys=True, separators=(",", ":")),
        ),
    )


def _validate_manager_spec(manager: Any) -> tuple[str, str, str, str]:
    if not isinstance(manager, dict):
        raise FleetError(INVALID_ARGUMENT, "manager must be a dict")
    expected_keys = {"name", "backend", "model", "effort"}
    if set(manager.keys()) != expected_keys:
        raise FleetError(
            INVALID_ARGUMENT,
            "manager must contain exactly name, backend, model, and effort",
        )
    name = _require_non_empty_str(manager["name"], "manager.name")
    backend = _require_non_empty_str(manager["backend"], "manager.backend")
    model = _require_non_empty_str(manager["model"], "manager.model")
    effort = _require_non_empty_str(manager["effort"], "manager.effort")
    if backend not in _KNOWN_BACKENDS:
        raise FleetError(INVALID_ARGUMENT, f"unknown backend: {backend!r}")
    entry = _CATALOG_BY_PAIR.get((backend, model))
    if entry is None:
        raise FleetError(
            MODEL_UNAVAILABLE,
            f"unknown model {model!r} for backend {backend!r}",
            details={"backend": backend, "requested": model},
        )
    if effort not in entry.efforts:
        raise FleetError(
            INVALID_ARGUMENT,
            f"effort {effort!r} is not allowed for model {entry.model!r}",
        )
    return name, backend, model, effort


def open_run(
    conn: sqlite3.Connection,
    *,
    request_id: str,
    run_id: str,
    goal: str,
    base_ref: str,
    mode: str,
    manager: dict[str, Any],
) -> dict[str, Any]:
    """Open a new run and create its root Manager session."""
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "run_id": run_id,
            "goal": goal,
            "base_ref": base_ref,
            "mode": mode,
            "manager": manager,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=None,
            request_id=request_id,
            operation="open_run",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        _require_non_empty_str(goal, "goal")
        _require_non_empty_str(base_ref, "base_ref")
        if mode not in _RUN_MODES:
            raise FleetError(INVALID_ARGUMENT, f"unknown mode: {mode!r}")
        mgr_name, mgr_backend, mgr_model, mgr_effort = _validate_manager_spec(manager)

        dup = conn.execute("SELECT 1 FROM runs WHERE id = ?", (run_id,)).fetchone()
        if dup is not None:
            raise FleetError(INVALID_ARGUMENT, f"run {run_id!r} already exists")

        now = _now()
        run_display_id = _next_display_id(conn, "R")
        mgr_display_id = _next_display_id(conn, "M")
        manager_id = _new_id()

        conn.execute(
            "INSERT INTO runs(id, display_id, root_session_id, goal, base_ref, mode, phase, "
            "created_at, updated_at, revision) VALUES (?, ?, NULL, ?, ?, ?, 'open', ?, ?, 1)",
            (run_id, run_display_id, goal, base_ref, mode, now, now),
        )
        conn.execute(
            "INSERT INTO sessions(id, display_id, run_id, parent_id, role, name, brief, can_start, "
            "backend, model, effort, model_source, state, binding_generation, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, NULL, 'manager', ?, ?, 1, ?, ?, ?, 'named', 'requested', 0, ?, ?, 1)",
            (
                manager_id,
                mgr_display_id,
                run_id,
                mgr_name,
                goal,
                mgr_backend,
                mgr_model,
                mgr_effort,
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE runs SET root_session_id = ? WHERE id = ?",
            (manager_id, run_id),
        )
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="run_opened",
            subjects=[run_display_id, mgr_display_id],
            data={
                "mode": mode,
                "backend": mgr_backend,
                "model": mgr_model,
                "effort": mgr_effort,
            },
        )
        result = {
            "run": {
                "id": run_id,
                "display_id": run_display_id,
                "goal": goal,
                "base_ref": base_ref,
                "mode": mode,
                "phase": "open",
                "revision": 1,
            },
            "manager": {
                "id": manager_id,
                "display_id": mgr_display_id,
                "run_id": run_id,
                "role": "manager",
                "name": mgr_name,
                "can_start": True,
                "backend": mgr_backend,
                "model": mgr_model,
                "effort": mgr_effort,
                "model_source": "named",
                "state": "requested",
                "revision": 1,
            },
            "phase": "open",
            "receipt": {
                "request_id": request_id,
                "operation": "open_run",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=None,
            request_id=request_id,
            operation="open_run",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def start_session(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    run_id: str,
    role: str,
    name: str,
    brief: str,
    model: str | None = None,
    effort: str | None = None,
    can_start: bool = False,
    decision_ref: str | None = None,
) -> dict[str, Any]:
    """Start a planner or worker session under an authorized caller."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "role": role,
            "name": name,
            "brief": brief,
            "model": model,
            "effort": effort,
            "can_start": can_start,
            "decision_ref": decision_ref,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="start_session",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        if role not in _CHILD_ROLES:
            raise FleetError(INVALID_ARGUMENT, f"role must be one of {_CHILD_ROLES}: {role!r}")
        _require_non_empty_str(name, "name")
        _require_non_empty_str(brief, "brief")
        if not isinstance(can_start, bool):
            raise FleetError(INVALID_ARGUMENT, "can_start must be a boolean")
        if decision_ref is not None:
            _require_non_empty_str(decision_ref, "decision_ref")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, can_start, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_can_start, c_state = caller
        if c_run_id != run_id:
            raise FleetError(FORBIDDEN, "forbidden")

        run_row = conn.execute(
            "SELECT phase FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None or run_row[0] != "open":
            raise FleetError(CLOSED, "run is not open")
        if c_state in ("cancelled", "completed"):
            raise FleetError(CLOSED, "caller session is closed")
        if not (c_role == "manager" or c_can_start == 1):
            raise FleetError(START_DISABLED, "start switch is disabled for this session")

        now = _now()
        start_id = _new_id()
        can_start_int = 1 if can_start else 0

        try:
            choice = models.resolve(role, model, effort)
            models.check_supported(choice)
        except FleetError as exc:
            requested_model_text = model if isinstance(model, str) else (
                None if model is None else json.dumps(model)
            )
            requested_effort_text = effort if isinstance(effort, str) else (
                None if effort is None else json.dumps(effort)
            )
            conn.execute(
                "INSERT INTO starts(id, run_id, starter_id, request_id, role, name, brief, "
                "requested_can_start, requested_model, requested_effort, model_source, backend, "
                "model, effort, state, error_code, resulting_session_id, decision_ref, "
                "created_at, updated_at, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, NULL, 'failed', ?, NULL, ?, ?, ?, 1)",
                (
                    start_id,
                    run_id,
                    c_id,
                    request_id,
                    role,
                    name,
                    brief,
                    can_start_int,
                    requested_model_text,
                    requested_effort_text,
                    exc.code,
                    decision_ref,
                    now,
                    now,
                ),
            )
            conn.commit()
            raise

        prefix = "P" if role == "planner" else "W"
        display_id = _next_display_id(conn, prefix)
        new_session_id = _new_id()

        conn.execute(
            "INSERT INTO sessions(id, display_id, run_id, parent_id, role, name, brief, can_start, "
            "backend, model, effort, model_source, state, binding_generation, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', 0, ?, ?, 1)",
            (
                new_session_id,
                display_id,
                run_id,
                c_id,
                role,
                name,
                brief,
                can_start_int,
                choice.backend,
                choice.model,
                choice.effort,
                choice.source,
                now,
                now,
            ),
        )
        conn.execute(
            "INSERT INTO starts(id, run_id, starter_id, request_id, role, name, brief, "
            "requested_can_start, requested_model, requested_effort, model_source, backend, "
            "model, effort, state, error_code, resulting_session_id, decision_ref, "
            "created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'requested', NULL, ?, ?, ?, ?, 1)",
            (
                start_id,
                run_id,
                c_id,
                request_id,
                role,
                name,
                brief,
                can_start_int,
                model,
                effort,
                choice.source,
                choice.backend,
                choice.model,
                choice.effort,
                new_session_id,
                decision_ref,
                now,
                now,
            ),
        )
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="session_started",
            subjects=[c_display_id, display_id],
            data={
                "role": role,
                "can_start": bool(can_start_int),
                "backend": choice.backend,
                "model": choice.model,
                "effort": choice.effort,
                "model_source": choice.source,
            },
        )
        result = {
            "session": {
                "id": new_session_id,
                "display_id": display_id,
                "run_id": run_id,
                "parent_id": c_id,
                "parent_display_id": c_display_id,
                "role": role,
                "name": name,
                "can_start": bool(can_start_int),
                "backend": choice.backend,
                "model": choice.model,
                "effort": choice.effort,
                "model_source": choice.source,
                "state": "requested",
                "revision": 1,
            },
            "start_id": start_id,
            "parent_link": {
                "parent_id": c_id,
                "parent_display_id": c_display_id,
            },
            "selected_model": {
                "backend": choice.backend,
                "model": choice.model,
                "effort": choice.effort,
                "source": choice.source,
            },
            "receipt": {
                "request_id": request_id,
                "operation": "start_session",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="start_session",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def set_start(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    session_id: str,
    can_start: bool,
    revision: int,
) -> dict[str, Any]:
    """Update a planner or worker session's start switch as the run's Manager."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "session_id": session_id,
            "can_start": can_start,
            "revision": revision,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="set_start",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(session_id, "session_id")
        if not isinstance(can_start, bool):
            raise FleetError(INVALID_ARGUMENT, "can_start must be a boolean")
        if type(revision) is not int or revision < 0:
            raise FleetError(INVALID_ARGUMENT, "revision must be a non-negative integer")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role = caller

        if c_id == session_id:
            raise FleetError(FORBIDDEN, "a session cannot change its own start switch")

        target = conn.execute(
            "SELECT id, display_id, run_id, role, can_start, revision FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        if target is None or c_role != "manager" or c_run_id != target[2]:
            raise FleetError(FORBIDDEN, "forbidden")

        t_id, t_display_id, t_run_id, _t_role, t_can_start, t_revision = target

        run_row = conn.execute("SELECT phase FROM runs WHERE id = ?", (t_run_id,)).fetchone()
        if run_row is None or run_row[0] != "open":
            raise FleetError(CLOSED, "run is not open")

        if t_revision != revision:
            raise FleetError(
                INVALID_ARGUMENT,
                f"stale revision {revision}; current revision is {t_revision}",
                details={"current_revision": t_revision},
            )

        now = _now()
        new_revision = t_revision + 1
        new_can_start_int = 1 if can_start else 0

        conn.execute(
            "UPDATE sessions SET can_start = ?, updated_at = ?, revision = ? "
            "WHERE id = ? AND revision = ?",
            (new_can_start_int, now, new_revision, t_id, t_revision),
        )
        _record_event(
            conn,
            at=now,
            run_id=t_run_id,
            action="start_switch_changed",
            subjects=[c_display_id, t_display_id],
            data={
                "can_start": bool(new_can_start_int),
                "previous_can_start": bool(t_can_start),
                "revision": new_revision,
            },
        )
        result = {
            "session_id": t_id,
            "display_id": t_display_id,
            "new_switch": bool(new_can_start_int),
            "can_start": bool(new_can_start_int),
            "effective_revision": new_revision,
            "revision": new_revision,
            "receipt": {
                "request_id": request_id,
                "operation": "set_start",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="set_start",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def whoami(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    """Return the session's identity, role, run, parent display id, switch, model choice, and state."""
    _require_non_empty_str(session_id, "session_id")
    row = conn.execute(
        "SELECT s.id, s.display_id, s.role, s.name, s.run_id, r.display_id, r.mode, r.phase, "
        "p.display_id, s.can_start, s.backend, s.model, s.effort, s.model_source, "
        "s.state, s.binding_generation, s.revision "
        "FROM sessions s "
        "JOIN runs r ON r.id = s.run_id "
        "LEFT JOIN sessions p ON p.id = s.parent_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise FleetError(NOT_BOUND, "session is not bound")
    (
        s_id,
        display_id,
        role,
        name,
        run_id,
        run_display_id,
        run_mode,
        run_phase,
        parent_display_id,
        can_start,
        backend,
        model,
        effort,
        model_source,
        state,
        binding_generation,
        revision,
    ) = row
    return {
        "id": s_id,
        "display_id": display_id,
        "role": role,
        "name": name,
        "run": {
            "id": run_id,
            "display_id": run_display_id,
            "mode": run_mode,
            "phase": run_phase,
        },
        "run_id": run_id,
        "run_display_id": run_display_id,
        "parent_display_id": parent_display_id,
        "can_start": bool(can_start),
        "model_choice": {
            "backend": backend,
            "model": model,
            "effort": effort,
            "source": model_source,
        },
        "state": state,
        "binding_generation": binding_generation,
        "revision": revision,
    }


def status(conn: sqlite3.Connection, caller_id: str, run_id: str) -> dict[str, Any]:
    """Return the run's session tree (display ids only for relations) visible to the caller."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(run_id, "run_id")

    caller = conn.execute(
        "SELECT id, display_id, run_id, role FROM sessions WHERE id = ?",
        (caller_id,),
    ).fetchone()
    if caller is None:
        raise FleetError(NOT_BOUND, "caller session is not bound")
    c_id, c_display_id, c_run_id, c_role = caller
    if c_run_id != run_id:
        raise FleetError(FORBIDDEN, "forbidden")

    run_row = conn.execute(
        "SELECT display_id, mode, phase, revision, root_session_id FROM runs WHERE id = ?",
        (run_id,),
    ).fetchone()
    if run_row is None:
        raise FleetError(FORBIDDEN, "forbidden")
    run_display_id, run_mode, run_phase, run_revision, root_session_id = run_row

    rows = conn.execute(
        "SELECT id, display_id, parent_id, role, name, can_start, backend, model, effort, "
        "model_source, state, revision "
        "FROM sessions WHERE run_id = ? ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()

    by_id: dict[str, dict[str, Any]] = {}
    children_of: dict[str, list[str]] = {}
    for row in rows:
        (
            s_id,
            display_id,
            parent_id,
            role,
            name,
            can_start,
            backend,
            model,
            effort,
            model_source,
            state,
            revision,
        ) = row
        by_id[s_id] = {
            "id": s_id,
            "display_id": display_id,
            "parent_id": parent_id,
            "role": role,
            "name": name,
            "can_start": bool(can_start),
            "model_choice": {
                "backend": backend,
                "model": model,
                "effort": effort,
                "source": model_source,
            },
            "state": state,
            "revision": revision,
        }
        children_of.setdefault(s_id, [])
        if parent_id is not None:
            children_of.setdefault(parent_id, []).append(s_id)

    root_id = root_session_id if c_role == "manager" else c_id
    if root_id not in by_id:
        raise FleetError(FORBIDDEN, "forbidden")

    # Iterative BFS so deep trees (e.g. depth 50+) never hit Python recursion limits.
    visible_order: list[str] = []
    queue = [root_id]
    idx = 0
    while idx < len(queue):
        current = queue[idx]
        idx += 1
        visible_order.append(current)
        queue.extend(children_of.get(current, ()))

    sessions_by_display: dict[str, dict[str, Any]] = {}
    tree_nodes: dict[str, dict[str, Any]] = {}
    for sid in visible_order:
        info = by_id[sid]
        parent_id = info["parent_id"]
        parent_display = by_id[parent_id]["display_id"] if parent_id in by_id else None
        child_displays = [by_id[cid]["display_id"] for cid in children_of.get(sid, ())]
        sessions_by_display[info["display_id"]] = {
            "display_id": info["display_id"],
            "role": info["role"],
            "name": info["name"],
            "parent": parent_display,
            "children": child_displays,
            "can_start": info["can_start"],
            "model_choice": info["model_choice"],
            "state": info["state"],
            "revision": info["revision"],
        }
        tree_nodes[sid] = {
            "display_id": info["display_id"],
            "role": info["role"],
            "name": info["name"],
            "parent": parent_display,
            "can_start": info["can_start"],
            "model_choice": info["model_choice"],
            "state": info["state"],
            "revision": info["revision"],
            "children": [],
        }

    for sid in visible_order:
        node = tree_nodes[sid]
        for cid in children_of.get(sid, ()):
            node["children"].append(tree_nodes[cid])

    return {
        "run": {
            "display_id": run_display_id,
            "mode": run_mode,
            "phase": run_phase,
            "revision": run_revision,
        },
        "root": by_id[root_id]["display_id"],
        "sessions": sessions_by_display,
        "tree": tree_nodes[root_id],
    }

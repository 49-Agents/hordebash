"""Fleet plans, immutable versions, Manager releases, run mode, and task assignments."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .errors import (
    CLOSED,
    FORBIDDEN,
    INVALID_ARGUMENT,
    NOT_BOUND,
    RELEASE_REQUIRED,
    STALE_RELEASE,
    FleetError,
)
from .sessions import (
    _RUN_MODES,
    _check_receipt,
    _input_digest,
    _new_id,
    _now,
    _record_event,
    _require_non_empty_str,
    _store_receipt,
    _write_tx,
)

_TASK_ITEM_KEYS = frozenset({"key", "depends_on", "scope", "checks"})
_CLOSED_SESSION_STATES = frozenset({"cancelled", "completed"})
_TERMINAL_ASSIGNMENT_STATES = frozenset({"superseded", "closed"})


def _validate_scope(scope: Any, task_key: str) -> str:
    if isinstance(scope, str):
        if not scope.strip():
            raise FleetError(INVALID_ARGUMENT, f"task {task_key!r} scope must be non-empty")
        return scope
    if isinstance(scope, list) and scope and all(isinstance(item, str) and item.strip() for item in scope):
        return json.dumps(scope, separators=(",", ":"))
    raise FleetError(
        INVALID_ARGUMENT,
        f"task {task_key!r} scope must be a non-empty string or list of non-empty strings",
    )


def _validate_task_graph(task_graph: Any) -> list[dict[str, Any]]:
    if not isinstance(task_graph, list):
        raise FleetError(INVALID_ARGUMENT, "task_graph must be a list")

    validated: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    deps_by_key: dict[str, list[str]] = {}

    for idx, item in enumerate(task_graph):
        if not isinstance(item, dict):
            raise FleetError(INVALID_ARGUMENT, f"task_graph[{idx}] must be an object")
        if set(item.keys()) != _TASK_ITEM_KEYS:
            raise FleetError(
                INVALID_ARGUMENT,
                f"task_graph[{idx}] must contain exactly key, depends_on, scope, and checks",
            )
        key = _require_non_empty_str(item["key"], f"task_graph[{idx}].key")
        if key in seen_keys:
            raise FleetError(INVALID_ARGUMENT, f"duplicate task key: {key!r}")
        seen_keys.add(key)

        depends_on = item["depends_on"]
        if not isinstance(depends_on, list):
            raise FleetError(INVALID_ARGUMENT, f"task {key!r} depends_on must be a list")
        clean_deps: list[str] = []
        for dep in depends_on:
            dep_str = _require_non_empty_str(dep, f"task {key!r} depends_on entry")
            if dep_str == key:
                raise FleetError(INVALID_ARGUMENT, f"task {key!r} cannot depend on itself")
            clean_deps.append(dep_str)

        scope_text = _validate_scope(item["scope"], key)
        checks = item["checks"]
        if not isinstance(checks, list):
            raise FleetError(INVALID_ARGUMENT, f"task {key!r} checks must be a list")

        deps_by_key[key] = clean_deps
        validated.append(
            {
                "key": key,
                "depends_on": clean_deps,
                "scope_text": scope_text,
                "scope_raw": item["scope"],
                "checks": checks,
            }
        )

    for key, deps in deps_by_key.items():
        for dep in deps:
            if dep not in seen_keys:
                raise FleetError(
                    INVALID_ARGUMENT,
                    f"task {key!r} depends on unknown task key {dep!r}",
                )

    # Iterative 3-color DFS cycle detection (0=unvisited, 1=visiting, 2=visited).
    state: dict[str, int] = {}
    for start_key in deps_by_key:
        if state.get(start_key, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start_key, 0)]
        state[start_key] = 1
        while stack:
            node, dep_idx = stack[-1]
            deps = deps_by_key[node]
            if dep_idx < len(deps):
                stack[-1] = (node, dep_idx + 1)
                nxt = deps[dep_idx]
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    raise FleetError(INVALID_ARGUMENT, "task_graph contains a dependency cycle")
                if nxt_state == 0:
                    state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                state[node] = 2
                stack.pop()

    return validated


def _validate_plan_inputs(
    *,
    spec: Any,
    base: Any,
    task_graph: Any,
    checks: Any,
    integration_instructions: Any,
    artifact_refs: Any,
) -> tuple[list[dict[str, Any]], str, str, str]:
    _require_non_empty_str(spec, "spec")
    _require_non_empty_str(base, "base")
    validated_tasks = _validate_task_graph(task_graph)
    if not isinstance(checks, list):
        raise FleetError(INVALID_ARGUMENT, "checks must be a list")
    if not isinstance(integration_instructions, str):
        raise FleetError(INVALID_ARGUMENT, "integration_instructions must be a string")
    if not isinstance(artifact_refs, list) or not all(
        isinstance(ref, str) and ref.strip() for ref in artifact_refs
    ):
        raise FleetError(INVALID_ARGUMENT, "artifact_refs must be a list of non-empty strings")

    payload = {
        "spec": spec,
        "base": base,
        "task_graph": task_graph,
        "checks": checks,
        "integration_instructions": integration_instructions,
        "artifact_refs": artifact_refs,
    }
    try:
        canonical_json = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    except TypeError as exc:
        raise FleetError(INVALID_ARGUMENT, "plan payload must be JSON-serializable") from exc
    digest = hashlib.sha256(canonical_json.encode("utf-8")).hexdigest()
    spec_digest = hashlib.sha256(spec.encode("utf-8")).hexdigest()
    return validated_tasks, canonical_json, digest, spec_digest


def publish_plan(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    run_id: str,
    spec: str,
    base: str,
    task_graph: list[dict[str, Any]],
    checks: list[Any],
    integration_instructions: str,
    artifact_refs: list[str],
    plan_id: str | None = None,
    predecessor: str | None = None,
) -> dict[str, Any]:
    """Publish a new plan or an immutable successor version as the authoring planner."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    input_digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "spec": spec,
            "base": base,
            "task_graph": task_graph,
            "checks": checks,
            "integration_instructions": integration_instructions,
            "artifact_refs": artifact_refs,
            "plan_id": plan_id,
            "predecessor": predecessor,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="publish_plan",
            digest=input_digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        if plan_id is not None:
            _require_non_empty_str(plan_id, "plan_id")
        if predecessor is not None:
            _require_non_empty_str(predecessor, "predecessor")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        run_row = conn.execute(
            "SELECT display_id, phase FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if c_run_id != run_id or run_row is None:
            raise FleetError(FORBIDDEN, "forbidden")
        run_display_id, run_phase = run_row

        if run_phase != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")
        if c_role != "planner":
            raise FleetError(FORBIDDEN, "only a planner can publish a plan")

        prev_version_id: str | None = None
        prev_number: int | None = None
        if plan_id is None:
            if predecessor is not None:
                raise FleetError(INVALID_ARGUMENT, "predecessor cannot be specified for a new plan")
            actual_plan_id = _new_id()
            version_number = 1
        else:
            plan_row = conn.execute(
                "SELECT id, run_id, author_session_id FROM plans WHERE id = ?",
                (plan_id,),
            ).fetchone()
            if plan_row is None or plan_row[1] != run_id or plan_row[2] != c_id:
                raise FleetError(FORBIDDEN, "forbidden")
            actual_plan_id = plan_row[0]
            latest = conn.execute(
                "SELECT id, number FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
                (actual_plan_id,),
            ).fetchone()
            if latest is None:
                raise FleetError(INVALID_ARGUMENT, "existing plan has no versions")
            prev_version_id, prev_number = latest
            if predecessor is not None and predecessor != prev_version_id:
                raise FleetError(
                    INVALID_ARGUMENT,
                    "predecessor does not match current plan version",
                )
            version_number = prev_number + 1

        validated_tasks, canonical_json, version_digest, spec_digest = _validate_plan_inputs(
            spec=spec,
            base=base,
            task_graph=task_graph,
            checks=checks,
            integration_instructions=integration_instructions,
            artifact_refs=artifact_refs,
        )

        now = _now()
        superseded_release_id: str | None = None
        superseded_assignment_ids: list[str] = []

        if plan_id is None:
            conn.execute(
                "INSERT INTO plans(id, run_id, author_session_id, created_at, updated_at, revision) "
                "VALUES (?, ?, ?, ?, ?, 1)",
                (actual_plan_id, run_id, c_id, now, now),
            )
        else:
            conn.execute(
                "UPDATE plans SET updated_at = ?, revision = revision + 1 WHERE id = ?",
                (now, actual_plan_id),
            )
            conn.execute(
                "UPDATE plan_versions SET state = 'superseded' WHERE plan_id = ? AND state = 'published'",
                (actual_plan_id,),
            )
            active_rel = conn.execute(
                "SELECT id FROM releases WHERE plan_id = ? AND state = 'active'",
                (actual_plan_id,),
            ).fetchone()
            if active_rel is not None:
                superseded_release_id = active_rel[0]
                conn.execute(
                    "UPDATE releases SET state = 'superseded', updated_at = ?, revision = revision + 1 "
                    "WHERE id = ?",
                    (now, superseded_release_id),
                )
                open_rows = conn.execute(
                    "SELECT id FROM assignments WHERE release_id = ? "
                    "AND state NOT IN ('superseded', 'closed')",
                    (superseded_release_id,),
                ).fetchall()
                superseded_assignment_ids = [row[0] for row in open_rows]
                if superseded_assignment_ids:
                    conn.execute(
                        "UPDATE assignments SET state = 'superseded', updated_at = ?, "
                        "revision = revision + 1 WHERE release_id = ? "
                        "AND state NOT IN ('superseded', 'closed')",
                        (now, superseded_release_id),
                    )
                _record_event(
                    conn,
                    at=now,
                    run_id=run_id,
                    action="plan_superseded",
                    subjects=[run_display_id, c_display_id],
                    data={
                        "plan_id": actual_plan_id,
                        "version": prev_number,
                        "superseded_by": version_number,
                        "release_id": superseded_release_id,
                        "superseded_assignments": len(superseded_assignment_ids),
                    },
                )

        version_id = _new_id()
        conn.execute(
            "INSERT INTO plan_versions(id, plan_id, number, predecessor_id, spec_digest, "
            "canonical_json, digest, base_ref, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'published', ?)",
            (
                version_id,
                actual_plan_id,
                version_number,
                prev_version_id,
                spec_digest,
                canonical_json,
                version_digest,
                base,
                now,
            ),
        )

        created_tasks: list[dict[str, Any]] = []
        for item in validated_tasks:
            task_id = _new_id()
            deps_json = json.dumps(item["depends_on"], separators=(",", ":"))
            checks_json = json.dumps(item["checks"], sort_keys=True, separators=(",", ":"))
            conn.execute(
                "INSERT INTO tasks(id, version_id, task_key, depends_on, scope, checks) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, version_id, item["key"], deps_json, item["scope_text"], checks_json),
            )
            created_tasks.append(
                {
                    "id": task_id,
                    "task_key": item["key"],
                    "depends_on": item["depends_on"],
                    "scope": item["scope_raw"],
                    "checks": item["checks"],
                }
            )

        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="plan_published",
            subjects=[run_display_id, c_display_id],
            data={
                "plan_id": actual_plan_id,
                "version_id": version_id,
                "version": version_number,
                "digest": version_digest,
                "task_count": len(created_tasks),
            },
        )

        result = {
            "plan_id": actual_plan_id,
            "version_id": version_id,
            "version": version_number,
            "digest": version_digest,
            "spec_digest": spec_digest,
            "base": base,
            "author_session_id": c_id,
            "predecessor_id": prev_version_id,
            "state": "published",
            "tasks": created_tasks,
            "supersessions": {
                "superseded_version_id": prev_version_id,
                "superseded_version_number": prev_number,
                "superseded_release_id": superseded_release_id,
                "superseded_assignment_ids": superseded_assignment_ids,
            },
            "notification": {
                "recipient_role": "manager",
                "run_id": run_id,
                "plan_id": actual_plan_id,
                "version": version_number,
            },
            "receipt": {
                "request_id": request_id,
                "operation": "publish_plan",
                "input_digest": input_digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="publish_plan",
            digest=input_digest,
            result=result,
            created_at=now,
        )
        return result


def release_plan(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    run_id: str,
    plan_id: str,
    version_number: int,
    digest: str,
) -> dict[str, Any]:
    """Release the exact current published version of a plan as the run's Manager."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    input_digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "plan_id": plan_id,
            "version_number": version_number,
            "digest": digest,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="release_plan",
            digest=input_digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        _require_non_empty_str(plan_id, "plan_id")
        if type(version_number) is not int or version_number < 1:
            raise FleetError(INVALID_ARGUMENT, "version_number must be a positive integer")
        _require_non_empty_str(digest, "digest")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        run_row = conn.execute(
            "SELECT phase, mode FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if c_role != "manager" or c_run_id != run_id or run_row is None:
            raise FleetError(FORBIDDEN, "forbidden")
        run_phase, run_mode = run_row

        if run_phase != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")
        if run_mode != "build":
            raise FleetError(
                RELEASE_REQUIRED,
                "plan-only run cannot release a plan for building",
                details={"reason": "plan_only_run"},
            )

        plan_row = conn.execute(
            "SELECT p.id, p.run_id, p.author_session_id, s.display_id "
            "FROM plans p JOIN sessions s ON s.id = p.author_session_id "
            "WHERE p.id = ?",
            (plan_id,),
        ).fetchone()
        if plan_row is None or plan_row[1] != run_id:
            raise FleetError(FORBIDDEN, "forbidden")
        _p_id, _p_run_id, author_id, author_display_id = plan_row

        latest = conn.execute(
            "SELECT id, number, digest, state, base_ref, canonical_json "
            "FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
        if (
            latest is None
            or latest[3] != "published"
            or latest[1] != version_number
            or latest[2] != digest
        ):
            raise FleetError(
                STALE_RELEASE,
                "version or digest does not match the plan's current published version",
            )
        version_id, _ver_num, _ver_digest, _ver_state, base_ref, canonical_json = latest

        existing_release = conn.execute(
            "SELECT id FROM releases WHERE plan_id = ? AND state = 'active'",
            (plan_id,),
        ).fetchone()
        if existing_release is not None:
            raise FleetError(INVALID_ARGUMENT, "plan already has an active release")

        now = _now()
        release_id = _new_id()
        conn.execute(
            "INSERT INTO releases(id, run_id, plan_id, version_id, digest, manager_session_id, "
            "state, created_at, updated_at, revision) VALUES (?, ?, ?, ?, ?, ?, 'active', ?, ?, 1)",
            (release_id, run_id, plan_id, version_id, digest, c_id, now, now),
        )

        raw_scope_by_key = {
            item["key"]: item["scope"]
            for item in json.loads(canonical_json)["task_graph"]
        }
        task_rows = conn.execute(
            "SELECT id, task_key, depends_on, checks FROM tasks WHERE version_id = ? ORDER BY rowid ASC",
            (version_id,),
        ).fetchall()
        tasks_list = [
            {
                "id": t_id,
                "task_key": t_key,
                "depends_on": json.loads(t_deps),
                "scope": raw_scope_by_key[t_key],
                "checks": json.loads(t_checks),
            }
            for t_id, t_key, t_deps, t_checks in task_rows
        ]

        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="plan_released",
            subjects=[c_display_id, author_display_id],
            data={
                "plan_id": plan_id,
                "version_id": version_id,
                "version": version_number,
                "release_id": release_id,
                "digest": digest,
            },
        )

        result = {
            "release": {
                "id": release_id,
                "run_id": run_id,
                "plan_id": plan_id,
                "version_id": version_id,
                "version": version_number,
                "digest": digest,
                "manager_session_id": c_id,
                "state": "active",
                "base_ref": base_ref,
            },
            "tasks": tasks_list,
            "reviewer": {
                "id": author_id,
                "display_id": author_display_id,
            },
            "receipt": {
                "request_id": request_id,
                "operation": "release_plan",
                "input_digest": input_digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="release_plan",
            digest=input_digest,
            result=result,
            created_at=now,
        )
        return result


def set_run_mode(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    run_id: str,
    mode: str,
    revision: int,
) -> dict[str, Any]:
    """Change a run's mode as the run's Manager; never releases any plan by itself."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    input_digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "mode": mode,
            "revision": revision,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="set_run_mode",
            digest=input_digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        if mode not in _RUN_MODES:
            raise FleetError(INVALID_ARGUMENT, f"unknown mode: {mode!r}")
        if type(revision) is not int or revision < 0:
            raise FleetError(INVALID_ARGUMENT, "revision must be a non-negative integer")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        run_row = conn.execute(
            "SELECT display_id, mode, phase, revision FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if c_role != "manager" or c_run_id != run_id or run_row is None:
            raise FleetError(FORBIDDEN, "forbidden")
        run_display_id, old_mode, run_phase, cur_revision = run_row

        if run_phase != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")
        if cur_revision != revision:
            raise FleetError(
                INVALID_ARGUMENT,
                f"stale revision {revision}; current revision is {cur_revision}",
                details={"current_revision": cur_revision},
            )

        now = _now()
        new_revision = cur_revision + 1
        conn.execute(
            "UPDATE runs SET mode = ?, updated_at = ?, revision = ? WHERE id = ? AND revision = ?",
            (mode, now, new_revision, run_id, cur_revision),
        )
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="run_mode_changed",
            subjects=[run_display_id, c_display_id],
            data={
                "mode": mode,
                "previous_mode": old_mode,
                "revision": new_revision,
            },
        )
        result = {
            "run_id": run_id,
            "display_id": run_display_id,
            "mode": mode,
            "previous_mode": old_mode,
            "run_revision": new_revision,
            "revision": new_revision,
            "phase": run_phase,
            "affected_sessions": [],
            "receipt": {
                "request_id": request_id,
                "operation": "set_run_mode",
                "input_digest": input_digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="set_run_mode",
            digest=input_digest,
            result=result,
            created_at=now,
        )
        return result


def assign(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    run_id: str,
    task_key: str,
    plan_id: str,
    worker_session_id: str,
    workspace_ref: str,
    base_ref: str,
) -> dict[str, Any]:
    """Assign a released task to an existing worker in the run; reviewer is the plan author."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    input_digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "task_key": task_key,
            "plan_id": plan_id,
            "worker_session_id": worker_session_id,
            "workspace_ref": workspace_ref,
            "base_ref": base_ref,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="assign",
            digest=input_digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(run_id, "run_id")
        _require_non_empty_str(task_key, "task_key")
        _require_non_empty_str(plan_id, "plan_id")
        _require_non_empty_str(worker_session_id, "worker_session_id")
        _require_non_empty_str(workspace_ref, "workspace_ref")
        _require_non_empty_str(base_ref, "base_ref")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        run_row = conn.execute(
            "SELECT phase FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if c_run_id != run_id or run_row is None:
            raise FleetError(FORBIDDEN, "forbidden")
        if run_row[0] != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")

        plan_row = conn.execute(
            "SELECT p.id, p.run_id, p.author_session_id, s.display_id "
            "FROM plans p JOIN sessions s ON s.id = p.author_session_id "
            "WHERE p.id = ?",
            (plan_id,),
        ).fetchone()
        if plan_row is None or plan_row[1] != run_id:
            raise FleetError(FORBIDDEN, "forbidden")
        _p_id, _p_run_id, author_id, author_display_id = plan_row

        if c_id != author_id and c_role != "manager":
            raise FleetError(FORBIDDEN, "forbidden")

        current_ver = conn.execute(
            "SELECT id, number FROM plan_versions WHERE plan_id = ? AND state = 'published' "
            "ORDER BY number DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
        if current_ver is None:
            raise FleetError(
                RELEASE_REQUIRED,
                "plan's current version has no active release",
            )
        version_id, version_number = current_ver

        active_rel = conn.execute(
            "SELECT id FROM releases WHERE plan_id = ? AND version_id = ? AND state = 'active'",
            (plan_id, version_id),
        ).fetchone()
        if active_rel is None:
            raise FleetError(
                RELEASE_REQUIRED,
                "plan's current version has no active release",
            )
        release_id = active_rel[0]

        task_row = conn.execute(
            "SELECT id FROM tasks WHERE version_id = ? AND task_key = ?",
            (version_id, task_key),
        ).fetchone()
        if task_row is None:
            raise FleetError(
                INVALID_ARGUMENT,
                f"unknown task_key {task_key!r} in current plan version",
            )
        task_id = task_row[0]

        existing_task_assignment = conn.execute(
            "SELECT id FROM assignments WHERE task_id = ? AND state NOT IN ('superseded', 'closed')",
            (task_id,),
        ).fetchone()
        if existing_task_assignment is not None:
            raise FleetError(INVALID_ARGUMENT, f"task {task_key!r} already has a current assignment")

        worker = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (worker_session_id,),
        ).fetchone()
        if worker is None:
            raise FleetError(INVALID_ARGUMENT, "worker session does not exist")
        w_id, w_display_id, w_run_id, w_role, w_state = worker
        if w_run_id != run_id:
            raise FleetError(FORBIDDEN, "forbidden")
        if w_role != "worker":
            raise FleetError(INVALID_ARGUMENT, "assigned session must have role 'worker'")
        if w_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "worker session is closed")

        existing_worker_assignment = conn.execute(
            "SELECT id FROM assignments WHERE worker_session_id = ? "
            "AND state NOT IN ('superseded', 'closed')",
            (w_id,),
        ).fetchone()
        if existing_worker_assignment is not None:
            raise FleetError(INVALID_ARGUMENT, "worker already has a current assignment")

        now = _now()
        assignment_id = _new_id()
        conn.execute(
            "INSERT INTO assignments(id, release_id, task_id, worker_session_id, "
            "reviewer_session_id, round, base_ref, workspace_ref, state, "
            "created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, 1, ?, ?, 'assigned', ?, ?, 1)",
            (
                assignment_id,
                release_id,
                task_id,
                w_id,
                author_id,
                base_ref,
                workspace_ref,
                now,
                now,
            ),
        )
        subjects = [c_display_id, w_display_id]
        if author_display_id not in subjects:
            subjects.append(author_display_id)
        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="task_assigned",
            subjects=subjects,
            data={
                "plan_id": plan_id,
                "version_id": version_id,
                "version": version_number,
                "release_id": release_id,
                "task_id": task_id,
                "task_key": task_key,
                "assignment_id": assignment_id,
                "round": 1,
            },
        )
        result = {
            "assignment": {
                "id": assignment_id,
                "release_id": release_id,
                "task_id": task_id,
                "task_key": task_key,
                "plan_id": plan_id,
                "version_id": version_id,
                "version": version_number,
                "worker_session_id": w_id,
                "worker_display_id": w_display_id,
                "reviewer_session_id": author_id,
                "reviewer_display_id": author_display_id,
                "round": 1,
                "base_ref": base_ref,
                "workspace_ref": workspace_ref,
                "state": "assigned",
                "revision": 1,
            },
            "reviewer_link": {
                "worker_id": w_id,
                "worker_display_id": w_display_id,
                "reviewer_id": author_id,
                "reviewer_display_id": author_display_id,
            },
            "base": base_ref,
            "round": 1,
            "receipt": {
                "request_id": request_id,
                "operation": "assign",
                "input_digest": input_digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="assign",
            digest=input_digest,
            result=result,
            created_at=now,
        )
        return result


def current_assignment(conn: sqlite3.Connection, worker_session_id: str) -> dict[str, Any] | None:
    """Return the worker's current (not superseded/closed) assignment, or None."""
    _require_non_empty_str(worker_session_id, "worker_session_id")
    row = conn.execute(
        "SELECT a.id, a.release_id, a.task_id, a.worker_session_id, a.reviewer_session_id, "
        "a.round, a.base_ref, a.workspace_ref, a.state, a.revision, "
        "t.task_key, t.depends_on, t.checks, "
        "r.plan_id, r.version_id, r.digest, r.state, "
        "pv.number, pv.state, pv.canonical_json, "
        "w.display_id, rev.display_id "
        "FROM assignments a "
        "JOIN tasks t ON t.id = a.task_id "
        "JOIN releases r ON r.id = a.release_id "
        "JOIN plan_versions pv ON pv.id = r.version_id "
        "JOIN sessions w ON w.id = a.worker_session_id "
        "JOIN sessions rev ON rev.id = a.reviewer_session_id "
        "WHERE a.worker_session_id = ? AND a.state NOT IN ('superseded', 'closed') "
        "ORDER BY a.created_at DESC, a.rowid DESC LIMIT 1",
        (worker_session_id,),
    ).fetchone()
    if row is None:
        return None
    (
        a_id,
        release_id,
        task_id,
        w_id,
        rev_id,
        round_no,
        base_ref,
        workspace_ref,
        a_state,
        a_revision,
        task_key,
        deps_json,
        checks_json,
        plan_id,
        version_id,
        digest,
        rel_state,
        ver_number,
        ver_state,
        canonical_json,
        w_display_id,
        rev_display_id,
    ) = row
    raw_scope = next(
        (item["scope"] for item in json.loads(canonical_json)["task_graph"] if item["key"] == task_key),
        None,
    )
    return {
        "id": a_id,
        "release_id": release_id,
        "release_state": rel_state,
        "task_id": task_id,
        "task_key": task_key,
        "depends_on": json.loads(deps_json),
        "scope": raw_scope,
        "checks": json.loads(checks_json),
        "plan_id": plan_id,
        "version_id": version_id,
        "version": ver_number,
        "version_state": ver_state,
        "digest": digest,
        "worker_session_id": w_id,
        "worker_display_id": w_display_id,
        "reviewer_session_id": rev_id,
        "reviewer_display_id": rev_display_id,
        "round": round_no,
        "base_ref": base_ref,
        "workspace_ref": workspace_ref,
        "state": a_state,
        "revision": a_revision,
    }


def check_can_build(conn: sqlite3.Connection, assignment_id: str | None) -> None:
    """Verify an assignment still points to the active release of the plan's current version."""
    if assignment_id is None:
        raise FleetError(RELEASE_REQUIRED, "worker has no released assignment")
    if not isinstance(assignment_id, str):
        raise FleetError(INVALID_ARGUMENT, "assignment_id must be a string")
    if not assignment_id.strip():
        raise FleetError(RELEASE_REQUIRED, "worker has no released assignment")

    row = conn.execute(
        "SELECT a.state, r.plan_id, r.version_id, r.state, pv.state, rn.mode, rn.phase, w.state "
        "FROM assignments a "
        "JOIN releases r ON r.id = a.release_id "
        "JOIN plan_versions pv ON pv.id = r.version_id "
        "JOIN runs rn ON rn.id = r.run_id "
        "JOIN sessions w ON w.id = a.worker_session_id "
        "WHERE a.id = ?",
        (assignment_id,),
    ).fetchone()
    if row is None:
        raise FleetError(RELEASE_REQUIRED, "worker has no released assignment")

    a_state, plan_id, version_id, rel_state, ver_state, run_mode, run_phase, w_state = row
    if run_phase != "open" or w_state in _CLOSED_SESSION_STATES:
        raise FleetError(CLOSED, "run or worker session is closed")
    if a_state == "closed":
        raise FleetError(CLOSED, "assignment is closed")
    if run_mode != "build":
        raise FleetError(
            RELEASE_REQUIRED,
            "run is in plan-only mode",
            details={"reason": "plan_only_run"},
        )

    latest_ver = conn.execute(
        "SELECT id, state FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
        (plan_id,),
    ).fetchone()
    if (
        a_state == "superseded"
        or rel_state != "active"
        or ver_state != "published"
        or latest_ver is None
        or latest_ver[0] != version_id
        or latest_ver[1] != "published"
    ):
        raise FleetError(
            STALE_RELEASE,
            "assignment's release is no longer the active release of the current plan version",
        )


def get_plan(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    plan_id: str,
    version_number: int | None = None,
) -> dict[str, Any]:
    """Read a plan version scoped by caller role (Manager, author, assigned worker, or starter)."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(plan_id, "plan_id")
    if version_number is not None and (type(version_number) is not int or version_number < 1):
        raise FleetError(INVALID_ARGUMENT, "version_number must be a positive integer")

    caller = conn.execute(
        "SELECT id, run_id, role, can_start FROM sessions WHERE id = ?",
        (caller_id,),
    ).fetchone()
    if caller is None:
        raise FleetError(NOT_BOUND, "caller session is not bound")
    c_id, c_run_id, c_role, c_can_start = caller

    plan_row = conn.execute(
        "SELECT id, run_id, author_session_id FROM plans WHERE id = ?",
        (plan_id,),
    ).fetchone()
    if plan_row is None or plan_row[1] != c_run_id:
        raise FleetError(FORBIDDEN, "forbidden")
    _p_id, run_id, author_id = plan_row

    if version_number is None:
        ver_row = conn.execute(
            "SELECT id, number, predecessor_id, spec_digest, canonical_json, digest, base_ref, state "
            "FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
    else:
        ver_row = conn.execute(
            "SELECT id, number, predecessor_id, spec_digest, canonical_json, digest, base_ref, state "
            "FROM plan_versions WHERE plan_id = ? AND number = ?",
            (plan_id, version_number),
        ).fetchone()
    if ver_row is None:
        if c_role != "manager" and c_id != author_id:
            raise FleetError(FORBIDDEN, "forbidden")
        raise FleetError(INVALID_ARGUMENT, "plan version not found")

    (
        ver_id,
        ver_num,
        predecessor_id,
        spec_digest,
        canonical_json,
        ver_digest,
        base_ref,
        ver_state,
    ) = ver_row

    is_full_viewer = c_role == "manager" or c_id == author_id
    worker_task_ids: set[str] = set()
    if not is_full_viewer:
        if c_role == "worker":
            assigned_rows = conn.execute(
                "SELECT a.task_id FROM assignments a "
                "JOIN tasks t ON t.id = a.task_id "
                "WHERE a.worker_session_id = ? AND t.version_id = ?",
                (c_id, ver_id),
            ).fetchall()
            worker_task_ids = {row[0] for row in assigned_rows}
        if not worker_task_ids and c_can_start != 1:
            raise FleetError(FORBIDDEN, "forbidden")

    rel_row = conn.execute(
        "SELECT id, state FROM releases WHERE version_id = ? ORDER BY rowid DESC LIMIT 1",
        (ver_id,),
    ).fetchone()
    if rel_row is None:
        release_id = None
        release_status = "unreleased"
    else:
        release_id, release_status = rel_row

    payload = json.loads(canonical_json)
    raw_scope_by_key = {item["key"]: item["scope"] for item in payload["task_graph"]}
    task_rows = conn.execute(
        "SELECT t.id, t.task_key, t.depends_on, t.checks, "
        "(SELECT a.id FROM assignments a WHERE a.task_id = t.id "
        " AND a.state NOT IN ('superseded', 'closed') LIMIT 1) AS open_assignment_id "
        "FROM tasks t WHERE t.version_id = ? ORDER BY t.rowid ASC",
        (ver_id,),
    ).fetchall()

    all_tasks: list[dict[str, Any]] = []
    open_task_refs: list[str] = []
    for t_id, t_key, t_deps, t_checks, open_a_id in task_rows:
        task_doc = {
            "id": t_id,
            "task_key": t_key,
            "depends_on": json.loads(t_deps),
            "scope": raw_scope_by_key[t_key],
            "checks": json.loads(t_checks),
            "assigned": open_a_id is not None,
        }
        all_tasks.append(task_doc)
        if open_a_id is None and release_status == "active":
            open_task_refs.append(t_key)

    if is_full_viewer:
        return {
            "plan_id": plan_id,
            "run_id": run_id,
            "author_session_id": author_id,
            "version_id": ver_id,
            "version": ver_num,
            "version_state": ver_state,
            "predecessor_id": predecessor_id,
            "digest": ver_digest,
            "spec_digest": spec_digest,
            "spec": payload["spec"],
            "base": base_ref,
            "checks": payload["checks"],
            "integration_instructions": payload["integration_instructions"],
            "relevant_instructions": payload["integration_instructions"],
            "artifact_refs": payload["artifact_refs"],
            "release_id": release_id,
            "release_status": release_status,
            "tasks": all_tasks,
            "open_task_refs": open_task_refs,
        }

    scoped_tasks = [t for t in all_tasks if t["id"] in worker_task_ids]
    return {
        "plan_id": plan_id,
        "run_id": run_id,
        "author_session_id": author_id,
        "version_id": ver_id,
        "version": ver_num,
        "version_state": ver_state,
        "digest": ver_digest,
        "base": base_ref,
        "release_id": release_id,
        "release_status": release_status,
        "tasks": scoped_tasks,
        "open_task_refs": open_task_refs if c_can_start == 1 else [],
        "relevant_instructions": None,
    }

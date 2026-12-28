"""MCP tool handlers for the remaining Hordebash fleet contracts."""

from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any

from . import accounts, availability, identity, mail, models, plans, review
from .errors import CLOSED, FORBIDDEN, INVALID_ARGUMENT, NOT_BOUND, FleetError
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



def _notify_manager(conn: Any, run_id: str, caller_id: str, request_id: str, body: str) -> None:
    """Mail the run's Manager so a waiting Manager wakes (skipped when the caller is the Manager)."""
    row = conn.execute("SELECT root_session_id FROM runs WHERE id = ?", (run_id,)).fetchone()
    if row is None or not row[0] or row[0] == caller_id:
        return
    link = mail.ensure_link(conn, run_id, caller_id, row[0], "escalation")
    mail.send(conn, caller_id=caller_id, request_id=f"{request_id}:manager-notice", link_id=link["id"], body=body)

def _close_session(conn: Any, session_id: str, by_display: str, reason_code: str) -> None:
    """Mark a session completed; the supervisor closes its terminal shortly after."""
    row = conn.execute("SELECT display_id, run_id, revision, state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None or row[3] in ("cancelled", "completed", "stopped"):
        return
    now = _now()
    with _write_tx(conn):
        conn.execute("UPDATE sessions SET state = 'completed', updated_at = ?, revision = ? WHERE id = ?",
                     (now, int(row[2]) + 1, session_id))
        _record_event(conn, at=now, run_id=str(row[1]), action="session_stopped",
                      subjects=[by_display, str(row[0])], data={"reason_code": reason_code})


def _finish_session(conn: Any, session: dict[str, Any], request_id: str, summary: str, refs: list[str]) -> dict[str, Any]:
    row = conn.execute("SELECT run_id, parent_id, state FROM sessions WHERE id = ?", (str(session["id"]),)).fetchone()
    if row is None or not row[1]:
        raise FleetError(FORBIDDEN, "forbidden")
    body = "Finished. " + summary.strip()
    if refs:
        body += "\nOutputs:\n" + "\n".join(f"- {r.strip()}" for r in refs)
    link = mail.ensure_link(conn, str(row[0]), str(session["id"]), str(row[1]), "parent")
    sent = mail.send(conn, caller_id=str(session["id"]), request_id=f"{request_id}:finish", link_id=link["id"], body=body)
    _close_session(conn, str(session["id"]), str(session["display_id"]), "finished")
    return {"message": sent.get("message"), "observed_state": "completed"}


def _complete_approved_workers(conn: Any, release_id: str, by_display: str) -> None:
    """Close workers of this release whose every assignment is reported or closed."""
    workers = conn.execute("SELECT DISTINCT worker_session_id FROM assignments WHERE release_id = ?", (release_id,)).fetchall()
    for (wid,) in workers:
        open_left = conn.execute(
            "SELECT 1 FROM assignments WHERE worker_session_id = ? AND state IN ('assigned', 'working', 'waiting')",
            (wid,)).fetchone()
        if open_left is None:
            _close_session(conn, str(wid), by_display, "result_approved")


def _require_str(args: dict[str, Any], key: str, *, max_length: int | None = None) -> str:
    return _require_non_empty_str(args.get(key), key, max_length=max_length)


def _optional_str(args: dict[str, Any], key: str) -> str | None:
    val = args.get(key)
    if val is None:
        return None
    return _require_non_empty_str(val, key)


def _require_int(
    args: dict[str, Any],
    key: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int:
    val = args.get(key)
    if type(val) is not int:
        raise FleetError(INVALID_ARGUMENT, f"{key} must be an integer")
    if minimum is not None and val < minimum:
        raise FleetError(INVALID_ARGUMENT, f"{key} must be >= {minimum}")
    if maximum is not None and val > maximum:
        raise FleetError(INVALID_ARGUMENT, f"{key} must be <= {maximum}")
    return val


def _optional_int(
    args: dict[str, Any],
    key: str,
    *,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    if args.get(key) is None:
        return None
    return _require_int(args, key, minimum=minimum, maximum=maximum)


def _resolve_run_arg(args: dict[str, Any], session: dict[str, Any]) -> str:
    run_arg = args.get("run")
    if run_arg is None:
        return str(session["run_id"])
    run_str = _require_non_empty_str(run_arg, "run")
    if run_str != session["run_id"]:
        raise FleetError(FORBIDDEN, "forbidden")
    return run_str


def _parse_version_number(
    conn: sqlite3.Connection,
    plan_id: str,
    raw_version: Any,
    *,
    field: str = "version",
) -> int:
    if type(raw_version) is int:
        if raw_version < 1:
            raise FleetError(INVALID_ARGUMENT, f"{field} must be a positive integer")
        return raw_version
    ver_str = _require_non_empty_str(raw_version, field).strip()
    if ver_str.isdigit():
        num = int(ver_str)
        if num < 1:
            raise FleetError(INVALID_ARGUMENT, f"{field} must be a positive integer")
        return num
    if ver_str.startswith("v") and ver_str[1:].isdigit():
        num = int(ver_str[1:])
        if num < 1:
            raise FleetError(INVALID_ARGUMENT, f"{field} must be a positive integer")
        return num
    row = conn.execute(
        "SELECT number FROM plan_versions WHERE id = ? AND plan_id = ?",
        (ver_str, plan_id),
    ).fetchone()
    if row is None:
        raise FleetError(INVALID_ARGUMENT, f"invalid {field}: {raw_version!r}")
    return int(row[0])


def _handle_runs(
    conn: sqlite3.Connection,
    session: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    phase = _optional_str(args, "phase")
    _optional_str(args, "cursor")
    caller_id = session["id"]
    if phase is None:
        rows = conn.execute(
            "SELECT DISTINCT r.id, r.display_id, r.mode, r.phase "
            "FROM runs r JOIN sessions s ON s.run_id = r.id "
            "WHERE s.id = ? ORDER BY r.created_at ASC, r.id ASC",
            (caller_id,),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT DISTINCT r.id, r.display_id, r.mode, r.phase "
            "FROM runs r JOIN sessions s ON s.run_id = r.id "
            "WHERE s.id = ? AND r.phase = ? ORDER BY r.created_at ASC, r.id ASC",
            (caller_id, phase),
        ).fetchall()

    runs_list = [
        {
            "id": str(r_id),
            "display_id": str(r_disp),
            "mode": str(mode),
            "phase": str(r_phase),
        }
        for r_id, r_disp, mode, r_phase in rows
    ]
    return {
        "runs": runs_list,
        "run_ids": [item["display_id"] for item in runs_list],
        "modes": {item["display_id"]: item["mode"] for item in runs_list},
        "states": {item["display_id"]: item["phase"] for item in runs_list},
        "next_cursor": None,
    }


def _handle_accounts(
    conn: sqlite3.Connection,
    args: dict[str, Any],
) -> dict[str, Any]:
    provider_filter = _optional_str(args, "provider")
    exact_model = _optional_str(args, "exact_model")
    _optional_str(args, "cursor")

    now_dt = datetime.now(timezone.utc)
    acct_rows = conn.execute(
        "SELECT a.id, a.provider, a.alias, a.eligible_models_json, a.signin_health, "
        "COALESCE(ap.is_active, 1) "
        "FROM accounts a "
        "LEFT JOIN account_profiles ap ON ap.account_id = a.id "
        "ORDER BY a.sort_order ASC, a.alias ASC"
    ).fetchall()

    matching_aliases: dict[str, dict[str, Any]] = {}
    for acct_id, provider, alias, models_json, signin_health, is_active in acct_rows:
        if provider_filter is not None and provider != provider_filter:
            continue
        eligible_models = list(json.loads(models_json)) if models_json else []
        if exact_model is not None and eligible_models and exact_model not in eligible_models:
            continue
        matching_aliases[str(alias)] = {
            "id": str(acct_id),
            "alias": str(alias),
            "provider": str(provider),
            "eligible_models": eligible_models,
            "signin_health": str(signin_health),
            "active": bool(is_active),
        }

    samples = accounts.latest_samples(conn)
    usage_windows: list[dict[str, Any]] = []
    latest_obs_by_alias: dict[str, datetime] = {}
    reset_candidates: list[datetime] = []

    for sample in samples:
        alias = str(sample["alias"])
        if alias not in matching_aliases:
            continue
        obs_dt = accounts._utc_dt(sample["observed_at"])
        prev_obs = latest_obs_by_alias.get(alias)
        if prev_obs is None or obs_dt > prev_obs:
            latest_obs_by_alias[alias] = obs_dt
        reset_at = sample.get("reset_at")
        if reset_at:
            reset_dt = accounts._utc_dt(reset_at)
            if reset_dt > now_dt:
                reset_candidates.append(reset_dt)
        usage_windows.append(
            {
                "alias": alias,
                "provider": sample["provider"],
                "active": bool(sample["active"]),
                "scope": sample["scope"],
                "used_fraction": sample["used_fraction"],
                "reset_at": reset_at,
                "source": sample["source"],
                "observed_at": sample["observed_at"],
            }
        )

    ages: dict[str, float] = {
        alias: max(0.0, (now_dt - obs_dt).total_seconds())
        for alias, obs_dt in latest_obs_by_alias.items()
    }

    bench_rows = conn.execute(
        "SELECT a.alias, b.scope, b.model, b.reason_code, b.source, b.deadline_at, b.is_estimate "
        "FROM benches b "
        "JOIN accounts a ON a.id = b.account_id "
        "WHERE b.cleared_at IS NULL "
        "ORDER BY b.deadline_at ASC, b.rowid ASC"
    ).fetchall()
    benches_by_alias: dict[str, dict[str, Any]] = {}
    for alias, scope, model, reason_code, source, deadline_at, is_estimate in bench_rows:
        alias_str = str(alias)
        if alias_str not in matching_aliases:
            continue
        if exact_model is not None and model is not None and model != exact_model:
            continue
        deadline_dt = accounts._utc_dt(deadline_at)
        if deadline_dt <= now_dt:
            continue
        reset_candidates.append(deadline_dt)
        prev = benches_by_alias.get(alias_str)
        if prev is None or deadline_dt > accounts._utc_dt(prev["deadline_at"]):
            benches_by_alias[alias_str] = {
                "alias": alias_str,
                "scope": scope,
                "model": model,
                "reason_code": reason_code,
                "source": source,
                "deadline_at": deadline_at,
                "is_estimate": bool(is_estimate),
            }

    safe_aliases = [
        {
            "alias": info["alias"],
            "provider": info["provider"],
            "active": info["active"],
            "signin_health": info["signin_health"],
            "eligible_models": info["eligible_models"],
            "benched": info["alias"] in benches_by_alias,
        }
        for info in matching_aliases.values()
    ]
    compatible_logins = [
        info["alias"]
        for info in matching_aliases.values()
        if info["active"] and info["alias"] not in benches_by_alias
    ]
    next_reset_dt = min(reset_candidates) if reset_candidates else None
    return {
        "safe_aliases": safe_aliases,
        "compatible_logins": compatible_logins,
        "usage_windows": usage_windows,
        "ages": ages,
        "bench": benches_by_alias,
        "next_reset": next_reset_dt.isoformat() if next_reset_dt is not None else None,
        "next_cursor": None,
    }


def _handle_model_question(
    conn: sqlite3.Connection,
    session: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    caller_id = str(session["id"])
    request_id = _require_str(args, "request_id", max_length=128)
    run_id = _resolve_run_arg(args, session)
    pending_start = _require_str(args, "pending_start")
    if args.get("owner_reply_ref") is not None:
        raise FleetError(
            FORBIDDEN,
            "owner reply must be recorded by the host, not via MCP",
        )
    revision = _optional_int(args, "revision", minimum=0)

    digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "pending_start": pending_start,
            "revision": revision,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="model_question",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        start_row = conn.execute(
            "SELECT id, run_id, starter_id, role, requested_model, requested_effort, "
            "model_source, backend, model, effort, state, error_code "
            "FROM starts WHERE id = ?",
            (pending_start,),
        ).fetchone()
        if start_row is None or start_row[1] != run_id:
            raise FleetError(FORBIDDEN, "forbidden")
        (
            start_id,
            _s_run_id,
            starter_id,
            s_role,
            req_model,
            req_effort,
            model_source,
            s_backend,
            s_model,
            s_effort,
            s_state,
            s_error_code,
        ) = start_row

        if session["role"] != "manager" and starter_id != caller_id:
            raise FleetError(FORBIDDEN, "forbidden")
        if s_state != "failed":
            raise FleetError(INVALID_ARGUMENT, "pending_start is not a failed start")

        q_row = conn.execute(
            "SELECT id, requested_model, requested_effort, error_code, state, "
            "owner_reply_ref, successor_request_id, revision "
            "FROM owner_questions WHERE start_id = ? ORDER BY rowid DESC LIMIT 1",
            (start_id,),
        ).fetchone()

        now = _now()
        if q_row is None:
            q_id = _new_id()
            q_error_code = str(s_error_code or "model_unavailable")
            q_req_model = req_model or s_model
            q_req_effort = req_effort or s_effort
            q_state = "open"
            q_owner_reply_ref = None
            q_successor_request_id = None
            q_rev = 1
            conn.execute(
                "INSERT INTO owner_questions(id, run_id, start_id, starter_id, "
                "requested_model, requested_effort, error_code, state, "
                "owner_reply_ref, successor_request_id, created_at, updated_at, revision) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'open', NULL, NULL, ?, ?, 1)",
                (
                    q_id,
                    run_id,
                    start_id,
                    starter_id,
                    q_req_model,
                    q_req_effort,
                    q_error_code,
                    now,
                    now,
                ),
            )
        else:
            (
                q_id,
                q_req_model,
                q_req_effort,
                q_error_code,
                q_state,
                q_owner_reply_ref,
                q_successor_request_id,
                q_rev,
            ) = q_row
            if revision is not None and int(q_rev) != revision:
                raise FleetError(
                    INVALID_ARGUMENT,
                    f"stale revision {revision}; current revision is {q_rev}",
                    details={"current_revision": int(q_rev)},
                )

        choice = models.LaunchChoice(
            role=str(s_role),
            backend=str(s_backend or "unknown"),
            model=str(q_req_model or "unknown"),
            effort=str(q_req_effort or "unknown"),
            source=str(model_source or ("named" if q_req_model else "default")),
        )
        question_payload = availability.owner_question(choice, str(q_error_code))

        result = {
            "question_id": str(q_id),
            "outstanding_question": {
                "id": str(q_id),
                "start_id": str(start_id),
                "starter_id": str(starter_id),
                "state": str(q_state),
                "text": question_payload["text"],
                "error_code": str(q_error_code),
                "revision": int(q_rev),
            },
            "original_choice": question_payload["requested"],
            "relay": caller_id != str(starter_id),
            "owner_decision": (
                {
                    "state": str(q_state),
                    "owner_reply_ref": q_owner_reply_ref,
                }
                if q_owner_reply_ref is not None or q_state != "open"
                else None
            ),
            "retry_reference": q_successor_request_id or str(q_id),
            "receipt": {
                "request_id": request_id,
                "operation": "model_question",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="model_question",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def _resolve_released_task(
    conn: sqlite3.Connection,
    run_id: str,
    released_task: str,
) -> tuple[str, str, str]:
    row = conn.execute(
        "SELECT t.task_key, pv.plan_id, pv.base_ref "
        "FROM tasks t "
        "JOIN plan_versions pv ON pv.id = t.version_id "
        "JOIN plans p ON p.id = pv.plan_id "
        "WHERE t.id = ? AND p.run_id = ?",
        (released_task, run_id),
    ).fetchone()
    if row is not None:
        return str(row[0]), str(row[1]), str(row[2])

    active_rows = conn.execute(
        "SELECT t.task_key, pv.plan_id, pv.base_ref "
        "FROM tasks t "
        "JOIN plan_versions pv ON pv.id = t.version_id "
        "JOIN releases r ON r.version_id = pv.id AND r.state = 'active' "
        "WHERE t.task_key = ? AND r.run_id = ?",
        (released_task, run_id),
    ).fetchall()
    if len(active_rows) == 1:
        row = active_rows[0]
        return str(row[0]), str(row[1]), str(row[2])
    if len(active_rows) > 1:
        raise FleetError(
            INVALID_ARGUMENT,
            f"ambiguous released_task {released_task!r}; pass the task id",
        )

    latest_rows = conn.execute(
        "SELECT t.task_key, pv.plan_id, pv.base_ref "
        "FROM tasks t "
        "JOIN plan_versions pv ON pv.id = t.version_id "
        "JOIN plans p ON p.id = pv.plan_id "
        "WHERE t.task_key = ? AND p.run_id = ? AND pv.state = 'published'",
        (released_task, run_id),
    ).fetchall()
    if len(latest_rows) == 1:
        row = latest_rows[0]
        return str(row[0]), str(row[1]), str(row[2])

    raise FleetError(
        INVALID_ARGUMENT,
        f"unknown released_task {released_task!r} in run",
    )


def _handle_assignment(
    conn: sqlite3.Connection,
    session: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    caller_id = str(session["id"])
    run_id = _resolve_run_arg(args, session)
    assignment_id = _require_str(args, "assignment")

    row = conn.execute(
        "SELECT a.id, a.release_id, a.task_id, a.worker_session_id, a.reviewer_session_id, "
        "a.round, a.base_ref, a.workspace_ref, a.state, a.revision, "
        "t.task_key, t.depends_on, t.checks, "
        "r.run_id, r.plan_id, r.version_id, r.digest, r.state, "
        "pv.number, pv.state, pv.canonical_json, "
        "w.display_id, rev.display_id "
        "FROM assignments a "
        "JOIN tasks t ON t.id = a.task_id "
        "JOIN releases r ON r.id = a.release_id "
        "JOIN plan_versions pv ON pv.id = r.version_id "
        "JOIN sessions w ON w.id = a.worker_session_id "
        "JOIN sessions rev ON rev.id = a.reviewer_session_id "
        "WHERE a.id = ?",
        (assignment_id,),
    ).fetchone()
    if row is None or row[13] != run_id:
        raise FleetError(FORBIDDEN, "forbidden")

    (
        a_id,
        release_id,
        task_id,
        worker_id,
        reviewer_id,
        round_no,
        base_ref,
        workspace_ref,
        a_state,
        a_revision,
        task_key,
        deps_json,
        checks_json,
        _r_run_id,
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

    if session["role"] != "manager" and caller_id not in (str(worker_id), str(reviewer_id)):
        raise FleetError(FORBIDDEN, "forbidden")

    raw_scope = next(
        (
            item["scope"]
            for item in json.loads(canonical_json)["task_graph"]
            if item["key"] == task_key
        ),
        None,
    )
    open_q_rows = conn.execute(
        "SELECT id, subject_ref, affected_task_refs_json, asker_id, addressee_id, state "
        "FROM questions WHERE run_id = ? AND state = 'open' ORDER BY rowid ASC",
        (run_id,),
    ).fetchall()
    outstanding_questions = []
    for q_id, subject_ref, refs_json, asker_id, addressee_id, q_state in open_q_rows:
        refs = json.loads(refs_json) if refs_json else []
        if subject_ref in (str(a_id), str(task_key)) or task_key in refs:
            outstanding_questions.append(
                {
                    "id": str(q_id),
                    "subject_ref": str(subject_ref),
                    "affected_task_refs": refs,
                    "asker_id": str(asker_id),
                    "addressee_id": str(addressee_id),
                    "state": str(q_state),
                }
            )

    return {
        "id": str(a_id),
        "release_id": str(release_id),
        "release_state": str(rel_state),
        "plan_id": str(plan_id),
        "version_id": str(version_id),
        "version": int(ver_number),
        "version_state": str(ver_state),
        "digest": str(digest),
        "task": {
            "id": str(task_id),
            "task_key": str(task_key),
            "scope": raw_scope,
        },
        "dependencies": json.loads(deps_json),
        "controls": {
            "state": str(a_state),
            "round": int(round_no),
            "revision": int(a_revision),
            "worker_session_id": str(worker_id),
            "worker_display_id": str(w_display_id),
            "reviewer_session_id": str(reviewer_id),
            "reviewer_display_id": str(rev_display_id),
        },
        "workspace": {
            "base_ref": str(base_ref),
            "workspace_ref": str(workspace_ref),
        },
        "checks": json.loads(checks_json),
        "outstanding_questions": outstanding_questions,
    }


def _handle_session_control(
    conn: sqlite3.Connection,
    session: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any]:
    caller_id = str(session["id"])
    request_id = _require_str(args, "request_id", max_length=128)
    run_id = _resolve_run_arg(args, session)
    target_session = _require_str(args, "session")
    generation = _require_int(args, "generation", minimum=0)
    action = _require_str(args, "action")
    reason_code = _require_str(args, "reason_code")
    revision = _optional_int(args, "revision", minimum=0)

    if action in ("resume", "cancel"):
        raise FleetError(CLOSED, f"session {action} is not available yet")
    if action != "stop":
        raise FleetError(INVALID_ARGUMENT, f"unknown action: {action!r}")

    digest = _input_digest(
        {
            "caller_id": caller_id,
            "run_id": run_id,
            "target_session": target_session,
            "generation": generation,
            "action": action,
            "reason_code": reason_code,
            "revision": revision,
        }
    )

    existing = _check_receipt(
        conn,
        session_id=caller_id,
        request_id=request_id,
        operation="session_control",
        digest=digest,
    )
    if existing is not None:
        return existing

    target = conn.execute(
        "SELECT id, display_id, run_id, parent_id, role, state, binding_generation, revision "
        "FROM sessions WHERE id = ?",
        (target_session,),
    ).fetchone()
    if target is None or target[2] != run_id:
        raise FleetError(FORBIDDEN, "forbidden")
    (
        t_id,
        t_display_id,
        t_run_id,
        t_parent_id,
        t_role,
        t_state,
        t_gen,
        t_rev,
    ) = target

    if session["role"] != "manager" and str(t_parent_id) != caller_id:
        raise FleetError(FORBIDDEN, "forbidden")
    if t_state in ("cancelled", "completed"):
        raise FleetError(CLOSED, "target session is closed")
    if int(t_gen) != generation:
        raise FleetError(
            INVALID_ARGUMENT,
            f"stale generation {generation}; current generation is {t_gen}",
            details={"current_generation": int(t_gen)},
        )
    if revision is not None and int(t_rev) != revision:
        raise FleetError(
            INVALID_ARGUMENT,
            f"stale revision {revision}; current revision is {t_rev}",
            details={"current_revision": int(t_rev)},
        )

    fenced = identity.fence(conn, str(t_id))
    now = _now()
    new_rev = int(fenced["revision"]) + 1
    with _write_tx(conn):
        existing_again = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="session_control",
            digest=digest,
        )
        if existing_again is not None:
            conn.rollback()
            return existing_again

        conn.execute(
            "UPDATE sessions SET state = 'stopped', updated_at = ?, revision = ? WHERE id = ?",
            (now, new_rev, t_id),
        )
        _record_event(
            conn,
            at=now,
            run_id=str(t_run_id),
            action="session_stopped",
            subjects=[str(session["display_id"]), str(t_display_id)],
            data={
                "reason_code": reason_code,
                "generation": int(fenced["generation"]),
                "revision": new_rev,
            },
        )
        result = {
            "requested_action": "stop",
            "observed_state": "stopped",
            "outstanding_effects": [],
            "session_id": str(t_id),
            "display_id": str(t_display_id),
            "generation": int(fenced["generation"]),
            "revision": new_rev,
            "receipt": {
                "request_id": request_id,
                "operation": "session_control",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="session_control",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def _map_exact_output_refs(raw: Any) -> list[dict[str, str]]:
    if not isinstance(raw, list):
        raise FleetError(INVALID_ARGUMENT, "exact_output_refs must be a list of strings")
    mapped: list[dict[str, str]] = []
    for idx, item in enumerate(raw):
        ref = _require_non_empty_str(item, f"exact_output_refs[{idx}]")
        mapped.append(
            {
                "ref": ref,
                "digest": hashlib.sha256(ref.encode("utf-8")).hexdigest(),
            }
        )
    return mapped


async def dispatch_tool(
    conn: sqlite3.Connection,
    db_lock: threading.Lock,
    *,
    tool_name: str,
    session: dict[str, Any],
    args: dict[str, Any],
) -> dict[str, Any] | None:
    """Dispatch the remaining 22 MCP fleet tools; returns None if unknown/unhandled."""
    caller_id = str(session["id"])

    if tool_name == "hordebash_open_run":
        raise FleetError(FORBIDDEN, "forbidden")

    if tool_name == "hordebash_artifact":
        ref = _require_str(args, "artifact_ref")
        report_id = ref.split(":", 1)[1] if ref.startswith("report:") else ref
        offset = int(args.get("offset") or 0)
        length = int(args.get("length") or 20000)
        with db_lock:
            row = conn.execute(
                "SELECT r.id, r.assignment_id, r.round, r.output_refs, r.checks, r.limitations, r.digest, r.state, "
                "r.worker_session_id, a.reviewer_session_id, rel.manager_session_id, rel.run_id "
                "FROM reports r JOIN assignments a ON a.id = r.assignment_id JOIN releases rel ON rel.id = r.release_id "
                "WHERE r.id = ?",
                (report_id,),
            ).fetchone()
        if row is None:
            raise FleetError(INVALID_ARGUMENT, "no such artifact")
        if caller_id not in (row[8], row[9], row[10]):
            raise FleetError(FORBIDDEN, "forbidden")
        doc = {
            "report_id": row[0], "assignment_id": row[1], "round": row[2], "state": row[7],
            "output_refs": json.loads(row[3]), "checks": json.loads(row[4]), "limitations": json.loads(row[5]),
            "digest": row[6],
        }
        text = json.dumps(doc, ensure_ascii=False, indent=1)
        end = offset + length
        return {"slice": text[offset:end], "digest": row[6], "next_offset": end if end < len(text) else None}

    if tool_name == "hordebash_runs":
        with db_lock:
            return _handle_runs(conn, session, args)

    if tool_name == "hordebash_accounts":
        with db_lock:
            return _handle_accounts(conn, args)

    if tool_name == "hordebash_model_question":
        with db_lock:
            return _handle_model_question(conn, session, args)

    if tool_name == "hordebash_publish_plan":
        run_id = _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        plan_id = _optional_str(args, "plan_id")
        predecessor = _optional_str(args, "predecessor")
        with db_lock:
            published = plans.publish_plan(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                run_id=run_id,
                spec=args.get("spec"),
                base=args.get("base"),
                task_graph=args.get("task_graph"),
                checks=args.get("checks"),
                integration_instructions=args.get("integration_instructions"),
                artifact_refs=args.get("artifact_refs"),
                plan_id=plan_id,
                predecessor=predecessor,
            )
            _notify_manager(
                conn, run_id, caller_id, request_id,
                f"Plan published: plan {published.get('plan_id')} version {published.get('version')} "
                f"(version id {published.get('version_id')}, digest {published.get('digest')}). "
                "Read it with hordebash_plan and release it with hordebash_release_plan.",
            )
            return published

    if tool_name == "hordebash_plan":
        _resolve_run_arg(args, session)
        plan_id = _require_str(args, "plan")
        _optional_str(args, "cursor")
        with db_lock:
            ver_num = (
                _parse_version_number(conn, plan_id, args["version"])
                if args.get("version") is not None
                else None
            )
            return plans.get_plan(
                conn,
                caller_id=caller_id,
                plan_id=plan_id,
                version_number=ver_num,
            )

    if tool_name == "hordebash_release_plan":
        run_id = _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        plan_id = _require_str(args, "plan")
        digest = _require_str(args, "digest")
        with db_lock:
            ver_num = _parse_version_number(
                conn, plan_id, args.get("exact_version"), field="exact_version"
            )
            return plans.release_plan(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                run_id=run_id,
                plan_id=plan_id,
                version_number=ver_num,
                digest=digest,
            )

    if tool_name == "hordebash_assign":
        run_id = _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        released_task = _require_str(args, "released_task")
        worker = _require_str(args, "worker")
        workspace_ref = _require_str(args, "workspace_ref")
        _optional_int(args, "revision", minimum=0)
        with db_lock:
            task_key, plan_id, base_ref = _resolve_released_task(
                conn, run_id, released_task
            )
            result = plans.assign(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                run_id=run_id,
                task_key=task_key,
                plan_id=plan_id,
                worker_session_id=worker,
                workspace_ref=workspace_ref,
                base_ref=base_ref,
            )
            # Tell the worker: a waiting client only wakes on mail.
            parent = conn.execute("SELECT parent_id FROM sessions WHERE id = ?", (worker,)).fetchone()
            purpose = "parent" if parent and parent[0] == caller_id else "review"
            link = mail.ensure_link(conn, run_id, caller_id, worker, purpose)
            mail.send(
                conn,
                caller_id=caller_id,
                request_id=f"{request_id}:notice",
                link_id=link["id"],
                body=(
                    f"You have a new assignment: task {task_key}, assignment id {result['assignment']['id']}. "
                    "Read it with hordebash_assignment, then do it."
                ),
            )
            return result

    if tool_name == "hordebash_assignment":
        with db_lock:
            return _handle_assignment(conn, session, args)

    if tool_name == "hordebash_run_control":
        run_id = _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        action = _require_str(args, "action")
        _require_str(args, "reason")
        revision = _require_int(args, "revision", minimum=0)
        if action == "cancel":
            raise FleetError(CLOSED, "run cancellation is not available yet")
        with db_lock:
            return plans.set_run_mode(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                run_id=run_id,
                mode=action,
                revision=revision,
            )

    if tool_name == "hordebash_thread":
        _resolve_run_arg(args, session)
        link_id = _require_str(args, "link")
        before = args.get("before")
        if before is None and args.get("cursor") is not None:
            before = _require_str(args, "cursor")
        with db_lock:
            return mail.thread(conn, caller_id=caller_id, link_id=link_id, before=before)

    if tool_name == "hordebash_inbox_next":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        message_id = _optional_str(args, "message_id")
        with db_lock:
            return mail.inbox_next(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                message_id=message_id,
            )

    if tool_name == "hordebash_inbox_ack":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        claim = _require_str(args, "claim")
        with db_lock:
            return mail.inbox_ack(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                claim_token=claim,
                ids=args.get("ids"),
                dispositions=args.get("dispositions"),
            )

    if tool_name == "hordebash_wait":
        _resolve_run_arg(args, session)
        observed_generation = _require_int(args, "observed_generation", minimum=0)
        timeout = _require_int(args, "timeout", minimum=0, maximum=50)
        deadline = time.monotonic() + float(timeout)
        while True:
            with db_lock:
                res = mail.wait_ready(
                    conn,
                    caller_id=caller_id,
                    observed_generation=observed_generation,
                )
            if res["ready"]:
                return res
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return res
            await asyncio.sleep(min(0.2, remaining))

    if tool_name == "hordebash_send":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        link_id = _require_str(args, "link")
        body = _require_str(args, "body")
        reply_id = _optional_str(args, "reply_id")
        with db_lock:
            return mail.send(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                link_id=link_id,
                body=body,
                reply_id=reply_id,
            )

    if tool_name == "hordebash_ask":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        link_id = _require_str(args, "link")
        subject_ref = _require_str(args, "subject_ref")
        question = _require_str(args, "question")
        with db_lock:
            return mail.ask(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                link_id=link_id,
                subject_ref=subject_ref,
                question=question,
                affected_task_refs=args.get("affected_task_refs"),
                evidence=args.get("evidence"),
            )

    if tool_name == "hordebash_answer":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        question_id = _require_str(args, "question")
        reply = _require_str(args, "reply")
        revision = _optional_int(args, "revision", minimum=0)
        with db_lock:
            return mail.answer(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                question_id=question_id,
                reply=reply,
                evidence=args.get("evidence"),
                revision=revision,
            )

    if tool_name == "hordebash_report":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        assignment_id = _require_str(args, "assignment")
        round_no = _require_int(args, "round", minimum=1)
        release_id = _require_str(args, "release")
        output_refs = _map_exact_output_refs(args.get("exact_output_refs"))
        with db_lock:
            return review.report(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                assignment_id=assignment_id,
                round=round_no,
                release_id=release_id,
                output_refs=output_refs,
                checks=args.get("checks"),
                limitations=args.get("limitations"),
            )

    if tool_name == "hordebash_request_changes":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        plan_version = _optional_str(args, "plan_version")
        findings = _require_str(args, "findings")
        criteria = _require_str(args, "criteria")
        with db_lock:
            return review.request_changes(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                report_ids=args.get("report_ids"),
                plan_version=plan_version,
                findings=findings,
                criteria=criteria,
            )

    if tool_name == "hordebash_approve_result":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        release_id = _require_str(args, "release")
        digest = _require_str(args, "digest")
        combined_candidate_digest = _require_str(args, "combined_candidate_digest")
        verdict = _require_str(args, "verdict")
        with db_lock:
            approved = review.approve_result(
                conn,
                caller_id=caller_id,
                request_id=request_id,
                release_id=release_id,
                digest=digest,
                report_manifest=args.get("report_manifest"),
                combined_candidate_digest=combined_candidate_digest,
                checks=args.get("checks"),
                verdict=verdict,
            )
            run_row = conn.execute("SELECT run_id FROM releases WHERE id = ?", (release_id,)).fetchone()
            _complete_approved_workers(conn, release_id, str(session["display_id"]))
            if run_row:
                _notify_manager(conn, run_row[0], caller_id, request_id,
                                f"Result approved for release {release_id} (verdict: {verdict}).")
            return approved

    if tool_name == "hordebash_finish":
        _resolve_run_arg(args, session)
        request_id = _require_str(args, "request_id", max_length=128)
        summary = _require_str(args, "summary")
        refs = args.get("output_refs") or []
        if not isinstance(refs, list) or not all(isinstance(r, str) and r.strip() for r in refs):
            raise FleetError(INVALID_ARGUMENT, "output_refs must be a list of non-empty strings")
        with db_lock:
            return _finish_session(conn, session, request_id, summary, refs)

    if tool_name == "hordebash_session_control":
        with db_lock:
            return _handle_session_control(conn, session, args)

    return None

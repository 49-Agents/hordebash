"""Automatic account rotation, limit tick pickup, and restart recovery."""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from . import tmuxctl as _fleet_tmux
from . import accounts, availability, briefs, continuity, identity, models, snapshot
from .accounts import _iso_utc, _utc_dt
from .errors import CLOSED, CONTINUITY_ERROR, INVALID_ARGUMENT, NOT_BOUND, FleetError
from .sessions import _new_id, _record_event, _require_non_empty_str, _write_tx

# Hooks for parallel modules (launcher, acp_runner) and tmux; tests may override these.
launcher: Any = None
acp_runner: Any = None
tmux: Any = _fleet_tmux

_ACP_BACKENDS = frozenset({"gemini", "deepseek"})
_LAUNCHER_BACKENDS = frozenset({"claude-code", "codex"})
_INCOMPLETE_ROTATION_STATES = ("observed", "fenced", "selecting", "resuming")
_CLOSED_SESSION_STATES = frozenset({"cancelled", "completed", "stopped"})
_LIVE_ATTEMPT_STATES = frozenset({"starting", "bound", "idle", "active"})


def _load_sibling(name: str) -> Any:
    return importlib.import_module(f"{__package__}.{name}")


def _get_launcher(override: Any = None) -> Any:
    if override is not None:
        return override
    if launcher is not None:
        return launcher
    return _load_sibling("launcher")


def _get_acp_runner(override: Any = None) -> Any:
    if override is not None:
        return override
    if acp_runner is not None:
        return acp_runner
    return _load_sibling("acp_runner")


def _rotation_dict(row: tuple[Any, ...]) -> dict[str, Any]:
    (
        rot_id,
        session_id,
        limit_event_id,
        old_account,
        new_account,
        old_generation,
        new_generation,
        state,
        reason,
        next_retry_at,
        history_mark_json,
        created_at,
        updated_at,
        revision,
    ) = row
    return {
        "id": rot_id,
        "session_id": session_id,
        "limit_event_id": limit_event_id,
        "old_account": old_account,
        "new_account": new_account,
        "old_generation": old_generation,
        "new_generation": new_generation,
        "state": state,
        "reason": reason,
        "next_retry_at": next_retry_at,
        "history_mark": json.loads(history_mark_json) if history_mark_json else None,
        "created_at": created_at,
        "updated_at": updated_at,
        "revision": revision,
    }


def _fetch_rotation(conn: sqlite3.Connection, rotation_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT id, session_id, limit_event_id, old_account, new_account, old_generation, "
        "new_generation, state, reason, next_retry_at, history_mark_json, created_at, updated_at, revision "
        "FROM rotations WHERE id = ?",
        (rotation_id,),
    ).fetchone()
    if row is None:
        raise FleetError(NOT_BOUND, f"unknown rotation: {rotation_id!r}")
    return _rotation_dict(row)


def _fetch_rotation_by_event(conn: sqlite3.Connection, event_id: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT id, session_id, limit_event_id, old_account, new_account, old_generation, "
        "new_generation, state, reason, next_retry_at, history_mark_json, created_at, updated_at, revision "
        "FROM rotations WHERE limit_event_id = ?",
        (event_id,),
    ).fetchone()
    return _rotation_dict(row) if row is not None else None


def _load_session_context(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    row = conn.execute(
        "SELECT s.id, s.display_id, s.run_id, s.parent_id, p.display_id, s.role, "
        "s.can_start, s.backend, s.model, s.effort, s.state, s.binding_generation, "
        "r.display_id, r.phase, r.base_ref "
        "FROM sessions s "
        "JOIN runs r ON r.id = s.run_id "
        "LEFT JOIN sessions p ON p.id = s.parent_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise FleetError(NOT_BOUND, f"unknown session: {session_id!r}")

    conv_row = conn.execute(
        "SELECT id, native_id, cwd, history_position, integrity_ref "
        "FROM conversations WHERE session_id = ?",
        (session_id,),
    ).fetchone()

    attempt_row = conn.execute(
        "SELECT att.id, att.attempt_number, att.binding_generation, att.account_id, "
        "att.verified_home_ref, att.process_identity, att.transport_ref, att.state, att.is_current, "
        "a.account_ref, a.alias, ap.home_path "
        "FROM attempts att "
        "LEFT JOIN accounts a ON a.id = att.account_id "
        "LEFT JOIN account_profiles ap ON ap.account_id = att.account_id "
        "WHERE att.session_id = ? "
        "ORDER BY att.is_current DESC, att.attempt_number DESC LIMIT 1",
        (session_id,),
    ).fetchone()

    return {
        "session": {
            "id": row[0],
            "display_id": row[1],
            "run_id": row[2],
            "parent_id": row[3],
            "parent_display_id": row[4],
            "role": row[5],
            "can_start": bool(row[6]),
            "backend": row[7],
            "model": row[8],
            "effort": row[9],
            "state": row[10],
            "binding_generation": row[11],
            "run_display_id": row[12],
            "run_phase": row[13],
            "base_ref": row[14],
        },
        "conversation": (
            {
                "id": conv_row[0],
                "native_id": conv_row[1],
                "cwd": conv_row[2],
                "history_position": conv_row[3],
                "integrity_ref": conv_row[4],
            }
            if conv_row is not None
            else None
        ),
        "attempt": (
            {
                "id": attempt_row[0],
                "attempt_number": attempt_row[1],
                "binding_generation": attempt_row[2],
                "account_id": attempt_row[3],
                "verified_home_ref": attempt_row[4],
                "process_identity": attempt_row[5],
                "transport_ref": attempt_row[6],
                "state": attempt_row[7],
                "is_current": bool(attempt_row[8]),
                "account_ref": attempt_row[9],
                "alias": attempt_row[10],
                "home_path": attempt_row[11],
            }
            if attempt_row is not None
            else None
        ),
    }


def _resolve_account_info(
    conn: sqlite3.Connection,
    settings: Any,
    account_ref: str | None,
) -> tuple[str | None, str | None]:
    """Return (alias, home_path) for *account_ref* using DB profiles and settings."""
    if not account_ref:
        return None, None
    row = conn.execute(
        "SELECT a.alias, ap.home_path "
        "FROM accounts a "
        "LEFT JOIN account_profiles ap ON ap.account_id = a.id "
        "WHERE a.account_ref = ?",
        (account_ref,),
    ).fetchone()
    alias = row[0] if row is not None else None
    home_path = row[1] if row is not None else None
    for acct in getattr(settings, "accounts", ()):
        if acct.ref == account_ref:
            if alias is None:
                alias = acct.alias
            if home_path is None:
                home_path = acct.home
            break
    return alias, home_path


def _parse_tmux_target(transport_ref: str | None) -> tuple[str | None, str | None]:
    if not transport_ref or not isinstance(transport_ref, str):
        return None, None
    text = transport_ref.strip()
    if not text:
        return None, None
    if text.startswith("{"):
        try:
            obj = json.loads(text)
        except ValueError:
            return None, None
        if isinstance(obj, dict):
            target = obj.get("tmux") or obj.get("session")
            socket = obj.get("socket")
            return (str(target), str(socket) if socket else None) if target else (None, None)
        return None, None
    if text.startswith(("acp:", "pid:")):
        return None, None
    if text.startswith("tmux:"):
        return text[5:] or None, None
    parts = text.split(":")
    if len(parts) >= 2 and parts[0] and parts[1]:
        return parts[1], parts[0]  # launcher form socket:session[:pane]
    return text, None


def _attempt_writer_alive(
    attempt: dict[str, Any] | None,
    session_info: dict[str, Any],
    *,
    tmux_mod: Any,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> bool:
    if attempt is None:
        return False
    if is_alive_fn is not None:
        return bool(is_alive_fn(attempt, session_info))
    tmux_session, socket = _parse_tmux_target(attempt.get("transport_ref"))
    if tmux_session is not None:
        if not tmux_mod.alive(tmux_session, socket=socket):
            return False
        try:
            tmux_mod.verify_destination(
                tmux_session,
                session_info["id"],
                session_info["run_id"],
                session_info["role"],
                socket=socket,
                require_existing=True,
            )
            return True
        except RuntimeError:
            return False
    return False


def _stop_verified_attempt(
    attempt: dict[str, Any] | None,
    session_info: dict[str, Any],
    *,
    tmux_mod: Any,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
) -> bool:
    """Kill only the verified tmux target or runner of *attempt*; return True if safely stopped."""
    if attempt is None:
        return True
    if stop_runner_fn is not None:
        result = stop_runner_fn(attempt, session_info)
        return True if result is None else bool(result)
    tmux_session, socket = _parse_tmux_target(attempt.get("transport_ref"))
    if tmux_session is None:
        return True
    if not tmux_mod.alive(tmux_session, socket=socket):
        return True
    try:
        tmux_mod.stop_owned(
            tmux_session,
            agent_id=session_info["id"],
            run_id=session_info["run_id"],
            role=session_info["role"],
            socket=socket,
        )
    except RuntimeError as exc:
        if "idle shell" in str(exc).lower():
            return True
        return False
    return not tmux_mod.alive(tmux_session, socket=socket)


def _retire_attempt(conn: sqlite3.Connection, attempt_id: str, now_iso: str, reason: str) -> None:
    with _write_tx(conn):
        conn.execute(
            "UPDATE attempts SET is_current = 0, state = 'stopped', ended_at = COALESCE(ended_at, ?), "
            "end_reason = COALESCE(end_reason, ?), updated_at = ?, revision = revision + 1 "
            "WHERE id = ? AND is_current = 1",
            (now_iso, reason, now_iso, attempt_id),
        )


def _update_rotation(
    conn: sqlite3.Connection,
    rotation_id: str,
    now_iso: str,
    **fields: Any,
) -> dict[str, Any]:
    assignments = ["updated_at = ?", "revision = revision + 1"]
    params: list[Any] = [now_iso]
    for key, value in fields.items():
        assignments.append(f"{key} = ?")
        params.append(value)
    params.append(rotation_id)
    with _write_tx(conn):
        conn.execute(
            f"UPDATE rotations SET {', '.join(assignments)} WHERE id = ?",
            params,
        )
    return _fetch_rotation(conn, rotation_id)


def _mark_history(
    backend: str,
    old_home: str | None,
    conversation: dict[str, Any] | None,
) -> continuity.HistoryMark | None:
    if backend not in _LAUNCHER_BACKENDS or conversation is None:
        return None
    native_id = conversation.get("native_id")
    if not native_id:
        return None
    if not old_home:
        raise FleetError(CONTINUITY_ERROR, "missing source home for history mark", details={"reason": "missing"})
    if backend == "codex":
        path = continuity.codex_rollout(old_home, native_id)
        return continuity.mark(path, old_home)
    cwd = conversation.get("cwd")
    if not cwd:
        raise FleetError(CONTINUITY_ERROR, "missing cwd for Claude transcript mark", details={"reason": "missing"})
    path = continuity.claude_transcript(old_home, cwd, native_id)
    return continuity.mark(path, old_home)


def _carry_and_verify(
    backend: str,
    old_home: str | None,
    new_home: str | None,
    conversation: dict[str, Any] | None,
    history_mark: continuity.HistoryMark | None,
    *,
    same_account: bool,
) -> None:
    if backend not in _LAUNCHER_BACKENDS or conversation is None:
        return
    native_id = conversation.get("native_id")
    if not native_id:
        return
    if not new_home:
        raise FleetError(CONTINUITY_ERROR, "missing destination home for carry", details={"reason": "missing"})

    if backend == "codex":
        if not same_account:
            if not old_home:
                raise FleetError(CONTINUITY_ERROR, "missing source home for codex carry", details={"reason": "missing"})
            continuity.codex_carry(old_home, new_home, native_id)
        target_path = continuity.codex_rollout(new_home, native_id)
    else:
        cwd = conversation.get("cwd")
        if not cwd:
            raise FleetError(CONTINUITY_ERROR, "missing cwd for Claude carry", details={"reason": "missing"})
        if not same_account:
            if not old_home:
                raise FleetError(CONTINUITY_ERROR, "missing source home for Claude carry", details={"reason": "missing"})
            continuity.claude_carry(old_home, new_home, cwd, native_id)
        target_path = continuity.claude_transcript(new_home, cwd, native_id)

    if history_mark is not None:
        continuity.check_prefix(history_mark, target_path)


def _is_continuity_refusal(exc_or_result: Any) -> bool:
    if isinstance(exc_or_result, FleetError):
        return exc_or_result.code == CONTINUITY_ERROR
    if isinstance(exc_or_result, BaseException):
        parts = [
            str(exc_or_result),
            str(getattr(exc_or_result, "stderr", "") or ""),
            str(getattr(exc_or_result, "stdout", "") or ""),
            str(getattr(exc_or_result, "output", "") or ""),
        ]
        lowered = " ".join(parts).lower()
        return "started with another account" in lowered or "continuity_error" in lowered
    if isinstance(exc_or_result, dict):
        if exc_or_result.get("code") == CONTINUITY_ERROR:
            return True
        text = " ".join(
            str(exc_or_result.get(k, "") or "")
            for k in ("error", "stderr", "message", "reason")
        ).lower()
        return "started with another account" in text or "continuity_error" in text
    return False


def _extract_resume_limit_payload(
    backend: str,
    exc_or_result: Any,
    settings: Any,
    session_id: str,
) -> Any | None:
    limit_file = Path(os.path.expanduser(settings.fleet_dir)) / "limits" / f"{session_id}.json"
    if limit_file.is_file():
        try:
            data = json.loads(limit_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        try:
            limit_file.unlink()
        except OSError:
            pass
        if isinstance(data, dict):
            return data.get("payload", data)

    if isinstance(exc_or_result, BaseException):
        if getattr(exc_or_result, "returncode", None) == 75:
            return {"code": "QUOTA", "message": str(exc_or_result) or "usage limit"}
        for candidate in (
            getattr(exc_or_result, "stderr", None),
            getattr(exc_or_result, "stdout", None),
            getattr(exc_or_result, "output", None),
            str(exc_or_result),
        ):
            if candidate and availability.classify_error(backend, str(candidate)) == "usage_limit":
                return str(candidate)
    elif isinstance(exc_or_result, dict):
        if exc_or_result.get("returncode") == 75:
            return exc_or_result.get("payload", exc_or_result)
        if availability.classify_error(backend, exc_or_result) == "usage_limit":
            return exc_or_result
    return None


def _resolve_acp_workspace(conn: sqlite3.Connection, session_info: dict[str, Any], conversation: dict[str, Any] | None) -> str:
    if conversation and conversation.get("cwd"):
        return str(conversation["cwd"])
    row = conn.execute(
        "SELECT workspace_ref FROM assignments WHERE worker_session_id = ? "
        "AND state NOT IN ('superseded', 'closed') ORDER BY rowid DESC LIMIT 1",
        (session_info["id"],),
    ).fetchone()
    if row is not None and row[0]:
        return str(row[0])
    return str(session_info["base_ref"])


def _deserialize_mark(raw_json: str | None) -> continuity.HistoryMark | None:
    if not raw_json:
        return None
    data = json.loads(raw_json)
    return continuity.HistoryMark(
        path_rel=data["path_rel"],
        size=data["size"],
        sha256=data["sha256"],
        lines=data["lines"],
    )


def _advance_rotation(
    conn: sqlite3.Connection,
    settings: Any,
    rotation_id: str,
    *,
    now_dt: datetime,
    is_recover: bool,
    probe_fn: Callable[[Any, models.LaunchChoice], availability.Availability] = availability.probe,
    launcher_mod: Any = None,
    acp_mod: Any = None,
    tmux_mod: Any = None,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> dict[str, Any]:
    now_iso = _iso_utc(now_dt)
    rot = _fetch_rotation(conn, rotation_id)
    if rot["state"] in ("continued", "failed"):
        return rot

    ctx = _load_session_context(conn, rot["session_id"])
    session_info = ctx["session"]
    conversation = ctx["conversation"]
    attempt = ctx["attempt"]
    backend = session_info["backend"]

    if session_info["state"] in _CLOSED_SESSION_STATES or session_info["run_phase"] != "open":
        return _update_rotation(conn, rotation_id, now_iso, state="failed", reason="closed")

    tmux_impl = tmux_mod if tmux_mod is not None else tmux

    if rot["state"] == "observed":
        fenced = identity.fence(conn, session_info["id"])
        rot = _update_rotation(
            conn,
            rotation_id,
            now_iso,
            state="fenced",
            new_generation=fenced["generation"],
        )

    target_gen = rot["new_generation"] or session_info["binding_generation"]
    if attempt is not None and attempt["is_current"]:
        if attempt["binding_generation"] >= target_gen:
            if is_recover and _attempt_writer_alive(
                attempt, session_info, tmux_mod=tmux_impl, is_alive_fn=is_alive_fn
            ):
                new_ref = rot["new_account"] or attempt["account_ref"]
                old_alias, _ = _resolve_account_info(conn, settings, rot["old_account"])
                new_alias, _ = _resolve_account_info(conn, settings, new_ref)
                with _write_tx(conn):
                    conn.execute(
                        "UPDATE rotations SET state = 'continued', new_account = ?, next_retry_at = NULL, "
                        "reason = NULL, updated_at = ?, revision = revision + 1 WHERE id = ?",
                        (new_ref, now_iso, rotation_id),
                    )
                    _record_event(
                        conn,
                        at=now_iso,
                        run_id=session_info["run_id"],
                        action="account_switched",
                        subjects=[session_info["display_id"]],
                        data={
                            "from_account": old_alias or rot["old_account"],
                            "to_account": new_alias or new_ref,
                            "retained_changes": True,
                        },
                    )
                return _fetch_rotation(conn, rotation_id)
            _retire_attempt(conn, attempt["id"], now_iso, "crashed")
        else:
            if not _stop_verified_attempt(
                attempt, session_info, tmux_mod=tmux_impl, stop_runner_fn=stop_runner_fn
            ):
                return rot
            _retire_attempt(conn, attempt["id"], now_iso, "usage_limit")

    old_ref = rot["old_account"]
    old_alias, old_home = _resolve_account_info(conn, settings, old_ref)

    saved_mark_raw = conn.execute(
        "SELECT history_mark_json FROM rotations WHERE id = ?",
        (rotation_id,),
    ).fetchone()[0]
    history_mark = _deserialize_mark(saved_mark_raw)

    if history_mark is None:
        try:
            history_mark = _mark_history(backend, old_home, conversation)
        except FleetError as exc:
            if exc.code == CONTINUITY_ERROR:
                return _update_rotation(
                    conn, rotation_id, now_iso, state="failed", reason="continuity_error"
                )
            raise
        if history_mark is not None:
            mark_json = json.dumps(
                {
                    "path_rel": history_mark.path_rel,
                    "size": history_mark.size,
                    "sha256": history_mark.sha256,
                    "lines": history_mark.lines,
                },
                sort_keys=True,
                separators=(",", ":"),
            )
            rot = _update_rotation(conn, rotation_id, now_iso, history_mark_json=mark_json)

    choice = models.resolve(session_info["role"], session_info["model"], session_info["effort"])
    prompt = briefs.render(
        session_info["role"],
        can_start=session_info["can_start"],
        run_display=session_info["run_display_id"],
        session_display=session_info["display_id"],
        parent_display=session_info["parent_display_id"],
        model_label=snapshot.label_for(session_info["model"]),
        effort=session_info["effort"],
        event="rotation",
    )

    provider_accounts = [a for a in getattr(settings, "accounts", ()) if a.provider == backend]
    max_tries = max(len(provider_accounts) + 1, 2)

    for try_idx in range(max_tries):
        sticky_ref = rot["new_account"] if rot["state"] == "resuming" and try_idx == 0 else None
        if rot["state"] != "selecting":
            rot = _update_rotation(conn, rotation_id, now_iso, state="selecting")

        selected = accounts.select_account(
            conn,
            choice,
            current_ref=sticky_ref,
            now=now_dt,
            probe_fn=probe_fn,
            run_id=session_info.get("run_id"),
        )
        if "account" not in selected:
            if selected.get("result") == "model_unavailable":
                return _update_rotation(
                    conn, rotation_id, now_iso, state="failed", reason="model_unavailable"
                )
            reset_dt = accounts.next_reset(conn, choice, now=now_dt)
            next_retry = _iso_utc(reset_dt) if reset_dt is not None else selected.get("next_reset")
            return _update_rotation(
                conn,
                rotation_id,
                now_iso,
                state="waiting_for_usage",
                new_account=None,
                next_retry_at=next_retry,
            )

        new_ref = selected["account"]
        new_alias, new_home = _resolve_account_info(conn, settings, new_ref)
        rot = _update_rotation(
            conn,
            rotation_id,
            now_iso,
            state="resuming",
            new_account=new_ref,
            next_retry_at=None,
        )

        try:
            _carry_and_verify(
                backend,
                old_home,
                new_home,
                conversation,
                history_mark,
                same_account=(new_ref == old_ref),
            )
        except FleetError as exc:
            if exc.code == CONTINUITY_ERROR:
                return _update_rotation(
                    conn, rotation_id, now_iso, state="failed", reason="continuity_error"
                )
            raise

        resume_outcome: Any = None
        resume_exc: BaseException | None = None
        try:
            if backend in _LAUNCHER_BACKENDS:
                mod = _get_launcher(launcher_mod)
                resume_outcome = mod.resume(
                    conn,
                    settings,
                    session_info["id"],
                    account_ref=new_ref,
                    prompt=prompt,
                )
            elif backend in _ACP_BACKENDS:
                mod = _get_acp_runner(acp_mod)
                workspace = _resolve_acp_workspace(conn, session_info, conversation)
                resume_outcome = mod.start_acp_session(
                    conn,
                    settings,
                    session_info["id"],
                    workspace,
                    prompt,
                )
            else:
                raise FleetError(INVALID_ARGUMENT, f"unsupported backend for rotation: {backend!r}")
        except BaseException as exc:
            resume_exc = exc

        err_obj = resume_exc if resume_exc is not None else resume_outcome
        if _is_continuity_refusal(err_obj):
            return _update_rotation(
                conn, rotation_id, now_iso, state="failed", reason="continuity_error"
            )

        limit_payload = _extract_resume_limit_payload(backend, err_obj, settings, session_info["id"])
        if limit_payload is not None:
            accounts.record_limit(
                conn,
                account_ref=new_ref,
                event_id=f"{rot['limit_event_id']}:retry:{try_idx}:{new_ref}",
                payload=limit_payload,
                backend=backend,
                now=now_dt,
                run_id=session_info["run_id"],
            )
            continue

        if resume_exc is not None:
            raise resume_exc

        with _write_tx(conn):
            conn.execute(
                "UPDATE rotations SET state = 'continued', new_account = ?, next_retry_at = NULL, "
                "reason = NULL, updated_at = ?, revision = revision + 1 WHERE id = ?",
                (new_ref, now_iso, rotation_id),
            )
            _record_event(
                conn,
                at=now_iso,
                run_id=session_info["run_id"],
                action="account_switched",
                subjects=[session_info["display_id"]],
                data={
                    "from_account": old_alias or old_ref,
                    "to_account": new_alias or new_ref,
                    "retained_changes": True,
                },
            )
        return _fetch_rotation(conn, rotation_id)

    reset_dt = accounts.next_reset(conn, choice, now=now_dt)
    next_retry = _iso_utc(reset_dt) if reset_dt is not None else None
    return _update_rotation(
        conn,
        rotation_id,
        now_iso,
        state="waiting_for_usage",
        new_account=None,
        next_retry_at=next_retry,
    )


def on_limit(
    conn: sqlite3.Connection,
    settings: Any,
    *,
    session_id: str,
    event_id: str,
    payload: dict[str, Any] | str,
    now: datetime | str | None = None,
    probe_fn: Callable[[Any, models.LaunchChoice], availability.Availability] = availability.probe,
    launcher_mod: Any = None,
    acp_mod: Any = None,
    tmux_mod: Any = None,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> dict[str, Any] | None:
    """Handle a usage limit event: bench account, create rotation, fence, and continue on next login."""
    _require_non_empty_str(session_id, "session_id")
    _require_non_empty_str(event_id, "event_id")
    now_dt = _utc_dt(now)
    now_iso = _iso_utc(now_dt)

    existing = _fetch_rotation_by_event(conn, event_id)
    if existing is not None:
        return existing

    ctx = _load_session_context(conn, session_id)
    session_info = ctx["session"]
    attempt = ctx["attempt"]
    if session_info["state"] in _CLOSED_SESSION_STATES or session_info["run_phase"] != "open":
        raise FleetError(CLOSED, "session is closed")

    backend = session_info["backend"]
    if availability.classify_error(backend, payload) != "usage_limit":
        return None

    old_account_ref = attempt["account_ref"] if attempt is not None else None
    if not old_account_ref:
        raise FleetError(NOT_BOUND, "session attempt has no bound account")

    bench = accounts.record_limit(
        conn,
        account_ref=old_account_ref,
        event_id=event_id,
        payload=payload,
        backend=backend,
        now=now_dt,
        run_id=session_info["run_id"],
    )
    if bench is None:
        return None

    old_generation = session_info["binding_generation"]
    rot_id = _new_id()
    with _write_tx(conn):
        cur = conn.execute(
            "INSERT OR IGNORE INTO rotations(id, session_id, limit_event_id, old_account, "
            "new_account, old_generation, new_generation, state, reason, next_retry_at, "
            "history_mark_json, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, NULL, ?, NULL, 'observed', NULL, NULL, NULL, ?, ?, 1)",
            (rot_id, session_id, event_id, old_account_ref, old_generation, now_iso, now_iso),
        )
        inserted = cur.rowcount == 1

    if not inserted:
        dup = _fetch_rotation_by_event(conn, event_id)
        if dup is not None:
            return dup

    fenced = identity.fence(conn, session_id)
    _update_rotation(
        conn,
        rot_id,
        now_iso,
        state="fenced",
        new_generation=fenced["generation"],
    )

    return _advance_rotation(
        conn,
        settings,
        rot_id,
        now_dt=now_dt,
        is_recover=False,
        probe_fn=probe_fn,
        launcher_mod=launcher_mod,
        acp_mod=acp_mod,
        tmux_mod=tmux_mod,
        stop_runner_fn=stop_runner_fn,
        is_alive_fn=is_alive_fn,
    )


def _pickup_acp_limit_files(
    conn: sqlite3.Connection,
    settings: Any,
    *,
    now_dt: datetime,
    probe_fn: Callable[[Any, models.LaunchChoice], availability.Availability],
    launcher_mod: Any,
    acp_mod: Any,
    tmux_mod: Any,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None,
) -> list[dict[str, Any]]:
    limits_dir = Path(os.path.expanduser(settings.fleet_dir)) / "limits"
    if not limits_dir.is_dir():
        return []

    picked: list[dict[str, Any]] = []
    for path in sorted(limits_dir.glob("*.json")):
        if not path.is_file():
            continue
        try:
            raw_bytes = path.read_bytes()
            data = json.loads(raw_bytes.decode("utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue

        session_id = data.get("session_id") or path.stem
        if not isinstance(session_id, str) or not session_id.strip():
            continue

        event_id = data.get("event_id")
        if not isinstance(event_id, str) or not event_id.strip():
            digest = hashlib.sha256(raw_bytes).hexdigest()[:16]
            event_id = f"acp-limit-{session_id}-{digest}"

        payload = data["payload"] if "payload" in data else data
        try:
            res = on_limit(
                conn,
                settings,
                session_id=session_id,
                event_id=event_id,
                payload=payload,
                now=now_dt,
                probe_fn=probe_fn,
                launcher_mod=launcher_mod,
                acp_mod=acp_mod,
                tmux_mod=tmux_mod,
                stop_runner_fn=stop_runner_fn,
                is_alive_fn=is_alive_fn,
            )
        except FleetError as exc:
            if exc.code in (NOT_BOUND, CLOSED):
                try:
                    path.unlink()
                except OSError:
                    pass
                continue
            raise

        try:
            path.unlink()
        except OSError:
            pass
        if res is not None:
            picked.append(res)
    return picked


def tick(
    conn: sqlite3.Connection,
    settings: Any,
    now: datetime | str | None = None,
    *,
    probe_fn: Callable[[Any, models.LaunchChoice], availability.Availability] = availability.probe,
    launcher_mod: Any = None,
    acp_mod: Any = None,
    tmux_mod: Any = None,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Pick up ACP limit files and retry waiting_for_usage rotations whose reset time passed."""
    now_dt = _utc_dt(now)

    picked = _pickup_acp_limit_files(
        conn,
        settings,
        now_dt=now_dt,
        probe_fn=probe_fn,
        launcher_mod=launcher_mod,
        acp_mod=acp_mod,
        tmux_mod=tmux_mod,
        stop_runner_fn=stop_runner_fn,
        is_alive_fn=is_alive_fn,
    )

    accounts.release_expired(conn, now=now_dt)

    rows = conn.execute(
        "SELECT id, next_retry_at FROM rotations "
        "WHERE state = 'waiting_for_usage' ORDER BY created_at ASC, rowid ASC"
    ).fetchall()

    retried: list[dict[str, Any]] = []
    for rot_id, next_retry_at in rows:
        if next_retry_at is not None and _utc_dt(next_retry_at) > now_dt:
            continue
        res = _advance_rotation(
            conn,
            settings,
            rot_id,
            now_dt=now_dt,
            is_recover=False,
            probe_fn=probe_fn,
            launcher_mod=launcher_mod,
            acp_mod=acp_mod,
            tmux_mod=tmux_mod,
            stop_runner_fn=stop_runner_fn,
            is_alive_fn=is_alive_fn,
        )
        retried.append(res)

    return {"picked_up": picked, "retried": retried}


def recover(
    conn: sqlite3.Connection,
    settings: Any,
    now: datetime | str | None = None,
    *,
    probe_fn: Callable[[Any, models.LaunchChoice], availability.Availability] = availability.probe,
    launcher_mod: Any = None,
    acp_mod: Any = None,
    tmux_mod: Any = None,
    stop_runner_fn: Callable[[dict[str, Any], dict[str, Any]], Any] | None = None,
    is_alive_fn: Callable[[dict[str, Any], dict[str, Any]], bool] | None = None,
) -> list[dict[str, Any]]:
    """Finish rotations left incomplete across a service restart without starting a second writer."""
    now_dt = _utc_dt(now)
    placeholders = ",".join("?" for _ in _INCOMPLETE_ROTATION_STATES)
    rows = conn.execute(
        f"SELECT id FROM rotations WHERE state IN ({placeholders}) "
        "ORDER BY created_at ASC, rowid ASC",
        _INCOMPLETE_ROTATION_STATES,
    ).fetchall()

    recovered: list[dict[str, Any]] = []
    for (rot_id,) in rows:
        res = _advance_rotation(
            conn,
            settings,
            rot_id,
            now_dt=now_dt,
            is_recover=True,
            probe_fn=probe_fn,
            launcher_mod=launcher_mod,
            acp_mod=acp_mod,
            tmux_mod=tmux_mod,
            stop_runner_fn=stop_runner_fn,
            is_alive_fn=is_alive_fn,
        )
        recovered.append(res)
    return recovered

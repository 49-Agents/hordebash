"""Fleet worker reports, change requests, combined result approval, and run closure."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from . import mail, plans
from .errors import (
    CLOSED,
    FORBIDDEN,
    INCOMPLETE_RESULT,
    INVALID_ARGUMENT,
    NOT_BOUND,
    RELEASE_REQUIRED,
    STALE_RELEASE,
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

_CLOSED_SESSION_STATES = frozenset({"cancelled", "completed"})


def _canonical_json(value: Any, field: str) -> str:
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    except TypeError as exc:
        raise FleetError(INVALID_ARGUMENT, f"{field} must be JSON-serializable") from exc


def _validate_output_refs(output_refs: Any) -> list[dict[str, str]]:
    if not isinstance(output_refs, list):
        raise FleetError(INVALID_ARGUMENT, "output_refs must be a list")
    cleaned: list[dict[str, str]] = []
    for idx, item in enumerate(output_refs):
        if not isinstance(item, dict) or set(item.keys()) != {"ref", "digest"}:
            raise FleetError(
                INVALID_ARGUMENT,
                f"output_refs[{idx}] must contain exactly ref and digest",
            )
        ref = _require_non_empty_str(item["ref"], f"output_refs[{idx}].ref")
        digest = _require_non_empty_str(item["digest"], f"output_refs[{idx}].digest")
        mail._reject_credentials(ref, f"output_refs[{idx}].ref")
        mail._reject_credentials(digest, f"output_refs[{idx}].digest")
        cleaned.append({"ref": ref, "digest": digest})
    return cleaned


def _validate_checks(checks: Any) -> tuple[list[Any], str]:
    if not isinstance(checks, list):
        raise FleetError(INVALID_ARGUMENT, "checks must be a list")
    checks_json = _canonical_json(checks, "checks")
    mail._reject_credentials(checks_json, "checks")
    return checks, checks_json


def _validate_limitations(limitations: Any) -> str:
    if not isinstance(limitations, (str, list, dict)):
        raise FleetError(INVALID_ARGUMENT, "limitations must be a string, list, or dict")
    limitations_json = _canonical_json(limitations, "limitations")
    mail._reject_credentials(limitations_json, "limitations")
    return limitations_json


def _validate_report_manifest(report_manifest: Any) -> list[dict[str, str]]:
    if not isinstance(report_manifest, list):
        raise FleetError(INVALID_ARGUMENT, "report_manifest must be a list")
    cleaned: list[dict[str, str]] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(report_manifest):
        if not isinstance(item, dict) or set(item.keys()) != {"report_id", "digest"}:
            raise FleetError(
                INVALID_ARGUMENT,
                f"report_manifest[{idx}] must contain exactly report_id and digest",
            )
        report_id = _require_non_empty_str(
            item["report_id"], f"report_manifest[{idx}].report_id"
        )
        digest = _require_non_empty_str(item["digest"], f"report_manifest[{idx}].digest")
        if report_id in seen_ids:
            raise FleetError(
                INVALID_ARGUMENT,
                f"duplicate report_id in report_manifest: {report_id!r}",
            )
        seen_ids.add(report_id)
        cleaned.append({"report_id": report_id, "digest": digest})
    return cleaned


def _send_review_notice(
    conn: sqlite3.Connection,
    *,
    run_id: str,
    sender_id: str,
    recipient_id: str,
    recipient_display_id: str,
    purpose: str,
    payload: dict[str, Any],
    created_at: str,
) -> dict[str, Any]:
    link = mail.ensure_link(conn, run_id, sender_id, recipient_id, purpose)
    body = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    msg_id = _new_id()
    cur = conn.execute(
        "INSERT INTO messages(id, run_id, link_id, sender_id, recipient_id, kind, body, reply_to, created_at) "
        "VALUES (?, ?, ?, ?, ?, 'message', ?, NULL, ?)",
        (msg_id, run_id, link["id"], sender_id, recipient_id, body, created_at),
    )
    seq = int(cur.lastrowid)
    wake_gen = mail._bump_recipient_wake(conn, recipient_id)
    return {
        "message_id": msg_id,
        "seq": seq,
        "link_id": link["id"],
        "purpose": purpose,
        "recipient_id": recipient_id,
        "recipient_display_id": recipient_display_id,
        "queued_wake": {
            "recipient_id": recipient_id,
            "generation": wake_gen,
            "hint_pending": True,
        },
    }


def report(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    assignment_id: str,
    round: int,
    release_id: str,
    output_refs: list[dict[str, str]],
    checks: list[Any],
    limitations: str | list[Any] | dict[str, Any],
) -> dict[str, Any]:
    """Submit a frozen worker report for an active assignment round and notify the reviewer."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "assignment_id": assignment_id,
            "round": round,
            "release_id": release_id,
            "output_refs": output_refs,
            "checks": checks,
            "limitations": limitations,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="report",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(assignment_id, "assignment_id")
        if type(round) is not int or round < 1:
            raise FleetError(INVALID_ARGUMENT, "round must be a positive integer")
        _require_non_empty_str(release_id, "release_id")
        cleaned_refs = _validate_output_refs(output_refs)
        cleaned_checks, checks_json = _validate_checks(checks)
        limitations_json = _validate_limitations(limitations)

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, _c_role, _c_state = caller

        asgn_row = conn.execute(
            "SELECT a.id, a.release_id, a.task_id, a.worker_session_id, a.reviewer_session_id, "
            "a.round, a.state, a.revision, r.run_id, r.plan_id, r.version_id, t.task_key, "
            "rev.display_id "
            "FROM assignments a "
            "JOIN releases r ON r.id = a.release_id "
            "JOIN tasks t ON t.id = a.task_id "
            "JOIN sessions rev ON rev.id = a.reviewer_session_id "
            "WHERE a.id = ?",
            (assignment_id,),
        ).fetchone()
        if asgn_row is None or asgn_row[8] != c_run_id or asgn_row[3] != c_id:
            raise FleetError(FORBIDDEN, "forbidden")

        (
            _a_id,
            a_release_id,
            task_id,
            _w_id,
            reviewer_id,
            a_round,
            a_state,
            a_revision,
            run_id,
            plan_id,
            version_id,
            task_key,
            rev_display_id,
        ) = asgn_row

        plans.check_can_build(conn, assignment_id)

        if release_id != a_release_id:
            rel_row = conn.execute(
                "SELECT plan_id FROM releases WHERE id = ?",
                (release_id,),
            ).fetchone()
            if rel_row is not None and rel_row[0] == plan_id:
                raise FleetError(
                    STALE_RELEASE,
                    "release_id does not match the assignment's active release",
                )
            raise FleetError(
                INVALID_ARGUMENT,
                "release_id does not match the assignment's release",
            )

        if round != a_round:
            raise FleetError(
                INVALID_ARGUMENT,
                f"round {round} does not match assignment current round {a_round}",
                details={"current_round": a_round},
            )

        if a_state == "reported":
            raise FleetError(
                INVALID_ARGUMENT,
                f"assignment already has a submitted report for round {a_round}",
            )
        dup_report = conn.execute(
            "SELECT id FROM reports WHERE assignment_id = ? AND round = ?",
            (assignment_id, round),
        ).fetchone()
        if dup_report is not None:
            raise FleetError(
                INVALID_ARGUMENT,
                f"report already exists for assignment {assignment_id!r} round {round}",
            )

        report_payload = {
            "assignment_id": assignment_id,
            "round": round,
            "release_id": release_id,
            "worker_session_id": c_id,
            "output_refs": cleaned_refs,
            "checks": cleaned_checks,
            "limitations": limitations,
        }
        report_digest = hashlib.sha256(
            _canonical_json(report_payload, "report").encode("utf-8")
        ).hexdigest()
        output_refs_json = _canonical_json(cleaned_refs, "output_refs")

        now = _now()
        report_id = _new_id()
        conn.execute(
            "INSERT INTO reports(id, assignment_id, round, release_id, worker_session_id, "
            "output_refs, checks, limitations, digest, state, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'current', ?)",
            (
                report_id,
                assignment_id,
                round,
                release_id,
                c_id,
                output_refs_json,
                checks_json,
                limitations_json,
                report_digest,
                now,
            ),
        )
        new_revision = a_revision + 1
        conn.execute(
            "UPDATE assignments SET state = 'reported', updated_at = ?, revision = ? "
            "WHERE id = ? AND revision = ?",
            (now, new_revision, assignment_id, a_revision),
        )

        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="report_submitted",
            subjects=[c_display_id, rev_display_id],
            data={
                "plan_id": plan_id,
                "version_id": version_id,
                "release_id": release_id,
                "task_id": task_id,
                "task_key": task_key,
                "assignment_id": assignment_id,
                "report_id": report_id,
                "round": round,
                "digest": report_digest,
            },
        )

        notice = _send_review_notice(
            conn,
            run_id=run_id,
            sender_id=c_id,
            recipient_id=reviewer_id,
            recipient_display_id=rev_display_id,
            purpose="review",
            payload={
                "type": "report_submitted",
                "report_id": report_id,
                "assignment_id": assignment_id,
                "release_id": release_id,
                "plan_id": plan_id,
                "version_id": version_id,
                "task_id": task_id,
                "task_key": task_key,
                "round": round,
                "digest": report_digest,
            },
            created_at=now,
        )

        result = {
            "report": {
                "id": report_id,
                "assignment_id": assignment_id,
                "round": round,
                "release_id": release_id,
                "worker_session_id": c_id,
                "output_refs": cleaned_refs,
                "checks": cleaned_checks,
                "limitations": limitations,
                "digest": report_digest,
                "state": "current",
                "created_at": now,
            },
            "digest": report_digest,
            "notice": notice,
            "assignment_state": "reported",
            "assignment_revision": new_revision,
            "receipt": {
                "request_id": request_id,
                "operation": "report",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="report",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def request_changes(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    report_ids: list[str] | tuple[str, ...] | None = None,
    plan_version: str | None = None,
    findings: str,
    criteria: str,
) -> dict[str, Any]:
    """Request worker revisions (authoring planner on reports) or plan revisions (Manager on plan_version)."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    report_ids_list = list(report_ids) if isinstance(report_ids, (list, tuple)) else report_ids
    digest = _input_digest(
        {
            "caller_id": caller_id,
            "report_ids": report_ids_list,
            "plan_version": plan_version,
            "findings": findings,
            "criteria": criteria,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="request_changes",
            digest=digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(findings, "findings")
        _require_non_empty_str(criteria, "criteria")
        mail._reject_credentials(findings, "findings")
        mail._reject_credentials(criteria, "criteria")

        if (report_ids is None) == (plan_version is None):
            raise FleetError(
                INVALID_ARGUMENT,
                "exactly one of report_ids or plan_version must be provided",
            )

        if report_ids is not None:
            if not isinstance(report_ids_list, list) or not report_ids_list:
                raise FleetError(
                    INVALID_ARGUMENT, "report_ids must be a non-empty list of report IDs"
                )
            seen: set[str] = set()
            for rid in report_ids_list:
                _require_non_empty_str(rid, "report_ids[]")
                if rid in seen:
                    raise FleetError(INVALID_ARGUMENT, "report_ids must not contain duplicates")
                seen.add(rid)
        if plan_version is not None:
            _require_non_empty_str(plan_version, "plan_version")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        run_row = conn.execute(
            "SELECT phase FROM runs WHERE id = ?",
            (c_run_id,),
        ).fetchone()
        if run_row is None or run_row[0] != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")

        now = _now()

        if plan_version is not None:
            if c_role != "manager":
                raise FleetError(FORBIDDEN, "forbidden")
            pv_row = conn.execute(
                "SELECT pv.id, pv.plan_id, pv.number, pv.digest, pv.state, "
                "p.run_id, p.author_session_id, a.display_id "
                "FROM plan_versions pv "
                "JOIN plans p ON p.id = pv.plan_id "
                "JOIN sessions a ON a.id = p.author_session_id "
                "WHERE pv.id = ?",
                (plan_version,),
            ).fetchone()
            if pv_row is None or pv_row[5] != c_run_id:
                raise FleetError(FORBIDDEN, "forbidden")

            pv_id, plan_id, pv_number, pv_digest, pv_state, _p_run, author_id, author_display_id = pv_row
            if pv_state != "published":
                raise FleetError(STALE_RELEASE, "plan version is superseded")

            notice = _send_review_notice(
                conn,
                run_id=c_run_id,
                sender_id=c_id,
                recipient_id=author_id,
                recipient_display_id=author_display_id,
                purpose="publication",
                payload={
                    "type": "plan_revision_requested",
                    "plan_id": plan_id,
                    "version_id": pv_id,
                    "version": pv_number,
                    "digest": pv_digest,
                    "findings": findings,
                    "criteria": criteria,
                },
                created_at=now,
            )
            _record_event(
                conn,
                at=now,
                run_id=c_run_id,
                action="changes_requested",
                subjects=[c_display_id, author_display_id],
                data={
                    "target": "plan_version",
                    "plan_id": plan_id,
                    "version_id": pv_id,
                    "version": pv_number,
                },
            )
            result = {
                "revision_request": {
                    "plan_id": plan_id,
                    "version_id": pv_id,
                    "version": pv_number,
                    "digest": pv_digest,
                    "author_session_id": author_id,
                },
                "affected_task_rounds": [],
                "invalidated_evidence": [],
                "notices": [notice],
                "receipt": {
                    "request_id": request_id,
                    "operation": "request_changes",
                    "input_digest": digest,
                },
            }
            _store_receipt(
                conn,
                session_id=c_id,
                request_id=request_id,
                operation="request_changes",
                digest=digest,
                result=result,
                created_at=now,
            )
            return result

        # Worker report corrections by the authoring planner.
        if c_role != "planner":
            raise FleetError(FORBIDDEN, "forbidden")

        targets: list[dict[str, Any]] = []
        for rp_id in report_ids_list:
            row = conn.execute(
                "SELECT rp.id, rp.assignment_id, rp.round, rp.release_id, rp.worker_session_id, "
                "rp.state, a.reviewer_session_id, a.round, a.state, a.revision, a.task_id, "
                "r.run_id, r.plan_id, r.version_id, pv.number, t.task_key, w.display_id "
                "FROM reports rp "
                "JOIN assignments a ON a.id = rp.assignment_id "
                "JOIN releases r ON r.id = rp.release_id "
                "JOIN plan_versions pv ON pv.id = r.version_id "
                "JOIN tasks t ON t.id = a.task_id "
                "JOIN sessions w ON w.id = rp.worker_session_id "
                "WHERE rp.id = ?",
                (rp_id,),
            ).fetchone()
            if row is None or row[11] != c_run_id or row[6] != c_id:
                raise FleetError(FORBIDDEN, "forbidden")
            targets.append(
                {
                    "report_id": row[0],
                    "assignment_id": row[1],
                    "report_round": row[2],
                    "release_id": row[3],
                    "worker_id": row[4],
                    "report_state": row[5],
                    "assignment_round": row[7],
                    "assignment_state": row[8],
                    "assignment_revision": row[9],
                    "task_id": row[10],
                    "plan_id": row[12],
                    "version_id": row[13],
                    "version": row[14],
                    "task_key": row[15],
                    "worker_display_id": row[16],
                }
            )

        for item in targets:
            plans.check_can_build(conn, item["assignment_id"])
            if (
                item["report_state"] != "current"
                or item["report_round"] != item["assignment_round"]
            ):
                raise FleetError(
                    INVALID_ARGUMENT,
                    f"report {item['report_id']!r} is not current",
                )
            if item["assignment_state"] != "reported":
                raise FleetError(
                    INVALID_ARGUMENT,
                    f"assignment {item['assignment_id']!r} is not in reported state",
                )

        affected_task_rounds: list[dict[str, Any]] = []
        invalidated_evidence: list[str] = []
        notices: list[dict[str, Any]] = []
        subjects: list[str] = [c_display_id]
        seen_subjects: set[str] = {c_display_id}

        for item in targets:
            new_round = item["assignment_round"] + 1
            new_rev = item["assignment_revision"] + 1
            conn.execute(
                "UPDATE reports SET state = 'superseded' WHERE id = ? AND state = 'current'",
                (item["report_id"],),
            )
            conn.execute(
                "UPDATE assignments SET round = ?, state = 'assigned', updated_at = ?, revision = ? "
                "WHERE id = ? AND revision = ?",
                (new_round, now, new_rev, item["assignment_id"], item["assignment_revision"]),
            )
            invalidated_evidence.append(item["report_id"])
            affected_task_rounds.append(
                {
                    "assignment_id": item["assignment_id"],
                    "task_id": item["task_id"],
                    "task_key": item["task_key"],
                    "previous_round": item["assignment_round"],
                    "round": new_round,
                    "revision": new_rev,
                }
            )
            notices.append(
                _send_review_notice(
                    conn,
                    run_id=c_run_id,
                    sender_id=c_id,
                    recipient_id=item["worker_id"],
                    recipient_display_id=item["worker_display_id"],
                    purpose="review",
                    payload={
                        "type": "changes_requested",
                        "report_id": item["report_id"],
                        "assignment_id": item["assignment_id"],
                        "release_id": item["release_id"],
                        "plan_id": item["plan_id"],
                        "version_id": item["version_id"],
                        "task_id": item["task_id"],
                        "task_key": item["task_key"],
                        "previous_round": item["assignment_round"],
                        "new_round": new_round,
                        "findings": findings,
                        "criteria": criteria,
                    },
                    created_at=now,
                )
            )
            if item["worker_display_id"] not in seen_subjects:
                seen_subjects.add(item["worker_display_id"])
                subjects.append(item["worker_display_id"])

        _record_event(
            conn,
            at=now,
            run_id=c_run_id,
            action="changes_requested",
            subjects=subjects,
            data={
                "target": "reports",
                "report_ids": invalidated_evidence,
                "assignment_ids": [item["assignment_id"] for item in targets],
                "task_keys": [item["task_key"] for item in targets],
                "rounds": [entry["round"] for entry in affected_task_rounds],
            },
        )

        result = {
            "revision_request": None,
            "affected_task_rounds": affected_task_rounds,
            "invalidated_evidence": invalidated_evidence,
            "notices": notices,
            "receipt": {
                "request_id": request_id,
                "operation": "request_changes",
                "input_digest": digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="request_changes",
            digest=digest,
            result=result,
            created_at=now,
        )
        return result


def approve_result(
    conn: sqlite3.Connection,
    *,
    caller_id: str,
    request_id: str,
    release_id: str,
    digest: str,
    report_manifest: list[dict[str, str]],
    combined_candidate_digest: str,
    checks: list[Any],
    verdict: str,
) -> dict[str, Any]:
    """Approve and close a release's combined result as the authoring planner."""
    _require_non_empty_str(caller_id, "caller_id")
    _require_non_empty_str(request_id, "request_id", max_length=128)
    req_digest = _input_digest(
        {
            "caller_id": caller_id,
            "release_id": release_id,
            "digest": digest,
            "report_manifest": report_manifest,
            "combined_candidate_digest": combined_candidate_digest,
            "checks": checks,
            "verdict": verdict,
        }
    )

    with _write_tx(conn):
        existing = _check_receipt(
            conn,
            session_id=caller_id,
            request_id=request_id,
            operation="approve_result",
            digest=req_digest,
        )
        if existing is not None:
            conn.rollback()
            return existing

        _require_non_empty_str(release_id, "release_id")
        _require_non_empty_str(digest, "digest")
        cleaned_manifest = _validate_report_manifest(report_manifest)
        _require_non_empty_str(combined_candidate_digest, "combined_candidate_digest")
        cleaned_checks, checks_json = _validate_checks(checks)
        _require_non_empty_str(verdict, "verdict")
        mail._reject_credentials(verdict, "verdict")

        caller = conn.execute(
            "SELECT id, display_id, run_id, role, state FROM sessions WHERE id = ?",
            (caller_id,),
        ).fetchone()
        if caller is None:
            raise FleetError(NOT_BOUND, "caller session is not bound")
        c_id, c_display_id, c_run_id, c_role, c_state = caller

        rel_row = conn.execute(
            "SELECT r.id, r.run_id, r.plan_id, r.version_id, r.digest, r.manager_session_id, "
            "r.state, p.author_session_id, pv.number, pv.state, rn.phase, rn.mode, m.display_id "
            "FROM releases r "
            "JOIN plans p ON p.id = r.plan_id "
            "JOIN plan_versions pv ON pv.id = r.version_id "
            "JOIN runs rn ON rn.id = r.run_id "
            "JOIN sessions m ON m.id = r.manager_session_id "
            "WHERE r.id = ?",
            (release_id,),
        ).fetchone()
        if (
            rel_row is None
            or rel_row[1] != c_run_id
            or c_role != "planner"
            or c_id != rel_row[7]
        ):
            raise FleetError(FORBIDDEN, "forbidden")

        (
            _r_id,
            run_id,
            plan_id,
            version_id,
            r_digest,
            manager_id,
            r_state,
            _author_id,
            pv_number,
            pv_state,
            run_phase,
            run_mode,
            m_display_id,
        ) = rel_row

        if run_phase != "open" or c_state in _CLOSED_SESSION_STATES:
            raise FleetError(CLOSED, "run or caller session is closed")
        if run_mode != "build":
            raise FleetError(
                RELEASE_REQUIRED,
                "plan-only run cannot approve build results",
                details={"reason": "plan_only_run"},
            )

        existing_result = conn.execute(
            "SELECT id FROM results WHERE release_id = ?",
            (release_id,),
        ).fetchone()
        if existing_result is not None:
            raise FleetError(CLOSED, "release already has an approved result")

        latest_ver = conn.execute(
            "SELECT id, state FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
            (plan_id,),
        ).fetchone()
        if (
            r_state != "active"
            or pv_state != "published"
            or latest_ver is None
            or latest_ver[0] != version_id
            or latest_ver[1] != "published"
            or digest != r_digest
        ):
            raise FleetError(
                STALE_RELEASE,
                "release is not the active release of the current plan version",
            )

        task_rows = conn.execute(
            "SELECT id, task_key FROM tasks WHERE version_id = ? ORDER BY rowid ASC",
            (version_id,),
        ).fetchall()

        expected_reports: dict[str, str] = {}
        assignments_to_close: list[dict[str, Any]] = []
        for task_id, task_key in task_rows:
            asgn = conn.execute(
                "SELECT a.id, a.round, a.state, a.worker_session_id, a.revision, w.display_id "
                "FROM assignments a "
                "JOIN sessions w ON w.id = a.worker_session_id "
                "WHERE a.task_id = ? AND a.release_id = ? AND a.state NOT IN ('superseded', 'closed')",
                (task_id, release_id),
            ).fetchone()
            if asgn is None or asgn[2] != "reported":
                raise FleetError(
                    INCOMPLETE_RESULT,
                    f"task {task_key!r} does not have a current reported assignment",
                )
            a_id, a_round, _a_state, worker_id, a_rev, w_display_id = asgn
            rp_row = conn.execute(
                "SELECT id, digest FROM reports "
                "WHERE assignment_id = ? AND round = ? AND state = 'current'",
                (a_id, a_round),
            ).fetchone()
            if rp_row is None:
                raise FleetError(
                    INCOMPLETE_RESULT,
                    f"task {task_key!r} is missing a current report for round {a_round}",
                )
            expected_reports[rp_row[0]] = rp_row[1]
            assignments_to_close.append(
                {
                    "assignment_id": a_id,
                    "task_id": task_id,
                    "task_key": task_key,
                    "worker_id": worker_id,
                    "worker_display_id": w_display_id,
                    "revision": a_rev,
                }
            )

        provided_reports = {item["report_id"]: item["digest"] for item in cleaned_manifest}
        if provided_reports != expected_reports:
            raise FleetError(
                INCOMPLETE_RESULT,
                "report_manifest does not match the current reports for all tasks of this version",
            )

        now = _now()
        result_id = _new_id()
        manifest_json = _canonical_json(cleaned_manifest, "report_manifest")
        conn.execute(
            "INSERT INTO results(id, release_id, planner_session_id, report_manifest, "
            "combined_candidate_digest, checks, verdict, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                result_id,
                release_id,
                c_id,
                manifest_json,
                combined_candidate_digest,
                checks_json,
                verdict,
                now,
            ),
        )

        closed_assignment_ids: list[str] = []
        terminal_task_ids: list[str] = []
        tasks_by_worker: dict[str, dict[str, Any]] = {}
        for item in assignments_to_close:
            conn.execute(
                "UPDATE assignments SET state = 'closed', updated_at = ?, revision = ? "
                "WHERE id = ? AND revision = ?",
                (now, item["revision"] + 1, item["assignment_id"], item["revision"]),
            )
            closed_assignment_ids.append(item["assignment_id"])
            terminal_task_ids.append(item["task_id"])
            w_entry = tasks_by_worker.setdefault(
                item["worker_id"],
                {
                    "worker_id": item["worker_id"],
                    "worker_display_id": item["worker_display_id"],
                    "task_ids": [],
                    "assignment_ids": [],
                },
            )
            w_entry["task_ids"].append(item["task_id"])
            w_entry["assignment_ids"].append(item["assignment_id"])

        worker_notices: list[dict[str, Any]] = []
        subjects: list[str] = [c_display_id, m_display_id]
        seen_subjects: set[str] = {c_display_id, m_display_id}

        for w_entry in tasks_by_worker.values():
            worker_notices.append(
                _send_review_notice(
                    conn,
                    run_id=run_id,
                    sender_id=c_id,
                    recipient_id=w_entry["worker_id"],
                    recipient_display_id=w_entry["worker_display_id"],
                    purpose="review",
                    payload={
                        "type": "result_approved",
                        "result_id": result_id,
                        "release_id": release_id,
                        "plan_id": plan_id,
                        "version_id": version_id,
                        "version": pv_number,
                        "combined_candidate_digest": combined_candidate_digest,
                        "verdict": verdict,
                        "task_ids": w_entry["task_ids"],
                        "assignment_ids": w_entry["assignment_ids"],
                    },
                    created_at=now,
                )
            )
            if w_entry["worker_display_id"] not in seen_subjects:
                seen_subjects.add(w_entry["worker_display_id"])
                subjects.append(w_entry["worker_display_id"])

        notice_to_m = _send_review_notice(
            conn,
            run_id=run_id,
            sender_id=c_id,
            recipient_id=manager_id,
            recipient_display_id=m_display_id,
            purpose="publication",
            payload={
                "type": "result_approved",
                "result_id": result_id,
                "release_id": release_id,
                "plan_id": plan_id,
                "version_id": version_id,
                "version": pv_number,
                "digest": r_digest,
                "combined_candidate_digest": combined_candidate_digest,
                "verdict": verdict,
                "terminal_task_ids": terminal_task_ids,
            },
            created_at=now,
        )

        _record_event(
            conn,
            at=now,
            run_id=run_id,
            action="result_approved",
            subjects=subjects,
            data={
                "plan_id": plan_id,
                "version_id": version_id,
                "version": pv_number,
                "release_id": release_id,
                "result_id": result_id,
                "digest": r_digest,
                "combined_candidate_digest": combined_candidate_digest,
                "closed_assignments": len(closed_assignment_ids),
                "report_count": len(cleaned_manifest),
            },
        )

        result = {
            "closed_result": {
                "id": result_id,
                "release_id": release_id,
                "plan_id": plan_id,
                "version_id": version_id,
                "version": pv_number,
                "digest": r_digest,
                "planner_session_id": c_id,
                "report_manifest": cleaned_manifest,
                "combined_candidate_digest": combined_candidate_digest,
                "checks": cleaned_checks,
                "verdict": verdict,
                "created_at": now,
            },
            "terminal_task_ids": terminal_task_ids,
            "closed_assignment_ids": closed_assignment_ids,
            "notice_to_m": notice_to_m,
            "worker_notices": worker_notices,
            "receipt": {
                "request_id": request_id,
                "operation": "approve_result",
                "input_digest": req_digest,
            },
        }
        _store_receipt(
            conn,
            session_id=c_id,
            request_id=request_id,
            operation="approve_result",
            digest=req_digest,
            result=result,
            created_at=now,
        )
        return result


def run_settled(conn: sqlite3.Connection, run_id: str) -> bool:
    """Return True when every plan of run_id is delivered (plan-only) or approved and no assignment is open."""
    _require_non_empty_str(run_id, "run_id")

    with mail._read_tx(conn):
        run_row = conn.execute(
            "SELECT mode, phase FROM runs WHERE id = ?",
            (run_id,),
        ).fetchone()
        if run_row is None:
            raise FleetError(INVALID_ARGUMENT, f"unknown run_id: {run_id!r}")
        mode, phase = run_row
        if phase == "cancelled":
            return False

        open_assignment = conn.execute(
            "SELECT 1 FROM assignments a "
            "JOIN releases r ON r.id = a.release_id "
            "WHERE r.run_id = ? AND a.state NOT IN ('superseded', 'closed') "
            "LIMIT 1",
            (run_id,),
        ).fetchone()
        if open_assignment is not None:
            return False

        plan_rows = conn.execute(
            "SELECT id FROM plans WHERE run_id = ?",
            (run_id,),
        ).fetchall()
        if not plan_rows:
            return False

        for (plan_id,) in plan_rows:
            latest_ver = conn.execute(
                "SELECT id, state FROM plan_versions WHERE plan_id = ? ORDER BY number DESC LIMIT 1",
                (plan_id,),
            ).fetchone()
            if latest_ver is None or latest_ver[1] != "published":
                return False
            version_id = latest_ver[0]

            if mode == "plan":
                active_rel = conn.execute(
                    "SELECT id FROM releases WHERE plan_id = ? AND state = 'active'",
                    (plan_id,),
                ).fetchone()
                if active_rel is not None:
                    has_res = conn.execute(
                        "SELECT 1 FROM results WHERE release_id = ?",
                        (active_rel[0],),
                    ).fetchone()
                    if has_res is None:
                        return False
            else:
                active_rel = conn.execute(
                    "SELECT id FROM releases WHERE plan_id = ? AND version_id = ? AND state = 'active'",
                    (plan_id, version_id),
                ).fetchone()
                if active_rel is None:
                    return False
                has_res = conn.execute(
                    "SELECT 1 FROM results WHERE release_id = ?",
                    (active_rel[0],),
                ).fetchone()
                if has_res is None:
                    return False

        return True

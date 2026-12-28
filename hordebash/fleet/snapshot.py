"""Safe tailnet-facing fleet snapshot schema, validator, publisher, and store builder."""
from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
MAX_EVENTS_PER_RUN = 20

MODEL_LABELS: dict[str, str] = {
    "gpt-6.3-astra": "Astra 6.3",
    "gpt-6.1-terra": "Terra 6.1",
    "gpt-6.1-sol": "Sol 6.1",
    "gpt-6-luna": "Luna 6",
    "claude-opus-5-6": "Opus 5.6",
    "claude-opus-5-5": "Opus 5.5",
    "claude-sonnet-5-6": "Sonnet 5.6",
    "claude-sonnet-5-5": "Sonnet 5.5",
    "claude-haiku-5-5": "Haiku 5.5",
    "gemini-4-hydrogen": "Hydrogen 4",
    "gemini-4-neon": "Neon 4",
    "gemini-4-carbon": "Carbon 4",
    "deepseek-harness": "DeepSeek",
}

_VALID_MODEL_LABELS = frozenset(MODEL_LABELS.values()) | {"unknown"}

_RUN_ID_RE = re.compile(r"^R[0-9]{2,}$")
_SESSION_ID_RE = re.compile(r"^[MPW][0-9]{2,}$")
_ACCOUNT_ALIAS_RE = re.compile(r"^[A-Z][0-9]{2,}$")
_DISPLAY_ID_RE = re.compile(r"^[A-Z][0-9]{2,}$")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_ISO_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")

_TOP_KEYS = frozenset({
    "schema",
    "generation",
    "observed_at",
    "published_at",
    "complete",
    "runs",
    "sessions",
    "accounts",
    "events",
})
_RUN_KEYS = frozenset({
    "id",
    "mode",
    "phase",
    "plan",
    "version",
    "release",
    "reviewer",
    "counts",
    "last_event_at",
})
_COUNT_KEYS = frozenset({"sessions", "active", "in_review", "on_hold"})
_SESSION_KEYS = frozenset({
    "id",
    "run",
    "parent",
    "role",
    "can_start",
    "reviewer",
    "attempt",
    "client",
    "model",
    "selection",
    "effort",
    "model_status",
    "account",
    "workflow",
    "runtime",
    "active_at",
    "heartbeat_at",
})
_ACCOUNT_KEYS = frozenset({
    "alias",
    "email",
    "provider",
    "availability",
    "active_turns",
    "bench_reason",
    "bench_until",
    "estimate",
    "windows",
    "sample_source",
    "sample_age_s",
})
_WINDOW_KEYS = frozenset({"scope", "used", "resets_at"})
_EVENT_KEYS = frozenset({
    "seq",
    "at",
    "run",
    "action",
    "subjects",
    "from_account",
    "to_account",
    "retained_changes",
    "version",
    "round",
})

RUN_MODES = frozenset({"build", "plan"})
RUN_PHASES = frozenset({"open", "building", "review", "complete", "cancelled"})
RUN_RELEASES = frozenset({"none", "released", "superseded"})
SESSION_ROLES = frozenset({"manager", "planner", "worker"})
CLIENTS = frozenset({"claude-code", "codex", "gemini", "deepseek"})
MODEL_SELECTIONS = frozenset({"default", "named"})
EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max", "unknown"})
MODEL_STATUSES = frozenset({"requested", "confirmed"})
WORKFLOW_STATES = frozenset({
    "waiting_for_release",
    "planning",
    "working",
    "question_pending",
    "reviewing",
    "in_review",
    "approved",
    "rotating",
    "continued",
    "waiting_for_usage",
    "disconnected",
    "idle",
})
RUNTIME_STATES = frozenset({"active", "idle", "stopped", "unknown"})
ACCOUNT_AVAILABILITIES = frozenset({"available", "benched", "waiting", "unknown"})
BENCH_REASONS = frozenset({"usage_limit", "auth_required"})
WINDOW_SCOPES = frozenset({"5h", "weekly", "daily", "monthly"})
SAMPLE_SOURCES = frozenset({"app_server", "client_event", "readiness", "none"})
EVENT_ACTIONS = frozenset({
    "run_opened",
    "session_started",
    "start_switch_changed",
    "plan_published",
    "plan_released",
    "task_assigned",
    "report_submitted",
    "changes_requested",
    "result_approved",
    "account_benched",
    "account_switched",
    "question_asked",
    "question_answered",
    "session_stopped",
})

_SKIPPED_EVENT_ACTIONS = frozenset({
    "plan_superseded",
    "run_mode_changed",
    "session_bound",
    "binding_fenced",
})

_EVENT_ACTION_MAP: dict[str, str | None] = {
    **{action: action for action in EVENT_ACTIONS},
    **{action: None for action in _SKIPPED_EVENT_ACTIONS},
}

_SOURCE_TABLES = ("runs", "sessions", "accounts", "benches", "samples", "events")


def label_for(model_id: str | None) -> str:
    """Return the safe display label for a catalog model id, or 'unknown'."""
    if not isinstance(model_id, str):
        return "unknown"
    return MODEL_LABELS.get(model_id, "unknown")


def is_email(val: Any) -> bool:
    return isinstance(val, str) and len(val) <= 120 and _EMAIL_RE.fullmatch(val) is not None


def _require_dict(obj: Any, where: str) -> dict[str, Any]:
    if not isinstance(obj, dict):
        raise ValueError(f"{where}: expected object")
    return obj


def _require_keys(obj: dict[str, Any], expected: frozenset[str], where: str) -> None:
    keys = set(obj.keys())
    missing = expected - keys
    if missing:
        raise ValueError(f"{where}: missing keys: {sorted(missing)}")
    extra = keys - expected
    if extra:
        raise ValueError(f"{where}: unexpected keys: {sorted(extra)}")


def _require_bool(val: Any, where: str) -> bool:
    if type(val) is not bool:
        raise ValueError(f"{where}: expected boolean")
    return val


def _require_nonneg_int(val: Any, where: str) -> int:
    if type(val) is not int or val < 0:
        raise ValueError(f"{where}: expected non-negative integer")
    return val


def _require_pattern(val: Any, pattern: re.Pattern[str], where: str) -> str:
    if not isinstance(val, str) or not pattern.match(val):
        raise ValueError(f"{where}: invalid format")
    return val


def _require_enum(val: Any, allowed: frozenset[str], where: str) -> str:
    if not isinstance(val, str) or val not in allowed:
        raise ValueError(f"{where}: invalid enum value")
    return val


def _require_iso_utc(val: Any, where: str) -> str:
    if not isinstance(val, str) or not _ISO_UTC_RE.match(val):
        raise ValueError(f"{where}: expected ISO UTC time YYYY-MM-DDTHH:MM:SSZ")
    try:
        datetime.strptime(val, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError as exc:
        raise ValueError(f"{where}: invalid calendar timestamp") from exc
    return val


def _require_nullable_iso_utc(val: Any, where: str) -> str | None:
    if val is None:
        return None
    return _require_iso_utc(val, where)


def validate(doc: Any) -> None:
    """Validate a snapshot document against SNAPSHOT-FORMAT.md; raise ValueError on error."""
    root = _require_dict(doc, "snapshot")
    _require_keys(root, _TOP_KEYS, "snapshot")

    if type(root["schema"]) is not int or root["schema"] != SCHEMA_VERSION:
        raise ValueError("snapshot.schema: must equal 1")
    _require_nonneg_int(root["generation"], "snapshot.generation")
    _require_iso_utc(root["observed_at"], "snapshot.observed_at")
    _require_iso_utc(root["published_at"], "snapshot.published_at")
    _require_bool(root["complete"], "snapshot.complete")

    for list_key in ("runs", "sessions", "accounts", "events"):
        if not isinstance(root[list_key], list):
            raise ValueError(f"snapshot.{list_key}: expected array")

    run_ids: set[str] = set()
    run_reviewers: list[tuple[str, str, str]] = []
    for idx, raw_run in enumerate(root["runs"]):
        where = f"runs[{idx}]"
        run = _require_dict(raw_run, where)
        _require_keys(run, _RUN_KEYS, where)
        rid = _require_pattern(run["id"], _RUN_ID_RE, f"{where}.id")
        if rid in run_ids:
            raise ValueError(f"{where}.id: duplicate run id {rid}")
        run_ids.add(rid)
        _require_enum(run["mode"], RUN_MODES, f"{where}.mode")
        _require_enum(run["phase"], RUN_PHASES, f"{where}.phase")
        if run["plan"] is not None:
            _require_nonneg_int(run["plan"], f"{where}.plan")
        if run["version"] is not None:
            _require_nonneg_int(run["version"], f"{where}.version")
        _require_enum(run["release"], RUN_RELEASES, f"{where}.release")
        if run["reviewer"] is not None:
            rev = _require_pattern(run["reviewer"], _SESSION_ID_RE, f"{where}.reviewer")
            run_reviewers.append((where, rid, rev))
        counts = _require_dict(run["counts"], f"{where}.counts")
        _require_keys(counts, _COUNT_KEYS, f"{where}.counts")
        for ck in _COUNT_KEYS:
            _require_nonneg_int(counts[ck], f"{where}.counts.{ck}")
        _require_nullable_iso_utc(run["last_event_at"], f"{where}.last_event_at")

    account_aliases: set[str] = set()
    for idx, raw_acct in enumerate(root["accounts"]):
        where = f"accounts[{idx}]"
        acct = _require_dict(raw_acct, where)
        _require_keys(acct, _ACCOUNT_KEYS, where)
        alias = _require_pattern(acct["alias"], _ACCOUNT_ALIAS_RE, f"{where}.alias")
        if alias in account_aliases:
            raise ValueError(f"{where}.alias: duplicate account alias {alias}")
        account_aliases.add(alias)
        if acct["email"] is not None and not is_email(acct["email"]):
            raise ValueError(f"{where}.email: invalid format")
        _require_enum(acct["provider"], CLIENTS, f"{where}.provider")
        _require_enum(acct["availability"], ACCOUNT_AVAILABILITIES, f"{where}.availability")
        _require_nonneg_int(acct["active_turns"], f"{where}.active_turns")
        if acct["bench_reason"] is not None:
            _require_enum(acct["bench_reason"], BENCH_REASONS, f"{where}.bench_reason")
        _require_nullable_iso_utc(acct["bench_until"], f"{where}.bench_until")
        _require_bool(acct["estimate"], f"{where}.estimate")
        if not isinstance(acct["windows"], list):
            raise ValueError(f"{where}.windows: expected array")
        for widx, raw_win in enumerate(acct["windows"]):
            w_where = f"{where}.windows[{widx}]"
            win = _require_dict(raw_win, w_where)
            _require_keys(win, _WINDOW_KEYS, w_where)
            _require_enum(win["scope"], WINDOW_SCOPES, f"{w_where}.scope")
            used = win["used"]
            if used is not None:
                if type(used) not in (int, float) or not math.isfinite(used) or used < 0.0 or used > 1.0:
                    raise ValueError(f"{w_where}.used: expected number in 0..1")
            _require_nullable_iso_utc(win["resets_at"], f"{w_where}.resets_at")
        _require_enum(acct["sample_source"], SAMPLE_SOURCES, f"{where}.sample_source")
        if acct["sample_age_s"] is not None:
            _require_nonneg_int(acct["sample_age_s"], f"{where}.sample_age_s")

    session_run: dict[str, str] = {}
    session_parents: list[tuple[str, str, str, str]] = []
    session_reviewers: list[tuple[str, str, str]] = []
    parent_of: dict[str, str | None] = {}
    for idx, raw_sess in enumerate(root["sessions"]):
        where = f"sessions[{idx}]"
        sess = _require_dict(raw_sess, where)
        _require_keys(sess, _SESSION_KEYS, where)
        sid = _require_pattern(sess["id"], _SESSION_ID_RE, f"{where}.id")
        if sid in session_run:
            raise ValueError(f"{where}.id: duplicate session id {sid}")
        srun = _require_pattern(sess["run"], _RUN_ID_RE, f"{where}.run")
        if srun not in run_ids:
            raise ValueError(f"{where}.run: unknown run {srun}")
        session_run[sid] = srun

        parent = sess["parent"]
        if parent is not None:
            parent = _require_pattern(parent, _SESSION_ID_RE, f"{where}.parent")
            if parent == sid:
                raise ValueError(f"{where}.parent: session cannot be its own parent")
            session_parents.append((where, sid, srun, parent))
        parent_of[sid] = parent

        _require_enum(sess["role"], SESSION_ROLES, f"{where}.role")
        _require_bool(sess["can_start"], f"{where}.can_start")
        if sess["reviewer"] is not None:
            rev = _require_pattern(sess["reviewer"], _SESSION_ID_RE, f"{where}.reviewer")
            session_reviewers.append((where, srun, rev))
        _require_nonneg_int(sess["attempt"], f"{where}.attempt")
        _require_enum(sess["client"], CLIENTS, f"{where}.client")
        _require_enum(sess["model"], _VALID_MODEL_LABELS, f"{where}.model")
        _require_enum(sess["selection"], MODEL_SELECTIONS, f"{where}.selection")
        _require_enum(sess["effort"], EFFORTS, f"{where}.effort")
        _require_enum(sess["model_status"], MODEL_STATUSES, f"{where}.model_status")
        if sess["account"] is not None:
            acct_ref = _require_pattern(sess["account"], _ACCOUNT_ALIAS_RE, f"{where}.account")
            if acct_ref not in account_aliases:
                raise ValueError(f"{where}.account: unknown account alias {acct_ref}")
        _require_enum(sess["workflow"], WORKFLOW_STATES, f"{where}.workflow")
        _require_enum(sess["runtime"], RUNTIME_STATES, f"{where}.runtime")
        _require_nullable_iso_utc(sess["active_at"], f"{where}.active_at")
        _require_nullable_iso_utc(sess["heartbeat_at"], f"{where}.heartbeat_at")

    for where, rid, rev in run_reviewers:
        if rev not in session_run or session_run[rev] != rid:
            raise ValueError(f"{where}.reviewer: session {rev} not in run {rid}")
    for where, _sid, srun, parent in session_parents:
        if parent not in session_run or session_run[parent] != srun:
            raise ValueError(f"{where}.parent: parent {parent} not in run {srun}")
    for where, srun, rev in session_reviewers:
        if rev not in session_run or session_run[rev] != srun:
            raise ValueError(f"{where}.reviewer: reviewer {rev} not in run {srun}")
    for sid in parent_of:
        seen: set[str] = set()
        cur: str | None = sid
        while cur is not None:
            if cur in seen:
                raise ValueError(f"sessions: cycle in parent chain at {cur}")
            seen.add(cur)
            cur = parent_of[cur]

    events_per_run: dict[str, int] = {}
    for idx, raw_ev in enumerate(root["events"]):
        where = f"events[{idx}]"
        ev = _require_dict(raw_ev, where)
        _require_keys(ev, _EVENT_KEYS, where)
        _require_nonneg_int(ev["seq"], f"{where}.seq")
        _require_iso_utc(ev["at"], f"{where}.at")
        erun = _require_pattern(ev["run"], _RUN_ID_RE, f"{where}.run")
        if erun not in run_ids:
            raise ValueError(f"{where}.run: unknown run {erun}")
        events_per_run[erun] = events_per_run.get(erun, 0) + 1
        if events_per_run[erun] > MAX_EVENTS_PER_RUN:
            raise ValueError(f"events: run {erun} exceeds {MAX_EVENTS_PER_RUN} events")
        _require_enum(ev["action"], EVENT_ACTIONS, f"{where}.action")
        if not isinstance(ev["subjects"], list):
            raise ValueError(f"{where}.subjects: expected array")
        for sidx, subj in enumerate(ev["subjects"]):
            _require_pattern(subj, _DISPLAY_ID_RE, f"{where}.subjects[{sidx}]")
        if ev["from_account"] is not None:
            fa = _require_pattern(ev["from_account"], _ACCOUNT_ALIAS_RE, f"{where}.from_account")
            if fa not in account_aliases:
                raise ValueError(f"{where}.from_account: unknown account alias {fa}")
        if ev["to_account"] is not None:
            ta = _require_pattern(ev["to_account"], _ACCOUNT_ALIAS_RE, f"{where}.to_account")
            if ta not in account_aliases:
                raise ValueError(f"{where}.to_account: unknown account alias {ta}")
        if ev["retained_changes"] is not None:
            _require_bool(ev["retained_changes"], f"{where}.retained_changes")
        if ev["version"] is not None:
            _require_nonneg_int(ev["version"], f"{where}.version")
        if ev["round"] is not None:
            _require_nonneg_int(ev["round"], f"{where}.round")


def _ensure_public_dir(dir_path: Path) -> None:
    """Create directory tree with 0755 permissions regardless of umask."""
    missing: list[Path] = []
    cur = dir_path
    while not cur.exists():
        missing.append(cur)
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    for d in reversed(missing):
        os.mkdir(d, 0o755)
        os.chmod(d, 0o755)
    os.chmod(dir_path, 0o755)


def publish(doc: dict[str, Any], directory: str | os.PathLike[str]) -> Path:
    """Validate and atomically publish snapshot.json into directory (0755 dir, 0644 file)."""
    validate(doc)
    dir_path = Path(directory)
    target = dir_path / "snapshot.json"

    if target.exists():
        try:
            current = json.loads(target.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"cannot read current snapshot generation: {exc}") from exc
        if isinstance(current, dict) and type(current.get("generation")) is int:
            if doc["generation"] <= current["generation"]:
                raise ValueError(
                    f"generation {doc['generation']} must be greater than current {current['generation']}"
                )

    _ensure_public_dir(dir_path)
    payload = (json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    tmp_path = dir_path / f"snapshot.json.{os.getpid()}.{threading.get_ident()}.tmp"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        view = memoryview(payload)
        while view:
            written = os.write(fd, view)
            view = view[written:]
        os.chmod(tmp_path, 0o644)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise
    os.close(fd)

    os.replace(tmp_path, target)
    os.chmod(target, 0o644)
    dir_fd = os.open(dir_path, os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)
    return target


def _parse_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _fmt_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _fmt_nullable_utc(value: Any) -> str | None:
    dt = _parse_utc(value)
    return _fmt_utc(dt) if dt is not None else None


def _select_rows(conn: sqlite3.Connection, table: str, order_by: str = "") -> list[dict[str, Any]]:
    clause = f" ORDER BY {order_by}" if order_by else ""
    cur = conn.execute(f"SELECT * FROM {table}{clause}")
    cols = [desc[0] for desc in cur.description]
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def _existing_source_tables(conn: sqlite3.Connection) -> set[str]:
    placeholders = ",".join("?" for _ in _SOURCE_TABLES)
    rows = conn.execute(
        f"SELECT name FROM sqlite_master WHERE type='table' AND name IN ({placeholders})",
        _SOURCE_TABLES,
    ).fetchall()
    return {row[0] for row in rows}


def _safe_int(val: Any) -> int | None:
    if type(val) is int and val >= 0:
        return val
    return None


def _map_session_states(
    role: str,
    raw_state: Any,
    raw_workflow: Any,
    raw_runtime: Any,
) -> tuple[str, str]:
    state = raw_state if isinstance(raw_state, str) else ""
    if isinstance(raw_runtime, str) and raw_runtime in RUNTIME_STATES:
        runtime = raw_runtime
    elif state == "active":
        runtime = "active"
    elif state in ("idle", "bound"):
        runtime = "idle"
    elif state in ("stopped", "cancelled", "completed"):
        runtime = "stopped"
    else:
        runtime = "unknown"

    if isinstance(raw_workflow, str) and raw_workflow in WORKFLOW_STATES:
        workflow = raw_workflow
    elif state == "active":
        workflow = "planning" if role == "planner" else "working"
    elif state == "requested":
        workflow = "waiting_for_release" if role == "worker" else "idle"
    elif state in ("stopped", "cancelled"):
        workflow = "disconnected"
    elif state == "completed":
        workflow = "approved" if role == "worker" else "idle"
    else:
        workflow = "idle"

    return workflow, runtime


def build_from_store(
    conn: sqlite3.Connection,
    now: datetime | str | None = None,
    activity: dict[str, dict[str, Any]] | None = None,
    samples: list[dict[str, Any]] | None = None,
    emails: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Read only runs/sessions/accounts/benches/samples/events via plain SELECTs into a safe snapshot.

    `activity` holds what is known better than the session row (activity.read), by session id; `samples` are
    usage readings beside the stored ones (usage.Reader), as rows of that table. `emails` are the accounts' own addresses
    by account id, the only way an address gets into a snapshot: nothing from the store is taken for one.
    """
    now_dt = _parse_utc(now) if now is not None else datetime.now(timezone.utc)
    if now_dt is None:
        raise ValueError("invalid now timestamp")
    now_iso = _fmt_utc(now_dt)

    tables = _existing_source_tables(conn)
    raw_runs = _select_rows(conn, "runs", "rowid") if "runs" in tables else []
    raw_sessions = _select_rows(conn, "sessions", "rowid") if "sessions" in tables else []
    if activity:
        raw_sessions = [{**row, **activity.get(row.get("id"), {})} for row in raw_sessions]
    raw_accounts = _select_rows(conn, "accounts", "rowid") if "accounts" in tables else []
    raw_benches = _select_rows(conn, "benches", "rowid") if "benches" in tables else []
    raw_samples = [*(_select_rows(conn, "samples", "rowid") if "samples" in tables else []), *(samples or [])]
    raw_events = _select_rows(conn, "events", "seq DESC") if "events" in tables else []

    # Map internal IDs -> safe synthetic display IDs without ever leaking free text.
    run_id_to_display: dict[Any, str] = {}
    used_run_displays: set[str] = set()
    next_run_num = 1
    for row in raw_runs:
        did = row.get("display_id")
        if isinstance(did, str) and _RUN_ID_RE.match(did) and did not in used_run_displays:
            chosen = did
        else:
            while f"R{next_run_num:02d}" in used_run_displays:
                next_run_num += 1
            chosen = f"R{next_run_num:02d}"
            next_run_num += 1
        used_run_displays.add(chosen)
        run_id_to_display[row.get("id")] = chosen
        run_id_to_display[chosen] = chosen

    current_account_by_session: dict[Any, Any] = {}
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'attempts'").fetchone():
        for sid, acct in conn.execute(
            "SELECT session_id, account_id FROM attempts WHERE is_current = 1 AND account_id IS NOT NULL ORDER BY attempt_number"
        ):
            current_account_by_session[sid] = acct
    account_id_to_alias: dict[Any, str] = {}
    used_aliases: set[str] = set()
    next_alias_num = 1
    for row in raw_accounts:
        alias = row.get("alias")
        if isinstance(alias, str) and _ACCOUNT_ALIAS_RE.match(alias) and alias not in used_aliases:
            chosen = alias
        else:
            while f"A{next_alias_num:02d}" in used_aliases:
                next_alias_num += 1
            chosen = f"A{next_alias_num:02d}"
            next_alias_num += 1
        used_aliases.add(chosen)
        account_id_to_alias[row.get("id")] = chosen
        account_id_to_alias[chosen] = chosen

    session_id_to_display: dict[Any, str] = {}
    session_run_display: dict[str, str] = {}
    used_session_displays: set[str] = set()
    next_sess_num = {"manager": 1, "planner": 1, "worker": 1}
    role_prefix = {"manager": "M", "planner": "P", "worker": "W"}
    for row in raw_sessions:
        rdisp = run_id_to_display.get(row.get("run_id"))
        if rdisp is None:
            continue
        role = row.get("role") if row.get("role") in SESSION_ROLES else "worker"
        did = row.get("display_id")
        if isinstance(did, str) and _SESSION_ID_RE.match(did) and did not in used_session_displays:
            chosen = did
        else:
            prefix = role_prefix[role]
            while f"{prefix}{next_sess_num[role]:02d}" in used_session_displays:
                next_sess_num[role] += 1
            chosen = f"{prefix}{next_sess_num[role]:02d}"
            next_sess_num[role] += 1
        used_session_displays.add(chosen)
        session_id_to_display[row.get("id")] = chosen
        session_id_to_display[chosen] = chosen
        session_run_display[chosen] = rdisp

    sessions_out: list[dict[str, Any]] = []
    active_turns_by_account: dict[str, int] = {}
    run_sessions: dict[str, list[dict[str, Any]]] = {d: [] for d in used_run_displays}

    for row in raw_sessions:
        rdisp = run_id_to_display.get(row.get("run_id"))
        sdisp = session_id_to_display.get(row.get("id"))
        if rdisp is None or sdisp is None:
            continue
        role = row.get("role") if row.get("role") in SESSION_ROLES else "worker"
        parent_disp = session_id_to_display.get(row.get("parent_id"))
        if parent_disp == sdisp or (parent_disp is not None and session_run_display.get(parent_disp) != rdisp):
            parent_disp = None
        rev_ref = row.get("reviewer_id") if "reviewer_id" in row else row.get("reviewer")
        rev_disp = session_id_to_display.get(rev_ref)
        if rev_disp is not None and session_run_display.get(rev_disp) != rdisp:
            rev_disp = None

        backend = row.get("backend")
        client = backend if backend in CLIENTS else "codex"
        effort_raw = row.get("effort")
        effort = effort_raw if effort_raw in EFFORTS else "unknown"
        model_source = row.get("model_source")
        selection = model_source if model_source in MODEL_SELECTIONS else "default"

        raw_state = row.get("state")
        raw_ms = row.get("model_status")
        if raw_ms in MODEL_STATUSES:
            model_status = raw_ms
        elif raw_state in ("requested", "starting", None):
            model_status = "requested"
        else:
            model_status = "confirmed"

        raw_attempt = row.get("attempt") if "attempt" in row else row.get("attempt_number")
        if type(raw_attempt) is int and raw_attempt >= 0:
            attempt = raw_attempt
        else:
            attempt = 0 if raw_state in ("requested", None) else 1

        acct_ref = row.get("account_id") if "account_id" in row else row.get("account")
        if acct_ref is None:
            acct_ref = current_account_by_session.get(row.get("id"))
        acct_alias = account_id_to_alias.get(acct_ref)
        workflow, runtime = _map_session_states(
            role,
            raw_state,
            row.get("workflow"),
            row.get("runtime"),
        )
        if acct_alias is not None and runtime == "active":
            active_turns_by_account[acct_alias] = active_turns_by_account.get(acct_alias, 0) + 1

        sess_doc = {
            "id": sdisp,
            "run": rdisp,
            "parent": parent_disp,
            "role": role,
            "can_start": bool(row.get("can_start", False)),
            "reviewer": rev_disp,
            "attempt": attempt,
            "client": client,
            "model": label_for(row.get("model")),
            "selection": selection,
            "effort": effort,
            "model_status": model_status,
            "account": acct_alias,
            "workflow": workflow,
            "runtime": runtime,
            "active_at": _fmt_nullable_utc(row.get("active_at")),
            "heartbeat_at": _fmt_nullable_utc(row.get("heartbeat_at")),
        }
        sessions_out.append(sess_doc)
        run_sessions[rdisp].append(sess_doc)

    # Index latest active bench per account.
    active_bench_by_alias: dict[str, dict[str, Any]] = {}
    for row in raw_benches:
        acct_ref = row.get("account_id") if "account_id" in row else row.get("account_alias")
        alias = account_id_to_alias.get(acct_ref)
        if alias is None:
            continue
        if row.get("cleared_at") is not None:
            continue
        until_raw = row.get("deadline_at") or row.get("deadline") or row.get("bench_until") or row.get("until_at")
        until_dt = _parse_utc(until_raw)
        if until_dt is not None and until_dt <= now_dt:
            continue
        reason_raw = row.get("reason_code") if "reason_code" in row else row.get("reason")
        reason = reason_raw if reason_raw in BENCH_REASONS else "usage_limit"
        existing = active_bench_by_alias.get(alias)
        if existing is None or (
            until_dt is not None
            and (existing["until_dt"] is None or until_dt > existing["until_dt"])
        ):
            active_bench_by_alias[alias] = {
                "reason": reason,
                "until_dt": until_dt,
                "until_iso": _fmt_utc(until_dt) if until_dt is not None else None,
                "estimate": bool(row.get("is_estimate", row.get("estimate", False))),
            }

    # Index latest samples per (account, scope).
    samples_by_alias: dict[str, dict[str, dict[str, Any]]] = {}
    latest_sample_by_alias: dict[str, tuple[datetime | None, str]] = {}
    for row in raw_samples:
        acct_ref = row.get("account_id") if "account_id" in row else row.get("account_alias")
        alias = account_id_to_alias.get(acct_ref)
        if alias is None:
            continue
        scope = row.get("window_name") or row.get("scope")
        if scope not in WINDOW_SCOPES:
            continue
        obs_dt = _parse_utc(row.get("observed_at"))
        source_raw = row.get("source")
        source = source_raw if source_raw in SAMPLE_SOURCES else "none"
        used_raw = row.get("used_fraction") if row.get("used_fraction") is not None else row.get("used")
        used: float | None = None
        if type(used_raw) in (int, float) and math.isfinite(used_raw) and 0.0 <= float(used_raw) <= 1.0:
            used = float(used_raw)
        resets_iso = _fmt_nullable_utc(row.get("reset_at") or row.get("resets_at"))

        per_scope = samples_by_alias.setdefault(alias, {})
        prev = per_scope.get(scope)
        if prev is None or (obs_dt is not None and (prev["obs_dt"] is None or obs_dt >= prev["obs_dt"])):
            per_scope[scope] = {
                "obs_dt": obs_dt,
                "window": {"scope": scope, "used": used, "resets_at": resets_iso},
            }

        prev_latest = latest_sample_by_alias.get(alias)
        if prev_latest is None or (
            obs_dt is not None and (prev_latest[0] is None or obs_dt >= prev_latest[0])
        ):
            latest_sample_by_alias[alias] = (obs_dt, source)

    accounts_out: list[dict[str, Any]] = []
    seen_accounts: set[str] = set()
    for row in raw_accounts:
        alias = account_id_to_alias.get(row.get("id"))
        if alias is None or alias in seen_accounts:
            continue
        seen_accounts.add(alias)
        prov_raw = row.get("provider")
        provider = prov_raw if prov_raw in CLIENTS else "codex"
        bench = active_bench_by_alias.get(alias)
        raw_avail = row.get("availability") if "availability" in row else row.get("health")
        if bench is not None:
            availability = "benched"
        elif raw_avail in ACCOUNT_AVAILABILITIES:
            availability = raw_avail
        else:
            availability = "available"

        turns = active_turns_by_account.get(alias)
        if turns is None:
            turns = _safe_int(row.get("active_turns")) or 0

        windows = [
            entry["window"]
            for entry in samples_by_alias.get(alias, {}).values()
        ]
        latest = latest_sample_by_alias.get(alias)
        if latest is not None:
            obs_dt, sample_source = latest
            sample_age_s = max(0, int((now_dt - obs_dt).total_seconds())) if obs_dt is not None else None
        else:
            sample_source = "none"
            sample_age_s = None

        accounts_out.append({
            "alias": alias,
            "email": (emails or {}).get(row.get("id")),
            "provider": provider,
            "availability": availability,
            "active_turns": turns,
            "bench_reason": bench["reason"] if bench is not None else None,
            "bench_until": bench["until_iso"] if bench is not None else None,
            "estimate": bench["estimate"] if bench is not None else False,
            "windows": windows,
            "sample_source": sample_source,
            "sample_age_s": sample_age_s,
        })

    events_out: list[dict[str, Any]] = []
    events_per_run: dict[str, int] = {}
    last_event_by_run: dict[str, str] = {}
    for row in raw_events:
        rdisp = run_id_to_display.get(row.get("run_id"))
        if rdisp is None:
            continue
        raw_action = row.get("action")
        action = _EVENT_ACTION_MAP.get(raw_action) if isinstance(raw_action, str) else None
        if action is None or action not in EVENT_ACTIONS:
            continue
        if events_per_run.get(rdisp, 0) >= MAX_EVENTS_PER_RUN:
            continue
        seq = _safe_int(row.get("seq"))
        if seq is None:
            continue
        at_iso = _fmt_nullable_utc(row.get("at")) or now_iso

        raw_subjects = row.get("subjects")
        if isinstance(raw_subjects, str):
            try:
                raw_subjects = json.loads(raw_subjects)
            except json.JSONDecodeError:
                raw_subjects = []
        subjects: list[str] = []
        if isinstance(raw_subjects, list):
            for item in raw_subjects:
                if isinstance(item, str) and _DISPLAY_ID_RE.match(item):
                    subjects.append(item)

        raw_data = row.get("data")
        if isinstance(raw_data, str):
            try:
                raw_data = json.loads(raw_data)
            except json.JSONDecodeError:
                raw_data = {}
        data = raw_data if isinstance(raw_data, dict) else {}

        from_acct = account_id_to_alias.get(data.get("from_account"))
        to_acct = account_id_to_alias.get(data.get("to_account"))
        retained = data.get("retained_changes") if type(data.get("retained_changes")) is bool else None
        version = _safe_int(data.get("version"))
        round_no = _safe_int(data.get("round"))

        events_per_run[rdisp] = events_per_run.get(rdisp, 0) + 1
        if rdisp not in last_event_by_run:
            last_event_by_run[rdisp] = at_iso

        events_out.append({
            "seq": seq,
            "at": at_iso,
            "run": rdisp,
            "action": action,
            "subjects": subjects,
            "from_account": from_acct,
            "to_account": to_acct,
            "retained_changes": retained,
            "version": version,
            "round": round_no,
        })

    runs_out: list[dict[str, Any]] = []
    seen_runs: set[str] = set()
    for row in raw_runs:
        rdisp = run_id_to_display.get(row.get("id"))
        if rdisp is None or rdisp in seen_runs:
            continue
        seen_runs.add(rdisp)
        mode = row.get("mode") if row.get("mode") in RUN_MODES else "build"
        phase = row.get("phase") if row.get("phase") in RUN_PHASES else "open"
        plan_num = _safe_int(row.get("plan") if "plan" in row else row.get("plan_number"))
        version_num = _safe_int(row.get("version"))
        rel_raw = row.get("release") if "release" in row else row.get("release_state")
        release = rel_raw if rel_raw in RUN_RELEASES else "none"

        rev_ref = row.get("reviewer_id") if "reviewer_id" in row else row.get("reviewer")
        rev_disp = session_id_to_display.get(rev_ref)
        if rev_disp is not None and session_run_display.get(rev_disp) != rdisp:
            rev_disp = None

        rsess = run_sessions.get(rdisp, [])
        active_cnt = sum(1 for s in rsess if s["runtime"] == "active")
        in_review_cnt = sum(1 for s in rsess if s["workflow"] == "in_review")
        on_hold_cnt = sum(
            1
            for s in rsess
            if s["workflow"] in ("waiting_for_release", "question_pending", "waiting_for_usage", "idle")
            and s["runtime"] != "active"
        )
        last_ev = _fmt_nullable_utc(row.get("last_event_at")) or last_event_by_run.get(rdisp)

        runs_out.append({
            "id": rdisp,
            "mode": mode,
            "phase": phase,
            "plan": plan_num,
            "version": version_num,
            "release": release,
            "reviewer": rev_disp,
            "counts": {
                "sessions": len(rsess),
                "active": active_cnt,
                "in_review": in_review_cnt,
                "on_hold": on_hold_cnt,
            },
            "last_event_at": last_ev,
        })

    doc = {
        "schema": SCHEMA_VERSION,
        "generation": 1,
        "observed_at": now_iso,
        "published_at": now_iso,
        "complete": True,
        "runs": runs_out,
        "sessions": sessions_out,
        "accounts": accounts_out,
        "events": events_out,
    }
    validate(doc)
    return doc


def make_large(seed: int = 0) -> dict[str, Any]:
    """Generate a deterministic large valid snapshot: 20 runs, 1,000 sessions, depth up to 8, 12 accounts."""
    import random

    rng = random.Random(seed)
    base_ts = int(datetime(2026, 12, 21, 14, 20, 0, tzinfo=timezone.utc).timestamp())

    account_specs = [
        ("C01", "claude-code"),
        ("C02", "claude-code"),
        ("C03", "claude-code"),
        ("C04", "claude-code"),
        ("X01", "codex"),
        ("X02", "codex"),
        ("X03", "codex"),
        ("X04", "codex"),
        ("G01", "gemini"),
        ("G02", "gemini"),
        ("D01", "deepseek"),
        ("D02", "deepseek"),
    ]
    models_by_client = {
        "claude-code": [("Opus 5.5", "xhigh"), ("Sonnet 5.5", "xhigh"), ("Haiku 5.5", "high")],
        "codex": [("Astra 6.3", "xhigh"), ("Terra 6.1", "max"), ("Sol 6.1", "max"), ("Luna 6", "max")],
        "gemini": [("Hydrogen 4", "high"), ("Neon 4", "high"), ("Carbon 4", "medium")],
        "deepseek": [("DeepSeek", "max")],
    }
    accounts_by_provider: dict[str, list[str]] = {}
    for alias, prov in account_specs:
        accounts_by_provider.setdefault(prov, []).append(alias)

    sessions: list[dict[str, Any]] = []
    runs: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    active_turns: dict[str, int] = {alias: 0 for alias, _ in account_specs}

    next_num = {"manager": 1, "planner": 1, "worker": 1}
    seq = 1
    sessions_per_run = 50  # 20 * 50 = 1,000 sessions

    for r_idx in range(1, 21):
        rid = f"R{r_idx:02d}"
        mode = "plan" if r_idx % 5 == 0 else "build"
        phase = "open" if mode == "plan" else rng.choice(["building", "review", "open"])
        release = "none" if mode == "plan" else "released"
        plan_num = 1
        version = 1 if mode == "plan" else rng.randint(1, 4)

        run_sess_list: list[dict[str, Any]] = []
        # Create a chain of depth 8: M (0) -> P1 (1) -> W1 (2) -> ... -> W7 (8)
        m_id = f"M{next_num['manager']:02d}"
        next_num["manager"] += 1
        p_id = f"P{next_num['planner']:02d}"
        next_num["planner"] += 1

        chain_ids = [m_id, p_id]
        for _ in range(7):
            w_id = f"W{next_num['worker']:02d}"
            next_num["worker"] += 1
            chain_ids.append(w_id)

        def _make_session(
            sid: str,
            parent_id: str | None,
            role: str,
            can_start: bool,
            reviewer_id: str | None,
        ) -> dict[str, Any]:
            if role == "planner" and rng.random() < 0.7:
                client, model_label, effort, sel = "codex", "Astra 6.3", "xhigh", "default"
            elif role == "worker" and rng.random() < 0.5:
                client, model_label, effort, sel = "deepseek", "DeepSeek", "max", "default"
            else:
                client = rng.choice(["claude-code", "codex", "gemini", "deepseek"])
                model_label, effort = rng.choice(models_by_client[client])
                sel = "named"
            acct = rng.choice(accounts_by_provider[client])
            if role == "manager":
                wf, rt = "idle", "idle"
            elif role == "planner":
                wf, rt = ("planning", "active") if mode == "plan" else rng.choice([("reviewing", "active"), ("idle", "idle")])
            else:
                wf, rt = rng.choice([
                    ("working", "active"),
                    ("in_review", "idle"),
                    ("waiting_for_release", "idle"),
                    ("question_pending", "idle"),
                ])
            if rt == "active":
                active_turns[acct] += 1
            act_ts = _fmt_utc(datetime.fromtimestamp(base_ts - rng.randint(1, 900), tz=timezone.utc))
            hb_ts = _fmt_utc(datetime.fromtimestamp(base_ts - rng.randint(0, 20), tz=timezone.utc))
            return {
                "id": sid,
                "run": rid,
                "parent": parent_id,
                "role": role,
                "can_start": can_start,
                "reviewer": reviewer_id,
                "attempt": 1,
                "client": client,
                "model": model_label,
                "selection": sel,
                "effort": effort,
                "model_status": "confirmed",
                "account": acct,
                "workflow": wf,
                "runtime": rt,
                "active_at": act_ts,
                "heartbeat_at": hb_ts,
            }

        # Depth 0..8 spine (9 sessions)
        run_sess_list.append(_make_session(chain_ids[0], None, "manager", True, None))
        run_sess_list.append(_make_session(chain_ids[1], chain_ids[0], "planner", True, None))
        for d in range(2, 9):
            can_start = d < 8
            run_sess_list.append(_make_session(chain_ids[d], chain_ids[d - 1], "worker", can_start, p_id))

        # Remaining 41 sessions in this run attached to existing start-enabled sessions (depth 1..7)
        startable = [chain_ids[0], chain_ids[1]] + chain_ids[2:8]
        for _ in range(sessions_per_run - len(chain_ids)):
            parent_id = rng.choice(startable)
            role = "planner" if (mode == "plan" and rng.random() < 0.4) or rng.random() < 0.1 else "worker"
            sid = f"{'P' if role == 'planner' else 'W'}{next_num[role]:02d}"
            next_num[role] += 1
            rev = None if role == "planner" else p_id
            run_sess_list.append(_make_session(sid, parent_id, role, rng.random() < 0.2, rev))

        sessions.extend(run_sess_list)

        # Up to 10 events per run (<= 20)
        run_event_actions = ["run_opened", "session_started", "plan_published", "plan_released", "task_assigned", "report_submitted"]
        last_ev_iso: str | None = None
        for e_idx in range(10):
            ev_ts = _fmt_utc(datetime.fromtimestamp(base_ts - (10 - e_idx) * 15, tz=timezone.utc))
            last_ev_iso = ev_ts
            subj = rng.choice(run_sess_list)["id"]
            events.append({
                "seq": seq,
                "at": ev_ts,
                "run": rid,
                "action": run_event_actions[e_idx % len(run_event_actions)],
                "subjects": [subj],
                "from_account": None,
                "to_account": None,
                "retained_changes": None,
                "version": version if e_idx in (2, 3) else None,
                "round": 1 if e_idx == 5 else None,
            })
            seq += 1

        runs.append({
            "id": rid,
            "mode": mode,
            "phase": phase,
            "plan": plan_num,
            "version": version,
            "release": release,
            "reviewer": p_id if mode == "build" else None,
            "counts": {
                "sessions": len(run_sess_list),
                "active": sum(1 for s in run_sess_list if s["runtime"] == "active"),
                "in_review": sum(1 for s in run_sess_list if s["workflow"] == "in_review"),
                "on_hold": sum(
                    1
                    for s in run_sess_list
                    if s["workflow"] in ("waiting_for_release", "question_pending", "waiting_for_usage", "idle")
                    and s["runtime"] != "active"
                ),
            },
            "last_event_at": last_ev_iso,
        })

    accounts: list[dict[str, Any]] = []
    for idx, (alias, prov) in enumerate(account_specs):
        benched = idx == 0
        accounts.append({
            "alias": alias,
            "email": None,
            "provider": prov,
            "availability": "benched" if benched else "available",
            "active_turns": active_turns[alias],
            "bench_reason": "usage_limit" if benched else None,
            "bench_until": "2026-12-21T15:00:00Z" if benched else None,
            "estimate": False,
            "windows": (
                []
                if prov == "deepseek"
                else [
                    {
                        "scope": "5h",
                        "used": 1.0 if benched else round(rng.uniform(0.05, 0.75), 2),
                        "resets_at": "2026-12-21T17:00:00Z",
                    },
                    {
                        "scope": "weekly",
                        "used": round(rng.uniform(0.1, 0.8), 2),
                        "resets_at": "2026-12-25T00:00:00Z",
                    },
                ]
            ),
            "sample_source": "none" if prov == "deepseek" else "client_event",
            "sample_age_s": None if prov == "deepseek" else rng.randint(15, 300),
        })

    now_iso = _fmt_utc(datetime.fromtimestamp(base_ts, tz=timezone.utc))
    doc = {
        "schema": SCHEMA_VERSION,
        "generation": 100,
        "observed_at": now_iso,
        "published_at": now_iso,
        "complete": True,
        "runs": runs,
        "sessions": sessions,
        "accounts": accounts,
        "events": events,
    }
    validate(doc)
    return doc

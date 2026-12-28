"""Launch and resume Claude Code and Codex fleet sessions in tmux."""

from __future__ import annotations

import glob
import importlib
import json
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import availability, briefs
from .config import Account, FleetSettings
from .errors import (
    CLOSED,
    CONTINUITY_ERROR,
    INVALID_ARGUMENT,
    INVALID_SETTINGS,
    NOT_BOUND,
    FleetError,
)
from .models import LaunchChoice
from .sessions import _new_id, _now, _record_event, _write_tx

try:
    from . import accounts  # type: ignore[no-redef]
except ImportError:
    accounts = None  # type: ignore[assignment]

try:
    from . import identity  # type: ignore[no-redef]
except ImportError:
    identity = None  # type: ignore[assignment]

TMUX_SOCKET = "hordebash-fleet"
TMUX_BACKENDS = ("claude-code", "codex")
_STRIP_ENV_KEYS = (
    "ANTHROPIC_API_KEY",
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDECODE",
    "CLAUDE_CODE_SESSION_ID",
    "CODEX_THREAD_ID",
    "HORDEBASH_MANAGER_PROVIDER",
)
_PROMPT_LINE_RE = re.compile(r"^\s*[>❯›](?:\s.*|$)")
_DIALOG_MARKERS = (
    "esc to interrupt",
    "enter to confirm",
    "esc to cancel",
    "press enter to continue",
    "yes, i trust this",  # "folder", or "repository" for a git checkout
    "yes, i accept",
)


def _accounts_module() -> Any:
    if accounts is not None:
        return accounts
    return importlib.import_module(f"{__package__}.accounts")


def _identity_module() -> Any:
    if identity is not None:
        return identity
    return importlib.import_module(f"{__package__}.identity")


def _utc_now(now: datetime | str | None) -> datetime:
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)
    if isinstance(now, str):
        parsed = datetime.fromisoformat(now)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)
    raise FleetError(INVALID_ARGUMENT, "now must be a datetime, ISO string, or None")


def _tmux_executable() -> str:
    return shutil.which("tmux") or "tmux"


def _tmux_session_name(display_id: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_-]+", "-", f"fleet-{display_id}").strip("-")
    if not cleaned:
        raise FleetError(INVALID_ARGUMENT, "session display_id cannot form a tmux name")
    return cleaned[:180]


def _run_tmux(
    *args: str,
    runner: Callable[..., Any],
    socket: str = TMUX_SOCKET,
    input_text: str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
) -> Any:
    cmd = [_tmux_executable(), "-L", socket, *args]
    kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "check": False,
        "timeout": 20,
    }
    if input_text is not None:
        kwargs["input"] = input_text
    if env is not None:
        kwargs["env"] = env
    proc = runner(cmd, **kwargs)
    rc = getattr(proc, "returncode", 0)
    if check and rc != 0:
        err = (getattr(proc, "stderr", "") or getattr(proc, "stdout", "") or "tmux command failed").strip()
        raise RuntimeError(err)
    return proc


def _ensure_private_dir(path: Path) -> None:
    missing: list[Path] = []
    current = path
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for directory in reversed(missing):
        try:
            os.mkdir(directory, 0o700)
        except FileExistsError:
            continue
        os.chmod(directory, 0o700)


def _write_private_json(path: Path, payload: dict[str, Any]) -> Path:
    _ensure_private_dir(path.parent)
    data = json.dumps(payload, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            fd = -1
            handle.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
        raise
    return path


def _forwarder_command(settings: FleetSettings, binding_id: str, secret_path: str | os.PathLike[str]) -> list[str]:
    url = f"http://{settings.mcp_host}:{settings.mcp_port}/mcp"
    return [
        sys.executable,
        "-m",
        "hordebash.fleet",
        "forward",
        "--binding",
        binding_id,
        "--secret-file",
        os.fspath(secret_path),
        "--url",
        url,
    ]


def _write_claude_mcp_config(settings: FleetSettings, binding_id: str, forwarder_cmd: list[str]) -> Path:
    fleet_dir = Path(os.path.expanduser(settings.fleet_dir))
    config_path = fleet_dir / "mcp" / f"{binding_id}.json"
    payload = {
        "mcpServers": {
            "hordebash": {
                "command": forwarder_cmd[0],
                "args": forwarder_cmd[1:],
            }
        }
    }
    return _write_private_json(config_path, payload)


def _toml_str(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _toml_array(values: list[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def _codex_mcp_args(forwarder_cmd: list[str]) -> list[str]:
    return [
        "-c",
        f"mcp_servers.hordebash.command={_toml_str(forwarder_cmd[0])}",
        "-c",
        f"mcp_servers.hordebash.args={_toml_array(forwarder_cmd[1:])}",
        "-c",
        "mcp_servers.hordebash.startup_timeout_sec=180",
    ]


def _build_client_argv(
    settings: FleetSettings,
    *,
    backend: str,
    model: str,
    effort: str,
    workspace: str,
    forwarder_cmd: list[str],
    native_id: str | None,
    resume_mode: bool,
    mcp_config_path: Path | None,
) -> list[str]:
    base_cmd = shlex.split(settings.clients.get(backend, backend))
    if backend == "claude-code":
        if mcp_config_path is None:
            raise RuntimeError("claude-code requires an mcp_config_path")
        argv = [*base_cmd, "--mcp-config", str(mcp_config_path)]
        if resume_mode:
            argv.extend(["--resume", str(native_id)])
        else:
            argv.extend(["--session-id", str(native_id)])
        argv.extend([
            "--model",
            model,
            "--effort",
            effort,
            "--permission-mode",
            "bypassPermissions",
        ])
        return argv

    if backend == "codex":
        argv = [*base_cmd]
        if resume_mode:
            argv.extend(["resume", str(native_id)])
        project = _toml_str(workspace)
        argv.extend([
            "--model",
            model,
            "-c",
            f"model_reasoning_effort={_toml_str(effort)}",
            "--sandbox",
            "danger-full-access",
            "--ask-for-approval",
            "never",
            "-c",
            "check_for_update_on_startup=false",
            "-c",
            'service_tier="default"',
            "-c",
            f'projects={{{project}={{trust_level="trusted"}}}}',
            *_codex_mcp_args(forwarder_cmd),
        ])
        return argv

    raise FleetError(INVALID_ARGUMENT, f"unsupported tmux backend: {backend!r}")


def _build_child_env(backend: str, account_home: str) -> tuple[dict[str, str], dict[str, str], list[str]]:
    unset_keys = list(_STRIP_ENV_KEYS)
    for key in sorted(os.environ):
        if key.startswith("HORDEBASH_") and key not in unset_keys:
            unset_keys.append(key)

    set_vars: dict[str, str] = {"HORDEBASH_FLEET_SESSION": "1"}
    if backend == "claude-code":
        set_vars["CLAUDE_CONFIG_DIR"] = account_home
        set_vars["CLAUDE_CODE_DISABLE_FAST_MODE"] = "1"
        # a loaded machine can take over 30 s to start the fleet link; Claude would then run without it
        set_vars["MCP_TIMEOUT"] = "180000"
    elif backend == "codex":
        set_vars["CODEX_HOME"] = account_home

    proc_env = dict(os.environ)
    for key in unset_keys:
        proc_env.pop(key, None)
    proc_env.update(set_vars)
    return proc_env, set_vars, unset_keys


def _wrap_env_command(
    argv: list[str],
    *,
    set_vars: dict[str, str],
    unset_keys: list[str],
) -> list[str]:
    cmd = ["env"]
    for key in unset_keys:
        cmd.extend(["-u", key])
    for key, value in set_vars.items():
        cmd.append(f"{key}={value}")
    cmd.extend(argv)
    return cmd


def _load_session_context(conn: sqlite3.Connection, session_id: str) -> dict[str, Any]:
    if not isinstance(session_id, str) or not session_id.strip():
        raise FleetError(INVALID_ARGUMENT, "session_id must be a non-empty string")
    row = conn.execute(
        "SELECT s.id, s.display_id, s.run_id, s.parent_id, s.role, s.can_start, "
        "s.backend, s.model, s.effort, s.model_source, s.state, s.binding_generation, "
        "r.display_id, r.phase, p.display_id "
        "FROM sessions s "
        "JOIN runs r ON r.id = s.run_id "
        "LEFT JOIN sessions p ON p.id = s.parent_id "
        "WHERE s.id = ?",
        (session_id,),
    ).fetchone()
    if row is None:
        raise FleetError(NOT_BOUND, f"session not found: {session_id!r}")
    (
        s_id,
        display_id,
        run_id,
        parent_id,
        role,
        can_start,
        backend,
        model,
        effort,
        model_source,
        state,
        binding_generation,
        run_display,
        run_phase,
        parent_display,
    ) = row
    if run_phase != "open" or state in ("cancelled", "completed"):
        raise FleetError(CLOSED, "session or run is closed")
    if backend not in TMUX_BACKENDS:
        raise FleetError(INVALID_ARGUMENT, f"backend {backend!r} is not launched in tmux")
    return {
        "session_id": str(s_id),
        "display_id": str(display_id),
        "run_id": str(run_id),
        "parent_id": parent_id,
        "role": str(role),
        "can_start": bool(can_start),
        "backend": str(backend),
        "model": str(model),
        "effort": str(effort),
        "model_source": str(model_source),
        "state": str(state),
        "binding_generation": int(binding_generation),
        "run_display": str(run_display),
        "parent_display": str(parent_display) if parent_display is not None else None,
    }


def _resolve_workspace(workspace: str | os.PathLike[str]) -> str:
    if not isinstance(workspace, (str, os.PathLike)):
        raise FleetError(INVALID_ARGUMENT, "workspace must be a directory path")
    raw = os.fspath(workspace)
    if not raw.strip():
        raise FleetError(INVALID_ARGUMENT, "workspace must be a non-empty path")
    resolved = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(resolved):
        raise FleetError(INVALID_ARGUMENT, f"workspace does not exist: {resolved}")
    return resolved


def _resolve_account_details(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    account_ref: str,
    backend: str,
) -> tuple[str | None, str]:
    matched: Account | None = None
    for entry in settings.accounts:
        if entry.ref == account_ref:
            matched = entry
            break

    row = conn.execute(
        "SELECT id, provider, home_ref FROM accounts WHERE account_ref = ?",
        (account_ref,),
    ).fetchone()

    account_id = str(row[0]) if row is not None else None
    provider = matched.provider if matched is not None else (str(row[1]) if row is not None else None)
    if provider is not None and provider != backend:
        raise FleetError(
            INVALID_ARGUMENT,
            f"account {account_ref!r} belongs to {provider!r}, not {backend!r}",
        )
    home = matched.home if matched is not None else (str(row[2]) if row is not None and row[2] else None)
    if not home:
        raise FleetError(
            INVALID_SETTINGS,
            f"account {account_ref!r} has no home directory configured",
        )
    return account_id, os.path.expanduser(home)


def _render_first_message(
    ctx: dict[str, Any],
    *,
    prompt: str,
    event: str | None,
) -> str:
    rendered = briefs.render(
        ctx["role"],
        can_start=ctx["can_start"],
        run_display=ctx["run_display"],
        session_display=ctx["display_id"],
        parent_display=ctx["parent_display"],
        model_label=ctx["model"],
        effort=ctx["effort"],
        event=event,
    )
    body = prompt.strip() if isinstance(prompt, str) else ""
    if not body:
        return rendered
    return f"{rendered}\n{prompt}"


def _pane_looks_ready(captured: str) -> bool:
    lines = [line.rstrip() for line in captured.splitlines() if line.strip()]
    tail = lines[-12:]
    for line in tail:
        lowered = line.lower()
        if any(marker in lowered for marker in _DIALOG_MARKERS):
            return False
    for line in tail[-8:]:
        if _PROMPT_LINE_RE.match(line):
            return True
    return False


def _wait_for_pane_ready(
    tmux_session: str,
    *,
    runner: Callable[..., Any],
    timeout: float,
) -> None:
    if timeout <= 0:
        return
    deadline = time.monotonic() + timeout
    last_action_at = 0.0
    captured = ""
    while True:
        proc = _run_tmux(
            "capture-pane",
            "-p",
            "-t",
            f"={tmux_session}:",
            runner=runner,
            check=False,
        )
        if getattr(proc, "returncode", 1) == 0:
            captured = getattr(proc, "stdout", "") or ""
            if _pane_looks_ready(captured):
                return
            now_mono = time.monotonic()
            if now_mono - last_action_at >= 0.4:
                lowered = captured.lower()
                if "press enter to continue" in lowered:
                    _run_tmux("send-keys", "-t", f"={tmux_session}:", "Enter", runner=runner, check=False)
                    last_action_at = now_mono
                elif "belongs to another account" in lowered and "copy to" in lowered:
                    key = "Enter" if re.search(r"[>❯]\s*copy to", lowered) else "Down"
                    _run_tmux("send-keys", "-t", f"={tmux_session}:", key, runner=runner, check=False)
                    last_action_at = now_mono
                elif "copy this session to" in lowered and "go back" in lowered:
                    key = "Enter" if re.search(r"[>❯]\s*continue", lowered) else "Up"
                    _run_tmux("send-keys", "-t", f"={tmux_session}:", key, runner=runner, check=False)
                    last_action_at = now_mono
                elif ("yes, i trust this" in lowered or "yes, i accept" in lowered) and "enter to confirm" in lowered:
                    if re.search(r"[>❯]\s*yes,\s+(?:i\s+trust\s+this|i\s+accept)", lowered):
                        _run_tmux("send-keys", "-t", f"={tmux_session}:", "Enter", runner=runner, check=False)
                    elif re.search(r"[>❯]\s*no,\s+exit", lowered):
                        _run_tmux("send-keys", "-t", f"={tmux_session}:", "Down", runner=runner, check=False)
                    last_action_at = now_mono
        if time.monotonic() >= deadline:
            if "enter to confirm" in captured.lower():
                # Text sent now would answer the question, and the preselected answer usually ends the client.
                raise RuntimeError("the client is waiting for an answer to a question the launcher does not know")
            return
        time.sleep(0.25)


def _wait_for_claude_copy(config_dir: str, cwd: str, old_id: str, *, started: float, timeout: float = 60.0) -> str | None:
    """Return the id of the conversation copy Claude made from *old_id* on this login."""
    from . import continuity

    folder = continuity.claude_transcript(config_dir, cwd, old_id).parent
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        for path in sorted(folder.glob("*.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True):
            if path.stem != old_id and path.stat().st_mtime >= started:
                return path.stem
        time.sleep(0.5)
    return None


def _paste_and_submit(
    tmux_session: str,
    message: str,
    *,
    runner: Callable[..., Any],
) -> None:
    buffer_name = f"hordebash-{uuid.uuid4().hex[:12]}"
    _run_tmux("load-buffer", "-b", buffer_name, "-", runner=runner, input_text=message)
    _run_tmux(
        "paste-buffer",
        "-d",
        "-p",
        "-b",
        buffer_name,
        "-t",
        f"={tmux_session}:",
        runner=runner,
    )
    time.sleep(0.05)
    _run_tmux("send-keys", "-t", f"={tmux_session}:", "Enter", runner=runner)


def _snapshot_codex_rollouts(codex_home: str) -> set[str]:
    pattern = os.path.join(codex_home, "sessions", "*", "*", "*", "rollout-*.jsonl")
    return {os.path.realpath(path) for path in glob.glob(pattern) if os.path.isfile(path)}


def _parse_rollout_meta(path: Path) -> tuple[str | None, str | None, datetime | None]:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            first_line = handle.readline()
    except OSError:
        return None, None, None
    if not first_line:
        return None, None, None
    try:
        record = json.loads(first_line)
    except ValueError:
        return None, None, None
    if not isinstance(record, dict) or record.get("type") != "session_meta":
        return None, None, None
    payload = record.get("payload")
    if not isinstance(payload, dict):
        return None, None, None
    thread_id = payload.get("id")
    cwd = payload.get("cwd")
    ts_raw = payload.get("timestamp") or record.get("timestamp")
    ts: datetime | None = None
    if isinstance(ts_raw, str):
        try:
            parsed = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
            ts = parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
        except ValueError:
            ts = None
    return (
        thread_id if isinstance(thread_id, str) and thread_id else None,
        cwd if isinstance(cwd, str) and cwd else None,
        ts,
    )


def find_codex_thread(
    codex_home: str,
    cwd: str,
    started_at: datetime,
    *,
    existing_paths: set[str] | None = None,
) -> str | None:
    """Find a newly created Codex thread ID under *codex_home* matching *cwd* and *started_at*."""
    target_cwd = os.path.realpath(cwd)
    started_epoch = started_at.timestamp() - 2.0
    pattern = os.path.join(codex_home, "sessions", "*", "*", "*", "rollout-*.jsonl")
    candidates: list[tuple[float, Path]] = []
    for raw_path in glob.glob(pattern):
        resolved = os.path.realpath(raw_path)
        if existing_paths is not None and resolved in existing_paths:
            continue
        path = Path(raw_path)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue
        if mtime < started_epoch:
            continue
        candidates.append((mtime, path))

    candidates.sort(key=lambda item: item[0], reverse=True)
    for _mtime, path in candidates:
        thread_id, meta_cwd, meta_ts = _parse_rollout_meta(path)
        if thread_id is None or meta_cwd is None:
            continue
        if os.path.realpath(meta_cwd) != target_cwd:
            continue
        if meta_ts is not None and meta_ts.timestamp() < started_epoch:
            continue
        return thread_id
    return None


def _wait_for_codex_thread(
    codex_home: str,
    cwd: str,
    started_at: datetime,
    *,
    existing_paths: set[str],
    timeout: float,
) -> str | None:
    found = find_codex_thread(codex_home, cwd, started_at, existing_paths=existing_paths)
    if found is not None or timeout <= 0:
        return found
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(0.2)
        found = find_codex_thread(codex_home, cwd, started_at, existing_paths=existing_paths)
        if found is not None:
            return found
    return None


def _launch_tmux_and_record(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    *,
    ctx: dict[str, Any],
    workspace: str,
    account_id: str | None,
    account_ref: str,
    account_home: str,
    prompt: str,
    native_id: str | None,
    resume_mode: bool,
    account_changed: bool,
    runner: Callable[..., Any],
    started_at: datetime,
    ready_timeout: float,
    rollout_timeout: float,
) -> dict[str, Any]:
    session_id = ctx["session_id"]
    backend = ctx["backend"]
    display_id = ctx["display_id"]
    tmux_session = _tmux_session_name(display_id)

    identity_mod = _identity_module()
    binding_id, secret = identity_mod.issue_binding(conn, session_id, backend)
    bindings_dir = os.path.join(os.path.expanduser(settings.fleet_dir), "bindings")
    secret_path = identity_mod.write_secret_file(bindings_dir, binding_id, secret)

    forwarder_cmd = _forwarder_command(settings, binding_id, secret_path)
    mcp_config_path = (
        _write_claude_mcp_config(settings, binding_id, forwarder_cmd)
        if backend == "claude-code"
        else None
    )

    argv = _build_client_argv(
        settings,
        backend=backend,
        model=ctx["model"],
        effort=ctx["effort"],
        workspace=workspace,
        forwarder_cmd=forwarder_cmd,
        native_id=native_id,
        resume_mode=resume_mode,
        mcp_config_path=mcp_config_path,
    )
    proc_env, set_vars, unset_keys = _build_child_env(backend, account_home)
    wrapped_cmd = _wrap_env_command(argv, set_vars=set_vars, unset_keys=unset_keys)

    now_iso = _now()
    attempt_id = _new_id()
    with _write_tx(conn):
        gen_row = conn.execute(
            "SELECT binding_generation FROM sessions WHERE id = ?",
            (session_id,),
        ).fetchone()
        binding_generation = int(gen_row[0]) if gen_row is not None else ctx["binding_generation"]

        conv_row = conn.execute(
            "SELECT id, native_id FROM conversations WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if conv_row is None:
            conversation_id = _new_id()
            conn.execute(
                "INSERT INTO conversations(id, run_id, session_id, backend, native_id, cwd, "
                "created_at, updated_at, revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                (conversation_id, ctx["run_id"], session_id, backend, native_id, workspace, now_iso, now_iso),
            )
        else:
            conversation_id = str(conv_row[0])
            conn.execute(
                "UPDATE conversations SET cwd = COALESCE(cwd, ?), native_id = COALESCE(native_id, ?), "
                "updated_at = ?, revision = revision + 1 WHERE id = ?",
                (workspace, native_id, now_iso, conversation_id),
            )

        prior_row = conn.execute(
            "SELECT id, attempt_number FROM attempts WHERE session_id = ? ORDER BY attempt_number DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        prior_attempt_id = str(prior_row[0]) if prior_row is not None else None
        attempt_number = (int(prior_row[1]) + 1) if prior_row is not None else 1

        conn.execute(
            "UPDATE attempts SET is_current = 0, ended_at = COALESCE(ended_at, ?), "
            "end_reason = COALESCE(end_reason, 'replaced'), updated_at = ?, revision = revision + 1 "
            "WHERE session_id = ? AND is_current = 1",
            (now_iso, now_iso, session_id),
        )
        conn.execute(
            "INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, "
            "binding_generation, prior_attempt_id, account_id, verified_home_ref, "
            "observed_model, observed_effort, state, is_current, created_at, updated_at, revision) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'starting', 1, ?, ?, 1)",
            (
                attempt_id,
                ctx["run_id"],
                session_id,
                conversation_id,
                attempt_number,
                binding_generation,
                prior_attempt_id,
                account_id,
                account_home,
                ctx["model"],
                ctx["effort"],
                now_iso,
                now_iso,
            ),
        )
        conn.execute(
            "UPDATE sessions SET state = 'starting', updated_at = ?, revision = revision + 1 WHERE id = ?",
            (now_iso, session_id),
        )

    existing_rollouts = (
        _snapshot_codex_rollouts(account_home)
        if backend == "codex" and native_id is None
        else set()
    )

    try:
        has_proc = _run_tmux("has-session", "-t", f"={tmux_session}", runner=runner, check=False)
        if getattr(has_proc, "returncode", 1) == 0:
            if not resume_mode:
                raise RuntimeError(f"tmux session already exists: {tmux_session}")
            _run_tmux("kill-session", "-t", f"={tmux_session}", runner=runner)

        new_args = ["new-session", "-d", "-s", tmux_session, "-c", workspace]
        for key, value in set_vars.items():
            new_args.extend(["-e", f"{key}={value}"])
        new_args.extend(["--", "exec " + shlex.join(wrapped_cmd)])  # the pane runs the client itself, under any shell
        _run_tmux(*new_args, runner=runner, env=proc_env)
        for key, value in (("HORDEBASH_AGENT_ID", ctx["session_id"]), ("HORDEBASH_RUN_ID", ctx["run_id"]), ("HORDEBASH_ROLE", ctx["role"])):
            _run_tmux("set-environment", "-t", f"={tmux_session}", key, value, runner=runner, check=False)

        pane_proc = _run_tmux(
            "list-panes",
            "-t",
            f"={tmux_session}:",
            "-F",
            "#{pane_id}\t#{pane_pid}",
            runner=runner,
        )
        pane_lines = (getattr(pane_proc, "stdout", "") or "").strip().splitlines()
        pane_id = ""
        pane_pid = ""
        if pane_lines and "\t" in pane_lines[0]:
            pane_id, pane_pid = pane_lines[0].split("\t", 1)
        transport_ref = f"{TMUX_SOCKET}:{tmux_session}:{pane_id}" if pane_id else f"{TMUX_SOCKET}:{tmux_session}"

        event = ("rotation" if account_changed else "resume") if resume_mode else None
        first_message = _render_first_message(ctx, prompt=prompt, event=event)
        _wait_for_pane_ready(tmux_session, runner=runner, timeout=ready_timeout)
        _paste_and_submit(tmux_session, first_message, runner=runner)

        if backend == "codex" and native_id is None:
            native_id = _wait_for_codex_thread(
                account_home,
                workspace,
                started_at,
                existing_paths=existing_rollouts,
                timeout=rollout_timeout,
            )
    except BaseException:
        fail_iso = _now()
        with _write_tx(conn):
            conn.execute(
                "UPDATE attempts SET state = 'failed', is_current = 0, ended_at = ?, "
                "end_reason = 'launch_failed', updated_at = ?, revision = revision + 1 WHERE id = ?",
                (fail_iso, fail_iso, attempt_id),
            )
        raise

    done_iso = _now()
    final_state = "bound" if native_id is not None else "starting"
    with _write_tx(conn):
        conn.execute(
            "UPDATE attempts SET transport_ref = ?, process_identity = ?, state = ?, "
            "updated_at = ?, revision = revision + 1 WHERE id = ?",
            (transport_ref, pane_pid or None, final_state, done_iso, attempt_id),
        )
        if native_id is not None:
            conn.execute(
                "UPDATE conversations SET native_id = COALESCE(native_id, ?), updated_at = ?, "
                "revision = revision + 1 WHERE id = ?",
                (native_id, done_iso, conversation_id),
            )
            conn.execute(
                "UPDATE sessions SET state = 'bound', updated_at = ?, revision = revision + 1 WHERE id = ?",
                (done_iso, session_id),
            )
            _record_event(
                conn,
                at=done_iso,
                run_id=ctx["run_id"],
                action="session_bound",
                subjects=[display_id],
                data={
                    "backend": backend,
                    "binding_generation": binding_generation,
                    "attempt_number": attempt_number,
                },
            )
        if resume_mode and account_changed:
            _record_event(
                conn,
                at=done_iso,
                run_id=ctx["run_id"],
                action="account_switched",
                subjects=[display_id],
                data={
                    "backend": backend,
                    "binding_generation": binding_generation,
                    "attempt_number": attempt_number,
                },
            )

    return {
        "result": "resumed" if resume_mode else "launched",
        "session_id": session_id,
        "display_id": display_id,
        "backend": backend,
        "model": ctx["model"],
        "effort": ctx["effort"],
        "state": final_state,
        "native_id": native_id,
        "account_ref": account_ref,
        "binding_id": binding_id,
        "binding_generation": binding_generation,
        "attempt_id": attempt_id,
        "attempt_number": attempt_number,
        "tmux_socket": TMUX_SOCKET,
        "tmux_session": tmux_session,
        "transport_ref": transport_ref,
        "mcp_config": str(mcp_config_path) if mcp_config_path is not None else None,
    }


def launch(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    session_id: str,
    *,
    workspace: str | os.PathLike[str],
    prompt: str = "",
    runner: Callable[..., Any] = subprocess.run,
    now: datetime | str | None = None,
    probe_fn: Callable[[Account, LaunchChoice], availability.Availability] | None = None,
    ready_timeout: float = 10.0,
    rollout_timeout: float = 10.0,
) -> dict[str, Any]:
    """Launch a Claude Code or Codex fleet session interactively in tmux."""
    ctx = _load_session_context(conn, session_id)
    abs_workspace = _resolve_workspace(workspace)
    now_dt = _utc_now(now)

    choice = LaunchChoice(
        role=ctx["role"],
        backend=ctx["backend"],
        model=ctx["model"],
        effort=ctx["effort"],
        source=ctx["model_source"],
    )
    if probe_fn is None:
        client_cmd = settings.clients.get(ctx["backend"])

        def _probe(account: Account, launch_choice: LaunchChoice) -> availability.Availability:
            return availability.probe(
                account,
                launch_choice,
                runner=runner,
                command=client_cmd,
                now=now_dt,
            )

        probe_cb = _probe
    else:
        probe_cb = probe_fn

    selection = _accounts_module().select_account(
        conn,
        choice,
        current_ref=None,
        now=now_dt,
        probe_fn=probe_cb,
        run_id=ctx["run_id"],
    )
    if "account" not in selection:
        return dict(selection)

    selected = selection["account"]
    account_ref = selected.ref if hasattr(selected, "ref") else str(selected)
    account_id, account_home = _resolve_account_details(conn, settings, account_ref, ctx["backend"])
    native_id = str(uuid.uuid4()) if ctx["backend"] == "claude-code" else None

    return _launch_tmux_and_record(
        conn,
        settings,
        ctx=ctx,
        workspace=abs_workspace,
        account_id=account_id,
        account_ref=account_ref,
        account_home=account_home,
        prompt=prompt,
        native_id=native_id,
        resume_mode=False,
        account_changed=False,
        runner=runner,
        started_at=now_dt,
        ready_timeout=ready_timeout,
        rollout_timeout=rollout_timeout,
    )


def resume(
    conn: sqlite3.Connection,
    settings: FleetSettings,
    session_id: str,
    *,
    account_ref: str,
    prompt: str = "",
    workspace: str | os.PathLike[str] | None = None,
    runner: Callable[..., Any] = subprocess.run,
    now: datetime | str | None = None,
    ready_timeout: float = 10.0,
) -> dict[str, Any]:
    """Resume an existing Claude Code or Codex fleet conversation in tmux."""
    ctx = _load_session_context(conn, session_id)
    now_dt = _utc_now(now)

    conv_row = conn.execute(
        "SELECT native_id, cwd FROM conversations WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    if conv_row is None or not conv_row[0]:
        raise FleetError(
            CONTINUITY_ERROR,
            "session has no recorded native conversation to resume",
            details={"reason": "missing"},
        )
    native_id = str(conv_row[0])
    recorded_cwd = str(conv_row[1]) if conv_row[1] else None
    if workspace is not None:
        abs_workspace = _resolve_workspace(workspace)
    elif recorded_cwd is not None:
        abs_workspace = _resolve_workspace(recorded_cwd)
    else:
        raise FleetError(INVALID_ARGUMENT, "workspace is required when conversation cwd is unset")

    prior_row = conn.execute(
        "SELECT a.verified_home_ref, acc.account_ref "
        "FROM attempts a "
        "LEFT JOIN accounts acc ON acc.id = a.account_id "
        "WHERE a.session_id = ? "
        "ORDER BY a.attempt_number DESC LIMIT 1",
        (session_id,),
    ).fetchone()
    prior_home = str(prior_row[0]) if prior_row is not None and prior_row[0] else None
    prior_ref = str(prior_row[1]) if prior_row is not None and prior_row[1] else None

    account_id, account_home = _resolve_account_details(conn, settings, account_ref, ctx["backend"])
    home_changed = prior_home is not None and os.path.realpath(prior_home) != os.path.realpath(account_home)
    account_changed = (prior_ref is not None and prior_ref != account_ref) or home_changed

    claude_fork = ctx["backend"] == "claude-code" and account_changed
    if claude_fork:
        # Interactive Claude refuses another login's session and offers "Copy to <login> and continue":
        # carry the transcript, take that copy in _wait_for_pane_ready, then record the copy's new id.
        if prior_home is None:
            raise FleetError(CONTINUITY_ERROR, "previous Claude home unknown", details={"reason": "missing"})
        from . import continuity

        continuity.claude_carry(prior_home, account_home, abs_workspace, native_id)

    if ctx["backend"] == "codex" and home_changed and prior_home is not None:
        from . import continuity

        continuity.codex_carry(prior_home, account_home, native_id)

    launch_started = time.time()
    result = _launch_tmux_and_record(
        conn,
        settings,
        ctx=ctx,
        workspace=abs_workspace,
        account_id=account_id,
        account_ref=account_ref,
        account_home=account_home,
        prompt=prompt,
        native_id=native_id,
        resume_mode=True,
        account_changed=account_changed,
        runner=runner,
        started_at=now_dt,
        ready_timeout=ready_timeout,
        rollout_timeout=0.0,
    )
    if claude_fork:
        new_id = _wait_for_claude_copy(account_home, abs_workspace, native_id, started=launch_started)
        if new_id is None:
            raise FleetError(CONTINUITY_ERROR, "Claude did not create the copied conversation", details={"reason": "missing"})
        with _write_tx(conn):
            conn.execute("UPDATE conversations SET native_id = ? WHERE session_id = ?", (new_id, session_id))
        result["native_id"] = new_id
    return result

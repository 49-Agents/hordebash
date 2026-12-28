"""Owner CLI operations for opening, attaching, launching, and listing runs."""

from __future__ import annotations

import argparse
import json
import os
import shlex
import sqlite3
import subprocess
from pathlib import Path
from typing import Any, Callable

from . import accounts, availability, config, identity, launcher, models, sessions, store
from .errors import CLOSED, INVALID_ARGUMENT, NOT_BOUND, FleetError
from .sessions import _new_id, _now, _require_non_empty_str, _write_tx

DEFAULT_MANAGER_BACKEND = "claude-code"
DEFAULT_MANAGER_MODELS: dict[str, str] = {
    "claude-code": "claude-sonnet-5-6",
    "codex": "gpt-6.3-astra",
}


def _resolve_repo(repo: str | os.PathLike[str]) -> str:
    raw = os.fspath(repo)
    _require_non_empty_str(raw, "repo")
    abs_repo = os.path.abspath(os.path.expanduser(raw))
    if not os.path.isdir(abs_repo):
        raise FleetError(INVALID_ARGUMENT, f"repo does not exist: {abs_repo}")
    return abs_repo


def _resolve_repo_head(repo: str) -> str:
    proc = subprocess.run(
        ["git", "-C", repo, "rev-parse", "--verify", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        detail = (proc.stderr or proc.stdout or "git rev-parse HEAD failed").strip()
        raise FleetError(INVALID_ARGUMENT, f"cannot resolve HEAD for repo {repo}: {detail}")
    return proc.stdout.strip()


def _normalize_mode(mode: str) -> str:
    if mode == "plan-only":
        return "plan"
    if mode in ("build", "plan"):
        return mode
    raise FleetError(INVALID_ARGUMENT, f"unknown mode: {mode!r}")


def _resolve_manager_choice(
    backend: str,
    model: str | None = None,
    effort: str | None = None,
) -> models.LaunchChoice:
    if backend not in launcher.TMUX_BACKENDS:
        raise FleetError(INVALID_ARGUMENT, f"unsupported manager backend: {backend!r}")
    chosen_model = model if model is not None else DEFAULT_MANAGER_MODELS[backend]
    choice = models.resolve("manager", chosen_model, effort)
    if choice.backend != backend:
        raise FleetError(
            INVALID_ARGUMENT,
            f"model {choice.model!r} belongs to {choice.backend!r}, not {backend!r}",
        )
    return choice


def _resolve_run_and_manager(
    conn: sqlite3.Connection,
    run_ref: str,
    *,
    require_open: bool = True,
) -> dict[str, Any]:
    _require_non_empty_str(run_ref, "run")
    row = conn.execute(
        "SELECT r.id, r.display_id, r.phase, r.root_session_id, "
        "s.id, s.display_id, s.backend, s.model, s.effort, s.state "
        "FROM runs r "
        "LEFT JOIN sessions s ON s.id = r.root_session_id "
        "WHERE r.id = ? OR r.display_id = ?",
        (run_ref, run_ref),
    ).fetchone()
    if row is None:
        raise FleetError(INVALID_ARGUMENT, f"run not found: {run_ref!r}")
    (
        run_id,
        run_display_id,
        phase,
        _root_session_id,
        manager_id,
        manager_display_id,
        backend,
        model,
        effort,
        manager_state,
    ) = row
    if require_open and phase != "open":
        raise FleetError(CLOSED, f"run {run_display_id} is closed")
    if manager_id is None:
        raise FleetError(NOT_BOUND, f"run {run_display_id} has no manager session")
    if require_open and manager_state in ("cancelled", "completed"):
        raise FleetError(CLOSED, f"manager {manager_display_id} is closed")
    return {
        "run_id": str(run_id),
        "run_display_id": str(run_display_id),
        "phase": str(phase),
        "manager_id": str(manager_id),
        "manager_display_id": str(manager_display_id),
        "backend": str(backend),
        "model": str(model),
        "effort": str(effort),
        "state": str(manager_state),
    }


def open_manager_run(
    conn: sqlite3.Connection,
    *,
    goal: str,
    repo: str | os.PathLike[str],
    base_ref: str | None = None,
    mode: str = "build",
    backend: str = DEFAULT_MANAGER_BACKEND,
    model: str | None = None,
    effort: str | None = None,
    name: str = "manager",
    request_id: str | None = None,
    run_id: str | None = None,
    account_refs: list[str] | None = None,
) -> dict[str, Any]:
    """Open a run with its root Manager session and record its repository workspace."""
    _require_non_empty_str(goal, "goal")
    abs_repo = _resolve_repo(repo)
    resolved_base = base_ref.strip() if isinstance(base_ref, str) and base_ref.strip() else _resolve_repo_head(abs_repo)
    store_mode = _normalize_mode(mode)
    choice = _resolve_manager_choice(backend, model, effort)

    actual_run_id = run_id if run_id is not None else _new_id()
    actual_req_id = request_id if request_id is not None else f"owner-open-{actual_run_id}"
    opened = sessions.open_run(
        conn,
        request_id=actual_req_id,
        run_id=actual_run_id,
        goal=goal,
        base_ref=resolved_base,
        mode=store_mode,
        manager={
            "name": name,
            "backend": choice.backend,
            "model": choice.model,
            "effort": choice.effort,
        },
    )
    with _write_tx(conn):
        conn.execute(
            "INSERT OR IGNORE INTO run_workspaces(run_id, repo, created_at) VALUES (?, ?, ?)",
            (opened["run"]["id"], abs_repo, _now()),
        )
        for ref in account_refs or ():
            conn.execute("INSERT OR IGNORE INTO run_accounts(run_id, account_ref) VALUES (?, ?)",
                         (opened["run"]["id"], ref))
    return {
        "run_id": opened["run"]["id"],
        "run_display_id": opened["run"]["display_id"],
        "manager_session_id": opened["manager"]["id"],
        "manager_display_id": opened["manager"]["display_id"],
        "repo": abs_repo,
        "accounts": list(account_refs or []) or "all signed-in accounts",
        "base_ref": resolved_base,
        "mode": mode if mode == "plan-only" else store_mode,
    }


def attach_manager(
    conn: sqlite3.Connection,
    settings: config.FleetSettings,
    *,
    run_ref: str,
    client: str,
) -> dict[str, Any]:
    """Issue a Manager binding and write/format client MCP config without exposing the secret."""
    if client not in launcher.TMUX_BACKENDS:
        raise FleetError(INVALID_ARGUMENT, f"unsupported client: {client!r}")
    info = _resolve_run_and_manager(conn, run_ref, require_open=True)
    manager_id = info["manager_id"]

    binding_id, secret = identity.issue_binding(conn, manager_id, client)
    bindings_dir = os.path.join(os.path.expanduser(settings.fleet_dir), "bindings")
    secret_path = identity.write_secret_file(bindings_dir, binding_id, secret)

    forwarder_cmd = launcher._forwarder_command(settings, binding_id, secret_path)
    mcp_config_path: Path | None = None
    codex_args: list[str] | None = None
    if client == "claude-code":
        mcp_config_path = launcher._write_claude_mcp_config(settings, binding_id, forwarder_cmd)
        quoted_path = shlex.quote(str(mcp_config_path))
        instruction = f"MCP config: {mcp_config_path}\nclaude --mcp-config {quoted_path}"
    else:
        codex_args = launcher._codex_mcp_args(forwarder_cmd)
        instruction = shlex.join(codex_args)

    managers_dir = Path(os.path.expanduser(settings.fleet_dir)) / "managers"
    managers_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    for key in (info["run_id"], info["run_display_id"]):
        target = managers_dir / f"{key}.json"
        target.write_text(json.dumps({"run_id": info["run_id"], "forwarder": forwarder_cmd}), encoding="utf-8")
        os.chmod(target, 0o600)

    gen_row = conn.execute(
        "SELECT binding_generation FROM sessions WHERE id = ?",
        (manager_id,),
    ).fetchone()
    binding_generation = int(gen_row[0]) if gen_row is not None else 0

    return {
        "run_id": info["run_id"],
        "run_display_id": info["run_display_id"],
        "manager_session_id": manager_id,
        "manager_display_id": info["manager_display_id"],
        "client": client,
        "binding_id": binding_id,
        "binding_generation": binding_generation,
        "mcp_config": str(mcp_config_path) if mcp_config_path is not None else None,
        "codex_args": codex_args,
        "instruction": instruction,
    }


def _git_top(path: str) -> str | None:
    proc = subprocess.run(["git", "-C", path, "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                          check=False, timeout=10)
    return proc.stdout.strip() if proc.returncode == 0 and proc.stdout.strip() else None


def join_session(
    conn: sqlite3.Connection,
    settings: config.FleetSettings,
    *,
    native_id: str,
    client: str,
    cwd: str | None = None,
    model: str | None = None,
    goal: str | None = None,
    transcript: str | None = None,
) -> dict[str, Any]:
    """Put a client session started by hand on the fleet as the Manager of its own run (idempotent)."""
    _require_non_empty_str(native_id, "native_id")
    row = conn.execute("SELECT j.run_id, r.display_id, s.display_id FROM joined_sessions j "
                       "JOIN runs r ON r.id = j.run_id JOIN sessions s ON s.id = j.session_id "
                       "WHERE j.native_id = ? AND j.left_at IS NULL", (native_id,)).fetchone()
    if row is not None:
        if goal:
            with _write_tx(conn):
                conn.execute("UPDATE runs SET goal = ? WHERE id = ?", (goal, row[0]))
        return {"run_id": row[0], "run_display_id": row[1], "manager_display_id": row[2], "joined": "already"}
    work = os.path.abspath(os.path.expanduser(cwd or os.getcwd()))
    repo = _git_top(work) or work
    base_ref = None if _git_top(work) else "none"
    label = "Claude Code" if client == "claude-code" else "Codex"
    try:
        choice_model = models.resolve("manager", model, None).model if model else None
        if choice_model and models.resolve("manager", choice_model, None).backend != client:
            choice_model = None
    except Exception:
        choice_model = None
    opened = open_manager_run(conn, goal=goal or f"{label} session in {os.path.basename(work) or work}",
                              repo=repo, base_ref=base_ref, backend=client, model=choice_model)
    attach_manager(conn, settings, run_ref=opened["run_id"], client=client)
    with _write_tx(conn):
        conn.execute("INSERT OR REPLACE INTO joined_sessions(native_id, client, run_id, session_id, cwd, transcript, "
                     "joined_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                     (native_id, client, opened["run_id"], opened["manager_session_id"], work, transcript, _now()))
    return {"run_id": opened["run_id"], "run_display_id": opened["run_display_id"],
            "manager_display_id": opened["manager_display_id"], "joined": "new"}


def leave_session(conn: sqlite3.Connection, *, native_id: str) -> dict[str, Any]:
    """Mark a hand-started session as ended when its client exits."""
    row = conn.execute("SELECT session_id FROM joined_sessions WHERE native_id = ? AND left_at IS NULL",
                       (native_id,)).fetchone()
    if row is None:
        return {"left": False}
    now = _now()
    with _write_tx(conn):
        conn.execute("UPDATE joined_sessions SET left_at = ? WHERE native_id = ?", (now, native_id))
        conn.execute("UPDATE sessions SET state = 'completed', updated_at = ?, revision = revision + 1 "
                     "WHERE id = ? AND state NOT IN ('completed', 'cancelled', 'stopped')", (now, row[0]))
    return {"left": True}


def _launched_by_fleet_or_headless() -> bool:
    """True for sessions the fleet started itself, and for one-shot runs (claude -p, codex exec)."""
    if "hordebash-fleet" in os.environ.get("TMUX", "") or os.environ.get("HORDEBASH_FLEET_SESSION"):
        return True
    try:
        pid = int(os.environ.get("HORDEBASH_HOOK_PARENT") or os.getppid())
    except ValueError:
        pid = os.getppid()
    for _ in range(8):
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as fh:
                argv = [a.decode(errors="replace") for a in fh.read().split(b"\0") if a]
            with open(f"/proc/{pid}/stat", "r") as fh:
                pid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            return False
        name = os.path.basename(argv[0]) if argv else ""
        if name in ("claude", "codex") or (len(argv) > 1 and os.path.basename(argv[1]) in ("claude", "codex")):
            return any(a in ("-p", "--print", "exec") for a in argv[1:])
        if pid <= 1:
            return False
    return False


def run_hook(conn: sqlite3.Connection, settings: config.FleetSettings, *, event: str, client: str,
             payload: dict[str, Any]) -> dict[str, Any]:
    """Join on session start, leave on session end; skips fleet-launched and one-shot sessions."""
    native = payload.get("session_id") or payload.get("thread_id") or payload.get("conversation_id")
    if not native or _launched_by_fleet_or_headless():
        return {"skipped": True}
    if event == "end":
        return leave_session(conn, native_id=str(native))
    model = payload.get("model")
    if isinstance(model, dict):
        model = model.get("id") or model.get("name")
    return join_session(conn, settings, native_id=str(native), client=client, cwd=payload.get("cwd"),
                        model=model if isinstance(model, str) else None,
                        transcript=payload.get("transcript_path"))


def launch_manager(
    conn: sqlite3.Connection,
    settings: config.FleetSettings,
    *,
    run_ref: str,
    backend: str,
    model: str | None = None,
    effort: str | None = None,
    prompt: str = "",
    runner: Callable[..., Any] = subprocess.run,
    probe_fn: Callable[[config.Account, models.LaunchChoice], availability.Availability] | None = None,
    ready_timeout: float = 10.0,
    rollout_timeout: float = 10.0,
) -> dict[str, Any]:
    """Launch the run's root Manager session in tmux using the run's repo as workspace."""
    info = _resolve_run_and_manager(conn, run_ref, require_open=True)
    manager_id = info["manager_id"]

    ws_row = conn.execute(
        "SELECT repo FROM run_workspaces WHERE run_id = ?",
        (info["run_id"],),
    ).fetchone()
    if ws_row is None or not ws_row[0]:
        raise FleetError(
            INVALID_ARGUMENT,
            f"run {info['run_display_id']} has no recorded workspace repo",
        )
    repo = str(ws_row[0])

    if model is None and info["backend"] == backend:
        target_model = info["model"]
        if effort is not None:
            choice = models.resolve("manager", target_model, effort)
            target_effort = choice.effort
        else:
            target_effort = info["effort"]
    else:
        choice = _resolve_manager_choice(backend, model, effort)
        target_model = choice.model
        target_effort = choice.effort

    if (backend, target_model, target_effort) != (info["backend"], info["model"], info["effort"]):
        with _write_tx(conn):
            conn.execute(
                "UPDATE sessions SET backend = ?, model = ?, effort = ?, updated_at = ?, "
                "revision = revision + 1 WHERE id = ?",
                (backend, target_model, target_effort, _now(), manager_id),
            )

    accounts.sync_inventory(conn, settings)
    return launcher.launch(
        conn,
        settings,
        manager_id,
        workspace=repo,
        prompt=prompt,
        runner=runner,
        probe_fn=probe_fn,
        ready_timeout=ready_timeout,
        rollout_timeout=rollout_timeout,
    )


def list_open_runs(db_path: str | os.PathLike[str]) -> list[dict[str, Any]]:
    """List open runs with their Manager and session counts by state without modifying the store."""
    expanded = os.path.expanduser(os.fspath(db_path))
    real_path = os.path.realpath(expanded)
    legacy = os.path.realpath(os.path.expanduser(store.LEGACY_STATE_PATH))
    if real_path == legacy or os.path.basename(expanded) == "state.sqlite3" or os.path.basename(real_path) == "state.sqlite3":
        store._refuse(f"{real_path}: a state.sqlite3 file is never a fleet store")

    if not os.path.exists(real_path):
        return []
    store._validate_existing(real_path)

    uri = f"{Path(real_path).as_uri()}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    try:
        run_rows = conn.execute(
            "SELECT r.id, r.display_id, r.goal, r.base_ref, r.mode, r.phase, "
            "m.id, m.display_id, m.backend, m.model, m.effort, m.state, "
            "rw.repo "
            "FROM runs r "
            "LEFT JOIN sessions m ON m.id = r.root_session_id "
            "LEFT JOIN run_workspaces rw ON rw.run_id = r.id "
            "WHERE r.phase = 'open' "
            "ORDER BY r.rowid ASC"
        ).fetchall()
        if not run_rows:
            return []

        run_ids = [str(row[0]) for row in run_rows]
        placeholders = ",".join("?" for _ in run_ids)
        count_rows = conn.execute(
            f"SELECT run_id, state, COUNT(*) FROM sessions "
            f"WHERE run_id IN ({placeholders}) GROUP BY run_id, state",
            run_ids,
        ).fetchall()
        counts_by_run: dict[str, dict[str, int]] = {}
        for r_id, s_state, cnt in count_rows:
            counts_by_run.setdefault(str(r_id), {})[str(s_state)] = int(cnt)

        items: list[dict[str, Any]] = []
        for (
            r_id,
            r_display,
            goal,
            base_ref,
            mode,
            phase,
            m_id,
            m_display,
            m_backend,
            m_model,
            m_effort,
            m_state,
            repo,
        ) in run_rows:
            items.append(
                {
                    "run_id": str(r_id),
                    "display_id": str(r_display),
                    "mode": "plan-only" if mode == "plan" else str(mode),
                    "phase": str(phase),
                    "base_ref": str(base_ref),
                    "repo": str(repo) if repo is not None else None,
                    "goal": str(goal),
                    "manager": (
                        {
                            "id": str(m_id),
                            "display_id": str(m_display),
                            "backend": str(m_backend),
                            "model": str(m_model),
                            "effort": str(m_effort),
                            "state": str(m_state),
                        }
                        if m_id is not None
                        else None
                    ),
                    "session_counts": counts_by_run.get(str(r_id), {}),
                }
            )
        return items
    finally:
        conn.close()


def _add_common_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--db",
        default=None,
        help="path to the fleet SQLite store (defaults to settings db_path)",
    )
    parser.add_argument(
        "--settings",
        default=None,
        help="path to fleet settings JSON",
    )



def _manager_forwarder(settings: config.FleetSettings, run_ref: str) -> list[str]:
    path = Path(os.path.expanduser(settings.fleet_dir)) / "managers" / f"{run_ref}.json"
    if not path.exists():
        raise FleetError(INVALID_ARGUMENT, f"no Manager attached for run {run_ref}; run `manager attach` first")
    return json.loads(path.read_text(encoding="utf-8"))["forwarder"]


async def _call_tools(forwarder: list[str], calls: list[tuple[str, dict[str, Any]]]) -> list[tuple[bool, str]]:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(command=forwarder[0], args=forwarder[1:])
    out: list[tuple[bool, str]] = []
    async with stdio_client(params) as (reader, writer):
        async with ClientSession(reader, writer) as session:
            await session.initialize()
            for name, arguments in calls:
                res = await session.call_tool(name, arguments)
                text = "\n".join(getattr(c, "text", str(c)) for c in res.content)
                out.append((bool(res.is_error), text))
    return out


def manager_call(settings: config.FleetSettings, run_ref: str, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
    import asyncio

    return asyncio.run(_call_tools(_manager_forwarder(settings, run_ref), [(tool, arguments)]))[0]


def manager_wait(settings: config.FleetSettings, run_ref: str, timeout_s: float) -> dict[str, Any]:
    """Block until the Manager has unhandled mail (or timeout); never uses a model."""
    import time

    deadline = time.monotonic() + timeout_s
    generation = 0
    first = True
    while True:
        remaining = deadline - time.monotonic()
        step = 0 if first else max(0, min(50, int(remaining)))
        err, text = manager_call(settings, run_ref, "hordebash_wait", {"observed_generation": generation, "timeout": step})
        if err:
            raise FleetError(INVALID_ARGUMENT, text)
        res = json.loads(text)
        if res.get("available", 0) > 0 or (not first and res.get("ready")):
            return {"mail": True, "available": res.get("available", 0)}
        generation = int(res.get("generation", generation))
        first = False
        if time.monotonic() >= deadline:
            return {"mail": False}

def _checked_accounts(settings: config.FleetSettings, raw: str | None) -> list[str] | None:
    if not raw:
        return None
    refs = [r.strip() for r in raw.split(",") if r.strip()]
    known = {a.ref for a in settings.accounts}
    unknown = [r for r in refs if r not in known]
    if unknown:
        raise FleetError(INVALID_ARGUMENT, f"unknown accounts {unknown}; known: {sorted(known)}")
    return refs


def add_manager_subparser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    manager_parser = subparsers.add_parser("manager", help="owner commands for runs and the root Manager")
    mgr_sub = manager_parser.add_subparsers(dest="manager_command", required=True)

    open_p = mgr_sub.add_parser("open", help="open a new run and root Manager session")
    open_p.add_argument("--goal", required=True, help="run goal")
    open_p.add_argument("--repo", required=True, help="path to the run repository")
    open_p.add_argument("--base-ref", default=None, help="base git ref (defaults to repo HEAD)")
    open_p.add_argument(
        "--mode",
        choices=("build", "plan-only"),
        default="build",
        help="run mode",
    )
    open_p.add_argument("--accounts", default=None,
                        help="comma-separated account refs from settings this run may use (default: all)")
    _add_common_options(open_p)

    attach_p = mgr_sub.add_parser("attach", help="attach an existing client session as Manager")
    attach_p.add_argument("--run", required=True, help="run ID or display ID")
    attach_p.add_argument(
        "--client",
        required=True,
        choices=launcher.TMUX_BACKENDS,
        help="client to generate MCP attachment config for",
    )
    _add_common_options(attach_p)

    launch_p = mgr_sub.add_parser("launch", help="launch the root Manager in tmux")
    launch_p.add_argument("--run", required=True, help="run ID or display ID")
    launch_p.add_argument(
        "--backend",
        required=True,
        choices=launcher.TMUX_BACKENDS,
        help="Manager backend",
    )
    launch_p.add_argument("--model", default=None, help="Manager model ID")
    launch_p.add_argument("--effort", default=None, help="Manager effort level")
    launch_p.add_argument("--prompt", default="", help="initial Manager prompt")
    _add_common_options(launch_p)

    call_p = mgr_sub.add_parser("call", help="call one fleet tool as the run's Manager")
    call_p.add_argument("--run", required=True, help="run ID or display ID")
    call_p.add_argument("tool", help="tool name, e.g. hordebash_start_planner")
    call_p.add_argument("arguments", nargs="?", default="{}", help="JSON arguments")
    _add_common_options(call_p)

    wait_p = mgr_sub.add_parser("wait", help="block until the Manager has mail (no model use)")
    wait_p.add_argument("--run", required=True, help="run ID or display ID")
    wait_p.add_argument("--timeout", type=float, default=3300.0, help="seconds before giving up")
    _add_common_options(wait_p)

    join_p = mgr_sub.add_parser("join", help="put this client session on the fleet as Manager of its own run")
    join_p.add_argument("--native-id", default=None, help="client session id (default: from the environment)")
    join_p.add_argument("--client", default=None, choices=["claude-code", "codex"])
    join_p.add_argument("--cwd", default=None)
    join_p.add_argument("--model", default=None)
    join_p.add_argument("--goal", default=None, help="set or replace the run goal")
    join_p.add_argument("--transcript", default=None)
    leave_p = mgr_sub.add_parser("leave", help="mark a joined client session as ended")
    leave_p.add_argument("--native-id", required=True)
    hook_p = mgr_sub.add_parser("hook", help="client start/end hook: reads the hook's JSON on stdin")
    hook_p.add_argument("--event", required=True, choices=["start", "end"])
    hook_p.add_argument("--client", required=True, choices=["claude-code", "codex"])
    _add_common_options(hook_p)
    _add_common_options(join_p)
    _add_common_options(leave_p)
    list_p = mgr_sub.add_parser("list", help="list open runs and session counts")
    _add_common_options(list_p)


def run_manager_command(args: argparse.Namespace) -> int:
    settings = config.load_settings(args.settings)
    db_path = args.db if args.db is not None else settings.db_path
    subcmd = args.manager_command

    if subcmd == "call":
        err, text = manager_call(settings, args.run, args.tool, json.loads(args.arguments))
        print(text)
        return 1 if err else 0
    if subcmd == "wait":
        print(json.dumps(manager_wait(settings, args.run, args.timeout)))
        return 0

    if subcmd == "list":
        runs = list_open_runs(db_path)
        print(json.dumps({"runs": runs}, indent=2))
        return 0

    conn = store.open_fleet_store(db_path)
    try:
        if subcmd == "hook":
            import sys
            try:
                payload = json.loads(sys.stdin.read() or "{}")
            except ValueError:
                payload = {}
            print(json.dumps(run_hook(conn, settings, event=args.event, client=args.client, payload=payload)))
            return 0
        if subcmd == "join":
            native = args.native_id or os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("CODEX_THREAD_ID")
            client = args.client or ("claude-code" if os.environ.get("CLAUDE_CODE_SESSION_ID") else "codex")
            if not native:
                raise FleetError(INVALID_ARGUMENT, "no session id: pass --native-id")
            print(json.dumps(join_session(conn, settings, native_id=native, client=client, cwd=args.cwd,
                                          model=args.model, goal=args.goal, transcript=args.transcript)))
            return 0
        if subcmd == "leave":
            print(json.dumps(leave_session(conn, native_id=args.native_id)))
            return 0
        if subcmd == "open":
            result = open_manager_run(
                conn,
                goal=args.goal,
                repo=args.repo,
                base_ref=args.base_ref,
                mode=args.mode,
                account_refs=_checked_accounts(settings, args.accounts),
            )
            print(json.dumps(result, indent=2))
            return 0
        if subcmd == "attach":
            result = attach_manager(
                conn,
                settings,
                run_ref=args.run,
                client=args.client,
            )
            print(result["instruction"])
            return 0
        if subcmd == "launch":
            result = launch_manager(
                conn,
                settings,
                run_ref=args.run,
                backend=args.backend,
                model=args.model,
                effort=args.effort,
                prompt=args.prompt,
            )
            print(json.dumps(result, indent=2))
            return 0 if result.get("result") == "launched" else 1
    finally:
        conn.close()

    raise FleetError(INVALID_ARGUMENT, f"unknown manager command: {subcmd!r}")

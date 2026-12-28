"""Tmux mail wake nudger for idle Claude Code and Codex fleet sessions."""

from __future__ import annotations

import logging
import re
import shutil
import signal
import sqlite3
import subprocess
import threading
import time
import uuid
from typing import Any, Callable

from . import mail
from .launcher import TMUX_BACKENDS, TMUX_SOCKET
from .store import open_fleet_store

DEFAULT_INTERVAL_S = 2.0
DEFAULT_GRACE_SECONDS = 2.0
NUDGE_TEXT = "You have new Hordebash mail. Call hordebash_inbox_next."

_SHELL_COMMANDS = frozenset({"bash", "sh", "zsh", "fish", "dash", "login", "-bash", "-zsh"})
_PROMPT_RE = re.compile(r"^\s*[>❯›](?:\s.*|$)")
_WORKING_RE = re.compile(
    r"^\s*(?:[•*⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●○◉◎]\s*)?working(?:\s*\(.*|\.\.\.|\s*)$",
    re.IGNORECASE,
)
_BUSY_OR_DIALOG_MARKERS = (
    "esc to interrupt",
    "enter to confirm",
    "esc to cancel",
    "press enter to continue",
    "yes, i trust this",
    "yes, i accept",
)

LOGGER = logging.getLogger("hordebash.fleet.waker")


def _tmux_executable() -> str:
    return shutil.which("tmux") or "tmux"


def _parse_transport_ref(transport_ref: str | None, display_id: str) -> tuple[str, str, str]:
    default_session = f"fleet-{display_id}"
    if not transport_ref:
        return TMUX_SOCKET, f"={default_session}:", f"={default_session}:"
    parts = transport_ref.split(":")
    if len(parts) >= 3:
        socket = parts[0] or TMUX_SOCKET
        session_name = parts[1] or default_session
        pane_id = parts[2]
        session_target = f"={session_name}:"
        pane_target = pane_id if pane_id.startswith("%") else session_target
        return socket, session_target, pane_target
    if len(parts) == 2:
        socket = parts[0] or TMUX_SOCKET
        session_name = parts[1] or default_session
        target = f"={session_name}:"
        return socket, target, target
    target = f"={transport_ref}:"
    return TMUX_SOCKET, target, target


def _run_tmux(
    *args: str,
    runner: Callable[..., Any],
    socket: str,
    input_text: str | None = None,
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
    return runner(cmd, **kwargs)


def is_pane_idle(captured: str, *, backend: str | None = None) -> bool:
    """Return True when the captured pane shows an input prompt and no active working marker."""
    if not isinstance(captured, str) or not captured.strip():
        return False
    lines = [line.rstrip() for line in captured.splitlines() if line.strip()]
    tail = lines[-12:]
    for line in tail:
        lowered = line.lower()
        if any(marker in lowered for marker in _BUSY_OR_DIALOG_MARKERS):
            return False
        if _WORKING_RE.match(line):
            return False
    for line in tail[-8:]:
        if _PROMPT_RE.match(line):
            return True
    return False


def _pane_is_live_client(
    socket: str,
    session_target: str,
    *,
    runner: Callable[..., Any],
) -> bool:
    proc = _run_tmux(
        "list-panes",
        "-t",
        session_target,
        "-F",
        "#{pane_id}\t#{pane_current_command}",
        runner=runner,
        socket=socket,
    )
    if getattr(proc, "returncode", 1) != 0:
        return False
    lines = [line for line in (getattr(proc, "stdout", "") or "").splitlines() if line.strip()]
    if not lines:
        return False
    for line in lines:
        parts = line.split("\t", 1)
        cmd = (parts[1] if len(parts) == 2 else parts[0]).strip().lower()
        if not cmd or cmd in _SHELL_COMMANDS or cmd.endswith("/bash") or cmd.endswith("/zsh"):
            continue
        return True
    return False


def _nudge_pane(
    socket: str,
    target: str,
    *,
    runner: Callable[..., Any],
    text: str | None = None,
) -> bool:
    buffer_name = f"hordebash-wake-{uuid.uuid4().hex[:12]}"
    load_proc = _run_tmux(
        "load-buffer",
        "-b",
        buffer_name,
        "-",
        runner=runner,
        socket=socket,
        input_text=text or NUDGE_TEXT,
    )
    if getattr(load_proc, "returncode", 1) != 0:
        return False
    paste_proc = _run_tmux(
        "paste-buffer",
        "-d",
        "-p",
        "-b",
        buffer_name,
        "-t",
        target,
        runner=runner,
        socket=socket,
    )
    if getattr(paste_proc, "returncode", 1) != 0:
        return False
    enter_proc = _run_tmux(
        "send-keys",
        "-t",
        target,
        "Enter",
        runner=runner,
        socket=socket,
    )
    return getattr(enter_proc, "returncode", 1) == 0


def wake_once(
    conn: sqlite3.Connection,
    *,
    runner: Callable[..., Any] = subprocess.run,
    grace_seconds: int | float = DEFAULT_GRACE_SECONDS,
) -> list[dict[str, Any]]:
    """Nudge idle Claude Code and Codex tmux panes that have pending mail hints."""
    hints = mail.pending_hints(conn, grace_seconds=grace_seconds)
    nudged: list[dict[str, Any]] = []
    for hint in hints:
        session_id = hint["session_id"]
        row = conn.execute(
            "SELECT a.transport_ref, s.display_id, s.backend, s.state "
            "FROM attempts a "
            "JOIN sessions s ON s.id = a.session_id "
            "WHERE a.session_id = ? "
            "AND a.is_current = 1 "
            "AND a.ended_at IS NULL "
            "AND s.backend IN ('claude-code', 'codex') "
            "AND s.state NOT IN ('cancelled', 'completed', 'stopped')",
            (session_id,),
        ).fetchone()
        if row is None:
            continue
        transport_ref, display_id, backend, _state = row
        if backend not in TMUX_BACKENDS:
            continue

        socket, session_target, pane_target = _parse_transport_ref(transport_ref, str(display_id))
        if not _pane_is_live_client(socket, session_target, runner=runner):
            continue

        cap_proc = _run_tmux(
            "capture-pane",
            "-p",
            "-t",
            pane_target,
            runner=runner,
            socket=socket,
        )
        if getattr(cap_proc, "returncode", 1) != 0:
            continue
        captured = getattr(cap_proc, "stdout", "") or ""
        if not is_pane_idle(captured, backend=str(backend)):
            continue

        if _nudge_pane(socket, pane_target, runner=runner):
            mail.mark_hint_sent(conn, session_id)
            nudged.append(
                {
                    "session_id": session_id,
                    "display_id": str(display_id),
                    "target": pane_target,
                }
            )
    return nudged


def run_forever(
    db_path: str,
    interval: float = DEFAULT_INTERVAL_S,
    *,
    stop_event: threading.Event | None = None,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Poll the fleet store and wake idle tmux sessions until stopped."""
    if interval <= 0:
        raise ValueError("interval must be positive")

    owns_stop = stop_event is None
    stop = stop_event if stop_event is not None else threading.Event()
    previous_sigterm = None
    if owns_stop and threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            stop.set()

        previous_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)

    conn = open_fleet_store(db_path)
    try:
        while not stop.is_set():
            try:
                wake_once(conn, runner=runner)
            except (OSError, RuntimeError, sqlite3.Error) as exc:
                LOGGER.warning("wake_once failed: %s", exc.__class__.__name__)
            if stop.wait(float(interval)):
                break
    finally:
        conn.close()
        if previous_sigterm is not None:
            signal.signal(signal.SIGTERM, previous_sigterm)

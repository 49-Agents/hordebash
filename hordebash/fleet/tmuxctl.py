"""Small tmux helpers for fleet-owned sessions (no dependency on legacy hordebash.tmux)."""
from __future__ import annotations

import shutil
import subprocess

DEFAULT_SOCKET = "hordebash-fleet"
SHELL_COMMANDS = {"bash", "sh", "zsh", "fish", "dash", "login", "-bash", "-zsh"}
OWNER_KEYS = ("HORDEBASH_AGENT_ID", "HORDEBASH_RUN_ID", "HORDEBASH_ROLE")


def _prefix(socket: str | None) -> list[str]:
    tmux = shutil.which("tmux")
    if not tmux:
        raise RuntimeError("tmux is not installed")
    value = socket or DEFAULT_SOCKET
    return [tmux, "-S", value] if "/" in value else [tmux, "-L", value]


def _run(*args: str, socket: str | None = None) -> str:
    result = subprocess.run([*_prefix(socket), *args], text=True, capture_output=True, check=False, timeout=20)
    if result.returncode:
        raise RuntimeError((result.stderr or result.stdout or "tmux command failed").strip())
    return result.stdout


def alive(session: str, socket: str | None = None) -> bool:
    try:
        prefix = _prefix(socket)
    except RuntimeError:
        return False
    return subprocess.run([*prefix, "has-session", "-t", f"={session}"], capture_output=True, check=False).returncode == 0


def metadata(session: str, socket: str | None = None) -> dict[str, str]:
    values: dict[str, str] = {}
    for line in _run("show-environment", "-t", f"={session}", socket=socket).splitlines():
        if line.startswith("-") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        values[key] = value
    return values


def verify_destination(session: str, agent_id: str, run_id: str, role: str, socket: str | None = None,
                       require_existing: bool = True) -> None:
    if not alive(session, socket):
        raise RuntimeError(f"tmux session is not running: {session}")
    saved = metadata(session, socket)
    expected = dict(zip(OWNER_KEYS, (agent_id, run_id, role)))
    if any(saved.get(key) != value for key, value in expected.items()):
        raise RuntimeError(f"tmux session {session} has no matching ownership metadata")
    panes = _run("list-panes", "-t", f"={session}:", "-F", "#{pane_current_command}", socket=socket).split()
    if len(panes) != 1:
        raise RuntimeError(f"tmux session {session} must have exactly one pane")
    current = panes[0].lower()
    if current in SHELL_COMMANDS or current.endswith(("/bash", "/zsh")):
        raise RuntimeError(f"tmux destination {session} is an idle shell, not the {role} runtime")


def stop_owned(session: str, *, agent_id: str, run_id: str, role: str, socket: str | None = None) -> None:
    verify_destination(session, agent_id, run_id, role, socket)
    _run("kill-session", "-t", f"={session}", socket=socket)

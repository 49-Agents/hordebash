"""Continuity helpers for Codex and Claude Code conversation histories.

Both clients accept altered native history silently, so Hordebash records the exact
byte prefix of a conversation's history file and verifies it before every
cross-home resume. Only the single conversation file is ever copied; credentials,
settings, indexes and other sessions never leave their home.
"""
from __future__ import annotations

import glob
import hashlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

from hordebash.fleet.errors import CONTINUITY_ERROR, FleetError

__all__ = [
    "HistoryMark",
    "mark",
    "check_prefix",
    "codex_rollout",
    "codex_carry",
    "codex_resume_argv",
    "codex_env",
    "claude_project_dir",
    "claude_transcript",
    "claude_carry",
    "claude_resume_argv",
    "claude_env",
]


@dataclass(frozen=True)
class HistoryMark:
    """Exact byte-prefix position of a conversation history file."""

    path_rel: str
    size: int
    sha256: str
    lines: int


def _error(reason: str, message: str) -> FleetError:
    return FleetError(CONTINUITY_ERROR, message, details={"reason": reason})


def mark(path, home) -> HistoryMark:
    """Record size, sha256 and line count of *path* relative to *home*."""
    path = Path(os.path.abspath(os.fspath(path)))
    home = Path(os.path.abspath(os.fspath(home)))
    digest = hashlib.sha256()
    size = 0
    lines = 0
    try:
        with open(path, "rb") as handle:
            for line in handle:
                digest.update(line)
                size += len(line)
                lines += 1
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        raise _error("missing", f"history file missing: {path}") from None
    return HistoryMark(os.path.relpath(path, home), size, digest.hexdigest(), lines)


def check_prefix(mark, path) -> None:
    """Verify that *path* starts with the exact bytes recorded in *mark*."""
    digest = hashlib.sha256()
    remaining = mark.size
    try:
        with open(path, "rb") as handle:
            while remaining > 0:
                chunk = handle.read(min(1 << 20, remaining))
                if not chunk:
                    break
                digest.update(chunk)
                remaining -= len(chunk)
    except (FileNotFoundError, NotADirectoryError, IsADirectoryError):
        raise _error("missing", f"history file missing: {path}") from None
    if remaining > 0:
        raise _error("shorter", f"history file is shorter than the recorded prefix: {path}")
    if digest.hexdigest() != mark.sha256:
        raise _error("diverged", f"history file does not start with the recorded bytes: {path}")


def _read_history(path: Path) -> bytes:
    with open(path, "rb") as handle:
        return handle.read()


def _make_parents(directory: Path) -> None:
    """Create missing directories up to *directory* with mode 0700."""
    missing: list[Path] = []
    current = directory
    while not current.exists():
        missing.append(current)
        if current.parent == current:
            break
        current = current.parent
    for item in reversed(missing):
        try:
            os.mkdir(item, 0o700)
        except FileExistsError:
            continue
        os.chmod(item, 0o700)


def _write_atomic(destination: Path, data: bytes) -> None:
    """Write *data* to a 0600 temp file beside *destination* and rename it."""
    _make_parents(destination.parent)
    fd, temp_name = tempfile.mkstemp(
        dir=str(destination.parent), prefix=f".{destination.name}.", suffix=".tmp"
    )
    temp = Path(temp_name)
    try:
        handle = os.fdopen(fd, "wb")
        fd = -1
        with handle:
            handle.write(data)
        os.chmod(temp, 0o600)
        os.replace(temp, destination)
    except BaseException:
        if fd >= 0:
            os.close(fd)
        try:
            temp.unlink()
        except FileNotFoundError:
            pass
        raise


def _carry_file(source: Path, destination: Path, destination_home: Path) -> HistoryMark:
    """Copy *source* to *destination*, keeping whichever history is longer."""
    if not source.is_file():
        raise _error("missing", f"history file missing: {source}")
    source_bytes = _read_history(source)
    if destination.exists():
        destination_bytes = _read_history(destination)
        if destination_bytes.startswith(source_bytes):
            return mark(destination, destination_home)
        if not source_bytes.startswith(destination_bytes):
            raise _error("diverged", f"history files diverge: {destination}")
    _write_atomic(destination, source_bytes)
    return mark(destination, destination_home)


def codex_rollout(home, thread_id) -> Path:
    """Return the single rollout file for *thread_id* under *home*."""
    home = Path(home)
    pattern = f"sessions/*/*/*/rollout-*-{glob.escape(str(thread_id))}.jsonl"
    matches = sorted(path for path in home.glob(pattern) if path.is_file())
    if not matches:
        raise _error("missing", f"no rollout found for thread {thread_id}")
    if len(matches) > 1:
        raise _error("ambiguous", f"several rollouts found for thread {thread_id}")
    return matches[0]


def codex_carry(src_home, dst_home, thread_id) -> HistoryMark:
    """Copy only the thread's rollout to *dst_home* at the same relative path."""
    src_home = Path(src_home)
    dst_home = Path(dst_home)
    source = codex_rollout(src_home, thread_id)
    relative = source.relative_to(src_home)
    return _carry_file(source, dst_home / relative, dst_home)


def codex_resume_argv(thread_id, model, effort, prompt_from_stdin=True) -> list[str]:
    """Build the Codex resume command; options precede the resume subcommand."""
    argv = [
        "codex",
        "exec",
        "--sandbox",
        "danger-full-access",
        "-c",
        'approval_policy="never"',
        "-c",
        f'model_reasoning_effort="{effort}"',
        "--model",
        model,
        "--skip-git-repo-check",
        "--json",
        "resume",
        thread_id,
    ]
    if prompt_from_stdin:
        argv.append("-")
    return argv


def codex_env(base_env, home) -> dict[str, str]:
    """Return a child environment that sets CODEX_HOME only."""
    env = dict(base_env)
    env["CODEX_HOME"] = os.fspath(home)
    return env


def claude_project_dir(cwd) -> str:
    """Return Claude Code's project folder name for the absolute *cwd*."""
    absolute = os.path.abspath(os.fspath(cwd))
    return re.sub(r"[^A-Za-z0-9-]", "-", absolute)


def claude_transcript(config_dir, cwd, session_id) -> Path:
    """Return ``<config_dir>/projects/<dir>/<session_id>.jsonl``."""
    return Path(config_dir) / "projects" / claude_project_dir(cwd) / f"{session_id}.jsonl"


def claude_carry(src_dir, dst_dir, cwd, session_id) -> HistoryMark:
    """Copy only the session's transcript to *dst_dir* at the same relative path."""
    src_dir = Path(src_dir)
    dst_dir = Path(dst_dir)
    source = claude_transcript(src_dir, cwd, session_id)
    destination = claude_transcript(dst_dir, cwd, session_id)
    return _carry_file(source, destination, dst_dir)


def claude_resume_argv(session_id, model, effort, prompt) -> list[str]:
    """Build the Claude Code resume command for the same session ID."""
    return [
        "claude",
        "-p",
        "--resume",
        session_id,
        "--allow-account-switch",
        "--model",
        model,
        "--effort",
        effort,
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "bypassPermissions",
        prompt,
    ]


def claude_env(base_env, config_dir) -> dict[str, str]:
    """Return a child environment with CLAUDE_CONFIG_DIR and no ANTHROPIC_API_KEY."""
    env = dict(base_env)
    env.pop("ANTHROPIC_API_KEY", None)
    env["CLAUDE_CONFIG_DIR"] = os.fspath(config_dir)
    return env

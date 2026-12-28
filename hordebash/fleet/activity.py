"""What each session is doing right now, for the published snapshot.

Claude Code and Codex sessions never write "active" into the store: only their terminal knows. A client redraws its
terminal every second while it works and leaves it alone while it waits, so the time of the last output tells the two
apart. Only that time is asked for; what is on the screen is never read.
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

WORKING_WITHIN_S = 8
JOINED_WORKING_WITHIN_S = 90
TMUX_CLIENTS = ("claude-code", "codex")
ENDED = ("stopped", "cancelled", "completed")
_REF_RE = re.compile(r"^([A-Za-z0-9_-]+):([A-Za-z0-9_-]+)(?::|$)")
_NO_SERVER_RE = re.compile(r"no server running|error connecting to|no such file", re.I)


def terminals(socket: str, runner: Callable[..., Any] = subprocess.run) -> dict[str, int] | None:
    """{tmux session: time of its last output} on one socket; None when tmux cannot say."""
    cmd = [shutil.which("tmux") or "tmux", "-L", socket, "list-panes", "-a", "-F",
           "#{session_name}\t#{pane_dead}\t#{window_activity}"]
    try:
        proc = runner(cmd, capture_output=True, text=True, check=False, timeout=4)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return {} if _NO_SERVER_RE.search(proc.stderr or "") else None
    out: dict[str, int] = {}
    for line in (proc.stdout or "").splitlines():
        name, dead, at = (line.split("\t") + ["", ""])[:3]
        if name and dead != "1" and at.isdigit():
            out[name] = max(int(at), out.get(name, 0))
    return out


def read(conn: sqlite3.Connection, now: datetime, runner: Callable[..., Any] = subprocess.run) -> dict[str, dict[str, Any]]:
    """{session id: the snapshot fields known better than the store's session row}. Never raises for a missing table."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    out: dict[str, dict[str, Any]] = {}
    if not {"sessions", "attempts"} <= tables:
        return out

    sockets: dict[str, dict[str, int] | None] = {}
    for sid, role, backend, state, ref, last, beat in conn.execute(
        "SELECT s.id, s.role, s.backend, s.state, a.transport_ref, a.last_activity_at, a.heartbeat_at "
        "FROM sessions s JOIN attempts a ON a.session_id = s.id AND a.is_current = 1"
    ).fetchall():
        info = out.setdefault(sid, {})
        if last:
            info["active_at"] = last
        if beat:
            info["heartbeat_at"] = beat
        found = _REF_RE.match(ref or "")
        if backend not in TMUX_CLIENTS or not found:
            continue
        socket, name = found.groups()
        if socket not in sockets:
            sockets[socket] = terminals(socket, runner)
        live = sockets[socket]
        if live is None:
            continue
        at = live.get(name)
        if at is not None:
            info["active_at"] = datetime.fromtimestamp(at, tz=timezone.utc).isoformat()
        if state in ENDED:
            continue
        if at is None:
            info.update(runtime="stopped", workflow="disconnected")
        elif now.timestamp() - at <= WORKING_WITHIN_S:
            info.update(runtime="active", workflow="planning" if role == "planner" else "working")
        else:
            info.update(runtime="idle")

    if "joined_sessions" in tables:
        # sessions started by hand have no fleet terminal: their conversation file tells when they last wrote
        for sid, transcript in conn.execute(
            "SELECT session_id, transcript FROM joined_sessions WHERE left_at IS NULL AND transcript IS NOT NULL"
        ).fetchall():
            try:
                at = os.path.getmtime(transcript)
            except OSError:
                continue
            info = out.setdefault(sid, {})
            info["active_at"] = datetime.fromtimestamp(at, tz=timezone.utc).isoformat()
            info["runtime"] = "active" if now.timestamp() - at <= JOINED_WORKING_WITHIN_S else "idle"
            if info["runtime"] == "active":
                info["workflow"] = "working"

    if "assignments" in tables:
        for worker, reviewer, state in conn.execute(
            "SELECT worker_session_id, reviewer_session_id, state FROM assignments WHERE state != 'superseded' ORDER BY rowid"
        ).fetchall():
            info = out.setdefault(worker, {})
            info["reviewer_id"] = reviewer
            if state == "closed":
                info["workflow"] = "approved"
            elif state == "reported":
                info["workflow"] = "in_review"
                if out.get(reviewer, {}).get("runtime") == "active":
                    out[reviewer]["workflow"] = "reviewing"
    if "questions" in tables:
        for (asker,) in conn.execute("SELECT DISTINCT asker_id FROM questions WHERE state = 'open'").fetchall():
            out.setdefault(asker, {})["workflow"] = "question_pending"
    return out

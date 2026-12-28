"""Launch started sessions and supervise them: wakes, usage limits, rotation retries, restart recovery."""
from __future__ import annotations

import hashlib
import importlib
import json
import logging
import os
import sqlite3
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from . import accounts, availability, config, rotation, waker
from .errors import FleetError
from .store import connect_open_store

log = logging.getLogger("hordebash.fleet.supervisor")
TMUX_BACKENDS = ("claude-code", "codex")
ACP_BACKENDS = ("gemini", "deepseek")
LIVE_STATES = ("starting", "bound", "idle", "active")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sibling(name: str) -> Any:
    return importlib.import_module(f"{__package__}.{name}")


def db_path_of(conn: sqlite3.Connection) -> str:
    for _seq, name, path in conn.execute("PRAGMA database_list"):
        if name == "main":
            return path
    raise RuntimeError("fleet store has no file path")


def prepare_workspace(conn: sqlite3.Connection, session_id: str, workspace: str | None = None) -> str:
    """Return the session's workspace: given path, the run repo (M/P), or a new git worktree (W)."""
    row = conn.execute("SELECT path FROM session_workspaces WHERE session_id = ?", (session_id,)).fetchone()
    if row:
        return row[0]
    s = conn.execute(
        "SELECT s.role, s.display_id, r.display_id, r.base_ref, w.repo FROM sessions s JOIN runs r ON r.id = s.run_id "
        "LEFT JOIN run_workspaces w ON w.run_id = r.id WHERE s.id = ?", (session_id,)).fetchone()
    if s is None:
        raise RuntimeError("unknown session")
    role, display, run_display, base_ref, repo = s
    branch = None
    if workspace:
        path = os.path.abspath(workspace)
        if not os.path.isdir(path):
            raise RuntimeError(f"workspace does not exist: {path}")
    elif repo is None:
        raise RuntimeError("run has no repository; open it with `python -m hordebash.fleet manager open --repo`")
    elif role != "worker":
        path = repo
    else:
        repo_path = Path(repo)
        path = str(repo_path.parent / f"{repo_path.name}-fleet" / f"{run_display}-{display}")
        branch = f"fleet/{run_display}/{display}"
        if not os.path.isdir(path):
            subprocess.run(["git", "-C", repo, "worktree", "add", "-q", "-b", branch, path, base_ref],
                           check=True, capture_output=True, text=True, timeout=60)
    conn.execute("INSERT OR IGNORE INTO session_workspaces(session_id, path, branch, created_at) VALUES (?,?,?,?)",
                 (session_id, path, branch, _now()))
    conn.commit()
    return path


def launch_session(db_path: str, session_id: str, brief: str, workspace: str | None = None,
                   settings: Any = None) -> dict[str, Any]:
    """Prepare the workspace and start the session's client. Failures are recorded, never raised."""
    conn = connect_open_store(db_path)
    try:
        settings = settings or config.load_settings()
        accounts.sync_inventory(conn, settings)
        backend = conn.execute("SELECT backend FROM sessions WHERE id = ?", (session_id,)).fetchone()[0]
        path = prepare_workspace(conn, session_id, workspace)
        if backend in TMUX_BACKENDS:
            result = _sibling("launcher").launch(conn, settings, session_id, workspace=path, prompt=brief)
        elif backend in ACP_BACKENDS:
            result = _sibling("acp_runner").start_acp_session(conn, settings, session_id, path, brief)
        else:
            raise RuntimeError(f"no launcher for backend {backend!r}")
        _tell_starter_if_not_started(conn, session_id, result)
        return result
    except Exception as exc:  # recorded for whoami/status
        log.exception("launch failed for %s", session_id)
        try:
            from .sessions import _record_event
            run_id, display = conn.execute("SELECT run_id, display_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
            _record_event(conn, at=_now(), run_id=run_id, action="launch_failed", subjects=[display],
                          data={"error": str(exc)[:500]})
            conn.commit()
        except Exception:
            log.exception("could not record launch failure")
        return {"result": "launch_failed", "error": str(exc)}
    finally:
        conn.close()


def _tell_starter_if_not_started(conn: Any, session_id: str, result: Any) -> None:
    """Mail the session's starter when no account could start it, so a waiting Manager is not left waiting."""
    if not isinstance(result, dict) or result.get("result") not in ("model_unavailable", "unavailable", "waiting_for_usage"):
        return
    row = conn.execute("SELECT run_id, display_id, parent_id FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None or not row[2]:
        return
    run_id, display, parent_id = str(row[0]), str(row[1]), str(row[2])
    if result["result"] == "waiting_for_usage":
        body = (f"Fleet notice: {display} has not started: every account for its model is at its usage limit. "
                f"It starts when a limit resets ({result.get('next_reset') or 'time unknown'}).")
    else:
        evidence = "; ".join(str(item) for item in (result.get("evidence") or []))[:300]
        body = (f"Fleet notice: {display} could not start: no usable account for its model"
                + (f" ({evidence})" if evidence else "") + ". Tell the owner; do not pick another model yourself.")
    try:
        from . import mail
        link = mail.ensure_link(conn, run_id, session_id, parent_id, "parent")
        mail.send(conn, caller_id=session_id, request_id=f"not-started-{session_id}", link_id=link["id"], body=body)
    except Exception:
        log.exception("could not tell the starter that %s did not start", display)


def launch_in_background(db_path: str, session_id: str, brief: str, workspace: str | None = None) -> threading.Thread:
    t = threading.Thread(target=launch_session, args=(db_path, session_id, brief, workspace),
                         name=f"fleet-launch-{session_id[:8]}", daemon=True)
    t.start()
    return t


class Supervisor:
    """One loop: wakes, ACP limit files and retries (rotation.tick), tmux pane limit scan; recover at start."""

    def __init__(self, db_path: str, *, interval: float = 3.0, settings: Any = None,
                 capture: Callable[[str, str], str] | None = None) -> None:
        self.db_path = db_path
        self.interval = interval
        self.settings = settings
        self._capture = capture or _capture_pane
        self._seen: dict[str, str] = {}
        self._relaunching: set[str] = set()
        self._idle: dict[str, tuple[float, int, float]] = {}
        self._idle_checked = float("-inf")
        self._idle_sent: dict[str, int] = {}
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._loop, name="fleet-supervisor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=10)

    def _loop(self) -> None:
        conn = connect_open_store(self.db_path)
        settings = self.settings or config.load_settings()
        self._step("accounts", lambda: accounts.sync_inventory(conn, settings))
        self._step("recover", lambda: rotation.recover(conn, settings))
        while not self._stop.is_set():
            self.once(conn, settings)
            self._stop.wait(self.interval)
        conn.close()

    def _step(self, name: str, fn: Callable[[], Any]) -> Any:
        try:
            return fn()
        except Exception:
            log.exception("supervisor step %s failed", name)
            return None

    def once(self, conn: sqlite3.Connection, settings: Any) -> None:
        self._step("wake", lambda: waker.wake_once(conn))
        self._step("tick", lambda: rotation.tick(conn, settings))
        self._step("limits", lambda: self.scan_limits(conn, settings))
        self._step("relaunch", lambda: self.relaunch_failed(conn))
        self._step("reap", lambda: self.reap_closed(conn))
        self._step("idle", lambda: self.nudge_idle_workers(conn))

    IDLE_NUDGE = ("Reminder from the fleet: you are idle but have not finished. Keep going on your task. "
                  "Never make a decision yourself: if anything is unclear or a choice is needed, ask with "
                  "hordebash_ask and wait. When done: hordebash_report for an assignment, hordebash_finish for a direct task.")

    def nudge_idle_workers(self, conn: sqlite3.Connection, *, idle_s: float = 180.0, check_s: float = 30.0,
                           max_nudges: int = 3) -> list[str]:
        """Remind a worker that sits idle without finishing; after max_nudges, tell its parent once."""
        now = time.monotonic()
        if now - self._idle_checked < check_s:
            return []
        self._idle_checked = now
        nudged = []
        rows = conn.execute(
            "SELECT s.id, s.display_id, s.run_id, s.parent_id, s.backend, a.transport_ref FROM sessions s "
            "JOIN attempts a ON a.session_id = s.id AND a.is_current = 1 AND a.ended_at IS NULL "
            f"WHERE s.role = 'worker' AND s.state NOT IN ('cancelled', 'completed', 'stopped') "
            f"AND s.backend IN ({','.join('?' * len(TMUX_BACKENDS))})", TMUX_BACKENDS).fetchall()
        seen = set()
        for sid, display, run_id, parent_id, backend, ref in rows:
            seen.add(sid)
            if not ref or ":" not in ref or self._worker_is_waiting(conn, sid):
                self._idle.pop(sid, None)
                continue
            # the count only resets when the worker sends something through the fleet, not on any busy moment
            sent = conn.execute("SELECT COUNT(*) FROM messages WHERE sender_id = ? AND body NOT LIKE 'Fleet notice:%'", (sid,)).fetchone()[0]
            if self._idle_sent.get(sid) != sent:
                self._idle_sent[sid] = sent
                self._idle.pop(sid, None)
            socket, tmux_session = ref.split(":")[:2]
            text = self._capture(socket, tmux_session)
            if not text or not waker.is_pane_idle(text, backend=backend):
                if sid in self._idle:
                    f0, c0, _l = self._idle[sid]
                    self._idle[sid] = (f0, c0, now)
                continue
            first, count, last = self._idle.setdefault(sid, (now, 0, now))
            if now - last < idle_s:
                continue
            if count < max_nudges:
                pane = ref.split(":")[2] if ref.count(":") >= 2 else f"={tmux_session}:"
                if waker._nudge_pane(socket, pane, runner=subprocess.run, text=self.IDLE_NUDGE):
                    self._idle[sid] = (first, count + 1, now)
                    nudged.append(sid)
            elif count == max_nudges and parent_id:
                from . import mail
                link = mail.ensure_link(conn, run_id, sid, parent_id, "parent")
                mail.send(conn, caller_id=sid, request_id=f"idle-{sid}-{int(first)}", link_id=link["id"],
                          body=f"Fleet notice: {display} has sat idle without finishing after {max_nudges} reminders. "
                               "Check on it, answer it, or stop it.")
                self._idle[sid] = (first, count + 1, now)
        for sid in list(self._idle):
            if sid not in seen:
                self._idle.pop(sid)
        return nudged

    @staticmethod
    def _worker_is_waiting(conn: sqlite3.Connection, sid: str) -> bool:
        """True when the worker has unread mail, an unanswered question, or only reported work awaiting review."""
        if conn.execute("SELECT 1 FROM messages WHERE recipient_id = ? AND handled_at IS NULL", (sid,)).fetchone():
            return True
        if conn.execute("SELECT 1 FROM messages q WHERE q.sender_id = ? AND q.kind = 'question' "
                        "AND NOT EXISTS (SELECT 1 FROM messages r WHERE r.reply_to = q.id)", (sid,)).fetchone():
            return True
        states = {r[0] for r in conn.execute("SELECT state FROM assignments WHERE worker_session_id = ?", (sid,))}
        return bool(states) and not (states & {"assigned", "working", "waiting"})

    def reap_closed(self, conn: sqlite3.Connection, *, grace_s: float = 90.0) -> list[str]:
        """Close the terminal of a session that is completed, stopped or cancelled (after grace_s, so its last turn ends)."""
        now = datetime.now(timezone.utc)
        closed = []
        rows = conn.execute(
            "SELECT a.id, a.transport_ref, s.id, s.run_id, s.role, s.updated_at FROM attempts a "
            "JOIN sessions s ON s.id = a.session_id WHERE a.is_current = 1 AND a.ended_at IS NULL "
            "AND s.state IN ('completed', 'stopped', 'cancelled')").fetchall()
        for attempt_id, ref, sid, run_id, role, updated in rows:
            if (now - datetime.fromisoformat(updated)).total_seconds() < grace_s:
                continue
            if ref and ref.count(":") >= 1:
                socket, tmux_session = ref.split(":")[:2]
                try:
                    from . import tmuxctl
                    if tmuxctl.alive(tmux_session, socket):
                        saved = tmuxctl.metadata(tmux_session, socket)
                        if (saved.get("HORDEBASH_AGENT_ID"), saved.get("HORDEBASH_RUN_ID")) != (sid, run_id):
                            continue
                        tmuxctl._run("kill-session", "-t", f"={tmux_session}", socket=socket)
                except Exception:
                    log.exception("could not close the terminal of %s", sid)
                    continue
            stamp = now.isoformat()
            conn.execute("UPDATE attempts SET state = 'ended', ended_at = ?, end_reason = 'session_closed', "
                         "updated_at = ? WHERE id = ?", (stamp, stamp, attempt_id))
            conn.commit()
            closed.append(sid)
        return closed

    def relaunch_failed(self, conn: sqlite3.Connection, *, max_tries: int = 3, wait_s: float = 60.0) -> list[str]:
        """Retry sessions whose launch failed and that never got an attempt (at most max_tries, wait_s apart)."""
        now = datetime.now(timezone.utc)
        retried = []
        rows = conn.execute(
            "SELECT s.id, s.display_id, s.brief, s.run_id FROM sessions s WHERE s.role != 'manager' "
            "AND s.state NOT IN ('cancelled', 'completed', 'stopped') "
            "AND NOT EXISTS (SELECT 1 FROM attempts a WHERE a.session_id = s.id)").fetchall()
        for sid, display, brief, run_id in rows:
            fails = conn.execute(
                "SELECT at FROM events WHERE run_id = ? AND action = 'launch_failed' AND subjects = ? ORDER BY at DESC",
                (run_id, f'["{display}"]')).fetchall()
            if not fails or len(fails) >= max_tries or sid in self._relaunching:
                continue
            if (now - datetime.fromisoformat(fails[0][0])).total_seconds() < wait_s:
                continue
            self._relaunching.add(sid)
            t = launch_in_background(self.db_path, sid, brief or "")
            threading.Thread(target=lambda t=t, sid=sid: (t.join(), self._relaunching.discard(sid)), daemon=True).start()
            retried.append(sid)
        return retried

    def scan_limits(self, conn: sqlite3.Connection, settings: Any) -> list[str]:
        fired = []
        rows = conn.execute(
            "SELECT a.id, a.session_id, a.transport_ref, s.backend FROM attempts a JOIN sessions s ON s.id = a.session_id "
            f"WHERE a.is_current = 1 AND a.state IN ({','.join('?' * len(LIVE_STATES))}) "
            f"AND s.backend IN ({','.join('?' * len(TMUX_BACKENDS))})", (*LIVE_STATES, *TMUX_BACKENDS)).fetchall()
        for attempt_id, session_id, ref, backend in rows:
            if not ref or ":" not in ref:
                continue
            if backend == "claude-code":
                notice = claude_limit_error(conn, attempt_id)  # its own record; the pane also shows what the agent reads
            else:
                socket, tmux_session = ref.split(":")[:2]
                text = self._capture(socket, tmux_session)
                # a limit only counts when the client itself shows it last and has stopped
                notice = client_limit_notice(text) if text and waker.is_pane_idle(text, backend=backend) else ""
            if not notice or backend == "codex" and not codex_turn_began(conn, attempt_id):
                continue
            digest = hashlib.sha256(notice.encode()).hexdigest()[:16]
            if self._seen.get(attempt_id) == digest:
                continue
            self._seen[attempt_id] = digest
            if availability.classify_error(backend, notice) == "usage_limit":
                rotation.on_limit(conn, settings, session_id=session_id, event_id=f"{attempt_id}:{digest}", payload=notice)
                fired.append(session_id)
        return fired


# Codex prints its own error as the last thing before its input box, as "■ ...", wrapped over several lines if long. A line
# without a marker belongs to the block above it, so it counts only when that block is the client's own.
_BOX_PREFIXES = ("─", "━", "›", ">", "❯", "?", "⏵", "←", "▸", "╭", "╰", "│")


def client_limit_notice(captured: str) -> str:
    """The client's own error block if it is the last one printed before the input box, else ''."""
    block: list[str] = []
    for line in reversed([line.strip() for line in captured.splitlines() if line.strip()][-20:]):
        lowered = line.lower()
        if not block and (line.startswith(_BOX_PREFIXES) or "for shortcuts" in lowered or "esc to" in lowered or "· " in line[:3]):
            continue
        block.append(line)
        if line.startswith("■"):
            return " ".join(reversed(block))
        if line.startswith(("•", "●", "⏺", "└", "⎿", "⚠", "✔", "✓", "✗")):
            return ""
    return ""


def codex_turn_began(conn: sqlite3.Connection, attempt_id: str) -> bool:
    """False while a moved Codex conversation only shows its past: it ends with the limit error of the account before."""
    row = conn.execute("SELECT a.verified_home_ref, c.native_id, a.created_at FROM attempts a "
                       "JOIN conversations c ON c.id = a.conversation_id WHERE a.id = ?", (attempt_id,)).fetchone()
    if not row or not all(row):
        return True
    try:
        lines = _tail(_sibling("continuity").codex_rollout(row[0], row[1]))
    except (OSError, FleetError):
        return True
    for line in reversed(lines):
        if '"task_started"' not in line and '"task_complete"' not in line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") == "event_msg" and (rec.get("payload") or {}).get("type") in ("task_started", "task_complete"):
            return str(rec.get("timestamp", "")).replace("Z", "+00:00") >= row[2]
    return True


def _tail(path: Any, size: int = 400_000) -> list[str]:
    with open(path, "rb") as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - size))
        return fh.read().decode("utf-8", "replace").splitlines()


def claude_limit_error(conn: sqlite3.Connection, attempt_id: str) -> str:
    """Text of the limit error that ends the attempt's Claude conversation, or an empty string."""
    row = conn.execute(
        "SELECT a.verified_home_ref, c.cwd, c.native_id, w.path, a.created_at FROM attempts a JOIN conversations c ON c.id = a.conversation_id "
        "LEFT JOIN session_workspaces w ON w.session_id = a.session_id WHERE a.id = ?", (attempt_id,)).fetchone()
    if not row or not row[0] or not row[2] or not (row[1] or row[3]):
        return ""
    return last_limit_error(_sibling("continuity").claude_transcript(row[0], row[1] or row[3], row[2]), row[4])


def last_limit_error(path: Any, since: str = "") -> str:
    try:
        lines = _tail(path)
    except OSError:
        return ""
    for line in reversed(lines):
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if rec.get("type") not in ("assistant", "user"):
            continue
        if not (rec.get("type") == "assistant" and rec.get("isApiErrorMessage") and rec.get("error") == "rate_limit"):
            return ""
        if since and str(rec.get("timestamp", "")).replace("Z", "+00:00") < since:
            return ""
        content = (rec.get("message") or {}).get("content")
        return content if isinstance(content, str) else " ".join(b.get("text", "") for b in content or [] if isinstance(b, dict))
    return ""


def _capture_pane(socket: str, tmux_session: str) -> str:
    r = subprocess.run(["tmux", "-L", socket, "capture-pane", "-p", "-S", "-60", "-t", f"={tmux_session}:"],
                       capture_output=True, text=True, check=False, timeout=10)
    return r.stdout if r.returncode == 0 else ""

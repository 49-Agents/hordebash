"""Tests for hordebash.fleet.activity: what a session does now, told from its terminal's last output."""
from __future__ import annotations

import sqlite3
import types
import unittest
from datetime import datetime, timezone

from hordebash.fleet import activity, snapshot

NOW = datetime(2026, 12, 22, 15, 0, 0, tzinfo=timezone.utc)
T = int(NOW.timestamp())


def store() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript(
        "CREATE TABLE runs(id, display_id, mode, phase);"
        "CREATE TABLE sessions(id, display_id, run_id, parent_id, role, can_start, backend, model, effort, model_source, state);"
        "CREATE TABLE attempts(session_id, account_id, attempt_number, is_current, transport_ref, last_activity_at, heartbeat_at);"
        "CREATE TABLE assignments(worker_session_id, reviewer_session_id, state);"
        "CREATE TABLE questions(asker_id, state);"
        "INSERT INTO runs VALUES('r', 'R01', 'build', 'open');"
    )
    rows = [("m", "M01", "manager", "claude-code", "requested", None),
            ("p", "P01", "planner", "codex", "bound", "hordebash-fleet:fleet-P01:%0"),
            ("busy", "W01", "worker", "claude-code", "bound", "hordebash-fleet:fleet-W01:%1"),
            ("quiet", "W02", "worker", "claude-code", "bound", "hordebash-fleet:fleet-W02:%2"),
            ("gone", "W03", "worker", "claude-code", "bound", "hordebash-fleet:fleet-W03:%0"),
            ("stopped", "W04", "worker", "claude-code", "stopped", "hordebash-fleet:fleet-W04:%4"),
            ("deep", "W05", "worker", "deepseek", "active", "runner:5")]
    for sid, did, role, backend, state, ref in rows:
        db.execute("INSERT INTO sessions VALUES(?,?,'r',?,?,0,?,'claude-opus-5-6','xhigh','named',?)",
                   (sid, did, None if sid == "m" else "m", role, backend, state))
        if ref:
            db.execute("INSERT INTO attempts VALUES(?,NULL,1,1,?,?,NULL)",
                       (sid, ref, "2026-12-22T14:59:00+00:00" if sid == "deep" else None))
    return db


def tmux(stdout: str = "", returncode: int = 0, stderr: str = ""):
    calls = []

    def run(cmd, **_kwargs):
        calls.append(cmd)
        return types.SimpleNamespace(stdout=stdout, returncode=returncode, stderr=stderr)
    run.calls = calls
    return run


PANES = (f"fleet-P01\t0\t{T - 1}\nfleet-W01\t0\t{T - 3}\nfleet-W02\t0\t{T - 1500}\nfleet-W04\t0\t{T - 2}\n")


class ActivityTests(unittest.TestCase):
    def shown(self, runner, *sql):
        db = store()
        for line in sql:
            db.execute(line)
        doc = snapshot.build_from_store(db, now=NOW, activity=activity.read(db, NOW, runner))
        return {s["id"]: s for s in doc["sessions"]}, doc

    def test_output_time_tells_working_quiet_and_gone_apart(self):
        runner = tmux(PANES)
        got, doc = self.shown(runner)
        state = {k: (v["workflow"], v["runtime"]) for k, v in got.items()}
        self.assertEqual(state["P01"], ("planning", "active"))
        self.assertEqual(state["W01"], ("working", "active"))
        self.assertEqual(state["W02"], ("idle", "idle"))
        self.assertEqual(got["W02"]["active_at"], "2026-12-22T14:35:00Z")
        self.assertEqual(state["W03"], ("disconnected", "stopped"))      # its pane number now belongs to P01
        self.assertEqual(state["W04"], ("disconnected", "stopped"))      # stopped on purpose, terminal still open
        self.assertEqual(state["W05"], ("working", "active"))            # DeepSeek reports by itself
        self.assertEqual(got["W05"]["active_at"], "2026-12-22T14:59:00Z")
        self.assertEqual(doc["runs"][0]["counts"]["active"], 3)
        self.assertEqual(len(runner.calls), 1)
        self.assertNotIn("capture-pane", runner.calls[0])

    def test_without_an_answer_from_tmux_the_store_counts(self):
        got, _ = self.shown(tmux(returncode=1, stderr="something else"))
        self.assertEqual({got[k]["runtime"] for k in ("P01", "W01", "W02", "W03")}, {"idle"})

        def broken(*_a, **_k):
            raise OSError("no tmux")
        got, _ = self.shown(broken)
        self.assertEqual(got["W01"]["runtime"], "idle")

    def test_without_a_tmux_server_no_session_is_left(self):
        got, _ = self.shown(tmux(returncode=1, stderr="no server running on /tmp/tmux-1000/hordebash-fleet"))
        self.assertEqual({got[k]["runtime"] for k in ("P01", "W01", "W02", "W03")}, {"stopped"})

    def test_reviews_and_questions(self):
        got, _ = self.shown(tmux(PANES), "INSERT INTO assignments VALUES('quiet', 'p', 'reported')",
                            "INSERT INTO assignments VALUES('gone', 'p', 'closed')", "INSERT INTO questions VALUES('busy', 'open')",
                            "INSERT INTO questions VALUES('p', 'answered')")
        self.assertEqual((got["W02"]["workflow"], got["W02"]["reviewer"]), ("in_review", "P01"))
        self.assertEqual(got["P01"]["workflow"], "reviewing")
        self.assertEqual(got["W03"]["workflow"], "approved")
        self.assertEqual(got["W01"]["workflow"], "question_pending")

    def test_an_empty_store_is_fine(self):
        self.assertEqual(activity.read(sqlite3.connect(":memory:"), NOW, tmux()), {})


if __name__ == "__main__":
    unittest.main()

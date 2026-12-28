"""Tests for hordebash.fleet.publisher and snapshot event filtering."""
from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hordebash.fleet import mail, plans, publisher, sessions, snapshot
from hordebash.fleet.__main__ import main as cli_main
from hordebash.fleet.store import open_fleet_store


def _read_snapshot(out_dir: Path) -> dict:
    return json.loads((out_dir / "snapshot.json").read_text(encoding="utf-8"))


class TestRunOnce(unittest.TestCase):
    def test_missing_db_publishes_empty_valid_snapshot_and_creates_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "missing" / "fleet.sqlite3"
            out_dir = tmp_path / "web"

            gen1 = publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:00Z")
            self.assertEqual(gen1, 1)
            self.assertFalse(db_path.exists())
            self.assertFalse(db_path.parent.exists())

            doc1 = _read_snapshot(out_dir)
            snapshot.validate(doc1)
            self.assertEqual(doc1["generation"], 1)
            self.assertEqual(doc1["observed_at"], "2026-12-21T14:20:00Z")
            self.assertEqual(doc1["published_at"], "2026-12-21T14:20:00Z")
            self.assertEqual(doc1["runs"], [])
            self.assertEqual(doc1["sessions"], [])
            self.assertEqual(doc1["accounts"], [])
            self.assertEqual(doc1["events"], [])

            gen2 = publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:05Z")
            self.assertEqual(gen2, 2)
            doc2 = _read_snapshot(out_dir)
            snapshot.validate(doc2)
            self.assertEqual(doc2["generation"], 2)

    def test_real_store_with_sessions_plans_and_mail_increments_and_skips_unknown_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"
            secret = "PRIVATE-SECRET-TOKEN"

            conn = open_fleet_store(str(db_path))
            try:
                opened = sessions.open_run(
                    conn,
                    request_id="req-open-1",
                    run_id="run-1",
                    goal=f"Build feature {secret}",
                    base_ref="main",
                    mode="plan",
                    manager={
                        "name": "mgr",
                        "backend": "claude-code",
                        "model": "claude-opus-5-6",
                        "effort": "xhigh",
                    },
                )
                mgr_id = opened["manager"]["id"]

                planner = sessions.start_session(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-start-p1",
                    run_id="run-1",
                    role="planner",
                    name="planner-1",
                    brief=f"Secret planner brief {secret}",
                )
                planner_id = planner["session"]["id"]

                worker = sessions.start_session(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-start-w1",
                    run_id="run-1",
                    role="worker",
                    name="worker-1",
                    brief=f"Secret worker brief {secret}",
                )
                worker_id = worker["session"]["id"]

                p1 = plans.publish_plan(
                    conn,
                    caller_id=planner_id,
                    request_id="req-plan-1",
                    run_id="run-1",
                    spec=f"Confidential spec {secret}",
                    base="main",
                    task_graph=[
                        {
                            "key": "t1",
                            "depends_on": [],
                            "scope": "hordebash/fleet/publisher.py",
                            "checks": ["pytest"],
                        }
                    ],
                    checks=["unit"],
                    integration_instructions="merge clean",
                    artifact_refs=[],
                )
                # Publish v2 to trigger plan_superseded event (must be skipped in snapshot).
                p2 = plans.publish_plan(
                    conn,
                    caller_id=planner_id,
                    request_id="req-plan-2",
                    run_id="run-1",
                    plan_id=p1["plan_id"],
                    predecessor=p1["version_id"],
                    spec=f"Confidential spec v2 {secret}",
                    base="main",
                    task_graph=[
                        {
                            "key": "t1",
                            "depends_on": [],
                            "scope": "hordebash/fleet/publisher.py",
                            "checks": ["pytest"],
                        }
                    ],
                    checks=["unit"],
                    integration_instructions="merge clean",
                    artifact_refs=[],
                )
                # Switch mode to build (triggers run_mode_changed -> must be skipped).
                plans.set_run_mode(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-mode-1",
                    run_id="run-1",
                    mode="build",
                    revision=opened["run"]["revision"],
                )
                plans.release_plan(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-rel-1",
                    run_id="run-1",
                    plan_id=p2["plan_id"],
                    version_number=p2["version"],
                    digest=p2["digest"],
                )
                plans.assign(
                    conn,
                    caller_id=planner_id,
                    request_id="req-assign-1",
                    run_id="run-1",
                    task_key="t1",
                    plan_id=p2["plan_id"],
                    worker_session_id=worker_id,
                    workspace_ref="/tmp/wt-secret",
                    base_ref="main",
                )

                link = mail.ensure_link(conn, "run-1", mgr_id, worker_id, "parent")
                mail.send(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-mail-1",
                    link_id=link["id"],
                    body=f"Private message {secret}",
                )
                q = mail.ask(
                    conn,
                    caller_id=worker_id,
                    request_id="req-ask-1",
                    link_id=link["id"],
                    subject_ref="t1",
                    question=f"Secret question {secret}?",
                )
                mail.answer(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-ans-1",
                    question_id=q["open_question"]["id"],
                    reply=f"Secret answer {secret}",
                )

                # Also insert session_bound and binding_fenced events allowed by schema.py.
                conn.execute(
                    "INSERT INTO events(at, run_id, action, subjects, data) VALUES (?, ?, ?, ?, ?)",
                    ("2026-12-21T14:19:00Z", "run-1", "session_bound", '["W01"]', "{}"),
                )
                conn.execute(
                    "INSERT INTO events(at, run_id, action, subjects, data) VALUES (?, ?, ?, ?, ?)",
                    ("2026-12-21T14:19:01Z", "run-1", "binding_fenced", '["W01"]', "{}"),
                )
                conn.commit()
            finally:
                conn.close()

            gen1 = publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:00Z")
            self.assertEqual(gen1, 1)
            doc1 = _read_snapshot(out_dir)
            snapshot.validate(doc1)

            self.assertEqual(len(doc1["runs"]), 1)
            self.assertEqual(len(doc1["sessions"]), 3)
            actions = {ev["action"] for ev in doc1["events"]}
            self.assertTrue(actions <= snapshot.EVENT_ACTIONS)
            for skipped in ("plan_superseded", "run_mode_changed", "session_bound", "binding_fenced"):
                self.assertNotIn(skipped, actions)
            self.assertIn("run_opened", actions)
            self.assertIn("session_started", actions)
            self.assertIn("plan_published", actions)
            self.assertIn("plan_released", actions)
            self.assertIn("task_assigned", actions)
            self.assertIn("question_asked", actions)
            self.assertIn("question_answered", actions)

            serialized = json.dumps(doc1)
            self.assertNotIn(secret, serialized)
            self.assertNotIn("/tmp/wt-secret", serialized)

            gen2 = publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:05Z")
            self.assertEqual(gen2, 2)
            doc2 = _read_snapshot(out_dir)
            snapshot.validate(doc2)
            self.assertEqual(doc2["generation"], 2)

    def test_unknown_event_actions_in_arbitrary_db_never_appear(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "custom.sqlite3"
            out_dir = tmp_path / "web"

            conn = sqlite3.connect(db_path)
            conn.executescript(
                """
                CREATE TABLE runs (
                    id TEXT PRIMARY KEY,
                    display_id TEXT UNIQUE NOT NULL,
                    goal TEXT NOT NULL,
                    base_ref TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    phase TEXT NOT NULL
                );
                CREATE TABLE events (
                    seq INTEGER PRIMARY KEY,
                    at TEXT NOT NULL,
                    run_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    subjects TEXT NOT NULL,
                    data TEXT NOT NULL
                );
                """
            )
            conn.execute("INSERT INTO runs VALUES ('r1', 'R01', 'g', 'main', 'build', 'open')")
            conn.execute(
                "INSERT INTO events VALUES (1, '2026-12-21T14:00:00Z', 'r1', 'run_opened', '[\"R01\"]', '{}')"
            )
            for idx, bad_action in enumerate(
                ("plan_superseded", "run_mode_changed", "session_bound", "binding_fenced", "totally_unknown_free_text"),
                start=2,
            ):
                conn.execute(
                    "INSERT INTO events VALUES (?, '2026-12-21T14:01:00Z', 'r1', ?, '[\"R01\"]', '{}')",
                    (idx, bad_action),
                )
            conn.commit()
            conn.close()

            publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:00Z")
            doc = _read_snapshot(out_dir)
            snapshot.validate(doc)
            self.assertEqual([ev["action"] for ev in doc["events"]], ["run_opened"])
            self.assertNotIn("totally_unknown_free_text", json.dumps(doc))

    def test_invalid_build_keeps_previous_file_and_logs_code_without_data(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"

            conn = open_fleet_store(str(db_path))
            conn.close()

            gen1 = publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:00Z")
            self.assertEqual(gen1, 1)
            prev_bytes = (out_dir / "snapshot.json").read_bytes()

            secret = "DO-NOT-LOG-THIS-SECRET"
            invalid_doc = {
                "schema": 1,
                "generation": 99,
                "observed_at": "2026-12-21T14:20:05Z",
                "published_at": "2026-12-21T14:20:05Z",
                "complete": True,
                "runs": [],
                "sessions": [],
                "accounts": [],
                "events": [],
                "unexpected_key": secret,
            }

            with mock.patch.object(snapshot, "build_from_store", return_value=invalid_doc):
                with self.assertLogs(publisher.LOGGER, level="WARNING") as logs:
                    with self.assertRaises(ValueError) as ctx:
                        publisher.run_once(db_path, out_dir, now="2026-12-21T14:20:05Z")

            self.assertEqual((out_dir / "snapshot.json").read_bytes(), prev_bytes)
            log_text = "\n".join(logs.output)
            self.assertIn("invalid_snapshot", log_text)
            self.assertNotIn(secret, log_text)
            self.assertNotIn("unexpected_key", log_text)
            self.assertNotIn(secret, str(ctx.exception))

    def test_read_only_db_bytes_and_mtime_unchanged_after_ten_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"

            conn = open_fleet_store(str(db_path))
            sessions.open_run(
                conn,
                request_id="req-open",
                run_id="run-ro",
                goal="ro check",
                base_ref="main",
                mode="build",
                manager={
                    "name": "mgr",
                    "backend": "claude-code",
                    "model": "claude-opus-5-6",
                    "effort": "xhigh",
                },
            )
            conn.close()

            before_bytes = db_path.read_bytes()
            before_sha = hashlib.sha256(before_bytes).hexdigest()
            before_mtime_ns = db_path.stat().st_mtime_ns

            for idx in range(10):
                gen = publisher.run_once(db_path, out_dir, now=f"2026-12-21T14:20:{idx:02d}Z")
                self.assertEqual(gen, idx + 1)

            after_bytes = db_path.read_bytes()
            after_sha = hashlib.sha256(after_bytes).hexdigest()
            after_mtime_ns = db_path.stat().st_mtime_ns
            self.assertEqual(after_sha, before_sha)
            self.assertEqual(after_bytes, before_bytes)
            self.assertEqual(after_mtime_ns, before_mtime_ns)


class TestRunForeverAndCLI(unittest.TestCase):
    def test_run_forever_picks_up_new_session_within_two_seconds(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"

            conn = open_fleet_store(str(db_path))
            opened = sessions.open_run(
                conn,
                request_id="req-open",
                run_id="run-live",
                goal="live check",
                base_ref="main",
                mode="build",
                manager={
                    "name": "mgr",
                    "backend": "claude-code",
                    "model": "claude-opus-5-6",
                    "effort": "xhigh",
                },
            )
            mgr_id = opened["manager"]["id"]

            stop_event = threading.Event()
            # Use a long interval (15s) to prove early wakeup on DB/WAL change.
            thread = threading.Thread(
                target=publisher.run_forever,
                args=(db_path, out_dir),
                kwargs={"interval": 15.0, "stop_event": stop_event},
                daemon=True,
            )
            thread.start()
            try:
                snap_file = out_dir / "snapshot.json"
                deadline = time.monotonic() + 2.0
                while time.monotonic() < deadline and not snap_file.exists():
                    time.sleep(0.05)
                self.assertTrue(snap_file.exists(), "initial snapshot not published")
                self.assertEqual(len(_read_snapshot(out_dir)["sessions"]), 1)

                # Start a new session while conn stays open (writes go to WAL).
                sessions.start_session(
                    conn,
                    caller_id=mgr_id,
                    request_id="req-start-w1",
                    run_id="run-live",
                    role="worker",
                    name="worker-live",
                    brief="do work",
                )

                deadline = time.monotonic() + 2.0
                updated = False
                while time.monotonic() < deadline:
                    doc = _read_snapshot(out_dir)
                    if len(doc["sessions"]) == 2:
                        updated = True
                        break
                    time.sleep(0.05)
                self.assertTrue(updated, "run_forever did not pick up new session within 2 s")
            finally:
                stop_event.set()
                thread.join(timeout=3.0)
                conn.close()
            self.assertFalse(thread.is_alive())

    def test_run_forever_backs_off_to_30s_after_repeated_failures(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"
            open_fleet_store(str(db_path)).close()

            cycle_waits: list[float] = []
            current_cycle = [0.0]
            sim_time = [0.0]

            class SimStop:
                def __init__(self) -> None:
                    self.calls = 0

                def is_set(self) -> bool:
                    return self.calls >= 4

                def wait(self, timeout: float) -> bool:
                    current_cycle[0] += timeout
                    sim_time[0] += timeout
                    return False

            sim_stop = SimStop()

            def sim_run_once(*_args, **_kwargs) -> int:
                if sim_stop.calls > 0:
                    cycle_waits.append(round(current_cycle[0], 2))
                current_cycle[0] = 0.0
                sim_stop.calls += 1
                raise ValueError("invalid_snapshot")

            with (
                mock.patch.object(publisher, "run_once", side_effect=sim_run_once),
                mock.patch.object(publisher.time, "monotonic", side_effect=lambda: sim_time[0]),
            ):
                publisher.run_forever(db_path, out_dir, interval=5.0, stop_event=sim_stop)

            # Failure 1 -> 5s, Failure 2 -> 5s, Failure 3 -> 30s backoff.
            self.assertEqual(cycle_waits[:3], [5.0, 5.0, 30.0])

    def test_cli_publish_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            db_path = tmp_path / "fleet.sqlite3"
            out_dir = tmp_path / "web"

            rc = cli_main(["publish", "--db", str(db_path), "--out", str(out_dir), "--once"])
            self.assertEqual(rc, 0)
            doc = _read_snapshot(out_dir)
            snapshot.validate(doc)
            self.assertEqual(doc["generation"], 1)


if __name__ == "__main__":
    unittest.main()

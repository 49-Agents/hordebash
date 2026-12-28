from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from pathlib import Path

from hordebash.fleet.errors import (
    FORBIDDEN,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    MODEL_UNAVAILABLE,
    NOT_BOUND,
    START_DISABLED,
    FleetError,
)
from hordebash.fleet.sessions import open_run, set_start, start_session, status, whoami
from hordebash.fleet.store import open_fleet_store

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


class SessionTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "fleet" / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

    def _open_default_run(self, run_id: str | None = None, req_id: str = "open-1") -> dict:
        rid = run_id or uuid.uuid4().hex
        return open_run(
            self.conn,
            request_id=req_id,
            run_id=rid,
            goal="build fleet sessions",
            base_ref="main",
            mode="build",
            manager=dict(MANAGER_SPEC),
        )

    def test_open_run_and_role_defaults(self):
        opened = self._open_default_run(run_id="run-1")
        self.assertEqual(opened["phase"], "open")
        self.assertEqual(opened["run"]["display_id"], "R01")
        mgr = opened["manager"]
        self.assertEqual(mgr["display_id"], "M01")
        self.assertTrue(mgr["can_start"])
        self.assertEqual(mgr["role"], "manager")
        self.assertEqual(mgr["model_source"], "named")
        self.assertEqual(mgr["state"], "requested")

        p1 = start_session(
            self.conn,
            caller_id=mgr["id"],
            request_id="start-p1",
            run_id="run-1",
            role="planner",
            name="architect",
            brief="design piece 1b",
        )
        self.assertEqual(p1["session"]["display_id"], "P01")
        self.assertEqual(p1["selected_model"], {
            "backend": "claude-code",
            "model": "claude-opus-5-6",
            "effort": "xhigh",
            "source": "default",
        })
        self.assertFalse(p1["session"]["can_start"])

        w1 = start_session(
            self.conn,
            caller_id=mgr["id"],
            request_id="start-w1",
            run_id="run-1",
            role="worker",
            name="builder",
            brief="implement piece 1b",
        )
        self.assertEqual(w1["session"]["display_id"], "W01")
        self.assertEqual(w1["selected_model"], {
            "backend": "claude-code",
            "model": "claude-sonnet-5-6",
            "effort": "high",
            "source": "default",
        })
        self.assertFalse(w1["session"]["can_start"])

        # Events must use display IDs and typed fields only (no goal/brief/name text).
        events = self.conn.execute(
            "SELECT action, subjects, data FROM events ORDER BY seq ASC"
        ).fetchall()
        self.assertEqual([e[0] for e in events], ["run_opened", "session_started", "session_started"])
        self.assertEqual(json.loads(events[0][1]), ["R01", "M01"])
        self.assertEqual(json.loads(events[1][1]), ["M01", "P01"])
        self.assertEqual(json.loads(events[2][1]), ["M01", "W01"])
        for _action, _subjects, data_json in events:
            self.assertNotIn("build fleet sessions", data_json)
            self.assertNotIn("design piece 1b", data_json)
            self.assertNotIn("architect", data_json)

    def test_manager_catalog_validation_has_no_default(self):
        with self.assertRaises(FleetError) as ctx:
            open_run(
                self.conn,
                request_id="bad-mgr-1",
                run_id="run-bad-1",
                goal="g",
                base_ref="main",
                mode="plan",
                manager={"name": "m", "backend": "codex", "model": "does-not-exist", "effort": "xhigh"},
            )
        self.assertEqual(ctx.exception.code, MODEL_UNAVAILABLE)

        with self.assertRaises(FleetError) as ctx:
            open_run(
                self.conn,
                request_id="bad-mgr-2",
                run_id="run-bad-2",
                goal="g",
                base_ref="main",
                mode="plan",
                manager={"name": "m", "backend": "claude-code", "model": "gpt-6.3-astra", "effort": "xhigh"},
            )
        self.assertEqual(ctx.exception.code, MODEL_UNAVAILABLE)

        with self.assertRaises(FleetError) as ctx:
            open_run(
                self.conn,
                request_id="bad-mgr-3",
                run_id="run-bad-3",
                goal="g",
                base_ref="main",
                mode="plan",
                manager={"name": "m", "backend": "deepseek", "model": "deepseek-harness", "effort": "low"},
            )
        self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 0)

    def test_start_switches_matrix_non_inheritance_and_revocation(self):
        opened = self._open_default_run(run_id="run-1")
        m_id = opened["manager"]["id"]

        p1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="m-p1",
            run_id="run-1",
            role="planner",
            name="p1",
            brief="plan",
        )["session"]
        w1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="m-w1",
            run_id="run-1",
            role="worker",
            name="w1",
            brief="work",
        )["session"]

        # With switches off, P->P, P->W, W->P, W->W all fail with START_DISABLED.
        for starter_id, target_role, req in (
            (p1["id"], "planner", "p1-p2-off"),
            (p1["id"], "worker", "p1-w2-off"),
            (w1["id"], "planner", "w1-p2-off"),
            (w1["id"], "worker", "w1-w2-off"),
        ):
            with self.assertRaises(FleetError) as ctx:
                start_session(
                    self.conn,
                    caller_id=starter_id,
                    request_id=req,
                    run_id="run-1",
                    role=target_role,
                    name="child",
                    brief="sub",
                )
            self.assertEqual(ctx.exception.code, START_DISABLED)

        # Turn switches on for P01 and W01.
        res_p = set_start(
            self.conn,
            caller_id=m_id,
            request_id="set-p1-on",
            session_id=p1["id"],
            can_start=True,
            revision=1,
        )
        self.assertTrue(res_p["can_start"])
        self.assertEqual(res_p["effective_revision"], 2)

        res_w = set_start(
            self.conn,
            caller_id=m_id,
            request_id="set-w1-on",
            session_id=w1["id"],
            can_start=True,
            revision=1,
        )
        self.assertTrue(res_w["can_start"])
        self.assertEqual(res_w["effective_revision"], 2)

        # Enabled P01 and W01 can start both planners and workers; child switch defaults to False (not inherited).
        p1_p = start_session(
            self.conn,
            caller_id=p1["id"],
            request_id="p1-p2-on",
            run_id="run-1",
            role="planner",
            name="p2",
            brief="sub-plan",
        )["session"]
        p1_w = start_session(
            self.conn,
            caller_id=p1["id"],
            request_id="p1-w2-on",
            run_id="run-1",
            role="worker",
            name="w2",
            brief="sub-work",
        )["session"]
        w1_p = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id="w1-p3-on",
            run_id="run-1",
            role="planner",
            name="p3",
            brief="sub-plan",
        )["session"]
        w1_w = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id="w1-w3-on",
            run_id="run-1",
            role="worker",
            name="w3",
            brief="sub-work",
        )["session"]
        for child in (p1_p, p1_w, w1_p, w1_w):
            self.assertFalse(child["can_start"])

        # Child created with explicit can_start=True keeps its switch when parent is later revoked.
        w1_w_enabled = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id="w1-w4-enabled",
            run_id="run-1",
            role="worker",
            name="w4",
            brief="sub-work",
            can_start=True,
        )["session"]
        self.assertTrue(w1_w_enabled["can_start"])

        # Revocation applies immediately to the next start.
        revoked = set_start(
            self.conn,
            caller_id=m_id,
            request_id="set-w1-off",
            session_id=w1["id"],
            can_start=False,
            revision=2,
        )
        self.assertFalse(revoked["can_start"])
        self.assertEqual(revoked["effective_revision"], 3)

        with self.assertRaises(FleetError) as ctx:
            start_session(
                self.conn,
                caller_id=w1["id"],
                request_id="w1-after-revoke",
                run_id="run-1",
                role="worker",
                name="w5",
                brief="blocked",
            )
        self.assertEqual(ctx.exception.code, START_DISABLED)

        # Prior child's explicit switch remains enabled.
        w4_child = start_session(
            self.conn,
            caller_id=w1_w_enabled["id"],
            request_id="w4-child",
            run_id="run-1",
            role="worker",
            name="w6",
            brief="allowed",
        )["session"]
        self.assertEqual(w4_child["parent_id"], w1_w_enabled["id"])

    def test_set_start_permissions_and_stale_revision(self):
        opened1 = self._open_default_run(run_id="run-1", req_id="open-r1")
        m1 = opened1["manager"]["id"]
        opened2 = self._open_default_run(run_id="run-2", req_id="open-r2")
        m2 = opened2["manager"]["id"]

        p1 = start_session(
            self.conn,
            caller_id=m1,
            request_id="r1-p1",
            run_id="run-1",
            role="planner",
            name="p1",
            brief="plan",
            can_start=True,
        )["session"]
        w1 = start_session(
            self.conn,
            caller_id=m1,
            request_id="r1-w1",
            run_id="run-1",
            role="worker",
            name="w1",
            brief="work",
        )["session"]

        # No self-enable (nor self-disable for Manager).
        for sid, req in ((w1["id"], "self-w1"), (p1["id"], "self-p1"), (m1, "self-m1")):
            with self.assertRaises(FleetError) as ctx:
                set_start(
                    self.conn,
                    caller_id=sid,
                    request_id=req,
                    session_id=sid,
                    can_start=True,
                    revision=1,
                )
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Only Manager sets switches (enabled planner cannot set worker switch).
        with self.assertRaises(FleetError) as ctx:
            set_start(
                self.conn,
                caller_id=p1["id"],
                request_id="p1-set-w1",
                session_id=w1["id"],
                can_start=True,
                revision=1,
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Manager of run-2 cannot touch run-1 sessions (nor start in run-1).
        with self.assertRaises(FleetError) as ctx:
            set_start(
                self.conn,
                caller_id=m2,
                request_id="m2-set-w1",
                session_id=w1["id"],
                can_start=True,
                revision=1,
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)
        self.assertNotIn("W01", ctx.exception.message)

        with self.assertRaises(FleetError) as ctx:
            start_session(
                self.conn,
                caller_id=m2,
                request_id="m2-start-in-r1",
                run_id="run-1",
                role="worker",
                name="intruder",
                brief="bad",
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Stale revision reports current_revision.
        set_start(
            self.conn,
            caller_id=m1,
            request_id="m1-set-w1-v2",
            session_id=w1["id"],
            can_start=True,
            revision=1,
        )
        with self.assertRaises(FleetError) as ctx:
            set_start(
                self.conn,
                caller_id=m1,
                request_id="m1-set-w1-stale",
                session_id=w1["id"],
                can_start=False,
                revision=1,
            )
        self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)
        self.assertEqual(ctx.exception.details, {"current_revision": 2})

    def test_unknown_model_records_failed_start_and_no_session(self):
        opened = self._open_default_run(run_id="run-1")
        m_id = opened["manager"]["id"]

        with self.assertRaises(FleetError) as ctx:
            start_session(
                self.conn,
                caller_id=m_id,
                request_id="bad-model-req",
                run_id="run-1",
                role="worker",
                name="w-bad",
                brief="try bad model",
                model="nonexistent-model-9",
            )
        self.assertEqual(ctx.exception.code, MODEL_UNAVAILABLE)

        session_count = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.assertEqual(session_count, 1)  # Only M01 exists.
        start_row = self.conn.execute(
            "SELECT state, error_code, resulting_session_id, requested_model "
            "FROM starts WHERE request_id = 'bad-model-req'"
        ).fetchone()
        self.assertEqual(start_row, ("failed", MODEL_UNAVAILABLE, None, "nonexistent-model-9"))

    def test_receipts_idempotency_conflict_and_permission_change(self):
        opened = self._open_default_run(run_id="run-1", req_id="open-1")
        again_open = self._open_default_run(run_id="run-1", req_id="open-1")
        self.assertEqual(again_open, opened)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM runs").fetchone()[0], 1)

        with self.assertRaises(FleetError) as ctx:
            open_run(
                self.conn,
                request_id="open-1",
                run_id="run-1",
                goal="DIFFERENT GOAL",
                base_ref="main",
                mode="build",
                manager=dict(MANAGER_SPEC),
            )
        self.assertEqual(ctx.exception.code, IDEMPOTENCY_CONFLICT)

        m_id = opened["manager"]["id"]
        w1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-w1",
            run_id="run-1",
            role="worker",
            name="w1",
            brief="work",
            can_start=True,
        )["session"]

        first_child = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id="w1-child-req",
            run_id="run-1",
            role="worker",
            name="w2",
            brief="subwork",
        )

        # Revoke W1's start switch, then retry the exact same request_id: receipt wins before permission checks.
        set_start(
            self.conn,
            caller_id=m_id,
            request_id="revoke-w1",
            session_id=w1["id"],
            can_start=False,
            revision=1,
        )
        retry_child = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id="w1-child-req",
            run_id="run-1",
            role="worker",
            name="w2",
            brief="subwork",
        )
        self.assertEqual(retry_child, first_child)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0], 3)

        # Same request_id with different body conflicts.
        with self.assertRaises(FleetError) as ctx:
            start_session(
                self.conn,
                caller_id=w1["id"],
                request_id="w1-child-req",
                run_id="run-1",
                role="worker",
                name="w2",
                brief="changed brief",
            )
        self.assertEqual(ctx.exception.code, IDEMPOTENCY_CONFLICT)

        # Same (caller, request_id) on set_start returns stored result even though revision bumped.
        first_set = set_start(
            self.conn,
            caller_id=m_id,
            request_id="revoke-w1",
            session_id=w1["id"],
            can_start=False,
            revision=1,
        )
        self.assertEqual(first_set["effective_revision"], 2)

    def test_concurrent_identical_start_race_produces_one_session(self):
        opened = self._open_default_run(run_id="run-race")
        m_id = opened["manager"]["id"]

        barrier = threading.Barrier(2)
        results: list[dict] = []
        errors: list[BaseException] = []

        def worker() -> None:
            conn = open_fleet_store(str(self.db_path))
            try:
                barrier.wait(timeout=5)
                res = start_session(
                    conn,
                    caller_id=m_id,
                    request_id="race-req-1",
                    run_id="run-race",
                    role="worker",
                    name="racer",
                    brief="race once",
                )
                results.append(res)
            except BaseException as exc:
                errors.append(exc)
            finally:
                conn.close()

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        self.assertEqual(results[0], results[1])
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM sessions WHERE run_id = 'run-race'").fetchone()[0],
            2,  # M01 + 1 worker
        )
        self.assertEqual(
            self.conn.execute("SELECT COUNT(*) FROM starts WHERE run_id = 'run-race'").fetchone()[0],
            1,
        )

    def test_deep_tree_50_and_200_siblings_and_scoped_reads(self):
        opened = self._open_default_run(run_id="run-deep")
        m_id = opened["manager"]["id"]

        # Depth 50 chain: M01 -> W01 -> W02 -> ... -> W50
        parent_id = m_id
        chain_ids = [m_id]
        for depth in range(1, 51):
            child = start_session(
                self.conn,
                caller_id=parent_id,
                request_id=f"deep-{depth}",
                run_id="run-deep",
                role="worker",
                name=f"w-depth-{depth}",
                brief=f"depth {depth}",
                can_start=True,
            )["session"]
            chain_ids.append(child["id"])
            parent_id = child["id"]

        mid_id = chain_ids[25]
        leaf_id = chain_ids[50]
        leaf_info = whoami(self.conn, leaf_id)
        self.assertEqual(leaf_info["display_id"], "W50")
        self.assertEqual(leaf_info["parent_display_id"], "W49")
        self.assertEqual(leaf_info["run_display_id"], "R01")

        mgr_info = whoami(self.conn, m_id)
        self.assertIsNone(mgr_info["parent_display_id"])

        mgr_status = status(self.conn, m_id, "run-deep")
        self.assertEqual(mgr_status["root"], "M01")
        self.assertEqual(len(mgr_status["sessions"]), 51)

        mid_status = status(self.conn, mid_id, "run-deep")
        self.assertEqual(mid_status["root"], "W25")
        self.assertEqual(len(mid_status["sessions"]), 26)
        self.assertNotIn("M01", mid_status["sessions"])
        self.assertNotIn("W24", mid_status["sessions"])
        self.assertIn("W50", mid_status["sessions"])

        # Verify relation fields use display IDs only (no internal UUIDs).
        for node in mid_status["sessions"].values():
            self.assertNotIn("id", node)
            self.assertNotIn("parent_id", node)
            if node["parent"] is not None:
                self.assertRegex(node["parent"], r"^[MPW]\d{2,}$")
            for cid in node["children"]:
                self.assertRegex(cid, r"^[MPW]\d{2,}$")

        # 200 siblings under M01 in a second run
        opened_wide = self._open_default_run(run_id="run-wide", req_id="open-wide")
        m_wide = opened_wide["manager"]["id"]
        for i in range(1, 201):
            res = start_session(
                self.conn,
                caller_id=m_wide,
                request_id=f"wide-{i}",
                run_id="run-wide",
                role="worker",
                name=f"sibling-{i}",
                brief=f"task {i}",
            )["session"]
            expected_num = 50 + i
            self.assertEqual(res["display_id"], f"W{expected_num:02d}")

        wide_status = status(self.conn, m_wide, "run-wide")
        self.assertEqual(len(wide_status["sessions"]), 201)
        self.assertEqual(len(wide_status["tree"]["children"]), 200)

        with self.assertRaises(FleetError) as ctx:
            whoami(self.conn, "missing-session-id")
        self.assertEqual(ctx.exception.code, NOT_BOUND)

        with self.assertRaises(FleetError) as ctx:
            status(self.conn, m_wide, "run-deep")
        self.assertEqual(ctx.exception.code, FORBIDDEN)

    def test_schema_triggers_and_one_manager_index(self):
        opened = self._open_default_run(run_id="run-1")
        m_id = opened["manager"]["id"]
        w1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="s-w1",
            run_id="run-1",
            role="worker",
            name="w1",
            brief="work",
        )["session"]
        w2 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="s-w2",
            run_id="run-1",
            role="worker",
            name="w2",
            brief="work",
        )["session"]

        # Immutability of role, parent_id, run_id on sessions.
        for stmt, params in (
            ("UPDATE sessions SET role = 'planner' WHERE id = ?", (w1["id"],)),
            ("UPDATE sessions SET parent_id = ? WHERE id = ?", (w2["id"], w1["id"])),
            ("UPDATE sessions SET run_id = 'other' WHERE id = ?", (w1["id"],)),
        ):
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute(stmt, params)

        # Exactly one manager per run.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO sessions(id, display_id, run_id, parent_id, role, name, brief, "
                "can_start, backend, model, effort, model_source, state, binding_generation, "
                "created_at, updated_at, revision) "
                "VALUES ('m2-id', 'M99', 'run-1', NULL, 'manager', 'm2', 'g', 1, 'codex', "
                "'gpt-6.3-astra', 'xhigh', 'named', 'requested', 0, '2026-12-21T00:00:00+00:00', "
                "'2026-12-21T00:00:00+00:00', 1)"
            )

        # Events table is append-only (no UPDATE or DELETE).
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("UPDATE events SET action = 'run_opened' WHERE seq = 1")
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute("DELETE FROM events WHERE seq = 1")


if __name__ == "__main__":
    unittest.main()

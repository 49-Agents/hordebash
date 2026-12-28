from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from hordebash.fleet.errors import (
    CLOSED,
    FORBIDDEN,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    NOT_BOUND,
    RELEASE_REQUIRED,
    STALE_RELEASE,
    START_DISABLED,
    FleetError,
)
from hordebash.fleet.plans import (
    assign,
    check_can_build,
    current_assignment,
    get_plan,
    publish_plan,
    release_plan,
    set_run_mode,
)
from hordebash.fleet.sessions import open_run, start_session
from hordebash.fleet.store import open_fleet_store

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


def _sample_tasks() -> list[dict]:
    return [
        {
            "key": "task-a",
            "depends_on": [],
            "scope": "hordebash/fleet/schema_plans.py",
            "checks": ["python -m unittest tests/fleet/test_plans.py"],
        },
        {
            "key": "task-b",
            "depends_on": ["task-a"],
            "scope": "hordebash/fleet/plans.py",
            "checks": ["python -m unittest tests/fleet/test_plans.py"],
        },
    ]


class PlanTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "fleet" / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

    def _setup_run(self, run_id: str = "run-1", mode: str = "build", req_prefix: str = "r1") -> dict:
        opened = open_run(
            self.conn,
            request_id=f"{req_prefix}-open",
            run_id=run_id,
            goal="ship piece 2a",
            base_ref="main",
            mode=mode,
            manager=dict(MANAGER_SPEC),
        )
        m_id = opened["manager"]["id"]
        p1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id=f"{req_prefix}-p1",
            run_id=run_id,
            role="planner",
            name="planner-1",
            brief="design plans",
            can_start=False,
        )["session"]
        w1 = start_session(
            self.conn,
            caller_id=m_id,
            request_id=f"{req_prefix}-w1",
            run_id=run_id,
            role="worker",
            name="worker-1",
            brief="build tasks",
            can_start=False,
        )["session"]
        return {"run": opened["run"], "manager": opened["manager"], "p1": p1, "w1": w1}

    def test_schema_immutability_and_constraints(self):
        env = self._setup_run()
        p1_id = env["p1"]["id"]

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-1",
            run_id="run-1",
            spec="full spec text",
            base="abc123",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine a and b",
            artifact_refs=["art-1"],
        )
        ver_id = pub["version_id"]

        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "UPDATE plan_versions SET canonical_json = '{}' WHERE id = ?",
                (ver_id,),
            )
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "UPDATE plan_versions SET digest = 'deadbeef' WHERE id = ?",
                (ver_id,),
            )

        # Updating state from published -> superseded is permitted.
        self.conn.execute(
            "UPDATE plan_versions SET state = 'superseded' WHERE id = ?",
            (ver_id,),
        )
        self.conn.commit()
        state = self.conn.execute(
            "SELECT state FROM plan_versions WHERE id = ?", (ver_id,)
        ).fetchone()[0]
        self.assertEqual(state, "superseded")

    def test_direct_worker_before_release_cannot_build(self):
        env = self._setup_run()
        w1_id = env["w1"]["id"]
        p1_id = env["p1"]["id"]

        self.assertIsNone(current_assignment(self.conn, w1_id))
        with self.assertRaises(FleetError) as ctx:
            check_can_build(self.conn, None)
        self.assertEqual(ctx.exception.code, RELEASE_REQUIRED)

        with self.assertRaises(FleetError) as ctx2:
            check_can_build(self.conn, "missing-assignment")
        self.assertEqual(ctx2.exception.code, RELEASE_REQUIRED)

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-1",
            run_id="run-1",
            spec="spec v1",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="merge",
            artifact_refs=[],
        )
        with self.assertRaises(FleetError) as ctx3:
            assign(
                self.conn,
                caller_id=p1_id,
                request_id="assign-before-release",
                run_id="run-1",
                task_key="task-a",
                plan_id=pub["plan_id"],
                worker_session_id=w1_id,
                workspace_ref="/wt/w1",
                base_ref="main",
            )
        self.assertEqual(ctx3.exception.code, RELEASE_REQUIRED)
        self.assertIsNone(current_assignment(self.conn, w1_id))

    def test_plan_only_run_cannot_release_and_mode_change_never_releases(self):
        env = self._setup_run(mode="plan")
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-1",
            run_id="run-1",
            spec="plan-only spec",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="none",
            artifact_refs=["doc-1"],
        )

        with self.assertRaises(FleetError) as ctx:
            release_plan(
                self.conn,
                caller_id=m_id,
                request_id="rel-plan-only",
                run_id="run-1",
                plan_id=pub["plan_id"],
                version_number=pub["version"],
                digest=pub["digest"],
            )
        self.assertEqual(ctx.exception.code, RELEASE_REQUIRED)
        self.assertEqual(ctx.exception.details, {"reason": "plan_only_run"})

        # Non-manager cannot change run mode.
        with self.assertRaises(FleetError) as ctx_forb:
            set_run_mode(
                self.conn,
                caller_id=p1_id,
                request_id="mode-by-p1",
                run_id="run-1",
                mode="build",
                revision=1,
            )
        self.assertEqual(ctx_forb.exception.code, FORBIDDEN)

        # Stale revision fails.
        with self.assertRaises(FleetError) as ctx_rev:
            set_run_mode(
                self.conn,
                caller_id=m_id,
                request_id="mode-stale-rev",
                run_id="run-1",
                mode="build",
                revision=99,
            )
        self.assertEqual(ctx_rev.exception.code, INVALID_ARGUMENT)

        # Manager switches run mode to build; this must NOT release the plan.
        changed = set_run_mode(
            self.conn,
            caller_id=m_id,
            request_id="mode-build",
            run_id="run-1",
            mode="build",
            revision=1,
        )
        self.assertEqual(changed["mode"], "build")
        self.assertEqual(changed["run_revision"], 2)

        with self.assertRaises(FleetError) as ctx_unreleased:
            assign(
                self.conn,
                caller_id=m_id,
                request_id="assign-after-mode",
                run_id="run-1",
                task_key="task-a",
                plan_id=pub["plan_id"],
                worker_session_id=w1_id,
                workspace_ref="/wt/w1",
                base_ref="main",
            )
        self.assertEqual(ctx_unreleased.exception.code, RELEASE_REQUIRED)

        # Explicit Manager release enables assignment and building.
        release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-now",
            run_id="run-1",
            plan_id=pub["plan_id"],
            version_number=pub["version"],
            digest=pub["digest"],
        )
        assigned = assign(
            self.conn,
            caller_id=m_id,
            request_id="assign-after-rel",
            run_id="run-1",
            task_key="task-a",
            plan_id=pub["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        check_can_build(self.conn, assigned["assignment"]["id"])

        # Switching back to plan mode blocks building on existing assignment.
        set_run_mode(
            self.conn,
            caller_id=m_id,
            request_id="mode-back-plan",
            run_id="run-1",
            mode="plan",
            revision=2,
        )
        with self.assertRaises(FleetError) as ctx_back:
            check_can_build(self.conn, assigned["assignment"]["id"])
        self.assertEqual(ctx_back.exception.code, RELEASE_REQUIRED)
        self.assertEqual(ctx_back.exception.details, {"reason": "plan_only_run"})

    def test_release_validation_wrong_digest_wrong_manager_superseded_version(self):
        env1 = self._setup_run(run_id="run-1", req_prefix="r1")
        env2 = self._setup_run(run_id="run-2", req_prefix="r2")
        m1_id = env1["manager"]["id"]
        m2_id = env2["manager"]["id"]
        p1_id = env1["p1"]["id"]
        w1_id = env1["w1"]["id"]

        v1 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v1",
            run_id="run-1",
            spec="spec v1",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )
        v2 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v2",
            run_id="run-1",
            spec="spec v2",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
            plan_id=v1["plan_id"],
            predecessor=v1["version_id"],
        )

        # Wrong digest -> STALE_RELEASE.
        with self.assertRaises(FleetError) as ctx_dig:
            release_plan(
                self.conn,
                caller_id=m1_id,
                request_id="rel-bad-digest",
                run_id="run-1",
                plan_id=v1["plan_id"],
                version_number=2,
                digest="0" * 64,
            )
        self.assertEqual(ctx_dig.exception.code, STALE_RELEASE)

        # Superseded version v1 -> STALE_RELEASE.
        with self.assertRaises(FleetError) as ctx_sup:
            release_plan(
                self.conn,
                caller_id=m1_id,
                request_id="rel-superseded",
                run_id="run-1",
                plan_id=v1["plan_id"],
                version_number=1,
                digest=v1["digest"],
            )
        self.assertEqual(ctx_sup.exception.code, STALE_RELEASE)

        # Wrong Manager (M2 of run-2) and non-Managers (P1, W1) -> FORBIDDEN.
        for bad_caller, req in ((m2_id, "rel-m2"), (p1_id, "rel-p1"), (w1_id, "rel-w1")):
            with self.assertRaises(FleetError) as ctx_forb:
                release_plan(
                    self.conn,
                    caller_id=bad_caller,
                    request_id=req,
                    run_id="run-1",
                    plan_id=v1["plan_id"],
                    version_number=2,
                    digest=v2["digest"],
                )
            self.assertEqual(ctx_forb.exception.code, FORBIDDEN)

        # M2 passing own run_id with run-1's plan_id -> FORBIDDEN.
        with self.assertRaises(FleetError) as ctx_cross:
            release_plan(
                self.conn,
                caller_id=m2_id,
                request_id="rel-cross-run",
                run_id="run-2",
                plan_id=v1["plan_id"],
                version_number=2,
                digest=v2["digest"],
            )
        self.assertEqual(ctx_cross.exception.code, FORBIDDEN)

        # Valid release of v2 succeeds; duplicate release with new request_id fails.
        release_plan(
            self.conn,
            caller_id=m1_id,
            request_id="rel-v2-ok",
            run_id="run-1",
            plan_id=v1["plan_id"],
            version_number=2,
            digest=v2["digest"],
        )
        with self.assertRaises(FleetError) as ctx_dup:
            release_plan(
                self.conn,
                caller_id=m1_id,
                request_id="rel-v2-dup",
                run_id="run-1",
                plan_id=v1["plan_id"],
                version_number=2,
                digest=v2["digest"],
            )
        self.assertEqual(ctx_dup.exception.code, INVALID_ARGUMENT)

    def test_release_v3_publish_v4_supersedes_assignment_until_v4_released(self):
        env = self._setup_run()
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-w2",
            run_id="run-1",
            role="worker",
            name="worker-2",
            brief="build task b",
        )["session"]["id"]

        v1 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-1",
            run_id="run-1",
            spec="v1",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )
        plan_id = v1["plan_id"]
        v2 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-2",
            run_id="run-1",
            spec="v2",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
            plan_id=plan_id,
        )
        v3 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-3",
            run_id="run-1",
            spec="v3",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
            plan_id=plan_id,
            predecessor=v2["version_id"],
        )
        self.assertEqual(v3["version"], 3)

        rel3 = release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-3",
            run_id="run-1",
            plan_id=plan_id,
            version_number=3,
            digest=v3["digest"],
        )
        a1 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="assign-w1-v3",
            run_id="run-1",
            task_key="task-a",
            plan_id=plan_id,
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        a2 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="assign-w2-v3",
            run_id="run-1",
            task_key="task-b",
            plan_id=plan_id,
            worker_session_id=w2_id,
            workspace_ref="/wt/w2",
            base_ref="main",
        )
        check_can_build(self.conn, a1["assignment"]["id"])
        check_can_build(self.conn, a2["assignment"]["id"])

        # Mark a2 closed to confirm closed assignments remain closed on supersession.
        self.conn.execute(
            "UPDATE assignments SET state = 'closed' WHERE id = ?",
            (a2["assignment"]["id"],),
        )
        self.conn.commit()

        # Publish v4 during work.
        v4 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-4",
            run_id="run-1",
            spec="v4 updated",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit", "lint"],
            integration_instructions="combine v4",
            artifact_refs=[],
            plan_id=plan_id,
            predecessor=v3["version_id"],
        )
        self.assertEqual(v4["version"], 4)
        self.assertEqual(v4["supersessions"]["superseded_version_number"], 3)
        self.assertEqual(v4["supersessions"]["superseded_release_id"], rel3["release"]["id"])
        self.assertEqual(v4["supersessions"]["superseded_assignment_ids"], [a1["assignment"]["id"]])

        # Old release and open assignment are superseded; closed stays closed.
        rel3_state = self.conn.execute(
            "SELECT state FROM releases WHERE id = ?", (rel3["release"]["id"],)
        ).fetchone()[0]
        a1_state = self.conn.execute(
            "SELECT state FROM assignments WHERE id = ?", (a1["assignment"]["id"],)
        ).fetchone()[0]
        a2_state = self.conn.execute(
            "SELECT state FROM assignments WHERE id = ?", (a2["assignment"]["id"],)
        ).fetchone()[0]
        self.assertEqual(rel3_state, "superseded")
        self.assertEqual(a1_state, "superseded")
        self.assertEqual(a2_state, "closed")

        # Worker has no current assignment and check_can_build fails.
        self.assertIsNone(current_assignment(self.conn, w1_id))
        with self.assertRaises(FleetError) as ctx_old:
            check_can_build(self.conn, a1["assignment"]["id"])
        self.assertEqual(ctx_old.exception.code, STALE_RELEASE)

        # Cannot assign on v4 until M releases v4.
        with self.assertRaises(FleetError) as ctx_unrel:
            assign(
                self.conn,
                caller_id=p1_id,
                request_id="assign-w1-v4-early",
                run_id="run-1",
                task_key="task-a",
                plan_id=plan_id,
                worker_session_id=w1_id,
                workspace_ref="/wt/w1",
                base_ref="main",
            )
        self.assertEqual(ctx_unrel.exception.code, RELEASE_REQUIRED)

        # Even after M releases v4, the old v3 assignment still fails check_can_build.
        release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-4",
            run_id="run-1",
            plan_id=plan_id,
            version_number=4,
            digest=v4["digest"],
        )
        with self.assertRaises(FleetError) as ctx_old2:
            check_can_build(self.conn, a1["assignment"]["id"])
        self.assertEqual(ctx_old2.exception.code, STALE_RELEASE)

        # New assignment on v4 succeeds and passes check_can_build.
        a1_v4 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="assign-w1-v4",
            run_id="run-1",
            task_key="task-a",
            plan_id=plan_id,
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        cur = current_assignment(self.conn, w1_id)
        self.assertIsNotNone(cur)
        self.assertEqual(cur["id"], a1_v4["assignment"]["id"])
        self.assertEqual(cur["version"], 4)
        check_can_build(self.conn, a1_v4["assignment"]["id"])

    def test_planner_with_switch_off_can_assign_existing_worker(self):
        env = self._setup_run()
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]

        # Confirm P1 cannot start new sessions.
        with self.assertRaises(FleetError) as ctx_start:
            start_session(
                self.conn,
                caller_id=p1_id,
                request_id="p1-try-start",
                run_id="run-1",
                role="worker",
                name="w-extra",
                brief="blocked",
            )
        self.assertEqual(ctx_start.exception.code, START_DISABLED)

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-1",
            run_id="run-1",
            spec="spec",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )
        release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-1",
            run_id="run-1",
            plan_id=pub["plan_id"],
            version_number=1,
            digest=pub["digest"],
        )

        # Assign task-b (which depends on task-a) first: dependencies are recorded, not enforced.
        before_count = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        assigned = assign(
            self.conn,
            caller_id=p1_id,
            request_id="assign-b",
            run_id="run-1",
            task_key="task-b",
            plan_id=pub["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        after_count = self.conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        self.assertEqual(before_count, after_count)
        self.assertEqual(assigned["assignment"]["reviewer_session_id"], p1_id)
        self.assertEqual(assigned["reviewer_link"]["reviewer_id"], p1_id)

        cur = current_assignment(self.conn, w1_id)
        self.assertEqual(cur["depends_on"], ["task-a"])

        # Manager can also assign an existing worker, and reviewer is still P1 (plan author).
        w2_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-w2",
            run_id="run-1",
            role="worker",
            name="worker-2",
            brief="build a",
        )["session"]["id"]
        assigned_by_m = assign(
            self.conn,
            caller_id=m_id,
            request_id="assign-a-by-m",
            run_id="run-1",
            task_key="task-a",
            plan_id=pub["plan_id"],
            worker_session_id=w2_id,
            workspace_ref="/wt/w2",
            base_ref="main",
        )
        self.assertEqual(assigned_by_m["assignment"]["reviewer_session_id"], p1_id)

        # Assigning non-worker or non-existent session fails without creating a session.
        with self.assertRaises(FleetError) as ctx_role:
            assign(
                self.conn,
                caller_id=m_id,
                request_id="assign-p1-bad",
                run_id="run-1",
                task_key="task-a",
                plan_id=pub["plan_id"],
                worker_session_id=p1_id,
                workspace_ref="/wt/p1",
                base_ref="main",
            )
        self.assertEqual(ctx_role.exception.code, INVALID_ARGUMENT)

    def test_only_author_can_publish_new_version(self):
        env = self._setup_run()
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        p2_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-p2",
            run_id="run-1",
            role="planner",
            name="planner-2",
            brief="other planner",
        )["session"]["id"]

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-p1",
            run_id="run-1",
            spec="author spec",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )

        # Neither M, W1, nor P2 can publish a new version of P1's plan (nor can M/W1 publish any plan).
        for caller, req in ((m_id, "m-pub"), (w1_id, "w-pub"), (p2_id, "p2-pub")):
            with self.assertRaises(FleetError) as ctx:
                publish_plan(
                    self.conn,
                    caller_id=caller,
                    request_id=req,
                    run_id="run-1",
                    spec="hijack",
                    base="main",
                    task_graph=_sample_tasks(),
                    checks=["unit"],
                    integration_instructions="combine",
                    artifact_refs=[],
                    plan_id=pub["plan_id"],
                )
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        with self.assertRaises(FleetError) as ctx_m_new:
            publish_plan(
                self.conn,
                caller_id=m_id,
                request_id="m-pub-new",
                run_id="run-1",
                spec="mgr plan",
                base="main",
                task_graph=_sample_tasks(),
                checks=["unit"],
                integration_instructions="combine",
                artifact_refs=[],
            )
        self.assertEqual(ctx_m_new.exception.code, FORBIDDEN)

        # Wrong predecessor fails.
        with self.assertRaises(FleetError) as ctx_pred:
            publish_plan(
                self.conn,
                caller_id=p1_id,
                request_id="p1-bad-pred",
                run_id="run-1",
                spec="v2",
                base="main",
                task_graph=_sample_tasks(),
                checks=["unit"],
                integration_instructions="combine",
                artifact_refs=[],
                plan_id=pub["plan_id"],
                predecessor="wrong-version-id",
            )
        self.assertEqual(ctx_pred.exception.code, INVALID_ARGUMENT)

    def test_cycles_unknown_deps_and_canonical_digest(self):
        env = self._setup_run()
        p1_id = env["p1"]["id"]

        bad_graphs = [
            # Unknown dependency
            [{"key": "a", "depends_on": ["missing"], "scope": "s", "checks": []}],
            # Self cycle
            [{"key": "a", "depends_on": ["a"], "scope": "s", "checks": []}],
            # 2-node cycle
            [
                {"key": "a", "depends_on": ["b"], "scope": "s", "checks": []},
                {"key": "b", "depends_on": ["a"], "scope": "s", "checks": []},
            ],
            # 3-node cycle with valid root
            [
                {"key": "root", "depends_on": [], "scope": "s", "checks": []},
                {"key": "a", "depends_on": ["root", "c"], "scope": "s", "checks": []},
                {"key": "b", "depends_on": ["a"], "scope": "s", "checks": []},
                {"key": "c", "depends_on": ["b"], "scope": "s", "checks": []},
            ],
        ]
        for idx, graph in enumerate(bad_graphs):
            with self.assertRaises(FleetError) as ctx:
                publish_plan(
                    self.conn,
                    caller_id=p1_id,
                    request_id=f"bad-graph-{idx}",
                    run_id="run-1",
                    spec="spec",
                    base="main",
                    task_graph=graph,
                    checks=[],
                    integration_instructions="none",
                    artifact_refs=[],
                )
            self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)

        # Valid diamond DAG and exact canonical JSON sha256 digest check.
        diamond = [
            {"key": "a", "depends_on": [], "scope": "s1", "checks": ["c1"]},
            {"key": "b", "depends_on": ["a"], "scope": "s2", "checks": []},
            {"key": "c", "depends_on": ["a"], "scope": "s3", "checks": []},
            {"key": "d", "depends_on": ["b", "c"], "scope": "s4", "checks": ["c2"]},
        ]
        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="good-diamond",
            run_id="run-1",
            spec="diamond spec",
            base="main",
            task_graph=diamond,
            checks=["all"],
            integration_instructions="merge",
            artifact_refs=["ref-1"],
        )
        expected_canonical = json.dumps(
            {
                "spec": "diamond spec",
                "base": "main",
                "task_graph": diamond,
                "checks": ["all"],
                "integration_instructions": "merge",
                "artifact_refs": ["ref-1"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        expected_digest = hashlib.sha256(expected_canonical.encode("utf-8")).hexdigest()
        self.assertEqual(pub["digest"], expected_digest)

    def test_get_plan_scoping_and_events_no_free_text(self):
        env = self._setup_run()
        env2 = self._setup_run(run_id="run-2", req_prefix="r2")
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-w2",
            run_id="run-1",
            role="worker",
            name="worker-2",
            brief="build b",
        )["session"]["id"]
        w_starter_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-ws",
            run_id="run-1",
            role="worker",
            name="worker-starter",
            brief="starter",
            can_start=True,
        )["session"]["id"]

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-scoped",
            run_id="run-1",
            spec="SECRET_SPEC_BODY",
            base="main",
            task_graph=_sample_tasks(),
            checks=["SECRET_CHECK"],
            integration_instructions="SECRET_INTEGRATION",
            artifact_refs=["art-9"],
        )
        plan_id = pub["plan_id"]
        release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-scoped",
            run_id="run-1",
            plan_id=plan_id,
            version_number=1,
            digest=pub["digest"],
        )
        assign(
            self.conn,
            caller_id=p1_id,
            request_id="assign-w1",
            run_id="run-1",
            task_key="task-a",
            plan_id=plan_id,
            worker_session_id=w1_id,
            workspace_ref="/secret/wt/w1",
            base_ref="main",
        )

        # M and author see full plan.
        for viewer in (m_id, p1_id):
            doc = get_plan(self.conn, caller_id=viewer, plan_id=plan_id)
            self.assertEqual(doc["spec"], "SECRET_SPEC_BODY")
            self.assertEqual([t["task_key"] for t in doc["tasks"]], ["task-a", "task-b"])
            self.assertEqual(doc["open_task_refs"], ["task-b"])
            self.assertEqual(doc["release_status"], "active")

        # Assigned worker W1 sees only its own task-a, never spec/instructions or task-b.
        w1_doc = get_plan(self.conn, caller_id=w1_id, plan_id=plan_id)
        self.assertNotIn("spec", w1_doc)
        self.assertIsNone(w1_doc["relevant_instructions"])
        self.assertEqual([t["task_key"] for t in w1_doc["tasks"]], ["task-a"])
        self.assertEqual(w1_doc["open_task_refs"], [])

        # Unassigned worker W2 (switch off) and run-2 manager are forbidden.
        for unauthorized in (w2_id, env2["manager"]["id"]):
            with self.assertRaises(FleetError) as ctx:
                get_plan(self.conn, caller_id=unauthorized, plan_id=plan_id)
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Unassigned starter gets open task refs only.
        ws_doc = get_plan(self.conn, caller_id=w_starter_id, plan_id=plan_id)
        self.assertEqual(ws_doc["tasks"], [])
        self.assertEqual(ws_doc["open_task_refs"], ["task-b"])
        self.assertNotIn("spec", ws_doc)

        # Events contain typed data only, never free text.
        events = self.conn.execute(
            "SELECT action, subjects, data FROM events WHERE run_id = 'run-1' ORDER BY seq ASC"
        ).fetchall()
        for _action, subjects_json, data_json in events:
            for item in json.loads(subjects_json):
                self.assertRegex(item, r"^[A-Z][0-9]{2,}$")
            for forbidden_text in (
                "SECRET_SPEC_BODY",
                "SECRET_CHECK",
                "SECRET_INTEGRATION",
                "/secret/wt/w1",
            ):
                self.assertNotIn(forbidden_text, data_json)

    def test_receipts_replay_and_conflict(self):
        env = self._setup_run(mode="plan")
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]

        pub1 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="req-pub",
            run_id="run-1",
            spec="spec 1",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )
        pub_replay = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="req-pub",
            run_id="run-1",
            spec="spec 1",
            base="main",
            task_graph=_sample_tasks(),
            checks=["unit"],
            integration_instructions="combine",
            artifact_refs=[],
        )
        self.assertEqual(pub1, pub_replay)
        with self.assertRaises(FleetError) as ctx_pub:
            publish_plan(
                self.conn,
                caller_id=p1_id,
                request_id="req-pub",
                run_id="run-1",
                spec="spec CHANGED",
                base="main",
                task_graph=_sample_tasks(),
                checks=["unit"],
                integration_instructions="combine",
                artifact_refs=[],
            )
        self.assertEqual(ctx_pub.exception.code, IDEMPOTENCY_CONFLICT)

        mode1 = set_run_mode(
            self.conn,
            caller_id=m_id,
            request_id="req-mode",
            run_id="run-1",
            mode="build",
            revision=1,
        )
        mode_replay = set_run_mode(
            self.conn,
            caller_id=m_id,
            request_id="req-mode",
            run_id="run-1",
            mode="build",
            revision=1,
        )
        self.assertEqual(mode1, mode_replay)
        with self.assertRaises(FleetError) as ctx_mode:
            set_run_mode(
                self.conn,
                caller_id=m_id,
                request_id="req-mode",
                run_id="run-1",
                mode="plan",
                revision=1,
            )
        self.assertEqual(ctx_mode.exception.code, IDEMPOTENCY_CONFLICT)

        rel1 = release_plan(
            self.conn,
            caller_id=m_id,
            request_id="req-rel",
            run_id="run-1",
            plan_id=pub1["plan_id"],
            version_number=1,
            digest=pub1["digest"],
        )
        rel_replay = release_plan(
            self.conn,
            caller_id=m_id,
            request_id="req-rel",
            run_id="run-1",
            plan_id=pub1["plan_id"],
            version_number=1,
            digest=pub1["digest"],
        )
        self.assertEqual(rel1, rel_replay)
        with self.assertRaises(FleetError) as ctx_rel:
            release_plan(
                self.conn,
                caller_id=m_id,
                request_id="req-rel",
                run_id="run-1",
                plan_id=pub1["plan_id"],
                version_number=1,
                digest="f" * 64,
            )
        self.assertEqual(ctx_rel.exception.code, IDEMPOTENCY_CONFLICT)

        asn1 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="req-assign",
            run_id="run-1",
            task_key="task-a",
            plan_id=pub1["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        asn_replay = assign(
            self.conn,
            caller_id=p1_id,
            request_id="req-assign",
            run_id="run-1",
            task_key="task-a",
            plan_id=pub1["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        self.assertEqual(asn1, asn_replay)
        with self.assertRaises(FleetError) as ctx_asn:
            assign(
                self.conn,
                caller_id=p1_id,
                request_id="req-assign",
                run_id="run-1",
                task_key="task-b",
                plan_id=pub1["plan_id"],
                worker_session_id=w1_id,
                workspace_ref="/wt/w1",
                base_ref="main",
            )
        self.assertEqual(ctx_asn.exception.code, IDEMPOTENCY_CONFLICT)


if __name__ == "__main__":
    unittest.main()

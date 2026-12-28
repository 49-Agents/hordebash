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
    INCOMPLETE_RESULT,
    INVALID_ARGUMENT,
    NOT_BOUND,
    RELEASE_REQUIRED,
    STALE_RELEASE,
    FleetError,
)
from hordebash.fleet.mail import inbox_ack, inbox_next
from hordebash.fleet.plans import assign, publish_plan, release_plan
from hordebash.fleet.review import approve_result, report, request_changes, run_settled
from hordebash.fleet.sessions import open_run, start_session
from hordebash.fleet.store import open_fleet_store

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


def _tasks_two_step() -> list[dict]:
    return [
        {
            "key": "task-a",
            "depends_on": [],
            "scope": "hordebash/fleet/schema_review.py",
            "checks": ["unit-a"],
        },
        {
            "key": "task-b",
            "depends_on": ["task-a"],
            "scope": "hordebash/fleet/review.py",
            "checks": ["unit-b", "integration"],
        },
    ]


class ReviewTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "fleet" / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

    def _setup_hierarchy(self, run_id: str = "run-1", mode: str = "build", prefix: str = "s1") -> dict:
        opened = open_run(
            self.conn,
            request_id=f"{prefix}-open",
            run_id=run_id,
            goal="ship piece 3a",
            base_ref="main",
            mode=mode,
            manager=dict(MANAGER_SPEC),
        )
        m = opened["manager"]
        # P1 has start switch OFF; W1 has start switch ON and starts W2.
        p1 = start_session(
            self.conn,
            caller_id=m["id"],
            request_id=f"{prefix}-p1",
            run_id=run_id,
            role="planner",
            name="planner-1",
            brief="design and review",
            can_start=False,
        )["session"]
        w1 = start_session(
            self.conn,
            caller_id=m["id"],
            request_id=f"{prefix}-w1",
            run_id=run_id,
            role="worker",
            name="worker-1",
            brief="build task-a",
            can_start=True,
        )["session"]
        w2 = start_session(
            self.conn,
            caller_id=w1["id"],
            request_id=f"{prefix}-w2",
            run_id=run_id,
            role="worker",
            name="worker-2",
            brief="build task-b",
            can_start=False,
        )["session"]
        return {
            "run": opened["run"],
            "manager": m,
            "p1": p1,
            "w1": w1,
            "w2": w2,
        }

    def _publish_release_assign(self, env: dict, *, prefix: str = "r1") -> dict:
        run_id = env["run"]["id"]
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id=f"{prefix}-pub",
            run_id=run_id,
            spec="piece 3a spec",
            base="main",
            task_graph=_tasks_two_step(),
            checks=["combined-check"],
            integration_instructions="combine task-a and task-b",
            artifact_refs=["art-1"],
        )
        rel = release_plan(
            self.conn,
            caller_id=m_id,
            request_id=f"{prefix}-rel",
            run_id=run_id,
            plan_id=pub["plan_id"],
            version_number=pub["version"],
            digest=pub["digest"],
        )
        a1 = assign(
            self.conn,
            caller_id=p1_id,
            request_id=f"{prefix}-asgn-a",
            run_id=run_id,
            task_key="task-a",
            plan_id=pub["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )
        a2 = assign(
            self.conn,
            caller_id=p1_id,
            request_id=f"{prefix}-asgn-b",
            run_id=run_id,
            task_key="task-b",
            plan_id=pub["plan_id"],
            worker_session_id=w2_id,
            workspace_ref="/wt/w2",
            base_ref="main",
        )
        return {
            "pub": pub,
            "rel": rel["release"],
            "a1": a1["assignment"],
            "a2": a2["assignment"],
        }

    def test_schema_immutability_and_constraints(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        p1_id = env["p1"]["id"]
        rel_id = flow["rel"]["id"]

        r1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "commit:aaa", "digest": "d1"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )
        r2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="rep-2",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "commit:bbb", "digest": "d2"}],
            checks=[{"name": "unit-b", "passed": True}],
            limitations=[],
        )

        # Reports content columns are immutable.
        for sql, params in [
            ("UPDATE reports SET digest = 'tampered' WHERE id = ?", (r1["report"]["id"],)),
            ("UPDATE reports SET output_refs = '[]' WHERE id = ?", (r1["report"]["id"],)),
            ("UPDATE reports SET checks = '[]' WHERE id = ?", (r1["report"]["id"],)),
            ("UPDATE reports SET limitations = '\"x\"' WHERE id = ?", (r1["report"]["id"],)),
            ("UPDATE reports SET round = 99 WHERE id = ?", (r1["report"]["id"],)),
        ]:
            with self.assertRaises(sqlite3.DatabaseError):
                self.conn.execute(sql, params)
            self.conn.rollback()

        # UNIQUE(assignment_id, round) blocks duplicate report rows at DB level too.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO reports(id, assignment_id, round, release_id, worker_session_id, "
                "output_refs, checks, limitations, digest, state, created_at) "
                "VALUES ('dup', ?, 1, ?, ?, '[]', '[]', '\"\"', 'd', 'current', '2026-12-21T00:00:00Z')",
                (flow["a1"]["id"], rel_id, w1_id),
            )
        self.conn.rollback()

        approved = approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="app-1",
            release_id=rel_id,
            digest=flow["rel"]["digest"],
            report_manifest=[
                {"report_id": r1["report"]["id"], "digest": r1["digest"]},
                {"report_id": r2["report"]["id"], "digest": r2["digest"]},
            ],
            combined_candidate_digest="cand-1",
            checks=[{"name": "combined", "passed": True}],
            verdict="approved",
        )
        res_id = approved["closed_result"]["id"]

        # Results are completely immutable.
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "UPDATE results SET verdict = 'rejected' WHERE id = ?",
                (res_id,),
            )
        self.conn.rollback()

        # UNIQUE(release_id) on results.
        with self.assertRaises(sqlite3.IntegrityError):
            self.conn.execute(
                "INSERT INTO results(id, release_id, planner_session_id, report_manifest, "
                "combined_candidate_digest, checks, verdict, created_at) "
                "VALUES ('dup-res', ?, ?, '[]', 'c', '[]', 'approved', '2026-12-21T00:00:00Z')",
                (rel_id, p1_id),
            )
        self.conn.rollback()

    def test_hierarchy_off_switch_planner_approves_and_closure_while_m_unread(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        rel_id = flow["rel"]["id"]

        # Confirm P1 has start switch off, yet owns review and approval.
        self.assertFalse(env["p1"]["can_start"])
        self.assertFalse(run_settled(self.conn, "run-1"))

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="w1-rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w1@c1", "digest": "sha1-a"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )
        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="w2-rep-1",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w2@c2", "digest": "sha1-b"}],
            checks=[{"name": "unit-b", "passed": True}],
            limitations="none",
        )

        # Verify canonical digest on report.
        expected_rep1_digest = hashlib.sha256(
            json.dumps(
                {
                    "assignment_id": flow["a1"]["id"],
                    "round": 1,
                    "release_id": rel_id,
                    "worker_session_id": w1_id,
                    "output_refs": [{"ref": "wt/w1@c1", "digest": "sha1-a"}],
                    "checks": [{"name": "unit-a", "passed": True}],
                    "limitations": "none",
                },
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
        ).hexdigest()
        self.assertEqual(rep1["digest"], expected_rep1_digest)

        # P1 receives both review notifications via mail (link purpose 'review').
        p_inbox = inbox_next(self.conn, caller_id=p1_id, request_id="p-next-1")
        self.assertEqual(len(p_inbox["messages"]), 2)
        for msg in p_inbox["messages"]:
            body = json.loads(msg["body"])
            self.assertEqual(body["type"], "report_submitted")
            link_purpose = self.conn.execute(
                "SELECT purpose FROM links WHERE id = ?", (msg["link_id"],)
            ).fetchone()[0]
            self.assertEqual(link_purpose, "review")
        inbox_ack(
            self.conn,
            caller_id=p1_id,
            request_id="p-ack-1",
            claim_token=p_inbox["claim_token"],
            ids=[m["id"] for m in p_inbox["messages"]],
            dispositions={m["id"]: "reviewed" for m in p_inbox["messages"]},
        )

        # M never reads mail during approval; closure completes anyway.
        approved = approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="p1-approve",
            release_id=rel_id,
            digest=flow["rel"]["digest"],
            report_manifest=[
                {"report_id": rep1["report"]["id"], "digest": rep1["digest"]},
                {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
            ],
            combined_candidate_digest="combined-sha256",
            checks=[{"name": "combined-check", "passed": True}],
            verdict="approved",
        )
        self.assertEqual(
            set(approved["terminal_task_ids"]),
            {flow["a1"]["task_id"], flow["a2"]["task_id"]},
        )
        self.assertTrue(run_settled(self.conn, "run-1"))

        # All assignments of the release are now closed.
        states = self.conn.execute(
            "SELECT state FROM assignments WHERE release_id = ?", (rel_id,)
        ).fetchall()
        self.assertEqual([s[0] for s in states], ["closed", "closed"])

        # Both workers received terminal notices; M received one informational notice later when it checks mail.
        for wid in (w1_id, w2_id):
            w_mail = inbox_next(self.conn, caller_id=wid, request_id=f"w-next-{wid}")
            self.assertEqual(len(w_mail["messages"]), 1)
            self.assertEqual(json.loads(w_mail["messages"][0]["body"])["type"], "result_approved")

        m_mail = inbox_next(self.conn, caller_id=m_id, request_id="m-next-late")
        self.assertEqual(len(m_mail["messages"]), 1)
        m_body = json.loads(m_mail["messages"][0]["body"])
        self.assertEqual(m_body["type"], "result_approved")
        self.assertEqual(m_body["release_id"], rel_id)
        self.assertEqual(m_body["combined_candidate_digest"], "combined-sha256")
        inbox_ack(
            self.conn,
            caller_id=m_id,
            request_id="m-ack-late",
            claim_token=m_mail["claim_token"],
            ids=[m_mail["messages"][0]["id"]],
            dispositions={m_mail["messages"][0]["id"]: "noted"},
        )

    def test_only_authoring_planner_can_approve_or_review(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        rel_id = flow["rel"]["id"]

        p2 = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-p2",
            run_id="run-1",
            role="planner",
            name="planner-2",
            brief="other planner",
            can_start=True,
        )["session"]

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w1@c1", "digest": "d1"}],
            checks=[],
            limitations="none",
        )
        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="rep-2",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w2@c2", "digest": "d2"}],
            checks=[],
            limitations="none",
        )
        manifest = [
            {"report_id": rep1["report"]["id"], "digest": rep1["digest"]},
            {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
        ]

        # M, W1, W2, and another planner P2 all get FORBIDDEN on approve_result.
        for idx, bad_caller in enumerate((m_id, w1_id, w2_id, p2["id"])):
            with self.assertRaises(FleetError) as ctx:
                approve_result(
                    self.conn,
                    caller_id=bad_caller,
                    request_id=f"bad-app-{idx}",
                    release_id=rel_id,
                    digest=flow["rel"]["digest"],
                    report_manifest=manifest,
                    combined_candidate_digest="cand",
                    checks=[],
                    verdict="approved",
                )
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        # M, W1, and P2 cannot request_changes on P1's worker reports.
        for idx, bad_caller in enumerate((m_id, w1_id, p2["id"])):
            with self.assertRaises(FleetError) as ctx:
                request_changes(
                    self.conn,
                    caller_id=bad_caller,
                    request_id=f"bad-rc-{idx}",
                    report_ids=[rep1["report"]["id"]],
                    findings="fix",
                    criteria="pass",
                )
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        # P1 and W1 cannot report on someone else's assignment.
        for idx, bad_caller in enumerate((p1_id, w2_id, m_id)):
            with self.assertRaises(FleetError) as ctx:
                report(
                    self.conn,
                    caller_id=bad_caller,
                    request_id=f"bad-rep-{idx}",
                    assignment_id=flow["a1"]["id"],
                    round=1,
                    release_id=rel_id,
                    output_refs=[],
                    checks=[],
                    limitations="none",
                )
            self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Unbound caller -> NOT_BOUND.
        with self.assertRaises(FleetError) as ctx:
            approve_result(
                self.conn,
                caller_id="nonexistent-session",
                request_id="unbound-app",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=manifest,
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx.exception.code, NOT_BOUND)

    def test_missing_or_mismatched_report_returns_incomplete_result(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        rel_id = flow["rel"]["id"]

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w1@c1", "digest": "d1"}],
            checks=[],
            limitations="none",
        )

        # Task-b has not reported yet.
        with self.assertRaises(FleetError) as ctx:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="app-missing-taskb",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": rep1["digest"]}
                ],
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx.exception.code, INCOMPLETE_RESULT)

        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="rep-2",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w2@c2", "digest": "d2"}],
            checks=[],
            limitations="none",
        )

        # Manifest missing rep2 even though both tasks reported -> INCOMPLETE_RESULT.
        with self.assertRaises(FleetError) as ctx2:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="app-partial-manifest",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": rep1["digest"]}
                ],
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx2.exception.code, INCOMPLETE_RESULT)

        # Wrong digest in manifest -> INCOMPLETE_RESULT.
        with self.assertRaises(FleetError) as ctx3:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="app-bad-digest",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": "wrong"},
                    {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
                ],
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx3.exception.code, INCOMPLETE_RESULT)

    def test_request_changes_reopens_only_affected_task_and_blocks_racing_approve(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        rel_id = flow["rel"]["id"]

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep-a-r1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w1@c1", "digest": "d1"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )
        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="rep-b-r1",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w2@c2", "digest": "d2"}],
            checks=[{"name": "unit-b", "passed": True}],
            limitations="none",
        )

        # Reopen only task-a; task-b's passing report stays current and untouched.
        rc = request_changes(
            self.conn,
            caller_id=p1_id,
            request_id="rc-a",
            report_ids=[rep1["report"]["id"]],
            findings="SECRET_FINDING edge case failed",
            criteria="SECRET_CRITERIA add regression test",
        )
        self.assertIsNone(rc["revision_request"])
        self.assertEqual(rc["invalidated_evidence"], [rep1["report"]["id"]])
        self.assertEqual(len(rc["affected_task_rounds"]), 1)
        self.assertEqual(rc["affected_task_rounds"][0]["task_key"], "task-a")
        self.assertEqual(rc["affected_task_rounds"][0]["previous_round"], 1)
        self.assertEqual(rc["affected_task_rounds"][0]["round"], 2)

        # Check DB states: rep1 superseded, a1 round=2 assigned; rep2 current, a2 round=1 reported.
        a1_row = self.conn.execute(
            "SELECT round, state FROM assignments WHERE id = ?", (flow["a1"]["id"],)
        ).fetchone()
        a2_row = self.conn.execute(
            "SELECT round, state FROM assignments WHERE id = ?", (flow["a2"]["id"],)
        ).fetchone()
        self.assertEqual(a1_row, (2, "assigned"))
        self.assertEqual(a2_row, (1, "reported"))

        r1_state = self.conn.execute(
            "SELECT state FROM reports WHERE id = ?", (rep1["report"]["id"],)
        ).fetchone()[0]
        r2_state = self.conn.execute(
            "SELECT state FROM reports WHERE id = ?", (rep2["report"]["id"],)
        ).fetchone()[0]
        self.assertEqual(r1_state, "superseded")
        self.assertEqual(r2_state, "current")

        # Superseded report cannot be un-superseded by trigger.
        with self.assertRaises(sqlite3.DatabaseError):
            self.conn.execute(
                "UPDATE reports SET state = 'current' WHERE id = ?",
                (rep1["report"]["id"],),
            )
        self.conn.rollback()

        # W1 got the change request mail; W2 got no mail.
        w1_mail = inbox_next(self.conn, caller_id=w1_id, request_id="w1-rc-mail")
        self.assertEqual(len(w1_mail["messages"]), 1)
        w1_body = json.loads(w1_mail["messages"][0]["body"])
        self.assertEqual(w1_body["type"], "changes_requested")
        self.assertEqual(w1_body["new_round"], 2)
        self.assertEqual(w1_body["findings"], "SECRET_FINDING edge case failed")
        w2_mail = inbox_next(self.conn, caller_id=w2_id, request_id="w2-rc-mail")
        self.assertEqual(w2_mail["messages"], [])

        # Racing approve_result using round-1 report fails with INCOMPLETE_RESULT.
        with self.assertRaises(FleetError) as ctx_race:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="race-app-1",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": rep1["digest"]},
                    {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
                ],
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx_race.exception.code, INCOMPLETE_RESULT)

        # W1 cannot submit a stale round=1 report now that assignment is on round=2.
        with self.assertRaises(FleetError) as ctx_round:
            report(
                self.conn,
                caller_id=w1_id,
                request_id="rep-a-stale-round",
                assignment_id=flow["a1"]["id"],
                round=1,
                release_id=rel_id,
                output_refs=[{"ref": "wt/w1@c2", "digest": "d1b"}],
                checks=[],
                limitations="none",
            )
        self.assertEqual(ctx_round.exception.code, INVALID_ARGUMENT)

        # W1 reports round 2.
        rep1_r2 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep-a-r2",
            assignment_id=flow["a1"]["id"],
            round=2,
            release_id=rel_id,
            output_refs=[{"ref": "wt/w1@c2", "digest": "d1b"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )

        # Stale manifest referencing round-1 superseded rep1 still fails even after round 2 report exists.
        with self.assertRaises(FleetError) as ctx_stale_rp:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="race-app-2",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": rep1["digest"]},
                    {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
                ],
                combined_candidate_digest="cand",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx_stale_rp.exception.code, INCOMPLETE_RESULT)

        # Approving with round-2 report for task-a and untouched round-1 report for task-b succeeds.
        approved = approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="app-after-r2",
            release_id=rel_id,
            digest=flow["rel"]["digest"],
            report_manifest=[
                {"report_id": rep1_r2["report"]["id"], "digest": rep1_r2["digest"]},
                {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
            ],
            combined_candidate_digest="cand-final",
            checks=[{"name": "combined", "passed": True}],
            verdict="approved",
        )
        self.assertEqual(approved["closed_result"]["verdict"], "approved")
        self.assertTrue(run_settled(self.conn, "run-1"))

    def test_publish_new_version_before_approval_returns_stale_release(self):
        env = self._setup_hierarchy()
        p1_id = env["p1"]["id"]
        m_id = env["manager"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]

        # Publish v1..v3 and release v3 to match worked case in plan section 5.
        v1 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v1",
            run_id="run-1",
            spec="v1",
            base="main",
            task_graph=_tasks_two_step(),
            checks=[],
            integration_instructions="merge",
            artifact_refs=[],
        )
        v2 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v2",
            run_id="run-1",
            plan_id=v1["plan_id"],
            predecessor=v1["version_id"],
            spec="v2",
            base="main",
            task_graph=_tasks_two_step(),
            checks=[],
            integration_instructions="merge",
            artifact_refs=[],
        )
        v3 = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v3",
            run_id="run-1",
            plan_id=v1["plan_id"],
            predecessor=v2["version_id"],
            spec="v3",
            base="main",
            task_graph=_tasks_two_step(),
            checks=[],
            integration_instructions="merge",
            artifact_refs=[],
        )
        rel3 = release_plan(
            self.conn,
            caller_id=m_id,
            request_id="rel-v3",
            run_id="run-1",
            plan_id=v3["plan_id"],
            version_number=3,
            digest=v3["digest"],
        )["release"]
        a1 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="asgn-a-v3",
            run_id="run-1",
            task_key="task-a",
            plan_id=v3["plan_id"],
            worker_session_id=w1_id,
            workspace_ref="/wt/w1",
            base_ref="main",
        )["assignment"]
        a2 = assign(
            self.conn,
            caller_id=p1_id,
            request_id="asgn-b-v3",
            run_id="run-1",
            task_key="task-b",
            plan_id=v3["plan_id"],
            worker_session_id=w2_id,
            workspace_ref="/wt/w2",
            base_ref="main",
        )["assignment"]

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="rep1-v3",
            assignment_id=a1["id"],
            round=1,
            release_id=rel3["id"],
            output_refs=[{"ref": "r1", "digest": "d1"}],
            checks=[],
            limitations="none",
        )
        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="rep2-v3",
            assignment_id=a2["id"],
            round=1,
            release_id=rel3["id"],
            output_refs=[{"ref": "r2", "digest": "d2"}],
            checks=[],
            limitations="none",
        )

        # Publish v4 before approval -> v3 release is superseded -> STALE_RELEASE.
        publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-v4",
            run_id="run-1",
            plan_id=v1["plan_id"],
            predecessor=v3["version_id"],
            spec="v4",
            base="main",
            task_graph=_tasks_two_step(),
            checks=[],
            integration_instructions="merge",
            artifact_refs=[],
        )

        with self.assertRaises(FleetError) as ctx:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="app-v3-after-v4",
                release_id=rel3["id"],
                digest=rel3["digest"],
                report_manifest=[
                    {"report_id": rep1["report"]["id"], "digest": rep1["digest"]},
                    {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
                ],
                combined_candidate_digest="cand-v3",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx.exception.code, STALE_RELEASE)

    def test_manager_request_changes_on_proposed_plan_version_and_plan_only_settled(self):
        env = self._setup_hierarchy(mode="plan")
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]

        self.assertFalse(run_settled(self.conn, "run-1"))

        pub = publish_plan(
            self.conn,
            caller_id=p1_id,
            request_id="pub-plan-only",
            run_id="run-1",
            spec="plan v1",
            base="main",
            task_graph=_tasks_two_step(),
            checks=["unit"],
            integration_instructions="none",
            artifact_refs=[],
        )
        self.assertTrue(run_settled(self.conn, "run-1"))

        # P1 cannot call request_changes on plan_version -> FORBIDDEN.
        with self.assertRaises(FleetError) as ctx:
            request_changes(
                self.conn,
                caller_id=p1_id,
                request_id="p-rc-plan",
                plan_version=pub["version_id"],
                findings="self",
                criteria="self",
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        rc = request_changes(
            self.conn,
            caller_id=m_id,
            request_id="m-rc-plan",
            plan_version=pub["version_id"],
            findings="SECRET_PLAN_FINDINGS clarify task-b",
            criteria="SECRET_PLAN_CRITERIA explicit acceptance",
        )
        self.assertEqual(rc["revision_request"]["version_id"], pub["version_id"])
        self.assertEqual(rc["affected_task_rounds"], [])
        self.assertEqual(rc["invalidated_evidence"], [])

        # No build state changes: no releases, no assignments, version still published.
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM releases").fetchone()[0], 0)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM assignments").fetchone()[0], 0)
        ver_state = self.conn.execute(
            "SELECT state FROM plan_versions WHERE id = ?", (pub["version_id"],)
        ).fetchone()[0]
        self.assertEqual(ver_state, "published")

        # Author received private mail on publication link.
        p_mail = inbox_next(self.conn, caller_id=p1_id, request_id="p-plan-rc-mail")
        self.assertEqual(len(p_mail["messages"]), 1)
        body = json.loads(p_mail["messages"][0]["body"])
        self.assertEqual(body["type"], "plan_revision_requested")
        self.assertEqual(body["findings"], "SECRET_PLAN_FINDINGS clarify task-b")
        link_purpose = self.conn.execute(
            "SELECT purpose FROM links WHERE id = ?", (p_mail["messages"][0]["link_id"],)
        ).fetchone()[0]
        self.assertEqual(link_purpose, "publication")

        # Events contain typed data only, never free text.
        events = self.conn.execute(
            "SELECT action, subjects, data FROM events WHERE run_id = 'run-1' ORDER BY seq ASC"
        ).fetchall()
        for _action, subjects_json, data_json in events:
            for subj in json.loads(subjects_json):
                self.assertRegex(subj, r"^[A-Z][0-9]{2,}$")
            self.assertNotIn("SECRET_PLAN_FINDINGS", data_json)
            self.assertNotIn("SECRET_PLAN_CRITERIA", data_json)

    def test_multi_plan_run_settled_and_events_no_free_text(self):
        env = self._setup_hierarchy()
        flow1 = self._publish_release_assign(env, prefix="p1")
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]

        # Second planner P2 and worker W3 in the same run.
        p2_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-p2",
            run_id="run-1",
            role="planner",
            name="planner-2",
            brief="second plan",
        )["session"]["id"]
        w3_id = start_session(
            self.conn,
            caller_id=m_id,
            request_id="start-w3",
            run_id="run-1",
            role="worker",
            name="worker-3",
            brief="build plan 2",
        )["session"]["id"]

        pub2 = publish_plan(
            self.conn,
            caller_id=p2_id,
            request_id="p2-pub",
            run_id="run-1",
            spec="plan 2",
            base="main",
            task_graph=[{"key": "task-c", "depends_on": [], "scope": "s3", "checks": []}],
            checks=[],
            integration_instructions="none",
            artifact_refs=[],
        )
        rel2 = release_plan(
            self.conn,
            caller_id=m_id,
            request_id="p2-rel",
            run_id="run-1",
            plan_id=pub2["plan_id"],
            version_number=1,
            digest=pub2["digest"],
        )["release"]
        a3 = assign(
            self.conn,
            caller_id=p2_id,
            request_id="p2-asgn",
            run_id="run-1",
            task_key="task-c",
            plan_id=pub2["plan_id"],
            worker_session_id=w3_id,
            workspace_ref="/wt/w3",
            base_ref="main",
        )["assignment"]

        # Approve plan 1 completely.
        r1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="r1",
            assignment_id=flow1["a1"]["id"],
            round=1,
            release_id=flow1["rel"]["id"],
            output_refs=[{"ref": "r1", "digest": "d1"}],
            checks=[],
            limitations="SECRET_LIMITATION_TEXT",
        )
        r2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="r2",
            assignment_id=flow1["a2"]["id"],
            round=1,
            release_id=flow1["rel"]["id"],
            output_refs=[{"ref": "r2", "digest": "d2"}],
            checks=[],
            limitations="none",
        )
        approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="app-p1",
            release_id=flow1["rel"]["id"],
            digest=flow1["rel"]["digest"],
            report_manifest=[
                {"report_id": r1["report"]["id"], "digest": r1["digest"]},
                {"report_id": r2["report"]["id"], "digest": r2["digest"]},
            ],
            combined_candidate_digest="cand-1",
            checks=[],
            verdict="SECRET_VERDICT_TEXT",
        )

        # Plan 2 is still open -> run_settled is False.
        self.assertFalse(run_settled(self.conn, "run-1"))

        r3 = report(
            self.conn,
            caller_id=w3_id,
            request_id="r3",
            assignment_id=a3["id"],
            round=1,
            release_id=rel2["id"],
            output_refs=[{"ref": "r3", "digest": "d3"}],
            checks=[],
            limitations="none",
        )
        approve_result(
            self.conn,
            caller_id=p2_id,
            request_id="app-p2",
            release_id=rel2["id"],
            digest=rel2["digest"],
            report_manifest=[{"report_id": r3["report"]["id"], "digest": r3["digest"]}],
            combined_candidate_digest="cand-2",
            checks=[],
            verdict="approved",
        )
        self.assertTrue(run_settled(self.conn, "run-1"))

        # No free text from limitations or verdicts in events.
        events = self.conn.execute(
            "SELECT subjects, data FROM events WHERE run_id = 'run-1' ORDER BY seq ASC"
        ).fetchall()
        for subjects_json, data_json in events:
            for subj in json.loads(subjects_json):
                self.assertRegex(subj, r"^[A-Z][0-9]{2,}$")
            self.assertNotIn("SECRET_LIMITATION_TEXT", data_json)
            self.assertNotIn("SECRET_VERDICT_TEXT", data_json)

    def test_receipts_replay_and_idempotency_conflict(self):
        env = self._setup_hierarchy()
        flow = self._publish_release_assign(env)
        m_id = env["manager"]["id"]
        p1_id = env["p1"]["id"]
        w1_id = env["w1"]["id"]
        w2_id = env["w2"]["id"]
        rel_id = flow["rel"]["id"]

        rep1 = report(
            self.conn,
            caller_id=w1_id,
            request_id="req-rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "c1", "digest": "d1"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )
        rep1_replay = report(
            self.conn,
            caller_id=w1_id,
            request_id="req-rep-1",
            assignment_id=flow["a1"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "c1", "digest": "d1"}],
            checks=[{"name": "unit-a", "passed": True}],
            limitations="none",
        )
        self.assertEqual(rep1, rep1_replay)

        with self.assertRaises(FleetError) as ctx_rep:
            report(
                self.conn,
                caller_id=w1_id,
                request_id="req-rep-1",
                assignment_id=flow["a1"]["id"],
                round=1,
                release_id=rel_id,
                output_refs=[{"ref": "c1", "digest": "CHANGED"}],
                checks=[{"name": "unit-a", "passed": True}],
                limitations="none",
            )
        self.assertEqual(ctx_rep.exception.code, IDEMPOTENCY_CONFLICT)

        rc1 = request_changes(
            self.conn,
            caller_id=p1_id,
            request_id="req-rc-1",
            report_ids=[rep1["report"]["id"]],
            findings="fix",
            criteria="pass",
        )
        rc1_replay = request_changes(
            self.conn,
            caller_id=p1_id,
            request_id="req-rc-1",
            report_ids=[rep1["report"]["id"]],
            findings="fix",
            criteria="pass",
        )
        self.assertEqual(rc1, rc1_replay)
        # Replaying rep1 even after it was superseded still returns the original receipt!
        self.assertEqual(
            report(
                self.conn,
                caller_id=w1_id,
                request_id="req-rep-1",
                assignment_id=flow["a1"]["id"],
                round=1,
                release_id=rel_id,
                output_refs=[{"ref": "c1", "digest": "d1"}],
                checks=[{"name": "unit-a", "passed": True}],
                limitations="none",
            ),
            rep1,
        )

        with self.assertRaises(FleetError) as ctx_rc:
            request_changes(
                self.conn,
                caller_id=p1_id,
                request_id="req-rc-1",
                report_ids=[rep1["report"]["id"]],
                findings="CHANGED",
                criteria="pass",
            )
        self.assertEqual(ctx_rc.exception.code, IDEMPOTENCY_CONFLICT)

        rep1_r2 = report(
            self.conn,
            caller_id=w1_id,
            request_id="req-rep-1-r2",
            assignment_id=flow["a1"]["id"],
            round=2,
            release_id=rel_id,
            output_refs=[{"ref": "c1b", "digest": "d1b"}],
            checks=[],
            limitations="none",
        )
        rep2 = report(
            self.conn,
            caller_id=w2_id,
            request_id="req-rep-2",
            assignment_id=flow["a2"]["id"],
            round=1,
            release_id=rel_id,
            output_refs=[{"ref": "c2", "digest": "d2"}],
            checks=[],
            limitations="none",
        )

        app1 = approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="req-app-1",
            release_id=rel_id,
            digest=flow["rel"]["digest"],
            report_manifest=[
                {"report_id": rep1_r2["report"]["id"], "digest": rep1_r2["digest"]},
                {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
            ],
            combined_candidate_digest="cand",
            checks=[],
            verdict="approved",
        )
        app1_replay = approve_result(
            self.conn,
            caller_id=p1_id,
            request_id="req-app-1",
            release_id=rel_id,
            digest=flow["rel"]["digest"],
            report_manifest=[
                {"report_id": rep1_r2["report"]["id"], "digest": rep1_r2["digest"]},
                {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
            ],
            combined_candidate_digest="cand",
            checks=[],
            verdict="approved",
        )
        self.assertEqual(app1, app1_replay)

        with self.assertRaises(FleetError) as ctx_app:
            approve_result(
                self.conn,
                caller_id=p1_id,
                request_id="req-app-1",
                release_id=rel_id,
                digest=flow["rel"]["digest"],
                report_manifest=[
                    {"report_id": rep1_r2["report"]["id"], "digest": rep1_r2["digest"]},
                    {"report_id": rep2["report"]["id"], "digest": rep2["digest"]},
                ],
                combined_candidate_digest="CHANGED",
                checks=[],
                verdict="approved",
            )
        self.assertEqual(ctx_app.exception.code, IDEMPOTENCY_CONFLICT)

        # Also test receipt replay for Manager plan_version request_changes.
        rc_m = request_changes(
            self.conn,
            caller_id=m_id,
            request_id="req-rc-m",
            plan_version=flow["pub"]["version_id"],
            findings="update",
            criteria="criteria",
        )
        rc_m_replay = request_changes(
            self.conn,
            caller_id=m_id,
            request_id="req-rc-m",
            plan_version=flow["pub"]["version_id"],
            findings="update",
            criteria="criteria",
        )
        self.assertEqual(rc_m, rc_m_replay)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hordebash.fleet import owner, sessions, supervisor
from hordebash.fleet.store import open_fleet_store

CODEX_LIMIT = "• Working on it\n■ Your workspace is out of credits. Add credits to continue.\n\n› Ask Codex to do anything\n"
QUOTED = ("• Found in the old log: 'You've hit your usage limit · resets 3pm' and "
          "'■ Your workspace is out of credits.'\n└ grep usage limit logs/*.txt\n\n› Ask Codex to do anything\n")
# A finished answer whose last, wrapped line talks about a limit.
ANSWERED = ("• I read the log. The agent stopped that night because its account\n"
            "  had reached the weekly limit, which resets at 3am.\n\n› Ask Codex to do anything\n")


def _repo(path: Path) -> None:
    path.mkdir(parents=True)
    for cmd in (["init", "-q"], ["-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "--allow-empty", "-m", "x"]):
        subprocess.run(["git", "-C", str(path), *cmd], check=True)


class SupervisorTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "repo"
        _repo(self.repo)
        self.db = str(self.root / "fleet" / "fleet.sqlite3")
        self.conn = open_fleet_store(self.db)
        self.addCleanup(self.conn.close)
        r = owner.open_manager_run(self.conn, goal="g", repo=self.repo)
        self.run_id, self.m = r["run_id"], r["manager_session_id"]

    def _start(self, role: str, model: str | None = None) -> str:
        res = sessions.start_session(self.conn, caller_id=self.m, request_id=f"r-{role}", run_id=self.run_id,
                                     role=role, name=role, brief="do it", model=model)
        return res["session"]["id"]

    def test_worker_gets_worktree_planner_gets_repo_and_launch_dispatch(self) -> None:
        with mock.patch("hordebash.fleet.models.deepseek_harness_present", return_value=True):
            w = self._start("worker", "deepseek-harness")
        p = self._start("planner")
        self.assertEqual(supervisor.prepare_workspace(self.conn, p), str(self.repo))
        path = supervisor.prepare_workspace(self.conn, w)
        self.assertTrue(Path(path, ".git").exists())
        self.assertIn("repo-fleet", path)
        fake = mock.Mock()
        fake.start_acp_session.return_value = {"result": "launched"}
        with mock.patch.object(supervisor, "_sibling", return_value=fake):
            out = supervisor.launch_session(self.db, w, "do it", settings=object())
        self.assertEqual(out, {"result": "launched"})  # a DeepSeek worker goes to the ACP runner
        self.assertEqual(fake.start_acp_session.call_args.args[3], path)

    def test_starter_is_told_when_no_account_can_start_the_session(self) -> None:
        from hordebash.fleet import mail
        w = self._start("worker")
        fake = mock.Mock()
        fake.launch.return_value = {"result": "unavailable", "reason": "auth_required", "evidence": ["claude-code is not signed in"]}
        with mock.patch.object(supervisor, "_sibling", return_value=fake):
            out = supervisor.launch_session(self.db, w, "do it", settings=mock.Mock(accounts=()))
        self.assertEqual(out["result"], "unavailable")
        inbox = mail.inbox_next(self.conn, caller_id=self.m, request_id="read-1")
        bodies = [m["body"] for m in inbox["messages"]]
        self.assertEqual(len(bodies), 1)
        self.assertIn("could not start", bodies[0])
        self.assertIn("not signed in", bodies[0])

    def test_limit_in_pane_fires_once(self) -> None:
        p = self._start("planner")
        self.conn.execute("UPDATE sessions SET backend='codex' WHERE id=?", (p,))
        self.conn.execute("INSERT INTO attempts(id, run_id, session_id, attempt_number, binding_generation, "
                          "transport_ref, state, is_current, created_at, updated_at) VALUES ('a1', ?, ?, 1, 1, "
                          "'hordebash-fleet:fleet-P01:%1', 'active', 1, '2026-12-21T00:00:00+00:00', '2026-12-21T00:00:00+00:00')", (self.run_id, p))
        self.conn.commit()
        sup = supervisor.Supervisor(self.db, capture=lambda s, t: CODEX_LIMIT)
        with mock.patch.object(supervisor.rotation, "on_limit") as on_limit:
            sup.scan_limits(self.conn, object())
            sup.scan_limits(self.conn, object())
        self.assertEqual(on_limit.call_count, 1)
        self.assertEqual(on_limit.call_args.kwargs["session_id"], p)
        for screen in (QUOTED, ANSWERED):
            quiet = supervisor.Supervisor(self.db, capture=lambda s, t: screen)
            with mock.patch.object(supervisor.rotation, "on_limit") as on_limit:
                quiet.scan_limits(self.conn, object())
            on_limit.assert_not_called()

    def test_claude_limit_is_the_clients_own_last_record(self) -> None:
        def rec(kind, text, at="2026-12-21T10:00:00.000Z", **more):
            return json.dumps({"type": kind, "timestamp": at, "message": {"content": [{"type": "text", "text": text}]}, **more})
        limit = rec("assistant", "You've hit your weekly limit · resets 3am", isApiErrorMessage=True, error="rate_limit")
        path = self.root / "t.jsonl"
        for records, since, found in (
                ([rec("user", "go on"), limit], "", True),
                ([limit, rec("user", "go on")], "", False),                       # it went on after the limit
                ([rec("assistant", "You've hit your weekly limit · resets 3am")], "", False),   # only its own words
                ([limit], "2026-12-21T11:00:00+00:00", False)):                    # from before this attempt
            path.write_text("\n".join(records))
            self.assertEqual("weekly limit" in supervisor.last_limit_error(path, since), found, records)

    def test_a_moved_codex_conversation_does_not_repeat_the_old_accounts_limit(self) -> None:
        w = self._start("worker")
        log = self.root / "home/sessions/2026/12/22/rollout-2026-12-22T12-44-31-thread-1.jsonl"
        log.parent.mkdir(parents=True)
        self.conn.execute("UPDATE sessions SET backend='codex' WHERE id=?", (w,))
        self.conn.execute("INSERT INTO conversations(id, run_id, session_id, backend, native_id, created_at, updated_at) "
                          "VALUES ('c1', ?, ?, 'codex', 'thread-1', '2026-12-22T17:44:29+00:00', '2026-12-22T17:44:29+00:00')", (self.run_id, w))
        self.conn.execute("INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, binding_generation, verified_home_ref, "
                          "transport_ref, state, is_current, created_at, updated_at) VALUES ('a2', ?, ?, 'c1', 2, 2, ?, "
                          "'hordebash-fleet:fleet-W01:%1', 'bound', 1, '2026-12-22T18:02:33.093348+00:00', '2026-12-22T18:02:33.093348+00:00')",
                          (self.run_id, w, str(self.root / "home")))
        self.conn.commit()

        def turn(at, kind="task_complete"):
            return json.dumps({"timestamp": at, "type": "event_msg", "payload": {"type": kind}})
        old = turn("2026-12-22T18:02:32.095Z")
        sup = supervisor.Supervisor(self.db, capture=lambda s, t: CODEX_LIMIT)
        for records, fires in (([old], 0), ([old, turn("2026-12-22T18:02:41.200Z", "task_started"), turn("2026-12-22T18:02:44.000Z")], 1)):
            log.write_text("\n".join(records))
            with mock.patch.object(supervisor.rotation, "on_limit") as on_limit:
                sup.scan_limits(self.conn, object())
            self.assertEqual(on_limit.call_count, fires, records)


if __name__ == "__main__":
    unittest.main()

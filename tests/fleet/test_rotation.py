"""Focused tests for automatic account rotation, tick pickup, and restart recovery."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hordebash.fleet import accounts, identity, rotation, sessions, snapshot
from hordebash.fleet.availability import Availability
from hordebash.fleet.config import Account, FleetSettings
from hordebash.fleet.errors import NOT_BOUND, FleetError
from hordebash.fleet.models import LaunchChoice
from hordebash.fleet.store import open_fleet_store


def _ok_probe(now: datetime):
    def probe(acct: Account, choice: LaunchChoice) -> Availability:
        return Availability(acct.ref, True, "ready", now, "ok")

    return probe


class _FakeTmux:
    def __init__(self, alive_sessions: dict[str, dict[str, str]] | None = None) -> None:
        self.sessions: dict[str, dict[str, str]] = dict(alive_sessions or {})
        self.stopped: list[str] = []

    def alive(self, session: str, socket: str | None = None) -> bool:
        return session in self.sessions

    def verify_destination(
        self,
        session: str,
        agent_id: str,
        run_id: str,
        role: str,
        socket: str | None = None,
        command: str | None = None,
        require_existing: bool = False,
    ) -> None:
        meta = self.sessions.get(session)
        if meta is None:
            raise RuntimeError(f"tmux session is not running: {session}")
        if (
            meta.get("agent_id") != agent_id
            or meta.get("run_id") != run_id
            or meta.get("role") != role
        ):
            raise RuntimeError(f"tmux session {session} has no matching ownership metadata")

    def stop_owned(
        self,
        session: str,
        *,
        agent_id: str,
        run_id: str,
        role: str,
        socket: str | None = None,
    ) -> None:
        self.verify_destination(session, agent_id, run_id, role, socket=socket, require_existing=True)
        self.sessions.pop(session, None)
        self.stopped.append(session)


class _FakeLauncher:
    def __init__(self, fail_exc: BaseException | None = None) -> None:
        self.calls: list[dict[str, object]] = []
        self.fail_exc = fail_exc

    def resume(self, conn, settings, session_id: str, *, account_ref: str, prompt: str):
        self.calls.append(
            {
                "session_id": session_id,
                "account_ref": account_ref,
                "prompt": prompt,
            }
        )
        if self.fail_exc is not None:
            raise self.fail_exc
        return {"ok": True, "session_id": session_id, "account_ref": account_ref}


class _FakeAcpRunner:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    def start_acp_session(self, conn, settings, session_id: str, workspace: str, prompt: str):
        self.calls.append(
            {
                "session_id": session_id,
                "workspace": workspace,
                "prompt": prompt,
            }
        )
        return {"ok": True, "session_id": session_id, "workspace": workspace}


class RotationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        for name in ("x1", "x2", "c1", "c2", "g1", "work"):
            (self.root / name).mkdir(parents=True)

        fleet_dir = self.root / "fleet"
        self.settings = FleetSettings(
            fleet_dir=str(fleet_dir),
            db_path=str(fleet_dir / "fleet.sqlite3"),
            accounts=(
                Account("x1", "X01", "codex", str(self.root / "x1"), None, 0, ()),
                Account("x2", "X02", "codex", str(self.root / "x2"), None, 1, ()),
                Account("c1", "C01", "claude-code", str(self.root / "c1"), None, 0, ()),
                Account("c2", "C02", "claude-code", str(self.root / "c2"), None, 1, ()),
                Account("g1", "G01", "gemini", str(self.root / "g1"), None, 0, ()),
            ),
        )
        self.conn = open_fleet_store(self.settings.db_path)
        self.addCleanup(self.conn.close)
        accounts.sync_inventory(self.conn, self.settings, self.now)

        opened = sessions.open_run(
            self.conn,
            request_id="req-open",
            run_id="run-1",
            goal="Rotation tests",
            base_ref="HEAD",
            mode="build",
            manager={
                "name": "M",
                "backend": "codex",
                "model": "gpt-6.3-astra",
                "effort": "xhigh",
            },
        )
        self.manager_id = opened["manager"]["id"]

    def _setup_session(
        self,
        *,
        role: str,
        name: str,
        model: str | None,
        effort: str | None,
        account_ref: str,
        native_id: str,
        cwd: Path,
        transport_ref: str | None,
        req_id: str,
    ) -> tuple[str, str, str]:
        started = sessions.start_session(
            self.conn,
            caller_id=self.manager_id,
            request_id=req_id,
            run_id="run-1",
            role=role,
            name=name,
            brief="test work",
            model=model,
            effort=effort,
        )
        sid = started["session"]["id"]
        backend = started["selected_model"]["backend"]
        binding_id, secret = identity.issue_binding(self.conn, sid, backend)
        acct_id = self.conn.execute(
            "SELECT id FROM accounts WHERE account_ref = ?",
            (account_ref,),
        ).fetchone()[0]
        now_iso = self.now.isoformat()
        with self.conn:
            self.conn.execute(
                "INSERT INTO conversations(id, run_id, session_id, backend, native_id, cwd, "
                "created_at, updated_at, revision) VALUES (?, 'run-1', ?, ?, ?, ?, ?, ?, 1)",
                (f"conv-{sid}", sid, backend, native_id, str(cwd), now_iso, now_iso),
            )
            self.conn.execute(
                "INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, "
                "binding_generation, account_id, transport_ref, state, is_current, created_at, updated_at, revision) "
                "VALUES (?, 'run-1', ?, ?, 1, 1, ?, ?, 'active', 1, ?, ?, 1)",
                (f"att-{sid}-1", sid, f"conv-{sid}", acct_id, transport_ref, now_iso, now_iso),
            )
        return sid, binding_id, secret

    def _write_codex_rollout(self, account_name: str, thread_id: str, content: bytes) -> Path:
        rollout = (
            self.root
            / account_name
            / "sessions"
            / "2026"
            / "12"
            / "21"
            / f"rollout-2026-12-21T14-00-00-{thread_id}.jsonl"
        )
        rollout.parent.mkdir(parents=True, exist_ok=True)
        rollout.write_bytes(content)
        return rollout

    def test_limit_fences_carries_and_resumes_same_native_id(self) -> None:
        thread_id = "019b1111-2222-7333-8444-555566667777"
        sid, _bid, secret = self._setup_session(
            role="planner",
            name="P1",
            model="gpt-6.3-astra",
            effort="xhigh",
            account_ref="x1",
            native_id=thread_id,
            cwd=self.root / "work",
            transport_ref="fleet-p01",
            req_id="req-p1",
        )
        src_rollout = self._write_codex_rollout(
            "x1", thread_id, b'{"type":"thread.started"}\n{"msg":"marker-1"}\n'
        )
        fake_tmux = _FakeTmux(
            {"fleet-p01": {"agent_id": sid, "run_id": "run-1", "role": "planner"}}
        )
        fake_launcher = _FakeLauncher()

        res = rotation.on_limit(
            self.conn,
            self.settings,
            session_id=sid,
            event_id="ev-codex-1",
            payload={
                "type": "turn.failed",
                "error": {
                    "codexErrorInfo": "UsageLimitExceeded",
                    "message": "You've hit your usage limit. Try again at 2026-12-21T15:00:00Z.",
                },
            },
            now=self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )

        self.assertIsNotNone(res)
        assert res is not None
        self.assertEqual(res["state"], "continued")
        self.assertEqual(res["old_account"], "x1")
        self.assertEqual(res["new_account"], "x2")
        self.assertEqual(res["old_generation"], 1)
        self.assertEqual(res["new_generation"], 2)
        self.assertEqual(fake_tmux.stopped, ["fleet-p01"])

        with self.assertRaises(FleetError) as ctx:
            identity.resolve(self.conn, secret)
        self.assertEqual(ctx.exception.code, NOT_BOUND)
        self.assertEqual(ctx.exception.details, {"reason": "fenced"})

        self.assertEqual(len(fake_launcher.calls), 1)
        call = fake_launcher.calls[0]
        self.assertEqual(call["session_id"], sid)
        self.assertEqual(call["account_ref"], "x2")
        self.assertIn("Account Rotation", str(call["prompt"]))

        # Same native ID preserved and rollout carried byte-for-byte to x2 home.
        stored_native = self.conn.execute(
            "SELECT native_id FROM conversations WHERE session_id = ?", (sid,)
        ).fetchone()[0]
        self.assertEqual(stored_native, thread_id)
        dst_rollout = self.root / "x2" / src_rollout.relative_to(self.root / "x1")
        self.assertEqual(dst_rollout.read_bytes(), src_rollout.read_bytes())

        ev_row = self.conn.execute(
            "SELECT subjects, data FROM events WHERE action = 'account_switched'"
        ).fetchone()
        self.assertIsNotNone(ev_row)
        self.assertEqual(json.loads(ev_row[0]), ["P01"])
        self.assertEqual(
            json.loads(ev_row[1]),
            {"from_account": "X01", "to_account": "X02", "retained_changes": True},
        )
        snap = snapshot.build_from_store(self.conn, now=self.now)
        self.assertTrue(any(ev["action"] == "account_switched" for ev in snap["events"]))

    def test_duplicate_event_id_creates_one_rotation(self) -> None:
        thread_id = "019b2222-3333-7444-8555-666677778888"
        sid, _bid, _sec = self._setup_session(
            role="planner",
            name="P1",
            model="gpt-6.3-astra",
            effort="xhigh",
            account_ref="x1",
            native_id=thread_id,
            cwd=self.root / "work",
            transport_ref="fleet-p01",
            req_id="req-p1",
        )
        self._write_codex_rollout("x1", thread_id, b'{"type":"thread.started"}\n')
        fake_tmux = _FakeTmux(
            {"fleet-p01": {"agent_id": sid, "run_id": "run-1", "role": "planner"}}
        )
        fake_launcher = _FakeLauncher()
        payload = {
            "type": "turn.failed",
            "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T15:00:00Z."},
        }

        first = rotation.on_limit(
            self.conn,
            self.settings,
            session_id=sid,
            event_id="ev-dup-1",
            payload=payload,
            now=self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )
        second = rotation.on_limit(
            self.conn,
            self.settings,
            session_id=sid,
            event_id="ev-dup-1",
            payload=payload,
            now=self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )

        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(fake_launcher.calls), 1)
        count = self.conn.execute("SELECT COUNT(*) FROM rotations").fetchone()[0]
        self.assertEqual(count, 1)

    def test_all_benched_waits_for_usage_then_tick_resumes_after_reset(self) -> None:
        thread_id = "019b3333-4444-7555-8666-777788889999"
        sid, _bid, _sec = self._setup_session(
            role="planner",
            name="P1",
            model="gpt-6.3-astra",
            effort="xhigh",
            account_ref="x1",
            native_id=thread_id,
            cwd=self.root / "work",
            transport_ref="fleet-p01",
            req_id="req-p1",
        )
        self._write_codex_rollout("x1", thread_id, b'{"type":"thread.started"}\n')
        accounts.record_limit(
            self.conn,
            account_ref="x2",
            event_id="ev-x2-pre",
            payload={
                "type": "turn.failed",
                "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T15:30:00Z."},
            },
            backend="codex",
            now=self.now,
        )

        fake_tmux = _FakeTmux(
            {"fleet-p01": {"agent_id": sid, "run_id": "run-1", "role": "planner"}}
        )
        fake_launcher = _FakeLauncher()
        res = rotation.on_limit(
            self.conn,
            self.settings,
            session_id=sid,
            event_id="ev-x1-all",
            payload={
                "type": "turn.failed",
                "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T15:00:00Z."},
            },
            now=self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )

        self.assertEqual(res["state"], "waiting_for_usage")
        self.assertEqual(res["next_retry_at"], "2026-12-21T15:00:00+00:00")
        self.assertEqual(len(fake_launcher.calls), 0)

        # Before reset: tick does not resume.
        before = datetime(2026, 12, 21, 14, 30, 0, tzinfo=timezone.utc)
        tick_early = rotation.tick(
            self.conn,
            self.settings,
            before,
            probe_fn=_ok_probe(before),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )
        self.assertEqual(tick_early["retried"], [])
        self.assertEqual(len(fake_launcher.calls), 0)

        # Also drop an ACP limit file to exercise ACP pickup in tick.
        g_sid, _g_bid, _g_sec = self._setup_session(
            role="worker",
            name="W1",
            model="gemini-4-hydrogen",
            effort="high",
            account_ref="g1",
            native_id="acp-gem-1",
            cwd=self.root / "work",
            transport_ref="acp:999",
            req_id="req-w1",
        )
        limits_dir = Path(self.settings.fleet_dir) / "limits"
        limits_dir.mkdir(parents=True, exist_ok=True)
        limit_file = limits_dir / f"{g_sid}.json"
        limit_file.write_text(
            json.dumps(
                {
                    "session_id": g_sid,
                    "event_id": "ev-acp-1",
                    "payload": {
                        "message": "You've hit your usage limit. Try again at 2026-12-21T16:00:00Z."
                    },
                }
            ),
            encoding="utf-8",
        )

        # After x1 reset: tick resumes x1 and picks up ACP limit file into waiting_for_usage.
        after = datetime(2026, 12, 21, 15, 5, 0, tzinfo=timezone.utc)
        fake_acp = _FakeAcpRunner()
        tick_after = rotation.tick(
            self.conn,
            self.settings,
            after,
            probe_fn=_ok_probe(after),
            launcher_mod=fake_launcher,
            acp_mod=fake_acp,
            tmux_mod=fake_tmux,
        )
        self.assertEqual(len(tick_after["retried"]), 1)
        self.assertEqual(tick_after["retried"][0]["state"], "continued")
        self.assertEqual(tick_after["retried"][0]["new_account"], "x1")
        self.assertEqual(len(fake_launcher.calls), 1)
        self.assertFalse(limit_file.exists())
        self.assertEqual(len(tick_after["picked_up"]), 1)
        self.assertEqual(tick_after["picked_up"][0]["state"], "waiting_for_usage")

    def test_a_stopped_session_is_not_brought_back_when_usage_returns(self) -> None:
        sid, _bid, _sec = self._setup_session(
            role="planner", name="P1", model="gpt-6.3-astra", effort="xhigh", account_ref="x1",
            native_id="019b3333-4444-7555-8666-777788889990", cwd=self.root / "work", transport_ref="fleet-p01", req_id="req-p1")
        stamp = "2026-12-21T14:30:00+00:00"
        self.conn.execute("INSERT INTO rotations(id, session_id, limit_event_id, old_account, old_generation, state, next_retry_at, created_at, "
                          "updated_at, revision) VALUES ('r1', ?, 'e1', 'x1', 1, 'waiting_for_usage', ?, ?, ?, 1)", (sid, stamp, stamp, stamp))
        self.conn.execute("UPDATE sessions SET state = 'stopped' WHERE id = ?", (sid,))
        self.conn.commit()
        after, launcher = datetime(2026, 12, 21, 15, 5, 0, tzinfo=timezone.utc), _FakeLauncher()
        done = rotation.tick(self.conn, self.settings, after, probe_fn=_ok_probe(after), launcher_mod=launcher)["retried"]
        self.assertEqual([(r["state"], r["reason"]) for r in done], [("failed", "closed")])
        self.assertEqual(launcher.calls, [])

    def test_recover_finishes_half_done_rotation_without_second_writer(self) -> None:
        thread_1 = "019b4444-5555-7666-8777-888899990001"
        sid1, _b1, _s1 = self._setup_session(
            role="planner",
            name="P1",
            model="gpt-6.3-astra",
            effort="xhigh",
            account_ref="x1",
            native_id=thread_1,
            cwd=self.root / "work",
            transport_ref="fleet-p01",
            req_id="req-p1",
        )
        self._write_codex_rollout("x1", thread_1, b'{"type":"thread.started"}\n')
        identity.fence(self.conn, sid1)
        now_iso = self.now.isoformat()
        with self.conn:
            self.conn.execute(
                "INSERT INTO rotations(id, session_id, limit_event_id, old_account, new_account, "
                "old_generation, new_generation, state, created_at, updated_at, revision) "
                "VALUES ('rot-fenced', ?, 'ev-half-1', 'x1', NULL, 1, 2, 'fenced', ?, ?, 1)",
                (sid1, now_iso, now_iso),
            )

        # Second session already has a live writer on the new generation (crashed in 'resuming' before marking continued).
        thread_2 = "019b4444-5555-7666-8777-888899990002"
        sid2, _b2, _s2 = self._setup_session(
            role="planner",
            name="P2",
            model="gpt-6.3-astra",
            effort="xhigh",
            account_ref="x1",
            native_id=thread_2,
            cwd=self.root / "work",
            transport_ref="fleet-p02-old",
            req_id="req-p2",
        )
        identity.fence(self.conn, sid2)
        identity.issue_binding(self.conn, sid2, "codex")
        x2_id = self.conn.execute("SELECT id FROM accounts WHERE account_ref = 'x2'").fetchone()[0]
        with self.conn:
            self.conn.execute(
                "UPDATE attempts SET is_current = 0, state = 'stopped' WHERE session_id = ?",
                (sid2,),
            )
            self.conn.execute(
                "INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, "
                "binding_generation, account_id, transport_ref, state, is_current, created_at, updated_at, revision) "
                "VALUES (?, 'run-1', ?, ?, 2, 3, ?, 'fleet-p02-new', 'active', 1, ?, ?, 1)",
                (f"att-{sid2}-2", sid2, f"conv-{sid2}", x2_id, now_iso, now_iso),
            )
            self.conn.execute(
                "INSERT INTO rotations(id, session_id, limit_event_id, old_account, new_account, "
                "old_generation, new_generation, state, created_at, updated_at, revision) "
                "VALUES ('rot-resuming', ?, 'ev-half-2', 'x1', 'x2', 1, 2, 'resuming', ?, ?, 1)",
                (sid2, now_iso, now_iso),
            )

        accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-half-bench",
            payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T15:00:00Z."}},
            backend="codex",
            now=self.now,
        )

        fake_tmux = _FakeTmux(
            {
                "fleet-p01": {"agent_id": sid1, "run_id": "run-1", "role": "planner"},
                "fleet-p02-new": {"agent_id": sid2, "run_id": "run-1", "role": "planner"},
            }
        )
        fake_launcher = _FakeLauncher()
        recovered = rotation.recover(
            self.conn,
            self.settings,
            self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )

        self.assertEqual([r["id"] for r in recovered], ["rot-fenced", "rot-resuming"])
        self.assertTrue(all(r["state"] == "continued" for r in recovered))
        # Only rot-fenced needed resume; rot-resuming already had a live writer so no second writer started.
        self.assertEqual(len(fake_launcher.calls), 1)
        self.assertEqual(fake_launcher.calls[0]["session_id"], sid1)
        self.assertEqual(fake_tmux.stopped, ["fleet-p01"])
        self.assertIn("fleet-p02-new", fake_tmux.sessions)

    def test_claude_cross_account_refusal_records_continuity_error(self) -> None:
        claude_sid = "7a1c9b2e-4d5f-4e6a-8b7c-9d0e1f2a3b4c"
        cwd = self.root / "work"
        sid, _bid, _sec = self._setup_session(
            role="worker",
            name="W1",
            model="claude-sonnet-5-6",
            effort="xhigh",
            account_ref="c1",
            native_id=claude_sid,
            cwd=cwd,
            transport_ref="fleet-w01",
            req_id="req-w-claude",
        )
        proj = cwd.as_posix()
        folder = "".join(ch if ch.isalnum() or ch == "-" else "-" for ch in proj)
        transcript = self.root / "c1" / "projects" / folder / f"{claude_sid}.jsonl"
        transcript.parent.mkdir(parents=True, exist_ok=True)
        transcript.write_bytes(b'{"type":"user","message":"hello"}\n')

        fake_tmux = _FakeTmux(
            {"fleet-w01": {"agent_id": sid, "run_id": "run-1", "role": "worker"}}
        )
        fake_launcher = _FakeLauncher(
            fail_exc=RuntimeError(
                "Failed to resume session: This session was started with another account."
            )
        )

        res = rotation.on_limit(
            self.conn,
            self.settings,
            session_id=sid,
            event_id="ev-claude-1",
            payload={
                "isApiErrorMessage": True,
                "apiError": "usage_limit_reached",
                "apiErrorStatus": 429,
                "apiErrorParams": {
                    "rate_limit_info": {"status": "rejected", "resetsAt": 1797894000}
                },
            },
            now=self.now,
            probe_fn=_ok_probe(self.now),
            launcher_mod=fake_launcher,
            tmux_mod=fake_tmux,
        )

        self.assertEqual(res["state"], "failed")
        self.assertEqual(res["reason"], "continuity_error")
        self.assertEqual(len(fake_launcher.calls), 1)
        switched = self.conn.execute(
            "SELECT COUNT(*) FROM events WHERE action = 'account_switched'"
        ).fetchone()[0]
        self.assertEqual(switched, 0)
        stored_native = self.conn.execute(
            "SELECT native_id FROM conversations WHERE session_id = ?", (sid,)
        ).fetchone()[0]
        self.assertEqual(stored_native, claude_sid)


if __name__ == "__main__":
    unittest.main()

from __future__ import annotations

import json
import os
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hordebash.fleet import launcher, mail, sessions, waker
from hordebash.fleet.config import Account, FleetSettings
from hordebash.fleet.errors import CONTINUITY_ERROR, FleetError
from hordebash.fleet.store import open_fleet_store


class _FakeIdentity:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self._counter = 0

    def issue_binding(self, conn, session_id: str, client: str) -> tuple[str, str]:
        self._counter += 1
        self.calls.append((session_id, client))
        conn.execute(
            "UPDATE sessions SET binding_generation = binding_generation + 1 WHERE id = ?",
            (session_id,),
        )
        conn.commit()
        return f"bind-{self._counter}", f"secret-{self._counter}"

    def write_secret_file(self, directory: str, binding_id: str, secret: str) -> str:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        path = os.path.join(directory, f"{binding_id}.secret")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(secret)
        os.chmod(path, 0o600)
        return path


class _FakeAccounts:
    def __init__(self, response) -> None:
        self.response = response
        self.calls: list[dict] = []

    def select_account(self, conn, choice, *, current_ref=None, now=None, probe_fn=None, run_id=None):
        self.calls.append(
            {
                "choice": choice,
                "current_ref": current_ref,
                "now": now,
                "probe_fn": probe_fn,
            }
        )
        if callable(self.response):
            return self.response(conn, choice, current_ref=current_ref, now=now, probe_fn=probe_fn)
        return self.response


class _FakeTmuxRunner:
    def __init__(self, *, pane_captures: dict[str, str] | None = None, on_new_session=None) -> None:
        self.calls: list[dict] = []
        self.pane_captures = pane_captures or {}
        self.on_new_session = on_new_session

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        if "-L" in argv:
            subcmd_idx = argv.index("-L") + 2
        else:
            subcmd_idx = 1
        subcmd = argv[subcmd_idx] if subcmd_idx < len(argv) else ""
        if subcmd == "has-session":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if subcmd == "new-session":
            if self.on_new_session is not None:
                self.on_new_session(argv, kwargs)
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if subcmd == "list-panes":
            return SimpleNamespace(returncode=0, stdout="%0\t4242\n", stderr="")
        if subcmd == "capture-pane":
            target = argv[argv.index("-t") + 1] if "-t" in argv else ""
            text = self.pane_captures.get(target, "❯ \n")
            return SimpleNamespace(returncode=0, stdout=text, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


class LauncherAndWakerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fleet_dir = self.root / "fleet"
        self.workspace = self.root / "work"
        self.workspace.mkdir(parents=True)
        self.claude_home = self.root / "claude-a"
        self.claude_home_b = self.root / "claude-b"
        self.codex_home_a = self.root / "codex-a"
        self.codex_home_b = self.root / "codex-b"
        for home in (self.claude_home, self.claude_home_b, self.codex_home_a, self.codex_home_b):
            home.mkdir(parents=True)

        self.db_path = self.fleet_dir / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

        self.settings = FleetSettings(
            fleet_dir=str(self.fleet_dir),
            db_path=str(self.db_path),
            accounts=(
                Account("claude-a", "Claude A", "claude-code", str(self.claude_home), None, 0, ()),
                Account("claude-b", "Claude B", "claude-code", str(self.claude_home_b), None, 1, ()),
                Account("codex-a", "Codex A", "codex", str(self.codex_home_a), None, 0, ()),
                Account("codex-b", "Codex B", "codex", str(self.codex_home_b), None, 1, ()),
            ),
        )

        opened = sessions.open_run(
            self.conn,
            request_id="req-open",
            run_id="run-1",
            goal="Test fleet launch",
            base_ref="HEAD",
            mode="build",
            manager={
                "name": "mgr",
                "backend": "claude-code",
                "model": "claude-sonnet-5-6",
                "effort": "xhigh",
            },
        )
        self.manager_id = opened["manager"]["id"]

    def _start_session(self, req_id: str, role: str, name: str, model: str) -> str:
        started = sessions.start_session(
            self.conn,
            caller_id=self.manager_id,
            request_id=req_id,
            run_id="run-1",
            role=role,
            name=name,
            brief=f"Brief for {name}",
            model=model,
        )
        return started["session"]["id"]

    def _insert_account_row(self, account: Account) -> str:
        now = "2026-12-21T00:00:00+00:00"
        acc_id = uuid.uuid4().hex
        self.conn.execute(
            "INSERT INTO accounts(id, provider, account_ref, alias, home_ref, sort_order, "
            "created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (acc_id, account.provider, account.ref, account.alias, account.home, account.order, now, now),
        )
        self.conn.commit()
        return acc_id

    def test_launch_claude_argv_env_mcp_config_and_db_records(self) -> None:
        session_id = self._start_session("req-w1", "worker", "w1", "claude-sonnet-5-6")
        acc_id = self._insert_account_row(self.settings.accounts[0])
        fake_id = _FakeIdentity()
        fake_acc = _FakeAccounts({"account": "claude-a"})
        runner = _FakeTmuxRunner()

        with (
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}, clear=False),
            mock.patch.object(launcher, "identity", fake_id),
            mock.patch.object(launcher, "accounts", fake_acc),
        ):
            result = launcher.launch(
                self.conn,
                self.settings,
                session_id,
                workspace=str(self.workspace),
                prompt="Implement piece 3B.",
                runner=runner,
                ready_timeout=0,
            )

        self.assertEqual(result["result"], "launched")
        self.assertEqual(result["state"], "bound")
        self.assertEqual(result["tmux_socket"], "hordebash-fleet")
        self.assertEqual(result["tmux_session"], "fleet-W01")
        uuid.UUID(result["native_id"])

        # Verify MCP config JSON file.
        mcp_path = Path(result["mcp_config"])
        self.assertTrue(mcp_path.is_file())
        self.assertEqual(stat.S_IMODE(mcp_path.stat().st_mode), 0o600)
        mcp_json = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(
            mcp_json,
            {
                "mcpServers": {
                    "hordebash": {
                        "command": sys.executable,
                        "args": [
                            "-m",
                            "hordebash.fleet",
                            "forward",
                            "--binding",
                            "bind-1",
                            "--secret-file",
                            str(self.fleet_dir / "bindings" / "bind-1.secret"),
                            "--url",
                            "http://127.0.0.1:2151/mcp",
                        ],
                    }
                }
            },
        )

        # Verify tmux new-session argv & sanitized env (ANTHROPIC_API_KEY absent).
        new_call = next(c for c in runner.calls if "new-session" in c["argv"])
        self.assertEqual(new_call["argv"][:4], [new_call["argv"][0], "-L", "hordebash-fleet", "new-session"])
        self.assertIn("-s", new_call["argv"])
        self.assertIn("fleet-W01", new_call["argv"])
        self.assertNotIn("ANTHROPIC_API_KEY", new_call["kwargs"]["env"])
        self.assertEqual(new_call["kwargs"]["env"]["CLAUDE_CONFIG_DIR"], str(self.claude_home))

        wrapped = shlex.split(new_call["argv"][-1])
        self.assertIn("-u", wrapped)
        self.assertIn("ANTHROPIC_API_KEY", wrapped)
        self.assertIn(f"CLAUDE_CONFIG_DIR={self.claude_home}", wrapped)
        self.assertIn("--mcp-config", wrapped)
        self.assertIn(str(mcp_path), wrapped)
        self.assertIn("--session-id", wrapped)
        self.assertIn(result["native_id"], wrapped)
        self.assertIn("--model", wrapped)
        self.assertIn("claude-sonnet-5-6", wrapped)
        self.assertIn("--effort", wrapped)
        self.assertIn("xhigh", wrapped)
        self.assertIn("--permission-mode", wrapped)
        self.assertIn("bypassPermissions", wrapped)

        # Verify first message = briefs.render(...) + prompt via load-buffer/paste-buffer/Enter.
        load_call = next(c for c in runner.calls if "load-buffer" in c["argv"])
        self.assertIn("Hordebash Fleet Brief", load_call["kwargs"]["input"])
        self.assertIn("Implement piece 3B.", load_call["kwargs"]["input"])
        self.assertTrue(any("paste-buffer" in c["argv"] for c in runner.calls))
        self.assertTrue(any("send-keys" in c["argv"] and "Enter" in c["argv"] for c in runner.calls))

        # Verify DB rows.
        s_row = self.conn.execute("SELECT state, binding_generation FROM sessions WHERE id = ?", (session_id,)).fetchone()
        self.assertEqual(tuple(s_row), ("bound", 1))
        c_row = self.conn.execute("SELECT native_id, cwd FROM conversations WHERE session_id = ?", (session_id,)).fetchone()
        self.assertEqual(tuple(c_row), (result["native_id"], str(self.workspace.resolve())))
        a_row = self.conn.execute(
            "SELECT account_id, binding_generation, transport_ref, state FROM attempts WHERE id = ?",
            (result["attempt_id"],),
        ).fetchone()
        self.assertEqual(tuple(a_row), (acc_id, 1, "hordebash-fleet:fleet-W01:%0", "bound"))

    def test_launch_codex_argv_env_mcp_and_rollout_discovery(self) -> None:
        session_id = self._start_session("req-p1", "planner", "p1", "gpt-6.3-astra")
        self._insert_account_row(self.settings.accounts[1])
        fake_id = _FakeIdentity()
        fake_acc = _FakeAccounts({"account": "codex-a"})
        thread_id = "019b1111-2222-7333-8444-555566667777"
        now_dt = datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc)

        def create_rollout(_argv, _kwargs):
            rollout_path = (
                self.codex_home_a
                / "sessions"
                / "2026"
                / "12"
                / "21"
                / f"rollout-2026-12-21T17-00-01-{thread_id}.jsonl"
            )
            rollout_path.parent.mkdir(parents=True, exist_ok=True)
            meta = {
                "timestamp": "2026-12-21T17:00:01Z",
                "type": "session_meta",
                "payload": {"id": thread_id, "cwd": str(self.workspace), "timestamp": "2026-12-21T17:00:01Z"},
            }
            rollout_path.write_text(json.dumps(meta) + "\n", encoding="utf-8")

        runner = _FakeTmuxRunner(on_new_session=create_rollout)
        with (
            mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}, clear=False),
            mock.patch.object(launcher, "identity", fake_id),
            mock.patch.object(launcher, "accounts", fake_acc),
        ):
            result = launcher.launch(
                self.conn,
                self.settings,
                session_id,
                workspace=str(self.workspace),
                prompt="Plan the change.",
                runner=runner,
                now=now_dt,
                ready_timeout=0,
                rollout_timeout=0,
            )

        self.assertEqual(result["state"], "bound")
        self.assertEqual(result["native_id"], thread_id)

        new_call = next(c for c in runner.calls if "new-session" in c["argv"])
        self.assertNotIn("ANTHROPIC_API_KEY", new_call["kwargs"]["env"])
        self.assertEqual(new_call["kwargs"]["env"]["CODEX_HOME"], str(self.codex_home_a))
        wrapped = shlex.split(new_call["argv"][-1])
        self.assertIn(f"CODEX_HOME={self.codex_home_a}", wrapped)
        self.assertIn("--model", wrapped)
        self.assertIn("gpt-6.3-astra", wrapped)
        self.assertIn('model_reasoning_effort="xhigh"', wrapped)
        self.assertIn("--sandbox", wrapped)
        self.assertIn("danger-full-access", wrapped)
        self.assertIn("--ask-for-approval", wrapped)
        self.assertIn("never", wrapped)
        self.assertIn(f'mcp_servers.hordebash.command="{sys.executable}"', wrapped)
        self.assertTrue(any(item.startswith("mcp_servers.hordebash.args=[") for item in wrapped))

    def test_launch_returns_account_selection_block_without_launching(self) -> None:
        session_id = self._start_session("req-w2", "worker", "w2", "claude-sonnet-5-6")
        fake_id = _FakeIdentity()
        runner = _FakeTmuxRunner()

        for response in (
            {"result": "waiting_for_usage", "next_reset": "2026-12-22T01:00:00+00:00"},
            {"result": "model_unavailable", "evidence": ["no signed-in account"]},
        ):
            fake_acc = _FakeAccounts(response)
            with (
                mock.patch.object(launcher, "identity", fake_id),
                mock.patch.object(launcher, "accounts", fake_acc),
            ):
                out = launcher.launch(
                    self.conn,
                    self.settings,
                    session_id,
                    workspace=str(self.workspace),
                    prompt="Wait",
                    runner=runner,
                )
            self.assertEqual(out, response)
        self.assertEqual(runner.calls, [])
        self.assertEqual(fake_id.calls, [])

    def test_resume_claude_same_account_and_codex_cross_account(self) -> None:
        # Claude: same-account resume uses --resume <uuid>; cross-account raises CONTINUITY_ERROR.
        c_sid = self._start_session("req-wc", "worker", "wc", "claude-sonnet-5-6")
        self._insert_account_row(self.settings.accounts[0])
        fake_id = _FakeIdentity()
        fake_acc = _FakeAccounts({"account": "claude-a"})
        runner = _FakeTmuxRunner()

        with (
            mock.patch.object(launcher, "identity", fake_id),
            mock.patch.object(launcher, "accounts", fake_acc),
        ):
            launched = launcher.launch(
                self.conn,
                self.settings,
                c_sid,
                workspace=str(self.workspace),
                prompt="Start",
                runner=runner,
                ready_timeout=0,
            )
            resumed = launcher.resume(
                self.conn,
                self.settings,
                c_sid,
                account_ref="claude-a",
                prompt="Continue",
                runner=runner,
                ready_timeout=0,
            )

        self.assertEqual(resumed["result"], "resumed")
        self.assertEqual(resumed["native_id"], launched["native_id"])
        self.assertEqual(resumed["attempt_number"], 2)
        resume_call = [c for c in runner.calls if "new-session" in c["argv"]][-1]
        wrapped = shlex.split(resume_call["argv"][-1])
        self.assertIn("--resume", wrapped)
        self.assertIn(launched["native_id"], wrapped)
        self.assertNotIn("--allow-account-switch", wrapped)

        # Cross-account Claude interactive resume is rejected.
        self._insert_account_row(self.settings.accounts[1])
        with self.assertRaises(FleetError) as caught:
            with mock.patch.object(launcher, "identity", fake_id):
                launcher.resume(
                    self.conn,
                    self.settings,
                    c_sid,
                    account_ref="claude-b",
                    prompt="Wrong",
                    runner=runner,
                )
        self.assertEqual(caught.exception.code, CONTINUITY_ERROR)

        # Codex: cross-account resume carries rollout and invokes `codex resume <thread_id>`.
        x_sid = self._start_session("req-px", "planner", "px", "gpt-6.3-astra")
        self._insert_account_row(self.settings.accounts[2])
        self._insert_account_row(self.settings.accounts[3])
        thread_id = "019b1111-2222-7333-8444-555566667778"
        now_dt = datetime(2026, 12, 21, 17, 5, 0, tzinfo=timezone.utc)

        def create_codex_rollout(_argv, _kwargs):
            rollout_path = (
                self.codex_home_a
                / "sessions"
                / "2026"
                / "12"
                / "21"
                / f"rollout-2026-12-21T17-05-01-{thread_id}.jsonl"
            )
            rollout_path.parent.mkdir(parents=True, exist_ok=True)
            meta = {
                "timestamp": "2026-12-21T17:05:01Z",
                "type": "session_meta",
                "payload": {"id": thread_id, "cwd": str(self.workspace), "timestamp": "2026-12-21T17:05:01Z"},
            }
            rollout_path.write_text(json.dumps(meta) + "\n", encoding="utf-8")

        x_runner = _FakeTmuxRunner(on_new_session=create_codex_rollout)
        with (
            mock.patch.object(launcher, "identity", fake_id),
            mock.patch.object(launcher, "accounts", _FakeAccounts({"account": "codex-a"})),
        ):
            launcher.launch(
                self.conn,
                self.settings,
                x_sid,
                workspace=str(self.workspace),
                prompt="Initial",
                runner=x_runner,
                now=now_dt,
                ready_timeout=0,
                rollout_timeout=0,
            )

        x_runner.on_new_session = None
        with mock.patch.object(launcher, "identity", fake_id):
            x_resumed = launcher.resume(
                self.conn,
                self.settings,
                x_sid,
                account_ref="codex-b",
                prompt="Resumed after limit",
                runner=x_runner,
                now=now_dt,
                ready_timeout=0,
            )

        self.assertEqual(x_resumed["native_id"], thread_id)
        carried = (
            self.codex_home_b
            / "sessions"
            / "2026"
            / "12"
            / "21"
            / f"rollout-2026-12-21T17-05-01-{thread_id}.jsonl"
        )
        self.assertTrue(carried.is_file())
        last_new = [c for c in x_runner.calls if "new-session" in c["argv"]][-1]
        self.assertEqual(last_new["kwargs"]["env"]["CODEX_HOME"], str(self.codex_home_b))
        x_wrapped = shlex.split(last_new["argv"][-1])
        idx = x_wrapped.index("codex")
        self.assertEqual(x_wrapped[idx : idx + 3], ["codex", "resume", thread_id])

    def test_questions_before_the_prompt_are_answered_or_stop_the_launch(self) -> None:
        def screen(name: str, choice: str) -> str:
            rows = [f" {'❯' if row == choice else ' '} {row}" for row in ("No, exit", f"Yes, I trust this {name}")]
            return "\n".join([f" Trust this {name}?", *rows, " enter to confirm · esc to cancel"])

        for name in ("folder", "repository"):
            state, keys = {"screen": screen(name, "No, exit")}, []

            def runner(argv, **_kwargs):
                if "send-keys" in argv:
                    keys.append(argv[-1])
                    state["screen"] = (screen(name, f"Yes, I trust this {name}") if argv[-1] == "Down" else "❯ ")
                return SimpleNamespace(returncode=0, stdout=state["screen"], stderr="")

            launcher._wait_for_pane_ready("fleet-W01", runner=runner, timeout=10)
            self.assertEqual(keys, ["Down", "Enter"])

        def unknown(argv, **_kwargs):
            return SimpleNamespace(returncode=0, stdout=" New terms\n ❯ No, exit\n   Yes\n enter to confirm", stderr="")

        with self.assertRaises(RuntimeError):
            launcher._wait_for_pane_ready("fleet-W01", runner=unknown, timeout=0.3)

    def test_waker_pastes_only_into_idle_panes(self) -> None:
        w1 = self._start_session("req-wake1", "worker", "busy-w", "claude-sonnet-5-6")
        w2 = self._start_session("req-wake2", "worker", "idle-w", "gpt-6.3-astra")
        self._insert_account_row(self.settings.accounts[0])
        self._insert_account_row(self.settings.accounts[2])
        fake_id = _FakeIdentity()

        runner1 = _FakeTmuxRunner()
        with (
            mock.patch.object(launcher, "identity", fake_id),
            mock.patch.object(launcher, "accounts", _FakeAccounts({"account": "claude-a"})),
        ):
            launcher.launch(
                self.conn,
                self.settings,
                w1,
                workspace=str(self.workspace),
                prompt="Work",
                runner=runner1,
                ready_timeout=0,
            )

        # Insert a live attempt for w2 directly (transport %1).
        now = "2026-12-21T00:00:00+00:00"
        self.conn.execute(
            "INSERT INTO attempts(id, run_id, session_id, attempt_number, binding_generation, "
            "transport_ref, state, is_current, created_at, updated_at) "
            "VALUES (?, 'run-1', ?, 1, 1, 'hordebash-fleet:fleet-W02:%1', 'bound', 1, ?, ?)",
            (uuid.uuid4().hex, w2, now, now),
        )
        self.conn.commit()

        link1 = mail.ensure_link(self.conn, "run-1", self.manager_id, w1, "parent")
        link2 = mail.ensure_link(self.conn, "run-1", self.manager_id, w2, "parent")
        mail.send(self.conn, caller_id=self.manager_id, request_id="m-1", link_id=link1["id"], body="ping 1")
        mail.send(self.conn, caller_id=self.manager_id, request_id="m-2", link_id=link2["id"], body="ping 2")

        wake_runner = _FakeTmuxRunner(
            pane_captures={
                "%0": "Thinking...\n• Working (4s • esc to interrupt)\n> ",
                "%1": "Finished previous turn.\n› \n",
            }
        )
        nudged = waker.wake_once(self.conn, runner=wake_runner, grace_seconds=2)

        self.assertEqual([item["session_id"] for item in nudged], [w2])
        paste_calls = [c for c in wake_runner.calls if "paste-buffer" in c["argv"]]
        self.assertEqual(len(paste_calls), 1)
        self.assertIn("%1", paste_calls[0]["argv"])
        load_calls = [c for c in wake_runner.calls if "load-buffer" in c["argv"]]
        self.assertEqual(load_calls[0]["kwargs"]["input"], waker.NUDGE_TEXT)

        rs1 = self.conn.execute(
            "SELECT last_hint_at FROM recipient_state WHERE session_id = ?", (w1,)
        ).fetchone()
        rs2 = self.conn.execute(
            "SELECT last_hint_at FROM recipient_state WHERE session_id = ?", (w2,)
        ).fetchone()
        self.assertIsNone(rs1[0])
        self.assertIsNotNone(rs2[0])


if __name__ == "__main__":
    unittest.main()

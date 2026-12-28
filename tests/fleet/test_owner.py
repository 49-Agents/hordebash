from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from hordebash.fleet import availability, owner, sessions
from hordebash.fleet.__main__ import main as cli_main
from hordebash.fleet.config import Account, FleetSettings
from hordebash.fleet.store import open_fleet_store


class _FakeTmuxRunner:
    def __init__(self) -> None:
        self.calls: list[dict] = []

    def __call__(self, argv, **kwargs):
        self.calls.append({"argv": list(argv), "kwargs": dict(kwargs)})
        subcmd_idx = argv.index("-L") + 2 if "-L" in argv else 1
        subcmd = argv[subcmd_idx] if subcmd_idx < len(argv) else ""
        if subcmd == "has-session":
            return SimpleNamespace(returncode=1, stdout="", stderr="")
        if subcmd == "list-panes":
            return SimpleNamespace(returncode=0, stdout="%0\t4242\n", stderr="")
        if subcmd == "capture-pane":
            return SimpleNamespace(returncode=0, stdout="❯ \n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")


def _init_git_repo(path: Path) -> str:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init"], cwd=path, check=True, capture_output=True, text=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Tester"], cwd=path, check=True, capture_output=True)
    (path / "README.md").write_text("hello\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)
    head = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path, check=True, capture_output=True, text=True)
    return head.stdout.strip()


class OwnerCliTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.fleet_dir = self.root / "fleet"
        self.db_path = self.fleet_dir / "fleet.sqlite3"
        self.repo = self.root / "repo"
        self.repo_head = _init_git_repo(self.repo)

        self.claude_home = self.root / "claude-a"
        self.codex_home = self.root / "codex-a"
        self.claude_home.mkdir(parents=True)
        self.codex_home.mkdir(parents=True)

        self.settings_path = self.root / "settings.json"
        self.settings_path.write_text(
            json.dumps(
                {
                    "fleet_dir": str(self.fleet_dir),
                    "db_path": str(self.db_path),
                    "accounts": [
                        {
                            "ref": "claude-a",
                            "alias": "Claude A",
                            "provider": "claude-code",
                            "home": str(self.claude_home),
                            "order": 0,
                        },
                        {
                            "ref": "codex-a",
                            "alias": "Codex A",
                            "provider": "codex",
                            "home": str(self.codex_home),
                            "order": 0,
                        },
                    ],
                }
            ),
            encoding="utf-8",
        )

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = cli_main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_open_and_attach_claude_and_codex(self) -> None:
        rc, out, err = self._run_cli(
            [
                "manager",
                "open",
                "--goal",
                "Ship feature X",
                "--repo",
                str(self.repo),
                "--mode",
                "plan-only",
                "--settings",
                str(self.settings_path),
            ]
        )
        self.assertEqual(rc, 0, err)
        opened = json.loads(out)
        self.assertEqual(opened["run_display_id"], "R01")
        self.assertEqual(opened["manager_display_id"], "M01")
        self.assertEqual(opened["base_ref"], self.repo_head)
        self.assertEqual(opened["mode"], "plan-only")

        conn = open_fleet_store(str(self.db_path))
        try:
            ws_row = conn.execute(
                "SELECT repo FROM run_workspaces WHERE run_id = ?",
                (opened["run_id"],),
            ).fetchone()
            self.assertEqual(ws_row, (str(self.repo.resolve()),))
            run_row = conn.execute(
                "SELECT mode, base_ref FROM runs WHERE id = ?",
                (opened["run_id"],),
            ).fetchone()
            self.assertEqual(run_row, ("plan", self.repo_head))
        finally:
            conn.close()

        rc, out_claude, err = self._run_cli(
            [
                "manager",
                "attach",
                "--run",
                "R01",
                "--client",
                "claude-code",
                "--settings",
                str(self.settings_path),
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("claude --mcp-config", out_claude)

        mcp_files = list((self.fleet_dir / "mcp").glob("*.json"))
        self.assertEqual(len(mcp_files), 1)
        mcp_path = mcp_files[0]
        self.assertIn(str(mcp_path), out_claude)
        mcp_doc = json.loads(mcp_path.read_text(encoding="utf-8"))
        args = mcp_doc["mcpServers"]["hordebash"]["args"]
        secret_file = Path(args[args.index("--secret-file") + 1])
        self.assertTrue(secret_file.is_file())
        self.assertEqual(stat.S_IMODE(secret_file.stat().st_mode), 0o600)
        claude_secret = secret_file.read_text(encoding="utf-8").strip()
        self.assertNotIn(claude_secret, out_claude)
        self.assertNotIn(claude_secret, mcp_path.read_text(encoding="utf-8"))

        rc, out_codex, err = self._run_cli(
            [
                "manager",
                "attach",
                "--run",
                "R01",
                "--client",
                "codex",
                "--settings",
                str(self.settings_path),
            ]
        )
        self.assertEqual(rc, 0, err)
        self.assertIn("-c", out_codex)
        self.assertIn("mcp_servers.hordebash.command=", out_codex)
        self.assertIn("mcp_servers.hordebash.args=", out_codex)

        secret_files = sorted((self.fleet_dir / "bindings").iterdir(), key=lambda p: p.stat().st_mtime_ns)
        self.assertEqual(len(secret_files), 2)
        for sf in secret_files:
            self.assertEqual(stat.S_IMODE(sf.stat().st_mode), 0o600)
            sec = sf.read_text(encoding="utf-8").strip()
            self.assertNotIn(sec, out_codex)

        conn = open_fleet_store(str(self.db_path))
        try:
            hashes = {
                r[0]
                for r in conn.execute(
                    "SELECT secret_hash FROM bindings WHERE session_id = ?",
                    (opened["manager_session_id"],),
                ).fetchall()
            }
            self.assertIn(hashlib.sha256(claude_secret.encode("utf-8")).hexdigest(), hashes)
        finally:
            conn.close()

    def test_launch_manager_with_fake_runner(self) -> None:
        conn = open_fleet_store(str(self.db_path))
        self.addCleanup(conn.close)
        opened = owner.open_manager_run(conn, goal="Launch manager", repo=self.repo)

        settings = FleetSettings(
            fleet_dir=str(self.fleet_dir),
            db_path=str(self.db_path),
            accounts=(
                Account("codex-a", "Codex A", "codex", str(self.codex_home), None, 0, ()),
            ),
        )
        runner = _FakeTmuxRunner()

        def _ready_probe(account: Account, _choice) -> availability.Availability:
            return availability.Availability(
                account_ref=account.ref,
                available=True,
                reason="ready",
                observed_at=datetime.now(timezone.utc),
            )

        res = owner.launch_manager(
            conn,
            settings,
            run_ref=opened["run_display_id"],
            backend="codex",
            model="gpt-6.3-astra",
            effort="xhigh",
            prompt="Coordinate plan",
            runner=runner,
            probe_fn=_ready_probe,
            ready_timeout=0,
            rollout_timeout=0,
        )
        self.assertEqual(res["result"], "launched")
        self.assertEqual(res["backend"], "codex")
        self.assertEqual(res["model"], "gpt-6.3-astra")
        self.assertEqual(res["effort"], "xhigh")
        self.assertEqual(res["tmux_session"], "fleet-M01")

        new_call = next(c for c in runner.calls if "new-session" in c["argv"])
        ws_idx = new_call["argv"].index("-c") + 1
        self.assertEqual(new_call["argv"][ws_idx], str(self.repo.resolve()))

        row = conn.execute(
            "SELECT backend, model, effort FROM sessions WHERE id = ?",
            (opened["manager_session_id"],),
        ).fetchone()
        self.assertEqual(row, ("codex", "gpt-6.3-astra", "xhigh"))

    def test_list_open_runs_read_only(self) -> None:
        # Missing store must stay missing when listing.
        rc, out_empty, err = self._run_cli(
            ["manager", "list", "--settings", str(self.settings_path)]
        )
        self.assertEqual(rc, 0, err)
        self.assertEqual(json.loads(out_empty), {"runs": []})
        self.assertFalse(self.db_path.exists())

        conn = open_fleet_store(str(self.db_path))
        try:
            r1 = owner.open_manager_run(conn, goal="Open run", repo=self.repo)
            r2 = owner.open_manager_run(conn, goal="Closed run", repo=self.repo)
            sessions.start_session(
                conn,
                caller_id=r1["manager_session_id"],
                request_id="req-p1",
                run_id=r1["run_id"],
                role="planner",
                name="p1",
                brief="Plan it",
            )
            conn.execute("UPDATE runs SET phase = 'completed' WHERE id = ?", (r2["run_id"],))
            conn.commit()
        finally:
            conn.close()

        rc, out_list, err = self._run_cli(
            ["manager", "list", "--settings", str(self.settings_path)]
        )
        self.assertEqual(rc, 0, err)
        listed = json.loads(out_list)["runs"]
        self.assertEqual(len(listed), 1)
        self.assertEqual(listed[0]["display_id"], "R01")
        self.assertEqual(listed[0]["manager"]["display_id"], "M01")
        self.assertEqual(listed[0]["session_counts"], {"requested": 2})


if __name__ == "__main__":
    unittest.main()

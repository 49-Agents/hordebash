from __future__ import annotations

import asyncio
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from hordebash.fleet import contracts
from hordebash.fleet.forwarder import validate_loopback_url
from hordebash.fleet.identity import issue_binding, write_secret_file
from hordebash.fleet.sessions import open_run, start_session
from hordebash.fleet.store import open_fleet_store

ROOT = Path(__file__).resolve().parents[2]

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def start_server(db: Path, port: int) -> subprocess.Popen:
    import http.client

    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "hordebash.fleet",
            "serve",
            "--no-supervisor",
            "--db",
            str(db),
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out, err = proc.communicate()
            raise AssertionError(f"server exited early ({proc.returncode}): {out}\n{err}")
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=1)
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 404:
                return proc
        except OSError:
            pass
        time.sleep(0.05)
    stop_server(proc)
    raise AssertionError("server did not become ready")


def stop_server(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None and not stream.closed:
            stream.close()


class ForwarderValidationTests(unittest.TestCase):
    def test_loopback_urls_only(self) -> None:
        for ok_url in (
            "http://127.0.0.1:2151/mcp",
            "http://localhost:2151/mcp",
            "http://[::1]:2151/mcp",
        ):
            self.assertEqual(validate_loopback_url(ok_url), ok_url)

        for bad_url in (
            "",
            "https://127.0.0.1:2151/mcp",
            "http://0.0.0.0:2151/mcp",
            "http://example.com:2151/mcp",
            "http://192.168.1.5:2151/mcp",
            "http://user:pass@127.0.0.1:2151/mcp",
        ):
            with self.assertRaises(ValueError, msg=bad_url):
                validate_loopback_url(bad_url)

    def test_cli_rejects_non_loopback_and_missing_secret(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            sec = Path(tmp) / "sec"
            sec.write_text("dummy", encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "hordebash.fleet",
                    "forward",
                    "--binding",
                    "b1",
                    "--secret-file",
                    str(sec),
                    "--url",
                    "http://evil.example:2151/mcp",
                ],
                cwd=ROOT,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2)
            self.assertIn("loopback", proc.stderr)

            proc2 = subprocess.run(
                [
                    sys.executable,
                    "-B",
                    "-m",
                    "hordebash.fleet",
                    "forward",
                    "--binding",
                    "b1",
                    "--secret-file",
                    str(Path(tmp) / "missing"),
                    "--url",
                    "http://127.0.0.1:2151/mcp",
                ],
                cwd=ROOT,
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(proc2.returncode, 1)


class ForwarderEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"
        self.bindings_dir = self.tmp / "fleet" / "bindings"

        conn = open_fleet_store(str(self.db))
        try:
            opened = open_run(
                conn,
                request_id="open-1",
                run_id="run-1",
                goal="forwarder e2e",
                base_ref="main",
                mode="build",
                manager=dict(MANAGER_SPEC),
            )
            self.manager_id = opened["manager"]["id"]
            self.binding_id, self.secret = issue_binding(
                conn, self.manager_id, "claude-code"
            )
            self.secret_file = write_secret_file(
                self.bindings_dir, self.binding_id, self.secret
            )
            w1 = start_session(
                conn,
                caller_id=self.manager_id,
                request_id="seed-w1",
                run_id="run-1",
                role="worker",
                name="w1",
                brief="work",
            )["session"]
            self.w1_id = w1["id"]
        finally:
            conn.close()

        self.port = free_port()
        self.proc = start_server(self.db, self.port)
        self.addCleanup(lambda: stop_server(self.proc))

    def test_stdio_forwarder_and_server_restart_mid_session(self) -> None:
        err_log = self.tmp / "forwarder.err"

        async def exercise() -> None:
            server_params = StdioServerParameters(
                command=sys.executable,
                args=[
                    "-B",
                    "-m",
                    "hordebash.fleet",
                    "forward",
                    "--binding",
                    self.binding_id,
                    "--secret-file",
                    str(self.secret_file),
                    "--url",
                    f"http://127.0.0.1:{self.port}/mcp",
                ],
                env={**os.environ, "PYTHONPATH": str(ROOT)},
                cwd=str(ROOT),
            )
            with err_log.open("w", encoding="utf-8") as err_file:
                async with stdio_client(server_params, errlog=err_file) as (read, write):
                    async with ClientSession(read, write) as session:
                        init = await session.initialize()
                        self.assertEqual(init.server_info.name, "hordebash-fleet")

                        listed = await session.list_tools()
                        self.assertEqual(
                            [t.name for t in listed.tools],
                            contracts.discoverable("M", bound=True, can_start=True),
                        )

                        res = await session.call_tool("hordebash_whoami", {})
                        self.assertFalse(res.is_error)
                        payload = json.loads(res.content[0].text)
                        self.assertEqual(payload["id"], self.manager_id)
                        self.assertEqual(payload["display_id"], "M01")
                        self.assertEqual(payload["binding"]["id"], self.binding_id)

                        # Restart the server mid-session on the same port and DB.
                        stop_server(self.proc)
                        self.proc = start_server(self.db, self.port)

                        # Next call through the same stdio session reconnects and succeeds.
                        after = await session.call_tool("hordebash_whoami", {})
                        self.assertFalse(after.is_error)
                        after_payload = json.loads(after.content[0].text)
                        self.assertEqual(after_payload["id"], self.manager_id)
                        self.assertEqual(after_payload["display_id"], "M01")

                        listed_after = await session.list_tools()
                        self.assertEqual(
                            [t.name for t in listed_after.tools],
                            contracts.discoverable("M", bound=True, can_start=True),
                        )

        asyncio.run(exercise())
        stderr_text = err_log.read_text(encoding="utf-8")
        self.assertNotIn(self.secret, stderr_text)


if __name__ == "__main__":
    unittest.main()

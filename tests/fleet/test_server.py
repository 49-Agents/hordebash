from __future__ import annotations

import asyncio
import http.client
import json
import os
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from hordebash.fleet.server import not_bound_payload
from hordebash.fleet.store import acquire_writer_lock

ROOT = Path(__file__).resolve().parents[2]


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def raw_request(
    port: int,
    method: str,
    path: str,
    *,
    host: str | None = None,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
) -> tuple[int, dict[str, str], bytes]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host if host is not None else f"127.0.0.1:{port}")
        for name, value in (headers or {}).items():
            conn.putheader(name, value)
        if body or method in ("POST", "PUT", "PATCH"):
            conn.putheader("Content-Length", str(len(body)))
        conn.endheaders()
        if body:
            conn.send(body)
        response = conn.getresponse()
        payload = response.read()
        return response.status, {k.lower(): v for k, v in response.getheaders()}, payload
    finally:
        conn.close()


def start_server(
    db: str | None,
    port: int,
    *,
    env: dict[str, str] | None = None,
    extra_args: list[str] | None = None,
) -> subprocess.Popen:
    args = [sys.executable, "-B", "-m", "hordebash.fleet", "serve", "--no-supervisor", "--port", str(port)]
    if db is not None:
        args += ["--db", db]
    args += extra_args or []
    full_env = dict(os.environ)
    full_env["PYTHONPATH"] = str(ROOT)
    if env:
        full_env.update(env)
    proc = subprocess.Popen(
        args,
        cwd=ROOT,
        env=full_env,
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
            status, _, _ = raw_request(port, "GET", "/")
            if status == 404:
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


class FleetServerTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.tmp = Path(cls._tmp.name).resolve()
        cls.db = cls.tmp / "fleet" / "fleet.sqlite3"
        cls.port = free_port()
        cls.proc = start_server(str(cls.db), cls.port)

    @classmethod
    def tearDownClass(cls):
        stop_server(cls.proc)
        cls._tmp.cleanup()

    def test_sdk_initialize_lists_only_whoami_and_returns_not_bound(self):
        from mcp import Client

        async def exercise() -> None:
            url = f"http://127.0.0.1:{self.port}/mcp"
            async with Client(url, mode="legacy") as client:
                init = client.session.initialize_result
                self.assertIsNotNone(init)
                self.assertEqual(init.server_info.name, "hordebash-fleet")
                listed = await client.list_tools()
                self.assertEqual([tool.name for tool in listed.tools], ["hordebash_whoami"])
                schema = listed.tools[0].input_schema
                self.assertEqual(schema.get("properties"), {})
                self.assertFalse(schema.get("required"))
                tool = listed.tools[0]
                self.assertEqual(tool.input_schema["type"], "object")

                result = await client.call_tool("hordebash_whoami", {})
                self.assertTrue(result.is_error)
                self.assertEqual(len(result.content), 1)
                self.assertEqual(result.content[0].type, "text")
                self.assertEqual(
                    json.loads(result.content[0].text),
                    {
                        "code": "not_bound",
                        "message": "this session has no fleet registration",
                    },
                )

                marker = "secret-request-marker-7f3c"
                second = await client.call_tool("hordebash_whoami", {"probe": marker})
                self.assertTrue(second.is_error)
                text = "\n".join(
                    block.text for block in second.content if getattr(block, "type", "") == "text"
                )
                self.assertNotIn(marker, text)

        asyncio.run(exercise())

    def test_foreign_origin_is_forbidden(self):
        status, _, _ = raw_request(
            self.port,
            "POST",
            "/mcp",
            headers={"Origin": "http://evil.example", "Content-Type": "application/json"},
            body=b"{}",
        )
        self.assertEqual(status, 403)
        status, _, _ = raw_request(
            self.port,
            "POST",
            "/mcp",
            headers={
                "Origin": f"https://127.0.0.1:{self.port}",
                "Content-Type": "application/json",
            },
            body=b"{}",
        )
        self.assertEqual(status, 403)
        status, _, _ = raw_request(
            self.port,
            "GET",
            "/",
            headers={"Origin": "http://localhost:1"},
        )
        self.assertEqual(status, 403)

    def test_allowed_origin_is_not_rejected(self):
        status, _, _ = raw_request(
            self.port,
            "GET",
            "/mcp",
            headers={"Origin": f"http://127.0.0.1:{self.port}", "Accept": "text/event-stream"},
        )
        self.assertNotIn(status, (403, 421))

    def test_wrong_host_is_rejected(self):
        status, _, _ = raw_request(self.port, "GET", "/", host=f"evil.example:{self.port}")
        self.assertIn(status, (403, 421))
        status, _, _ = raw_request(self.port, "GET", "/", host="127.0.0.1")
        self.assertIn(status, (403, 421))
        status, _, _ = raw_request(self.port, "GET", "/", host=f"127.0.0.1:{self.port}")
        self.assertEqual(status, 404)

    def test_disallowed_method_and_paths(self):
        status, headers, _ = raw_request(
            self.port, "PUT", "/mcp", headers={"Content-Type": "application/json"}, body=b"{}"
        )
        self.assertIn(status, (404, 405))
        self.assertEqual(status, 405)
        self.assertIn("GET", headers.get("allow", ""))
        status, _, _ = raw_request(self.port, "GET", "/")
        self.assertEqual(status, 404)

    def test_no_redirects(self):
        status, headers, _ = raw_request(self.port, "GET", "/mcp/")
        self.assertEqual(status, 404)
        self.assertNotIn("location", headers)
        status, headers, _ = raw_request(self.port, "GET", "/mcp//")
        self.assertEqual(status, 404)
        self.assertNotIn("location", headers)

    def test_server_holds_store_and_writer_lock(self):
        self.assertTrue(self.db.exists())
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)
        with self.assertRaises(RuntimeError):
            acquire_writer_lock(str(self.db))
        conn = sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True)
        try:
            row = conn.execute(
                "SELECT value FROM fleet_meta WHERE key='signature'"
            ).fetchone()
        finally:
            conn.close()
        self.assertEqual(row, ("hordebash-fleet",))


class FleetServerExitTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"

    def test_non_loopback_host_exits_two_without_creating_store(self):
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "hordebash.fleet",
                "serve",
                "--no-supervisor",
                "--db",
                str(self.db),
                "--host",
                "0.0.0.0",
                "--port",
                str(free_port()),
            ],
            cwd=ROOT,
            env={**os.environ, "PYTHONPATH": str(ROOT)},
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(proc.returncode, 2, proc.stderr)
        self.assertIn("loopback", proc.stderr)
        self.assertFalse(self.db.exists())
        self.assertFalse(self.db.parent.exists())

    def test_serve_rejects_non_loopback_host(self):
        from hordebash.fleet.server import serve

        with self.assertRaises(ValueError):
            serve(str(self.db), "0.0.0.0", free_port())
        self.assertFalse(self.db.exists())

    def test_serve_stops_cleanly_on_sigterm_and_releases_lock(self):
        port = free_port()
        proc = start_server(str(self.db), port)
        try:
            status, _, _ = raw_request(port, "GET", "/")
            self.assertEqual(status, 404)
        finally:
            stop_server(proc)
        self.assertIn(proc.returncode, (0, -signal.SIGTERM))
        lock = acquire_writer_lock(str(self.db))
        lock.close()


class NotBoundPayloadTests(unittest.TestCase):
    def test_payload_is_exact_json(self):
        self.assertEqual(
            not_bound_payload(),
            '{"code": "not_bound", "message": "this session has no fleet registration"}',
        )


class FleetBoundServerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"
        self.port = free_port()
        self.proc = start_server(str(self.db), self.port)
        self.addCleanup(lambda: stop_server(self.proc))

    def _bearer_auth(self, secret: str):
        import httpx2

        class _BearerAuth(httpx2.Auth):
            def __init__(self, token: str) -> None:
                self._token = token

            def auth_flow(self, request):
                request.headers["Authorization"] = f"Bearer {self._token}"
                yield request

        return _BearerAuth(secret)

    def test_provisional_hidden_tool_returns_forbidden(self):
        from mcp import Client

        async def exercise() -> None:
            url = f"http://127.0.0.1:{self.port}/mcp"
            async with Client(url, mode="legacy") as client:
                res = await client.call_tool("hordebash_status", {"run": "run-1"})
                self.assertTrue(res.is_error)
                self.assertEqual(json.loads(res.content[0].text)["code"], "forbidden")

        asyncio.run(exercise())

    def test_bound_roles_switches_forged_ids_receipts_and_fencing(self):
        from mcp import Client
        from mcp.types import ToolListChangedNotification

        from hordebash.fleet import contracts
        from hordebash.fleet.identity import fence, issue_binding
        from hordebash.fleet.sessions import open_run
        from hordebash.fleet.store import open_fleet_store

        conn = open_fleet_store(str(self.db))
        try:
            opened = open_run(
                conn,
                request_id="open-1",
                run_id="run-1",
                goal="test bound server",
                base_ref="main",
                mode="build",
                manager={
                    "name": "lead-manager",
                    "backend": "claude-code",
                    "model": "claude-opus-5-6",
                    "effort": "xhigh",
                },
            )
            m_id = opened["manager"]["id"]
            _m_bid, m_secret = issue_binding(conn, m_id, "claude-code")
        finally:
            conn.close()

        async def exercise() -> None:
            url = f"http://127.0.0.1:{self.port}/mcp"
            async with Client(url, mode="legacy", auth=self._bearer_auth(m_secret)) as m_client:
                m_listed = await m_client.list_tools()
                self.assertEqual(
                    [t.name for t in m_listed.tools],
                    contracts.discoverable("M", bound=True, can_start=True),
                )

                # Catalog works.
                cat_res = await m_client.call_tool("hordebash_catalog", {})
                self.assertFalse(cat_res.is_error)
                cat_data = json.loads(cat_res.content[0].text)
                self.assertTrue(
                    any(e["model"] == "gpt-6.3-astra" for e in cat_data["exact_choices"])
                )

                # M starts P1 (can_start defaults to False) and W1 via MCP.
                p1_res = await m_client.call_tool(
                    "hordebash_start_planner",
                    {
                        "request_id": "req-p1",
                        "run": "run-1",
                        "name": "p1",
                        "charter": "plan it",
                        "base_ref": "main",
                    },
                )
                self.assertFalse(p1_res.is_error)
                p1_data = json.loads(p1_res.content[0].text)
                p1_id = p1_data["session"]["id"]
                self.assertFalse(p1_data["session"]["can_start"])

                w1_res = await m_client.call_tool(
                    "hordebash_start_worker",
                    {
                        "request_id": "req-w1",
                        "run": "run-1",
                        "name": "w1",
                        "brief": "build it",
                    },
                )
                self.assertFalse(w1_res.is_error)
                w1_data = json.loads(w1_res.content[0].text)
                w1_id = w1_data["session"]["id"]

                # M receipt lookup recovers req-p1; missing request is absent.
                rec_res = await m_client.call_tool(
                    "hordebash_receipt",
                    {"original_request_id": "req-p1"},
                )
                self.assertFalse(rec_res.is_error)
                rec_data = json.loads(rec_res.content[0].text)
                self.assertEqual(rec_data["status"], "completed")
                self.assertEqual(
                    rec_data["scoped_result_reference"]["result"]["session"]["id"],
                    p1_id,
                )

                # Unimplemented authorized tool returns closed/not available yet.
                unimpl = await m_client.call_tool("hordebash_artifact", {"artifact_ref": "art-1"})
                self.assertTrue(unimpl.is_error)
                self.assertEqual(
                    json.loads(unimpl.content[0].text),
                    {"code": "invalid_argument", "message": "no such artifact"},
                )

                # M calling planner-only tool returns forbidden.
                m_forb = await m_client.call_tool(
                    "hordebash_publish_plan",
                    {
                        "request_id": "pub-1",
                        "spec": "s",
                        "base": "main",
                        "task_graph": [],
                        "checks": [],
                        "integration_instructions": "i",
                        "artifact_refs": [],
                    },
                )
                self.assertTrue(m_forb.is_error)
                self.assertEqual(json.loads(m_forb.content[0].text)["code"], "forbidden")

                # Issue bindings for P1 and W1.
                db_conn = open_fleet_store(str(self.db))
                try:
                    _p_bid, p_secret = issue_binding(db_conn, p1_id, "codex")
                    _w_bid, w_secret = issue_binding(db_conn, w1_id, "deepseek")
                finally:
                    db_conn.close()

                p_notifications: list[str] = []

                async def p_msg_handler(msg) -> None:
                    if isinstance(msg, Exception):
                        return
                    root = getattr(msg, "root", msg)
                    if isinstance(root, ToolListChangedNotification):
                        p_notifications.append("tools/list_changed")

                async with (
                    Client(
                        url,
                        mode="legacy",
                        auth=self._bearer_auth(p_secret),
                        message_handler=p_msg_handler,
                    ) as p_client,
                    Client(
                        url,
                        mode="legacy",
                        auth=self._bearer_auth(w_secret),
                    ) as w_client,
                ):
                    # P with switch off lacks start tools and calling them returns start_disabled.
                    p_listed_off = await p_client.list_tools()
                    self.assertEqual(
                        [t.name for t in p_listed_off.tools],
                        contracts.discoverable("P", bound=True, can_start=False),
                    )
                    self.assertNotIn("hordebash_start_worker", [t.name for t in p_listed_off.tools])
                    p_denied = await p_client.call_tool(
                        "hordebash_start_worker",
                        {
                            "request_id": "p-w2-off",
                            "run": "run-1",
                            "name": "w2",
                            "brief": "blocked",
                        },
                    )
                    self.assertTrue(p_denied.is_error)
                    self.assertEqual(
                        json.loads(p_denied.content[0].text)["code"],
                        "start_disabled",
                    )

                    # P calling M-only hordebash_set_start returns forbidden.
                    p_forb = await p_client.call_tool(
                        "hordebash_set_start",
                        {
                            "request_id": "p-set",
                            "session": w1_id,
                            "can_start": True,
                            "revision": 2,
                        },
                    )
                    self.assertTrue(p_forb.is_error)
                    self.assertEqual(json.loads(p_forb.content[0].text)["code"], "forbidden")

                    # M toggles P1's switch ON -> P1's next tools/list includes start tools.
                    toggle_on = await m_client.call_tool(
                        "hordebash_set_start",
                        {
                            "request_id": "toggle-p1-on",
                            "session": p1_id,
                            "can_start": True,
                            "revision": 2,
                        },
                    )
                    self.assertFalse(toggle_on.is_error)

                    p_listed_on = await p_client.list_tools()
                    self.assertEqual(
                        [t.name for t in p_listed_on.tools],
                        contracts.discoverable("P", bound=True, can_start=True),
                    )
                    self.assertIn("hordebash_start_worker", [t.name for t in p_listed_on.tools])

                    # Wait briefly for tools/list_changed notification if delivered over GET SSE.
                    for _ in range(20):
                        if p_notifications:
                            break
                        await asyncio.sleep(0.02)
                    self.assertEqual(p_notifications, ["tools/list_changed"])

                    # Now P1 can start a child worker.
                    p_w2 = await p_client.call_tool(
                        "hordebash_start_worker",
                        {
                            "request_id": "p-w2-on",
                            "run": "run-1",
                            "name": "w2",
                            "brief": "subwork",
                            "caller_id": m_id,  # forged caller_id must be ignored
                        },
                    )
                    self.assertFalse(p_w2.is_error)
                    p_w2_data = json.loads(p_w2.content[0].text)
                    self.assertEqual(p_w2_data["session"]["parent_id"], p1_id)

                    # Toggle P1's switch back OFF -> stale call returns start_disabled.
                    toggle_off = await m_client.call_tool(
                        "hordebash_set_start",
                        {
                            "request_id": "toggle-p1-off",
                            "session": p1_id,
                            "can_start": False,
                            "revision": 3,
                        },
                    )
                    self.assertFalse(toggle_off.is_error)
                    stale_call = await p_client.call_tool(
                        "hordebash_start_worker",
                        {
                            "request_id": "p-w3-stale",
                            "run": "run-1",
                            "name": "w3",
                            "brief": "blocked again",
                        },
                    )
                    self.assertTrue(stale_call.is_error)
                    self.assertEqual(
                        json.loads(stale_call.content[0].text)["code"],
                        "start_disabled",
                    )

                    # Forged session id in arguments is ignored for W1.
                    w_who = await w_client.call_tool(
                        "hordebash_whoami",
                        {"session_id": m_id, "caller_id": m_id},
                    )
                    self.assertFalse(w_who.is_error)
                    self.assertEqual(json.loads(w_who.content[0].text)["id"], w1_id)

                    w_status = await w_client.call_tool(
                        "hordebash_status",
                        {"run": "run-1", "session": m_id},
                    )
                    self.assertFalse(w_status.is_error)
                    w_status_data = json.loads(w_status.content[0].text)
                    self.assertEqual(w_status_data["root"], "W01")
                    self.assertNotIn("M01", w_status_data["sessions"])

                    # W1 cannot read M01's receipt even with forged session_id.
                    w_rec = await w_client.call_tool(
                        "hordebash_receipt",
                        {"original_request_id": "req-p1", "session_id": m_id},
                    )
                    self.assertFalse(w_rec.is_error)
                    self.assertEqual(json.loads(w_rec.content[0].text)["status"], "absent")

                    # Fenced binding is rejected with not_bound + reason='fenced'.
                    db_conn = open_fleet_store(str(self.db))
                    try:
                        fence(db_conn, w1_id)
                    finally:
                        db_conn.close()

                    w_fenced_list = await w_client.list_tools()
                    self.assertEqual(
                        [t.name for t in w_fenced_list.tools],
                        ["hordebash_whoami"],
                    )
                    w_fenced_call = await w_client.call_tool("hordebash_whoami", {})
                    self.assertTrue(w_fenced_call.is_error)
                    self.assertEqual(
                        json.loads(w_fenced_call.content[0].text),
                        {
                            "code": "not_bound",
                            "message": "binding has been fenced",
                            "details": {"reason": "fenced"},
                        },
                    )

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()

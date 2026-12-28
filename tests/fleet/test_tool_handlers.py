from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from hordebash.fleet import accounts, mail
from hordebash.fleet.identity import issue_binding
from hordebash.fleet.sessions import open_run
from hordebash.fleet.store import open_fleet_store

ROOT = Path(__file__).resolve().parents[2]


def _free_port() -> int:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _bearer_auth(secret: str):
    import httpx2

    class _BearerAuth(httpx2.Auth):
        def __init__(self, token: str) -> None:
            self._token = token

        def auth_flow(self, request):
            request.headers["Authorization"] = f"Bearer {self._token}"
            yield request

    return _BearerAuth(secret)


def _start_server(db: str, port: int) -> subprocess.Popen:
    import http.client

    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "hordebash.fleet",
            "serve",
            "--no-supervisor",
            "--db",
            db,
            "--port",
            str(port),
        ],
        cwd=ROOT,
        env={**os.environ, "PYTHONPATH": str(ROOT)},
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
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
            resp = conn.getresponse()
            resp.read()
            conn.close()
            if resp.status == 404:
                return proc
        except OSError:
            pass
        time.sleep(0.05)
    _stop_server(proc)
    raise AssertionError("server did not become ready")


def _stop_server(proc: subprocess.Popen) -> None:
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


class FleetToolHandlersHTTPTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"
        self.port = _free_port()
        self.proc = _start_server(str(self.db), self.port)
        self.addCleanup(lambda: _stop_server(self.proc))

    def _seed_run(self, run_id: str = "run-1") -> tuple[str, str]:
        conn = open_fleet_store(str(self.db))
        try:
            opened = open_run(
                conn,
                request_id=f"open-{run_id}",
                run_id=run_id,
                goal="build the feature",
                base_ref="main",
                mode="build",
                manager={
                    "name": "lead-m",
                    "backend": "claude-code",
                    "model": "claude-opus-5-6",
                    "effort": "xhigh",
                },
            )
            m_id = opened["manager"]["id"]
            _bid, m_secret = issue_binding(conn, m_id, "claude-code")
            return m_id, m_secret
        finally:
            conn.close()

    def test_end_to_end_http_plan_release_assign_report_approve(self) -> None:
        from mcp import Client

        m_id, m_secret = self._seed_run("run-e2e")
        url = f"http://127.0.0.1:{self.port}/mcp"

        async def exercise() -> None:
            async with Client(url, mode="legacy", auth=_bearer_auth(m_secret)) as m_client:
                runs_res = await m_client.call_tool("hordebash_runs", {})
                self.assertFalse(runs_res.is_error, runs_res.content)
                runs_data = json.loads(runs_res.content[0].text)
                self.assertEqual(runs_data["run_ids"], ["R01"])
                self.assertEqual(runs_data["modes"], {"R01": "build"})
                self.assertEqual(runs_data["states"], {"R01": "open"})

                p_res = await m_client.call_tool(
                    "hordebash_start_planner",
                    {
                        "request_id": "start-p1",
                        "run": "run-e2e",
                        "name": "p1",
                        "charter": "plan the work",
                        "base_ref": "main",
                    },
                )
                self.assertFalse(p_res.is_error, p_res.content)
                p_id = json.loads(p_res.content[0].text)["session"]["id"]

                w_res = await m_client.call_tool(
                    "hordebash_start_worker",
                    {
                        "request_id": "start-w1",
                        "run": "run-e2e",
                        "name": "w1",
                        "brief": "implement task",
                    },
                )
                self.assertFalse(w_res.is_error, w_res.content)
                w_id = json.loads(w_res.content[0].text)["session"]["id"]

                # Verify parent links were created automatically on start_session.
                conn = open_fleet_store(str(self.db))
                try:
                    m_links = mail.links_for(conn, m_id)
                    peers = {link["peer_id"]: link["purpose"] for link in m_links}
                    self.assertEqual(peers.get(p_id), "parent")
                    self.assertEqual(peers.get(w_id), "parent")
                    _pb, p_secret = issue_binding(conn, p_id, "codex")
                    _wb, w_secret = issue_binding(conn, w_id, "deepseek")
                finally:
                    conn.close()

                async with (
                    Client(url, mode="legacy", auth=_bearer_auth(p_secret)) as p_client,
                    Client(url, mode="legacy", auth=_bearer_auth(w_secret)) as w_client,
                ):
                    pub_res = await p_client.call_tool(
                        "hordebash_publish_plan",
                        {
                            "request_id": "pub-1",
                            "spec": "implement module X",
                            "base": "main",
                            "task_graph": [
                                {
                                    "key": "t1",
                                    "depends_on": [],
                                    "scope": "hordebash/fleet/x.py",
                                    "checks": ["unittest"],
                                }
                            ],
                            "checks": ["unittest"],
                            "integration_instructions": "merge cleanly",
                            "artifact_refs": ["art-spec-1"],
                        },
                    )
                    self.assertFalse(pub_res.is_error, pub_res.content)
                    pub_data = json.loads(pub_res.content[0].text)
                    plan_id = pub_data["plan_id"]
                    ver = str(pub_data["version"])
                    digest = pub_data["digest"]

                    p_read = await p_client.call_tool(
                        "hordebash_plan",
                        {"plan": plan_id, "version": ver},
                    )
                    self.assertFalse(p_read.is_error, p_read.content)
                    self.assertEqual(json.loads(p_read.content[0].text)["digest"], digest)

                    rel_res = await m_client.call_tool(
                        "hordebash_release_plan",
                        {
                            "request_id": "rel-1",
                            "plan": plan_id,
                            "exact_version": ver,
                            "digest": digest,
                        },
                    )
                    self.assertFalse(rel_res.is_error, rel_res.content)
                    rel_data = json.loads(rel_res.content[0].text)
                    release_id = rel_data["release"]["id"]
                    released_task_id = rel_data["tasks"][0]["id"]

                    assign_res = await p_client.call_tool(
                        "hordebash_assign",
                        {
                            "request_id": "asgn-1",
                            "released_task": released_task_id,
                            "worker": w_id,
                            "workspace_ref": "wt/t1",
                        },
                    )
                    self.assertFalse(assign_res.is_error, assign_res.content)
                    asgn_id = json.loads(assign_res.content[0].text)["assignment"]["id"]

                    w_asgn = await w_client.call_tool(
                        "hordebash_assignment",
                        {"assignment": asgn_id},
                    )
                    self.assertFalse(w_asgn.is_error, w_asgn.content)
                    self.assertEqual(
                        json.loads(w_asgn.content[0].text)["task"]["task_key"],
                        "t1",
                    )

                    rep_res = await w_client.call_tool(
                        "hordebash_report",
                        {
                            "request_id": "rep-1",
                            "assignment": asgn_id,
                            "round": 1,
                            "release": release_id,
                            "exact_output_refs": ["out/x.py"],
                            "checks": [{"name": "unittest", "ok": True}],
                            "limitations": "none",
                        },
                    )
                    self.assertFalse(rep_res.is_error, rep_res.content)
                    rep_data = json.loads(rep_res.content[0].text)
                    report_id = rep_data["report"]["id"]
                    report_digest = rep_data["digest"]

                    # W calling hordebash_approve_result -> forbidden.
                    w_app = await w_client.call_tool(
                        "hordebash_approve_result",
                        {
                            "request_id": "w-app-1",
                            "release": release_id,
                            "digest": digest,
                            "report_manifest": [
                                {"report_id": report_id, "digest": report_digest}
                            ],
                            "combined_candidate_digest": "cand-1",
                            "checks": ["unittest"],
                            "verdict": "approved",
                        },
                    )
                    self.assertTrue(w_app.is_error)
                    self.assertEqual(json.loads(w_app.content[0].text)["code"], "forbidden")

                    # P drains inbox notice and approves the combined result.
                    inbox_res = await p_client.call_tool(
                        "hordebash_inbox_next",
                        {"request_id": "p-inbox-1"},
                    )
                    self.assertFalse(inbox_res.is_error, inbox_res.content)
                    inbox_data = json.loads(inbox_res.content[0].text)
                    msg_ids = [m["id"] for m in inbox_data["messages"]]
                    self.assertEqual(len(msg_ids), 1)

                    ack_res = await p_client.call_tool(
                        "hordebash_inbox_ack",
                        {
                            "request_id": "p-ack-1",
                            "claim": inbox_data["claim"],
                            "ids": msg_ids,
                            "dispositions": {msg_ids[0]: "reviewed"},
                        },
                    )
                    self.assertFalse(ack_res.is_error, ack_res.content)

                    app_res = await p_client.call_tool(
                        "hordebash_approve_result",
                        {
                            "request_id": "p-app-1",
                            "release": release_id,
                            "digest": digest,
                            "report_manifest": [
                                {"report_id": report_id, "digest": report_digest}
                            ],
                            "combined_candidate_digest": "cand-1",
                            "checks": ["unittest"],
                            "verdict": "approved",
                        },
                    )
                    self.assertFalse(app_res.is_error, app_res.content)
                    app_data = json.loads(app_res.content[0].text)
                    self.assertEqual(app_data["closed_result"]["verdict"], "approved")
                    self.assertEqual(len(app_data["terminal_task_ids"]), 1)

                    fin_res = await p_client.call_tool(
                        "hordebash_finish",
                        {"request_id": "p-fin-1", "summary": "plan built and approved", "output_refs": ["out/a.md"]},
                    )
                    self.assertFalse(fin_res.is_error, fin_res.content)
                    conn = open_fleet_store(str(self.db))
                    try:
                        states = dict(conn.execute("SELECT id, state FROM sessions WHERE id IN (?, ?)", (p_id, w_id)).fetchall())
                        self.assertEqual(states, {p_id: "completed", w_id: "completed"})
                        body = conn.execute("SELECT body FROM messages WHERE recipient_id = ? AND body LIKE 'Finished.%'", (m_id,)).fetchone()
                        self.assertIn("out/a.md", body[0])
                    finally:
                        conn.close()

        asyncio.run(exercise())

    def test_mail_wait_thread_ask_answer_and_run_control_http(self) -> None:
        from mcp import Client

        m_id, m_secret = self._seed_run("run-mail")
        url = f"http://127.0.0.1:{self.port}/mcp"

        async def exercise() -> None:
            async with Client(url, mode="legacy", auth=_bearer_auth(m_secret)) as m_client:
                p_res = await m_client.call_tool(
                    "hordebash_start_planner",
                    {
                        "request_id": "start-p",
                        "run": "run-mail",
                        "name": "p1",
                        "charter": "plan",
                        "base_ref": "main",
                    },
                )
                self.assertFalse(p_res.is_error, p_res.content)
                p_id = json.loads(p_res.content[0].text)["session"]["id"]

                conn = open_fleet_store(str(self.db))
                try:
                    links = mail.links_for(conn, p_id)
                    parent_link = next(l for l in links if l["purpose"] == "parent")
                    link_id = parent_link["id"]
                    _pb, p_secret = issue_binding(conn, p_id, "codex")
                finally:
                    conn.close()

                # Switch run mode to plan and back to build via hordebash_run_control.
                rc1 = await m_client.call_tool(
                    "hordebash_run_control",
                    {
                        "request_id": "rc-1",
                        "run": "run-mail",
                        "action": "plan",
                        "reason": "plan first",
                        "revision": 1,
                    },
                )
                self.assertFalse(rc1.is_error, rc1.content)
                self.assertEqual(json.loads(rc1.content[0].text)["mode"], "plan")

                rc2 = await m_client.call_tool(
                    "hordebash_run_control",
                    {
                        "request_id": "rc-2",
                        "run": "run-mail",
                        "action": "build",
                        "reason": "ready to build",
                        "revision": 2,
                    },
                )
                self.assertFalse(rc2.is_error, rc2.content)
                self.assertEqual(json.loads(rc2.content[0].text)["mode"], "build")

                async with Client(url, mode="legacy", auth=_bearer_auth(p_secret)) as p_client:
                    wait_empty = await p_client.call_tool(
                        "hordebash_wait",
                        {"observed_generation": 0, "timeout": 0},
                    )
                    self.assertFalse(wait_empty.is_error, wait_empty.content)
                    self.assertFalse(json.loads(wait_empty.content[0].text)["ready"])

                    send_res = await m_client.call_tool(
                        "hordebash_send",
                        {
                            "request_id": "send-1",
                            "link": link_id,
                            "body": "start planning",
                        },
                    )
                    self.assertFalse(send_res.is_error, send_res.content)

                    wait_ready = await p_client.call_tool(
                        "hordebash_wait",
                        {"observed_generation": 0, "timeout": 1},
                    )
                    self.assertFalse(wait_ready.is_error, wait_ready.content)
                    self.assertTrue(json.loads(wait_ready.content[0].text)["ready"])

                    thread_res = await p_client.call_tool(
                        "hordebash_thread",
                        {"link": link_id},
                    )
                    self.assertFalse(thread_res.is_error, thread_res.content)
                    self.assertEqual(len(json.loads(thread_res.content[0].text)["messages"]), 1)

                    ask_res = await p_client.call_tool(
                        "hordebash_ask",
                        {
                            "request_id": "ask-1",
                            "link": link_id,
                            "subject_ref": "spec",
                            "question": "should we target py312?",
                        },
                    )
                    self.assertFalse(ask_res.is_error, ask_res.content)
                    q_id = json.loads(ask_res.content[0].text)["open_question"]["id"]

                    ans_res = await m_client.call_tool(
                        "hordebash_answer",
                        {
                            "request_id": "ans-1",
                            "question": q_id,
                            "reply": "yes, py312",
                        },
                    )
                    self.assertFalse(ans_res.is_error, ans_res.content)
                    self.assertEqual(
                        json.loads(ans_res.content[0].text)["disposition"],
                        "answered",
                    )

        asyncio.run(exercise())

    def test_accounts_model_question_open_run_artifact_and_session_control_http(self) -> None:
        from mcp import Client

        m_id, m_secret = self._seed_run("run-ctrl")

        # Seed an account, sample, and bench.
        conn = open_fleet_store(str(self.db))
        try:
            accounts.sync_inventory(
                conn,
                SimpleNamespace(
                    accounts=[
                        SimpleNamespace(
                            ref="codex-acct-1",
                            alias="X01",
                            provider="codex",
                            home="/home/secret/codex-x01",
                            selector=None,
                            order=1,
                            models=("gpt-6.3-astra",),
                        )
                    ]
                ),
            )
            now_dt = datetime.now(timezone.utc)
            future = (now_dt + timedelta(minutes=30)).isoformat()
            accounts.record_sample(
                conn,
                account_ref="codex-acct-1",
                scope="5h",
                used_fraction=0.75,
                reset_at=future,
                source="codex_rpc",
                observed_at=now_dt,
            )
            accounts.record_limit(
                conn,
                account_ref="codex-acct-1",
                event_id="limit-evt-1",
                payload={"type": "error", "message": "You've hit your usage limit. Try again later."},
                backend="codex",
                now=now_dt,
                scope="5h",
                model="gpt-6.3-astra",
            )
        finally:
            conn.close()

        url = f"http://127.0.0.1:{self.port}/mcp"

        async def exercise() -> None:
            async with Client(url, mode="legacy", auth=_bearer_auth(m_secret)) as m_client:
                open_res = await m_client.call_tool(
                    "hordebash_open_run",
                    {
                        "request_id": "open-2",
                        "run": "run-2",
                        "goal": "g",
                        "base_ref": "main",
                        "mode": "build",
                    },
                )
                self.assertTrue(open_res.is_error)
                self.assertEqual(json.loads(open_res.content[0].text)["code"], "forbidden")

                art_res = await m_client.call_tool(
                    "hordebash_artifact",
                    {"artifact_ref": "art-1"},
                )
                self.assertTrue(art_res.is_error)
                self.assertEqual(json.loads(art_res.content[0].text)["code"], "invalid_argument")

                acct_res = await m_client.call_tool("hordebash_accounts", {})
                self.assertFalse(acct_res.is_error, acct_res.content)
                acct_text = acct_res.content[0].text
                self.assertNotIn("/home/secret/codex-x01", acct_text)
                self.assertNotIn("codex-acct-1", acct_text)
                acct_data = json.loads(acct_text)
                self.assertEqual(acct_data["safe_aliases"][0]["alias"], "X01")
                self.assertIn("X01", acct_data["bench"])
                self.assertIsNotNone(acct_data["next_reset"])

                # Trigger failed start and record/read owner question.
                bad_start = await m_client.call_tool(
                    "hordebash_start_worker",
                    {
                        "request_id": "bad-w",
                        "run": "run-ctrl",
                        "name": "w-bad",
                        "brief": "fail",
                        "model": "nonexistent-model",
                    },
                )
                self.assertTrue(bad_start.is_error)
                self.assertEqual(
                    json.loads(bad_start.content[0].text)["code"],
                    "model_unavailable",
                )

                conn = open_fleet_store(str(self.db))
                try:
                    row = conn.execute(
                        "SELECT id FROM starts WHERE request_id = 'bad-w'"
                    ).fetchone()
                    self.assertIsNotNone(row)
                    start_id = str(row[0])
                finally:
                    conn.close()

                mq_res = await m_client.call_tool(
                    "hordebash_model_question",
                    {"request_id": "mq-1", "pending_start": start_id},
                )
                self.assertFalse(mq_res.is_error, mq_res.content)
                mq_data = json.loads(mq_res.content[0].text)
                self.assertEqual(mq_data["outstanding_question"]["state"], "open")
                self.assertIn("nonexistent-model", mq_data["outstanding_question"]["text"])

                mq_forb = await m_client.call_tool(
                    "hordebash_model_question",
                    {
                        "request_id": "mq-2",
                        "pending_start": start_id,
                        "owner_reply_ref": "forged",
                    },
                )
                self.assertTrue(mq_forb.is_error)
                self.assertEqual(json.loads(mq_forb.content[0].text)["code"], "forbidden")

                # Start planner, bind, then stop via hordebash_session_control.
                p_res = await m_client.call_tool(
                    "hordebash_start_planner",
                    {
                        "request_id": "start-p-ctrl",
                        "run": "run-ctrl",
                        "name": "p-ctrl",
                        "charter": "plan",
                        "base_ref": "main",
                    },
                )
                self.assertFalse(p_res.is_error, p_res.content)
                p_id = json.loads(p_res.content[0].text)["session"]["id"]

                conn = open_fleet_store(str(self.db))
                try:
                    _pb, p_secret = issue_binding(conn, p_id, "codex")
                finally:
                    conn.close()

                resume_res = await m_client.call_tool(
                    "hordebash_session_control",
                    {
                        "request_id": "sc-resume",
                        "session": p_id,
                        "generation": 1,
                        "action": "resume",
                        "reason_code": "owner_stop",
                    },
                )
                self.assertTrue(resume_res.is_error)
                self.assertEqual(json.loads(resume_res.content[0].text)["code"], "closed")

                stop_res = await m_client.call_tool(
                    "hordebash_session_control",
                    {
                        "request_id": "sc-stop",
                        "session": p_id,
                        "generation": 1,
                        "action": "stop",
                        "reason_code": "owner_stop",
                    },
                )
                self.assertFalse(stop_res.is_error, stop_res.content)
                stop_data = json.loads(stop_res.content[0].text)
                self.assertEqual(stop_data["observed_state"], "stopped")

                async with Client(url, mode="legacy", auth=_bearer_auth(p_secret)) as p_client:
                    fenced_who = await p_client.call_tool("hordebash_whoami", {})
                    self.assertTrue(fenced_who.is_error)
                    self.assertEqual(
                        json.loads(fenced_who.content[0].text)["details"],
                        {"reason": "fenced"},
                    )

        asyncio.run(exercise())

    def test_request_changes_http(self) -> None:
        from mcp import Client

        _m_id, m_secret = self._seed_run("run-rev")
        url = f"http://127.0.0.1:{self.port}/mcp"

        async def exercise() -> None:
            async with Client(url, mode="legacy", auth=_bearer_auth(m_secret)) as m_client:
                p_res = await m_client.call_tool(
                    "hordebash_start_planner",
                    {
                        "request_id": "start-p",
                        "run": "run-rev",
                        "name": "p1",
                        "charter": "plan",
                        "base_ref": "main",
                    },
                )
                p_id = json.loads(p_res.content[0].text)["session"]["id"]
                w_res = await m_client.call_tool(
                    "hordebash_start_worker",
                    {
                        "request_id": "start-w",
                        "run": "run-rev",
                        "name": "w1",
                        "brief": "work",
                    },
                )
                w_id = json.loads(w_res.content[0].text)["session"]["id"]

                conn = open_fleet_store(str(self.db))
                try:
                    _pb, p_secret = issue_binding(conn, p_id, "codex")
                    _wb, w_secret = issue_binding(conn, w_id, "deepseek")
                finally:
                    conn.close()

                async with (
                    Client(url, mode="legacy", auth=_bearer_auth(p_secret)) as p_client,
                    Client(url, mode="legacy", auth=_bearer_auth(w_secret)) as w_client,
                ):
                    pub = json.loads(
                        (
                            await p_client.call_tool(
                                "hordebash_publish_plan",
                                {
                                    "request_id": "pub-rev",
                                    "spec": "spec",
                                    "base": "main",
                                    "task_graph": [
                                        {
                                            "key": "t1",
                                            "depends_on": [],
                                            "scope": "hordebash/fleet/x.py",
                                            "checks": ["unittest"],
                                        }
                                    ],
                                    "checks": ["unittest"],
                                    "integration_instructions": "merge",
                                    "artifact_refs": ["art-1"],
                                },
                            )
                        ).content[0].text
                    )
                    rel = json.loads(
                        (
                            await m_client.call_tool(
                                "hordebash_release_plan",
                                {
                                    "request_id": "rel-rev",
                                    "plan": pub["plan_id"],
                                    "exact_version": str(pub["version"]),
                                    "digest": pub["digest"],
                                },
                            )
                        ).content[0].text
                    )
                    asgn = json.loads(
                        (
                            await p_client.call_tool(
                                "hordebash_assign",
                                {
                                    "request_id": "asgn-rev",
                                    "released_task": rel["tasks"][0]["id"],
                                    "worker": w_id,
                                    "workspace_ref": "wt/t1",
                                },
                            )
                        ).content[0].text
                    )
                    rep1 = json.loads(
                        (
                            await w_client.call_tool(
                                "hordebash_report",
                                {
                                    "request_id": "rep-r1",
                                    "assignment": asgn["assignment"]["id"],
                                    "round": 1,
                                    "release": rel["release"]["id"],
                                    "exact_output_refs": ["out/v1"],
                                    "checks": ["unittest"],
                                    "limitations": "none",
                                },
                            )
                        ).content[0].text
                    )
                    rc_res = await p_client.call_tool(
                        "hordebash_request_changes",
                        {
                            "request_id": "chg-1",
                            "report_ids": [rep1["report"]["id"]],
                            "findings": "missing edge test",
                            "criteria": "add test",
                        },
                    )
                    self.assertFalse(rc_res.is_error, rc_res.content)
                    rc_data = json.loads(rc_res.content[0].text)
                    self.assertEqual(rc_data["affected_task_rounds"][0]["round"], 2)

        asyncio.run(exercise())


if __name__ == "__main__":
    unittest.main()

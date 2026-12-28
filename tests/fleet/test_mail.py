from __future__ import annotations

import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hordebash.fleet.errors import (
    CLAIM_EXPIRED,
    CLOSED,
    FORBIDDEN,
    IDEMPOTENCY_CONFLICT,
    INVALID_ARGUMENT,
    NOT_BOUND,
    FleetError,
)
from hordebash.fleet.mail import (
    answer,
    ask,
    ensure_link,
    inbox_ack,
    inbox_next,
    links_for,
    mark_hint_sent,
    pending_hints,
    send,
    thread,
    wait,
    wait_ready,
)
from hordebash.fleet.sessions import open_run, start_session
from hordebash.fleet.store import open_fleet_store

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


class MailTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.db_path = Path(self._tmp.name) / "fleet" / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

    def _setup_run(self, run_id: str = "run-1") -> tuple[str, str, str, str]:
        opened = open_run(
            self.conn,
            request_id=f"open-{run_id}",
            run_id=run_id,
            goal="test mail",
            base_ref="main",
            mode="build",
            manager=dict(MANAGER_SPEC),
        )
        mgr_id = opened["manager"]["id"]
        p1 = start_session(
            self.conn,
            caller_id=mgr_id,
            request_id=f"start-p1-{run_id}",
            run_id=run_id,
            role="planner",
            name="planner-1",
            brief="plan",
            can_start=True,
        )["session"]["id"]
        w1 = start_session(
            self.conn,
            caller_id=mgr_id,
            request_id=f"start-w1-{run_id}",
            run_id=run_id,
            role="worker",
            name="worker-1",
            brief="build 1",
        )["session"]["id"]
        w2 = start_session(
            self.conn,
            caller_id=mgr_id,
            request_id=f"start-w2-{run_id}",
            run_id=run_id,
            role="worker",
            name="worker-2",
            brief="build 2",
        )["session"]["id"]
        return mgr_id, p1, w1, w2

    def test_ensure_link_idempotent_unordered_and_links_for(self):
        mgr_id, p1, w1, w2 = self._setup_run()

        link1 = ensure_link(self.conn, "run-1", p1, w1, "review")
        link2 = ensure_link(self.conn, "run-1", w1, p1, "review")
        self.assertEqual(link1["id"], link2["id"])
        self.assertEqual(link1["a_session_id"], min(p1, w1))
        self.assertEqual(link1["b_session_id"], max(p1, w1))

        # Distinct purpose creates a distinct link on the same pair.
        link_parent = ensure_link(self.conn, "run-1", p1, w1, "parent")
        self.assertNotEqual(link_parent["id"], link1["id"])

        ensure_link(self.conn, "run-1", mgr_id, p1, "publication")
        ensure_link(self.conn, "run-1", w2, mgr_id, "escalation")

        p1_links = links_for(self.conn, p1)
        self.assertEqual(len(p1_links), 3)
        self.assertEqual({item["purpose"] for item in p1_links}, {"review", "parent", "publication"})
        for item in p1_links:
            if item["purpose"] == "publication":
                self.assertEqual(item["peer_id"], mgr_id)
            else:
                self.assertEqual(item["peer_id"], w1)

        with self.assertRaises(FleetError) as ctx:
            ensure_link(self.conn, "run-1", w1, w1, "review")
        self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)

        # Cross-run link is forbidden.
        mgr2, _, w_other, _ = self._setup_run(run_id="run-2")
        with self.assertRaises(FleetError) as ctx:
            ensure_link(self.conn, "run-1", p1, w_other, "review")
        self.assertEqual(ctx.exception.code, FORBIDDEN)
        self.assertTrue(mgr2)

    def test_lose_a_hint_keeps_hint_pending_and_mail_available(self):
        mgr_id, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        sent = send(
            self.conn,
            caller_id=p1,
            request_id="send-1",
            link_id=link["id"],
            body="start task 1",
        )
        self.assertEqual(sent["queued_wake"]["generation"], 1)
        self.assertTrue(sent["queued_wake"]["hint_pending"])

        # Hint is immediately due before any send attempt.
        due = pending_hints(self.conn, grace_seconds=30)
        self.assertEqual([d["session_id"] for d in due], [w1])

        # Suppose wake delivery sends a hint and marks it sent, then the hint is lost in transit.
        marked = mark_hint_sent(self.conn, w1)
        self.assertTrue(marked["hint_pending"])
        self.assertIsNotNone(marked["last_hint_at"])

        # Coalesced within the grace interval.
        self.assertEqual(pending_hints(self.conn, grace_seconds=30), [])

        # Simulate grace interval elapsed: hint is still pending and reissued.
        past = (datetime.now(timezone.utc) - timedelta(seconds=45)).isoformat()
        self.conn.execute(
            "UPDATE recipient_state SET last_hint_at = ? WHERE session_id = ?",
            (past, w1),
        )
        self.conn.commit()
        due_again = pending_hints(self.conn, grace_seconds=30)
        self.assertEqual([d["session_id"] for d in due_again], [w1])

        # Mail remained available the whole time.
        ready = wait_ready(self.conn, caller_id=w1, observed_generation=0)
        self.assertTrue(ready["ready"])
        self.assertEqual(ready["status"], "ready")
        self.assertEqual(ready["available"], 1)

        claimed = inbox_next(self.conn, caller_id=w1, request_id="claim-1")
        self.assertEqual(len(claimed["messages"]), 1)
        self.assertEqual(claimed["messages"][0]["id"], sent["message"]["id"])
        # Claim token is random and only its hash is stored in claims.
        stored_hash = self.conn.execute(
            "SELECT token_hash FROM claims WHERE recipient_id = ?",
            (w1,),
        ).fetchone()[0]
        self.assertNotEqual(stored_hash, claimed["claim"])
        self.assertEqual(
            stored_hash,
            hashlib.sha256(claimed["claim"].encode("utf-8")).hexdigest(),
        )
        self.assertEqual(pending_hints(self.conn, grace_seconds=0), [])
        self.assertTrue(mgr_id)

    def test_expire_half_a_claim_returns_expired_items_not_live_ones(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        m1 = send(self.conn, caller_id=p1, request_id="s1", link_id=link["id"], body="msg 1")["message"]
        m2 = send(self.conn, caller_id=p1, request_id="s2", link_id=link["id"], body="msg 2")["message"]
        c1 = inbox_next(self.conn, caller_id=w1, request_id="c1", limit=1, claim_seconds=60)
        c2 = inbox_next(self.conn, caller_id=w1, request_id="c2", limit=1, claim_seconds=600)
        self.assertEqual([m["id"] for m in c1["messages"]], [m1["id"]])
        self.assertEqual([m["id"] for m in c2["messages"]], [m2["id"]])

        # Expire only the first claim, leaving the second claim live.
        c1_hash = hashlib.sha256(c1["claim"].encode("utf-8")).hexdigest()
        expired_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
        self.conn.execute(
            "UPDATE claims SET expires_at = ? WHERE token_hash = ?",
            (expired_at, c1_hash),
        )
        self.conn.commit()

        # Acking the expired claim must fail with CLAIM_EXPIRED.
        with self.assertRaises(FleetError) as ctx:
            inbox_ack(
                self.conn,
                caller_id=w1,
                request_id="ack-expired",
                claim_token=c1["claim"],
                ids=[m1["id"]],
                dispositions={m1["id"]: "done"},
            )
        self.assertEqual(ctx.exception.code, CLAIM_EXPIRED)

        # Next inbox_next returns m1 (expired) and does NOT return m2 (still live).
        c3 = inbox_next(self.conn, caller_id=w1, request_id="c3", limit=10)
        self.assertEqual([m["id"] for m in c3["messages"]], [m1["id"]])
        self.assertFalse(c3["more"])

        # Both live claims can be acknowledged cleanly.
        ack2 = inbox_ack(
            self.conn,
            caller_id=w1,
            request_id="ack-2",
            claim_token=c2["claim"],
            ids=[m2["id"]],
            dispositions={m2["id"]: "done"},
        )
        self.assertEqual(ack2["handled_ids"], [m2["id"]])
        self.assertEqual(ack2["remaining_count"], 1)

        ack3 = inbox_ack(
            self.conn,
            caller_id=w1,
            request_id="ack-3",
            claim_token=c3["claim"],
            ids=[m1["id"]],
            dispositions={m1["id"]: "done"},
        )
        self.assertEqual(ack3["handled_ids"], [m1["id"]])
        self.assertEqual(ack3["remaining_count"], 0)

    def test_mail_added_while_arming_wait_is_seen(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        before = wait_ready(self.conn, caller_id=w1, observed_generation=0)
        self.assertFalse(before["ready"])
        self.assertEqual(before["status"], "timeout")
        self.assertEqual(before["available"], 0)
        self.assertEqual(before["generation"], 0)

        # Another writer adds mail while caller is about to arm wait with observed_generation=0.
        other_conn = open_fleet_store(str(self.db_path))
        self.addCleanup(other_conn.close)
        send(
            other_conn,
            caller_id=p1,
            request_id="race-send",
            link_id=link["id"],
            body="arrived while arming",
        )

        armed = wait_ready(self.conn, caller_id=w1, observed_generation=before["generation"])
        self.assertTrue(armed["ready"])
        self.assertEqual(armed["status"], "ready")
        self.assertEqual(armed["available"], 1)
        self.assertEqual(armed["generation"], 1)

        # Blocking wait helper returns immediately when already ready and times out when quiet.
        res_ready = wait(
            lambda: open_fleet_store(str(self.db_path)),
            caller_id=w1,
            observed_generation=0,
            timeout=2,
            poll_interval=0.05,
        )
        self.assertTrue(res_ready["ready"])

        # Claim and ack all mail; now waiting with current generation times out cleanly.
        c = inbox_next(self.conn, caller_id=w1, request_id="c-drain")
        mid = c["messages"][0]["id"]
        ack = inbox_ack(
            self.conn,
            caller_id=w1,
            request_id="ack-drain",
            claim_token=c["claim"],
            ids=[mid],
            dispositions={mid: "done"},
        )
        res_timeout = wait(
            lambda: open_fleet_store(str(self.db_path)),
            caller_id=w1,
            observed_generation=ack["generation"],
            timeout=0.05,
            poll_interval=0.01,
        )
        self.assertFalse(res_timeout["ready"])
        self.assertTrue(res_timeout["timed_out"])

    def test_concurrent_inbox_next_never_claims_same_message(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        total = 12
        sent_ids = [
            send(
                self.conn,
                caller_id=p1,
                request_id=f"bulk-{i}",
                link_id=link["id"],
                body=f"item {i}",
            )["message"]["id"]
            for i in range(total)
        ]

        barrier = threading.Barrier(2)
        claimed_by_thread: list[list[str]] = [[], []]
        errors: list[BaseException] = []

        def worker_claim(slot: int, batch_prefix: str) -> None:
            t_conn = open_fleet_store(str(self.db_path))
            try:
                barrier.wait(timeout=5)
                for step in range(total):
                    res = inbox_next(
                        t_conn,
                        caller_id=w1,
                        request_id=f"{batch_prefix}-{step}",
                        limit=2,
                    )
                    if not res["messages"]:
                        break
                    claimed_by_thread[slot].extend(m["id"] for m in res["messages"])
            except BaseException as exc:  # pragma: no cover - assertion below checks empty
                errors.append(exc)
            finally:
                t_conn.close()

        t1 = threading.Thread(target=worker_claim, args=(0, "t1"))
        t2 = threading.Thread(target=worker_claim, args=(1, "t2"))
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)

        self.assertEqual(errors, [])
        all_claimed = claimed_by_thread[0] + claimed_by_thread[1]
        self.assertEqual(len(all_claimed), len(set(all_claimed)))
        self.assertEqual(set(all_claimed), set(sent_ids))
        self.assertEqual(set(claimed_by_thread[0]) & set(claimed_by_thread[1]), set())

    def test_reply_marks_answered_message_handled(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        q_msg = send(
            self.conn,
            caller_id=p1,
            request_id="ask-p1",
            link_id=link["id"],
            body="please check module A",
        )["message"]

        reply_res = send(
            self.conn,
            caller_id=w1,
            request_id="reply-w1",
            link_id=link["id"],
            body="checked module A",
            reply_id=q_msg["id"],
        )
        self.assertEqual(reply_res["consumed_id"], q_msg["id"])

        row = self.conn.execute(
            "SELECT handled_at, disposition FROM messages WHERE id = ?",
            (q_msg["id"],),
        ).fetchone()
        self.assertIsNotNone(row[0])
        self.assertEqual(row[1], "replied")

        # Handled message no longer appears in inbox_next or wait_ready.
        w1_wait = wait_ready(self.conn, caller_id=w1, observed_generation=1)
        self.assertFalse(w1_wait["ready"])
        self.assertEqual(inbox_next(self.conn, caller_id=w1, request_id="empty")["messages"], [])

        # Cannot reply on behalf of a message addressed to someone else.
        with self.assertRaises(FleetError) as ctx:
            send(
                self.conn,
                caller_id=w1,
                request_id="reply-wrong",
                link_id=link["id"],
                body="trying to consume own outgoing",
                reply_id=reply_res["message"]["id"],
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

    def test_credential_looking_body_rejected_without_logging(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        bad_bodies = [
            "key is sk-abcdefghijklmnop1234",
            "jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiIxMjMifQ.sig",
            "-----BEGIN RSA PRIVATE KEY-----\nMIIE...\n-----END RSA PRIVATE KEY-----",
            "login at https://auth.example.com/callback?code=secret123",
            "visit http://localhost:8080/oauth?foo=1&token=mysecrettoken",
        ]
        for idx, body in enumerate(bad_bodies):
            with self.assertRaises(FleetError) as ctx:
                send(
                    self.conn,
                    caller_id=p1,
                    request_id=f"bad-body-{idx}",
                    link_id=link["id"],
                    body=body,
                )
            self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)
            self.assertNotIn("sk-", ctx.exception.message)
            self.assertNotIn("eyJ", ctx.exception.message)
            self.assertNotIn("PRIVATE KEY", ctx.exception.message)
            self.assertNotIn("secret", ctx.exception.message)

        # Also rejected in ask and answer.
        with self.assertRaises(FleetError) as ctx:
            ask(
                self.conn,
                caller_id=w1,
                request_id="bad-ask",
                link_id=link["id"],
                subject_ref="task-1",
                question="use sk-abcdefghijklmnop1234?",
            )
        self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 0)

    def test_non_endpoint_send_and_thread_forbidden(self):
        _, p1, w1, w2 = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        with self.assertRaises(FleetError) as ctx:
            send(
                self.conn,
                caller_id=w2,
                request_id="non-endpoint",
                link_id=link["id"],
                body="intruding message",
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)
        self.assertEqual(ctx.exception.message, "forbidden")

        with self.assertRaises(FleetError) as ctx:
            thread(self.conn, caller_id=w2, link_id=link["id"])
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        with self.assertRaises(FleetError) as ctx:
            send(
                self.conn,
                caller_id="unknown-session",
                request_id="unbound",
                link_id=link["id"],
                body="hello",
            )
        self.assertEqual(ctx.exception.code, NOT_BOUND)

    def test_receipts_replay_and_conflict(self):
        _, p1, w1, _ = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        s1 = send(
            self.conn,
            caller_id=p1,
            request_id="req-send",
            link_id=link["id"],
            body="hello worker",
        )
        s2 = send(
            self.conn,
            caller_id=p1,
            request_id="req-send",
            link_id=link["id"],
            body="hello worker",
        )
        self.assertEqual(s1, s2)
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0], 1)

        with self.assertRaises(FleetError) as ctx:
            send(
                self.conn,
                caller_id=p1,
                request_id="req-send",
                link_id=link["id"],
                body="changed body",
            )
        self.assertEqual(ctx.exception.code, IDEMPOTENCY_CONFLICT)

        c1 = inbox_next(self.conn, caller_id=w1, request_id="req-claim")
        c2 = inbox_next(self.conn, caller_id=w1, request_id="req-claim")
        self.assertEqual(c1, c2)

        mid = c1["messages"][0]["id"]
        a1 = inbox_ack(
            self.conn,
            caller_id=w1,
            request_id="req-ack",
            claim_token=c1["claim"],
            ids=[mid],
            dispositions={mid: "done"},
        )
        a2 = inbox_ack(
            self.conn,
            caller_id=w1,
            request_id="req-ack",
            claim_token=c1["claim"],
            ids=[mid],
            dispositions={mid: "done"},
        )
        self.assertEqual(a1, a2)

    def test_priority_ordering_ask_answer_and_thread(self):
        _, p1, w1, w2 = self._setup_run()
        link = ensure_link(self.conn, "run-1", p1, w1, "review")

        m_norm1 = send(self.conn, caller_id=p1, request_id="n1", link_id=link["id"], body="normal 1")["message"]
        q = ask(
            self.conn,
            caller_id=p1,
            request_id="q1",
            link_id=link["id"],
            subject_ref="task-2",
            question="which base branch?",
            affected_task_refs=["T1", "T2"],
        )
        m_norm2 = send(self.conn, caller_id=p1, request_id="n2", link_id=link["id"], body="normal 2")["message"]
        m_cancel = send(
            self.conn,
            caller_id=p1,
            request_id="c-msg",
            link_id=link["id"],
            body="cancel old task",
            kind="cancellation",
        )["message"]

        # Priority order: cancellation first, then question/answer, then normal oldest-first.
        batch = inbox_next(self.conn, caller_id=w1, request_id="prio-claim", limit=10)
        self.assertEqual(
            [m["id"] for m in batch["messages"]],
            [m_cancel["id"], q["open_question"]["message_id"], m_norm1["id"], m_norm2["id"]],
        )

        # Non-addressee cannot answer.
        with self.assertRaises(FleetError) as ctx:
            answer(
                self.conn,
                caller_id=w2,
                request_id="ans-bad",
                question_id=q["open_question"]["id"],
                reply="forbidden",
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Asker cannot answer own question.
        with self.assertRaises(FleetError) as ctx:
            answer(
                self.conn,
                caller_id=p1,
                request_id="ans-self",
                question_id=q["open_question"]["id"],
                reply="self",
            )
        self.assertEqual(ctx.exception.code, FORBIDDEN)

        # Addressee answers: closes question, marks question msg handled, wakes asker.
        ans = answer(
            self.conn,
            caller_id=w1,
            request_id="ans-ok",
            question_id=q["open_question"]["id"],
            reply="use fleet/integration",
            revision=1,
            plan_revision_required=True,
        )
        self.assertEqual(ans["disposition"], "answered")
        self.assertTrue(ans["plan_revision_required"])
        self.assertEqual(ans["queued_wake"]["recipient_id"], p1)
        self.assertEqual(ans["queued_wake"]["generation"], 1)

        q_row = self.conn.execute(
            "SELECT state, answer_message_id, plan_revision_required, revision FROM questions WHERE id = ?",
            (q["open_question"]["id"],),
        ).fetchone()
        self.assertEqual(q_row[0], "answered")
        self.assertEqual(q_row[1], ans["delivered_answer"]["message_id"])
        self.assertEqual(q_row[2], 1)
        self.assertEqual(q_row[3], 2)

        # Answering an already answered question fails with CLOSED.
        with self.assertRaises(FleetError) as ctx:
            answer(
                self.conn,
                caller_id=w1,
                request_id="ans-again",
                question_id=q["open_question"]["id"],
                reply="second answer",
            )
        self.assertEqual(ctx.exception.code, CLOSED)

        # Events contain only typed fields (no free text from question/reply).
        events = self.conn.execute(
            "SELECT action, subjects, data FROM events WHERE action IN ('question_asked', 'question_answered') ORDER BY seq ASC"
        ).fetchall()
        self.assertEqual([e[0] for e in events], ["question_asked", "question_answered"])
        self.assertEqual(json.loads(events[0][1]), ["P01", "W01"])
        self.assertEqual(json.loads(events[1][1]), ["W01", "P01"])
        for _a, _s, data_json in events:
            self.assertNotIn("which base branch?", data_json)
            self.assertNotIn("use fleet/integration", data_json)

        # Thread returns chronological messages without claiming or mutating.
        p1_before = wait_ready(self.conn, caller_id=p1, observed_generation=0)
        t_page = thread(self.conn, caller_id=p1, link_id=link["id"], limit=3)
        self.assertEqual(len(t_page["messages"]), 3)
        self.assertTrue(t_page["more"])
        self.assertEqual(t_page["messages"][-1]["id"], ans["delivered_answer"]["message_id"])

        t_prev = thread(self.conn, caller_id=p1, link_id=link["id"], before=t_page["next_cursor"], limit=3)
        self.assertEqual(len(t_prev["messages"]), 2)
        self.assertFalse(t_prev["more"])
        self.assertEqual(t_prev["dispositions"][q["open_question"]["message_id"]], "answered")

        # Reading thread did not claim p1's answer message.
        p1_after = wait_ready(self.conn, caller_id=p1, observed_generation=0)
        self.assertEqual(p1_after["available"], p1_before["available"])


if __name__ == "__main__":
    unittest.main()

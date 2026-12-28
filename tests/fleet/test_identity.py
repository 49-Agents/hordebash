from __future__ import annotations

import base64
import hashlib
import os
import stat
import tempfile
import unittest
from pathlib import Path

from hordebash.fleet.errors import CLOSED, INVALID_ARGUMENT, NOT_BOUND, FleetError
from hordebash.fleet.identity import fence, issue_binding, resolve, write_secret_file
from hordebash.fleet.sessions import open_run, start_session
from hordebash.fleet.store import open_fleet_store

MANAGER_SPEC = {
    "name": "lead-manager",
    "backend": "claude-code",
    "model": "claude-opus-5-6",
    "effort": "xhigh",
}


class IdentityTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db_path = self.tmp / "fleet" / "fleet.sqlite3"
        self.conn = open_fleet_store(str(self.db_path))
        self.addCleanup(self.conn.close)

        opened = open_run(
            self.conn,
            request_id="open-1",
            run_id="run-1",
            goal="identity tests",
            base_ref="main",
            mode="build",
            manager=dict(MANAGER_SPEC),
        )
        self.manager_id = opened["manager"]["id"]
        self.worker_id = start_session(
            self.conn,
            caller_id=self.manager_id,
            request_id="start-w1",
            run_id="run-1",
            role="worker",
            name="w1",
            brief="work",
        )["session"]["id"]

    def test_issue_binding_and_resolve_never_store_clear_secret(self) -> None:
        binding_id, secret = issue_binding(self.conn, self.worker_id, "deepseek")
        self.assertTrue(binding_id)
        # 32 random bytes, urlsafe base64 without stripping padding or with padding
        padded = secret + "=" * (-len(secret) % 4)
        self.assertEqual(len(base64.urlsafe_b64decode(padded)), 32)

        row = self.conn.execute(
            "SELECT session_id, generation, secret_hash, client, revoked_at "
            "FROM bindings WHERE id = ?",
            (binding_id,),
        ).fetchone()
        self.assertIsNotNone(row)
        self.assertEqual(row[0], self.worker_id)
        self.assertEqual(row[1], 1)
        self.assertEqual(row[2], hashlib.sha256(secret.encode("utf-8")).hexdigest())
        self.assertEqual(row[3], "deepseek")
        self.assertIsNone(row[4])

        # Secret must never appear anywhere in the database tables.
        for table in ("bindings", "events"):
            rows = self.conn.execute(f"SELECT * FROM {table}").fetchall()
            self.assertNotIn(secret, repr(rows))

        # Session binding_generation bumped.
        gen = self.conn.execute(
            "SELECT binding_generation FROM sessions WHERE id = ?",
            (self.worker_id,),
        ).fetchone()[0]
        self.assertEqual(gen, 1)

        resolved = resolve(self.conn, secret)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved["session"]["id"], self.worker_id)
        self.assertEqual(resolved["session"]["role"], "worker")
        self.assertEqual(resolved["session"]["binding_generation"], 1)
        self.assertEqual(resolved["binding"]["id"], binding_id)
        self.assertEqual(resolved["binding"]["generation"], 1)
        self.assertEqual(resolved["binding"]["client"], "deepseek")
        self.assertNotIn("secret", resolved["binding"])
        self.assertNotIn("secret_hash", resolved["binding"])

        self.assertIsNone(resolve(self.conn, "unknown-secret"))
        self.assertIsNone(resolve(self.conn, ""))

    def test_reissuing_binding_fences_prior_generation(self) -> None:
        b1, s1 = issue_binding(self.conn, self.worker_id, "deepseek")
        b2, s2 = issue_binding(self.conn, self.worker_id, "deepseek")
        self.assertNotEqual(b1, b2)
        self.assertNotEqual(s1, s2)

        with self.assertRaises(FleetError) as ctx:
            resolve(self.conn, s1)
        self.assertEqual(ctx.exception.code, NOT_BOUND)
        self.assertEqual(ctx.exception.details, {"reason": "fenced"})

        resolved2 = resolve(self.conn, s2)
        self.assertIsNotNone(resolved2)
        self.assertEqual(resolved2["binding"]["id"], b2)
        self.assertEqual(resolved2["binding"]["generation"], 2)

    def test_fence_revokes_all_bindings_and_records_event(self) -> None:
        b1, s1 = issue_binding(self.conn, self.worker_id, "deepseek")
        fenced = fence(self.conn, self.worker_id)
        self.assertEqual(fenced["generation"], 2)
        self.assertEqual(fenced["revoked_count"], 1)

        revoked_at = self.conn.execute(
            "SELECT revoked_at FROM bindings WHERE id = ?",
            (b1,),
        ).fetchone()[0]
        self.assertIsNotNone(revoked_at)

        with self.assertRaises(FleetError) as ctx:
            resolve(self.conn, s1)
        self.assertEqual(ctx.exception.code, NOT_BOUND)
        self.assertEqual(ctx.exception.details, {"reason": "fenced"})

        events = self.conn.execute(
            "SELECT action, subjects, data FROM events "
            "WHERE action IN ('session_bound', 'binding_fenced') ORDER BY seq ASC"
        ).fetchall()
        self.assertEqual([e[0] for e in events], ["session_bound", "binding_fenced"])
        self.assertNotIn(s1, repr(events))

    def test_unknown_and_closed_sessions(self) -> None:
        with self.assertRaises(FleetError) as ctx:
            issue_binding(self.conn, "missing-session", "codex")
        self.assertEqual(ctx.exception.code, NOT_BOUND)

        with self.assertRaises(FleetError) as ctx:
            fence(self.conn, "missing-session")
        self.assertEqual(ctx.exception.code, NOT_BOUND)

        self.conn.execute(
            "UPDATE sessions SET state = 'cancelled' WHERE id = ?",
            (self.worker_id,),
        )
        self.conn.commit()
        with self.assertRaises(FleetError) as ctx:
            issue_binding(self.conn, self.worker_id, "deepseek")
        self.assertEqual(ctx.exception.code, CLOSED)

    def test_write_secret_file_permissions(self) -> None:
        bindings_dir = self.tmp / "fleet" / "bindings"
        old_umask = os.umask(0o022)
        try:
            path = write_secret_file(bindings_dir, "bind_123", "top-secret-value")
        finally:
            os.umask(old_umask)

        self.assertTrue(path.exists())
        self.assertEqual(path.read_text(encoding="utf-8"), "top-secret-value")
        self.assertEqual(stat.S_IMODE(os.stat(bindings_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)

        for bad_id in ("../escape", "a/b", "a\\b", "."):
            with self.assertRaises(FleetError) as ctx:
                write_secret_file(bindings_dir, bad_id, "sec")
            self.assertEqual(ctx.exception.code, INVALID_ARGUMENT)


if __name__ == "__main__":
    unittest.main()

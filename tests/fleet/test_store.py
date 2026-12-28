from __future__ import annotations

import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import hordebash.fleet
from hordebash.fleet.schema import FLEET_TABLES
from hordebash.fleet.store import acquire_writer_lock, open_fleet_store

ROOT = Path(__file__).resolve().parents[2]


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT)
    return env


def _run_python(code: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=ROOT,
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
    )


class FleetPackageTests(unittest.TestCase):
    def test_schema_version_constant(self):
        self.assertEqual(hordebash.fleet.FLEET_SCHEMA_VERSION, 1)


class OpenStoreTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"

    def _meta(self, conn: sqlite3.Connection) -> dict[str, str]:
        return dict(conn.execute("SELECT key, value FROM fleet_meta").fetchall())

    def test_creates_private_parent_and_file_modes(self):
        conn = open_fleet_store(str(self.db))
        self.addCleanup(conn.close)
        self.assertEqual(stat.S_IMODE(os.stat(self.db.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)

    def test_creates_nested_parent_directories_with_0700(self):
        deep = self.tmp / "a" / "b" / "fleet.sqlite3"
        conn = open_fleet_store(str(deep))
        conn.close()
        self.assertEqual(stat.S_IMODE(os.stat(deep.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(deep.parent.parent).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(deep).st_mode), 0o600)

    def test_meta_rows_and_pragmas(self):
        conn = open_fleet_store(str(self.db))
        self.addCleanup(conn.close)
        meta = self._meta(conn)
        self.assertEqual(
            set(meta), {"signature", "schema_version", "installation_id", "created_at"}
        )
        self.assertEqual(meta["signature"], "hordebash-fleet")
        self.assertEqual(meta["schema_version"], "1")
        installation_id = uuid.UUID(meta["installation_id"])
        self.assertEqual(installation_id.version, 4)
        created = datetime.fromisoformat(meta["created_at"])
        self.assertEqual(created.utcoffset(), timedelta(0))
        self.assertEqual(created.tzinfo, timezone.utc)
        self.assertEqual(conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA busy_timeout").fetchone()[0], 5000)
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        self.assertLessEqual({"fleet_meta", *FLEET_TABLES}, tables)  # extension modules add more tables

    def test_installation_id_stable_on_reopen(self):
        first = open_fleet_store(str(self.db))
        meta_first = self._meta(first)
        first.close()
        second = open_fleet_store(str(self.db))
        self.addCleanup(second.close)
        meta_second = self._meta(second)
        self.assertEqual(meta_second["installation_id"], meta_first["installation_id"])
        self.assertEqual(meta_second["created_at"], meta_first["created_at"])

    def test_reopens_existing_fleet_store_while_writer_is_open(self):
        first = open_fleet_store(str(self.db))
        self.addCleanup(first.close)
        # The schema may live only in the WAL while the first connection is open.
        second = open_fleet_store(str(self.db))
        self.addCleanup(second.close)
        self.assertEqual(self._meta(second), self._meta(first))

    def test_existing_file_mode_is_corrected_to_0600(self):
        conn = open_fleet_store(str(self.db))
        conn.close()
        os.chmod(self.db, 0o644)
        conn = open_fleet_store(str(self.db))
        self.addCleanup(conn.close)
        self.assertEqual(stat.S_IMODE(os.stat(self.db).st_mode), 0o600)

    def test_refuses_legacy_state_path_from_home(self):
        home = self.tmp / "home"
        legacy = home / ".hordebash" / "state.sqlite3"
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(RuntimeError) as ctx:
                open_fleet_store(str(legacy))
        self.assertIn("state.sqlite3", str(ctx.exception))
        self.assertFalse(home.exists())
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(RuntimeError):
                open_fleet_store("~/.hordebash/state.sqlite3")
        self.assertFalse(home.exists())

    def test_refuses_legacy_state_path_through_symlink(self):
        home = self.tmp / "home"
        home.mkdir()
        (home / ".hordebash").mkdir()
        legacy = home / ".hordebash" / "state.sqlite3"
        legacy.write_bytes(b"marker")
        link = self.tmp / "alias.sqlite3"
        link.symlink_to(legacy)
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            with self.assertRaises(RuntimeError):
                open_fleet_store(str(link))
        self.assertEqual(legacy.read_bytes(), b"marker")

    def test_refuses_any_file_named_state_sqlite3(self):
        path = self.tmp / "other" / "state.sqlite3"
        with self.assertRaises(RuntimeError) as ctx:
            open_fleet_store(str(path))
        self.assertIn("state.sqlite3", str(ctx.exception))
        self.assertFalse(path.parent.exists())

    def test_refuses_foreign_sqlite_database(self):
        path = self.tmp / "foreign.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE something(x INTEGER)")
        conn.commit()
        conn.close()
        before = path.read_bytes()
        mtime = os.stat(path).st_mtime_ns
        with self.assertRaises(RuntimeError) as ctx:
            open_fleet_store(str(path))
        self.assertIn("not an hordebash-fleet store", str(ctx.exception))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(os.stat(path).st_mtime_ns, mtime)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["foreign.sqlite3"])

    def test_refuses_sqlite_database_with_wrong_signature(self):
        path = self.tmp / "wrong.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE fleet_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute("INSERT INTO fleet_meta VALUES('signature', 'something-else')")
        conn.execute("INSERT INTO fleet_meta VALUES('schema_version', '1')")
        conn.commit()
        conn.close()
        before = path.read_bytes()
        with self.assertRaises(RuntimeError):
            open_fleet_store(str(path))
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["wrong.sqlite3"])

    def test_refuses_foreign_wal_database_without_modifying_it(self):
        path = self.tmp / "foreign-wal.sqlite3"
        conn = sqlite3.connect(path)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE something(x INTEGER)")
        conn.commit()
        conn.close()
        before_files = {p.name: p.read_bytes() for p in self.tmp.iterdir()}
        before_mtime = os.stat(path).st_mtime_ns
        with self.assertRaises(RuntimeError):
            open_fleet_store(str(path))
        after_files = {p.name: p.read_bytes() for p in self.tmp.iterdir()}
        self.assertEqual(after_files, before_files)
        self.assertEqual(os.stat(path).st_mtime_ns, before_mtime)

    def test_refuses_non_sqlite_file(self):
        path = self.tmp / "notes.sqlite3"
        content = b"this is a plain marker file, not SQLite\n"
        path.write_bytes(content)
        os.utime(path, (1_600_000_000, 1_600_000_000))
        with self.assertRaises(RuntimeError) as ctx:
            open_fleet_store(str(path))
        self.assertIn("not a SQLite database", str(ctx.exception))
        self.assertEqual(path.read_bytes(), content)
        self.assertEqual(os.stat(path).st_mtime, 1_600_000_000)
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["notes.sqlite3"])

    def test_refuses_empty_existing_file(self):
        path = self.tmp / "empty.sqlite3"
        path.write_bytes(b"")
        with self.assertRaises(RuntimeError):
            open_fleet_store(str(path))
        self.assertEqual(path.read_bytes(), b"")
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), ["empty.sqlite3"])

    def test_refuses_newer_schema_version(self):
        conn = open_fleet_store(str(self.db))
        conn.close()
        raw = sqlite3.connect(self.db)
        raw.execute("UPDATE fleet_meta SET value='2' WHERE key='schema_version'")
        raw.commit()
        raw.close()
        before = self.db.read_bytes()
        with self.assertRaises(RuntimeError) as ctx:
            open_fleet_store(str(self.db))
        self.assertIn("newer", str(ctx.exception))
        self.assertEqual(self.db.read_bytes(), before)
        self.assertEqual(
            sorted(p.name for p in self.db.parent.iterdir()), ["fleet.sqlite3"]
        )

    def test_schema_version_equal_to_supported_is_accepted(self):
        conn = open_fleet_store(str(self.db))
        conn.execute("UPDATE fleet_meta SET value='1' WHERE key='schema_version'")
        conn.commit()
        conn.close()
        reopened = open_fleet_store(str(self.db))
        self.addCleanup(reopened.close)
        self.assertEqual(self._meta(reopened)["schema_version"], "1")


class WriterLockTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.db = self.tmp / "fleet" / "fleet.sqlite3"
        conn = open_fleet_store(str(self.db))
        conn.close()

    def _acquire_in_subprocess(self) -> subprocess.CompletedProcess[str]:
        code = (
            "from hordebash.fleet.store import acquire_writer_lock\n"
            f"lock = acquire_writer_lock({str(self.db)!r})\n"
            "lock.close()\n"
            "print('acquired')\n"
        )
        return _run_python(code)

    def test_second_holder_in_another_process_fails_then_succeeds_after_release(self):
        first = acquire_writer_lock(str(self.db))
        try:
            second = self._acquire_in_subprocess()
            self.assertNotEqual(second.returncode, 0)
            self.assertIn("RuntimeError", second.stderr)
            self.assertIn("locked", second.stderr)
            self.assertNotIn("acquired", second.stdout)
        finally:
            first.close()
        third = self._acquire_in_subprocess()
        self.assertEqual(third.returncode, 0, third.stderr)
        self.assertIn("acquired", third.stdout)

    def test_lock_file_is_private(self):
        lock = acquire_writer_lock(str(self.db))
        try:
            lock_path = Path(f"{self.db}.lock")
            self.assertTrue(lock_path.exists())
            self.assertEqual(stat.S_IMODE(os.stat(lock_path).st_mode), 0o600)
        finally:
            lock.close()

    def test_same_process_second_acquire_fails(self):
        first = acquire_writer_lock(str(self.db))
        try:
            with self.assertRaises(RuntimeError):
                acquire_writer_lock(str(self.db))
        finally:
            first.close()


if __name__ == "__main__":
    unittest.main()

"""Tests for hordebash.fleet.snapshot and its JSON fixtures."""
from __future__ import annotations

import copy
import json
import os
import sqlite3
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hordebash.fleet import models
from hordebash.fleet.snapshot import (
    MODEL_LABELS,
    build_from_store,
    label_for,
    make_large,
    publish,
    validate,
)

FIXTURES_DIR = Path(__file__).resolve().parents[2] / "hordebash" / "fleet" / "fixtures"


def _load_fixture(name: str) -> dict:
    return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))


def _tree_depth(sessions: list[dict]) -> int:
    by_id = {s["id"]: s for s in sessions}
    depths: dict[str, int] = {}

    def depth(sid: str) -> int:
        if sid in depths:
            return depths[sid]
        parent = by_id[sid]["parent"]
        d = 0 if parent is None else 1 + depth(parent)
        depths[sid] = d
        return d

    return max((depth(s["id"]) for s in sessions), default=0)


class TestModelLabels(unittest.TestCase):
    def test_all_catalog_models_have_labels(self):
        for entry in models.CATALOG:
            self.assertIn(entry.model, MODEL_LABELS)
            self.assertNotEqual(label_for(entry.model), "unknown")

    def test_unknown_models_map_to_unknown(self):
        self.assertEqual(label_for("nonexistent-model"), "unknown")
        self.assertEqual(label_for(""), "unknown")
        self.assertEqual(label_for(None), "unknown")
        self.assertEqual(label_for(123), "unknown")  # type: ignore[arg-type]


class TestFixtures(unittest.TestCase):
    def test_fictional_fixture(self):
        doc = _load_fixture("fictional.json")
        validate(doc)
        self.assertEqual([r["id"] for r in doc["runs"]], ["R07", "R08"])
        self.assertEqual(len(doc["sessions"]), 7)
        self.assertEqual(
            [a["alias"] for a in doc["accounts"]],
            ["C01", "C02", "X01", "X02", "G01", "D01"],
        )
        switches = [e for e in doc["events"] if e["action"] == "account_switched"]
        self.assertEqual(len(switches), 1)
        self.assertEqual(switches[0]["subjects"], ["W02"])
        self.assertEqual(switches[0]["from_account"], "C01")
        self.assertEqual(switches[0]["to_account"], "C02")
        self.assertTrue(switches[0]["retained_changes"])

    def test_empty_fixture(self):
        doc = _load_fixture("empty.json")
        validate(doc)
        self.assertEqual(doc["runs"], [])
        self.assertEqual(doc["sessions"], [])
        self.assertEqual(doc["accounts"], [])
        self.assertEqual(doc["events"], [])

    def test_stale_fixture(self):
        doc = _load_fixture("stale.json")
        validate(doc)
        obs = datetime.strptime(doc["observed_at"], "%Y-%m-%dT%H:%M:%SZ")
        pub = datetime.strptime(doc["published_at"], "%Y-%m-%dT%H:%M:%SZ")
        self.assertEqual((pub - obs).total_seconds(), 600)

    def test_large_fixture_and_generator(self):
        doc = _load_fixture("large.json")
        validate(doc)
        self.assertEqual(len(doc["runs"]), 20)
        self.assertEqual(len(doc["sessions"]), 1000)
        self.assertEqual(len(doc["accounts"]), 12)
        self.assertEqual(_tree_depth(doc["sessions"]), 8)
        self.assertEqual(doc, make_large(0))
        self.assertNotEqual(make_large(0), make_large(1))


class TestValidateRejections(unittest.TestCase):
    def setUp(self):
        self.base = _load_fixture("fictional.json")

    def test_rejects_extra_and_missing_keys_at_every_level(self):
        targets = [
            lambda d: d,
            lambda d: d["runs"][0],
            lambda d: d["runs"][0]["counts"],
            lambda d: d["sessions"][0],
            lambda d: d["accounts"][0],
            lambda d: d["accounts"][0]["windows"][0],
            lambda d: d["events"][0],
        ]
        for pick in targets:
            with self.subTest(extra=pick):
                doc = copy.deepcopy(self.base)
                pick(doc)["extra_key"] = "x"
                with self.assertRaises(ValueError):
                    validate(doc)

            with self.subTest(missing=pick):
                doc = copy.deepcopy(self.base)
                obj = pick(doc)
                first_key = next(iter(obj))
                del obj[first_key]
                with self.assertRaises(ValueError):
                    validate(doc)

    def test_rejects_free_text_and_unknown_enums(self):
        cases = [
            ("run.mode", lambda d: d["runs"][0].__setitem__("mode", "deploy")),
            ("run.phase", lambda d: d["runs"][0].__setitem__("phase", "almost done")),
            ("run.release", lambda d: d["runs"][0].__setitem__("release", "pending")),
            ("session.role", lambda d: d["sessions"][0].__setitem__("role", "boss")),
            ("session.client", lambda d: d["sessions"][0].__setitem__("client", "unknown")),
            ("session.model", lambda d: d["sessions"][0].__setitem__("model", "GPT-4o")),
            ("session.selection", lambda d: d["sessions"][0].__setitem__("selection", "auto")),
            ("session.effort", lambda d: d["sessions"][0].__setitem__("effort", "turbo")),
            ("session.model_status", lambda d: d["sessions"][0].__setitem__("model_status", "ok")),
            ("session.workflow", lambda d: d["sessions"][0].__setitem__("workflow", "thinking hard")),
            ("session.runtime", lambda d: d["sessions"][0].__setitem__("runtime", "crashed")),
            ("account.provider", lambda d: d["accounts"][0].__setitem__("provider", "openai")),
            ("account.availability", lambda d: d["accounts"][0].__setitem__("availability", "busy")),
            ("account.bench_reason", lambda d: d["accounts"][0].__setitem__("bench_reason", "billed")),
            ("window.scope", lambda d: d["accounts"][0]["windows"][0].__setitem__("scope", "yearly")),
            ("account.sample_source", lambda d: d["accounts"][0].__setitem__("sample_source", "guess")),
            ("event.action", lambda d: d["events"][0].__setitem__("action", "custom_action")),
        ]
        for label, mutate in cases:
            with self.subTest(label=label):
                doc = copy.deepcopy(self.base)
                mutate(doc)
                with self.assertRaises(ValueError):
                    validate(doc)

    def test_an_account_may_show_its_address_and_nothing_else_there(self):
        for value, fine in ((None, True), ("me.too+hordebash@mail.example.com", True), ("/home/user/secret.txt", False), ("<b>@example.com", False),
                            ("a@b", False), ("token me@example.com", False), ("me@example.com\n", False), (7, False)):
            with self.subTest(value=value):
                doc = copy.deepcopy(self.base)
                doc["accounts"][0]["email"] = value
                if fine:
                    validate(doc)
                else:
                    self.assertRaises(ValueError, validate, doc)

    def test_rejects_path_and_email_strings_anywhere(self):
        poison_values = ["/home/user/secret.txt", "C:\\users\\secret", "someone@example.com"]
        mutators = [
            lambda d, v: d.__setitem__("observed_at", v),
            lambda d, v: d["runs"][0].__setitem__("id", v),
            lambda d, v: d["runs"][0].__setitem__("reviewer", v),
            lambda d, v: d["sessions"][1].__setitem__("parent", v),
            lambda d, v: d["sessions"][1].__setitem__("model", v),
            lambda d, v: d["sessions"][1].__setitem__("workflow", v),
            lambda d, v: d["sessions"][1].__setitem__("account", v),
            lambda d, v: d["accounts"][0].__setitem__("alias", v),
            lambda d, v: d["events"][0].__setitem__("subjects", [v]),
        ]
        for poison in poison_values:
            for idx, mutate in enumerate(mutators):
                with self.subTest(poison=poison, idx=idx):
                    doc = copy.deepcopy(self.base)
                    mutate(doc, poison)
                    with self.assertRaises(ValueError):
                        validate(doc)

    def test_rejects_bad_ids_times_and_ranges(self):
        bad_cases = [
            lambda d: d["runs"][0].__setitem__("id", "R7"),
            lambda d: d["runs"][0].__setitem__("id", "r07"),
            lambda d: d["sessions"][0].__setitem__("id", "X01"),
            lambda d: d["sessions"][0].__setitem__("id", "W1"),
            lambda d: d["accounts"][0].__setitem__("alias", "12"),
            lambda d: d.__setitem__("observed_at", "2026-12-21T14:20:00+00:00"),
            lambda d: d.__setitem__("published_at", "2026-02-30T14:20:00Z"),
            lambda d: d["accounts"][0]["windows"][0].__setitem__("used", 1.05),
            lambda d: d["accounts"][0]["windows"][0].__setitem__("used", -0.1),
            lambda d: d["accounts"][0]["windows"][0].__setitem__("used", float("nan")),
            lambda d: d["accounts"][0]["windows"][0].__setitem__("used", True),
            lambda d: d.__setitem__("schema", 2),
            lambda d: d.__setitem__("generation", True),
            lambda d: d.__setitem__("generation", -1),
        ]
        for idx, mutate in enumerate(bad_cases):
            with self.subTest(idx=idx):
                doc = copy.deepcopy(self.base)
                mutate(doc)
                with self.assertRaises(ValueError):
                    validate(doc)

    def test_rejects_21_events_in_one_run(self):
        doc = _load_fixture("empty.json")
        doc["runs"].append({
            "id": "R01",
            "mode": "build",
            "phase": "open",
            "plan": None,
            "version": None,
            "release": "none",
            "reviewer": None,
            "counts": {"sessions": 0, "active": 0, "in_review": 0, "on_hold": 0},
            "last_event_at": "2026-12-21T14:20:00Z",
        })
        for seq in range(1, 21):
            doc["events"].append({
                "seq": seq,
                "at": "2026-12-21T14:20:00Z",
                "run": "R01",
                "action": "run_opened",
                "subjects": ["R01"],
                "from_account": None,
                "to_account": None,
                "retained_changes": None,
                "version": None,
                "round": None,
            })
        validate(doc)

        doc["events"].append({
            "seq": 21,
            "at": "2026-12-21T14:20:00Z",
            "run": "R01",
            "action": "run_opened",
            "subjects": ["R01"],
            "from_account": None,
            "to_account": None,
            "retained_changes": None,
            "version": None,
            "round": None,
        })
        with self.assertRaises(ValueError):
            validate(doc)

    def test_rejects_dangling_references_and_cross_run_refs(self):
        cases = [
            # Dangling parent
            lambda d: d["sessions"][1].__setitem__("parent", "M99"),
            # Parent in another run (M02 is in R08, P01 is in R07)
            lambda d: d["sessions"][1].__setitem__("parent", "M02"),
            # Self parent
            lambda d: d["sessions"][0].__setitem__("parent", "M01"),
            # Dangling session run
            lambda d: d["sessions"][0].__setitem__("run", "R99"),
            # Dangling session reviewer
            lambda d: d["sessions"][2].__setitem__("reviewer", "P99"),
            # Reviewer in another run
            lambda d: d["sessions"][2].__setitem__("reviewer", "P02"),
            # Dangling run reviewer
            lambda d: d["runs"][0].__setitem__("reviewer", "P99"),
            # Dangling account alias
            lambda d: d["sessions"][0].__setitem__("account", "Z99"),
            # Dangling event from_account
            lambda d: d["events"][1].__setitem__("from_account", "Z99"),
        ]
        for idx, mutate in enumerate(cases):
            with self.subTest(idx=idx):
                doc = copy.deepcopy(self.base)
                mutate(doc)
                with self.assertRaises(ValueError):
                    validate(doc)


class TestBuildFromStore(unittest.TestCase):
    def _create_1b_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                display_id TEXT UNIQUE NOT NULL,
                goal TEXT NOT NULL,
                base_ref TEXT NOT NULL,
                mode TEXT NOT NULL,
                phase TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE sessions (
                id TEXT PRIMARY KEY,
                display_id TEXT UNIQUE NOT NULL,
                run_id TEXT NOT NULL,
                parent_id TEXT,
                role TEXT NOT NULL,
                name TEXT NOT NULL,
                brief TEXT NOT NULL,
                can_start INTEGER NOT NULL DEFAULT 0,
                backend TEXT NOT NULL,
                model TEXT NOT NULL,
                effort TEXT NOT NULL,
                model_source TEXT NOT NULL,
                state TEXT NOT NULL,
                binding_generation INTEGER DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                revision INTEGER NOT NULL DEFAULT 1
            );
            CREATE TABLE accounts (
                id TEXT PRIMARY KEY,
                ref TEXT UNIQUE NOT NULL,
                alias TEXT UNIQUE NOT NULL,
                provider TEXT NOT NULL,
                home TEXT,
                selector TEXT,
                "order" INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE benches (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                scope TEXT,
                reason_code TEXT,
                source TEXT,
                deadline TEXT,
                estimate INTEGER NOT NULL DEFAULT 0
            );
            CREATE TABLE samples (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                scope TEXT NOT NULL,
                used REAL,
                observed_at TEXT NOT NULL,
                resets_at TEXT,
                source TEXT NOT NULL
            );
            CREATE TABLE events (
                seq INTEGER PRIMARY KEY,
                at TEXT NOT NULL,
                run_id TEXT NOT NULL,
                action TEXT NOT NULL,
                subjects TEXT NOT NULL,
                data TEXT NOT NULL
            );
            CREATE TABLE receipts (
                session_id TEXT NOT NULL,
                request_id TEXT NOT NULL,
                result_json TEXT NOT NULL
            );
            """
        )
        return conn

    def test_empty_connection_returns_valid_empty_snapshot(self):
        conn = sqlite3.connect(":memory:")
        doc = build_from_store(conn, "2026-12-21T14:20:00Z")
        validate(doc)
        self.assertEqual(doc["runs"], [])
        self.assertEqual(doc["sessions"], [])
        self.assertEqual(doc["accounts"], [])
        self.assertEqual(doc["events"], [])

    def test_reads_only_snapshot_tables_and_strips_all_secrets(self):
        conn = self._create_1b_db()
        secret = "SECRET-MARKER"
        secret_path = "/home/user/SECRET-MARKER/auth.json"
        secret_email = "SECRET-MARKER@example.com"

        conn.execute(
            "INSERT INTO runs VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (
                f"run-{secret}",
                "R01",
                f"Secret goal {secret}",
                secret_path,
                "build",
                "open",
                "2026-12-21T14:00:00+00:00",
                "2026-12-21T14:00:00+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1)",
            (
                f"sess-m-{secret}",
                "M01",
                f"run-{secret}",
                None,
                "manager",
                f"Manager {secret}",
                f"Brief {secret_path} {secret_email}",
                1,
                "claude-code",
                "claude-opus-5-6",
                "xhigh",
                "named",
                "idle",
                "2026-12-21T14:00:00Z",
                "2026-12-21T14:10:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO sessions VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, 1)",
            (
                f"sess-w-{secret}",
                "W01",
                f"run-{secret}",
                f"sess-m-{secret}",
                "worker",
                f"Worker {secret}",
                f"Confidential brief {secret}",
                0,
                "deepseek",
                "unknown-future-model",
                "bogus-effort",
                "default",
                "active",
                "2026-12-21T14:05:00Z",
                "2026-12-21T14:15:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO accounts VALUES (?, ?, ?, ?, ?, ?, 1)",
            (f"acct-{secret}", secret_email, "C01", "claude-code", secret_path, secret, ),
        )
        conn.execute(
            "INSERT INTO benches VALUES (?, ?, ?, ?, ?, ?, 0)",
            (
                f"bench-{secret}",
                f"acct-{secret}",
                "5h",
                "usage_limit",
                f"raw provider stderr {secret}",
                "2026-12-21T15:00:00Z",
            ),
        )
        conn.execute(
            "INSERT INTO samples VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                f"sample-{secret}",
                f"acct-{secret}",
                "5h",
                1.0,
                "2026-12-21T14:16:00Z",
                "2026-12-21T15:00:00Z",
                "client_event",
            ),
        )
        # Insert 25 events to verify truncation to latest 20 and secret stripping in data/subjects.
        for seq in range(1, 26):
            conn.execute(
                "INSERT INTO events VALUES (?, ?, ?, ?, ?, ?)",
                (
                    seq,
                    f"2026-12-21T14:{seq:02d}:00Z",
                    f"run-{secret}",
                    "session_started",
                    json.dumps(["W01", secret, secret_path]),
                    json.dumps({"note": secret, "from_account": f"acct-{secret}"}),
                ),
            )
        conn.execute(
            "INSERT INTO receipts VALUES (?, ?, ?)",
            (f"sess-m-{secret}", "req-1", json.dumps({"secret": secret})),
        )

        # Enforce via sqlite authorizer that non-allowlisted tables are never accessed.
        read_tables: set[str] = set()

        def authorizer(action, arg1, arg2, db_name, trigger_name):
            if action == sqlite3.SQLITE_READ:
                read_tables.add(arg1)
            return sqlite3.SQLITE_OK

        conn.set_authorizer(authorizer)
        doc = build_from_store(conn, datetime(2026, 12, 21, 14, 20, 0, tzinfo=timezone.utc))
        conn.set_authorizer(None)

        self.assertTrue(
            read_tables <= {"sqlite_master", "sqlite_schema", "runs", "sessions", "accounts", "benches", "samples", "events"}
        )
        self.assertNotIn("receipts", read_tables)
        validate(doc)

        serialized = json.dumps(doc)
        self.assertNotIn(secret, serialized)
        self.assertNotIn(secret_path, serialized)
        self.assertNotIn(secret_email, serialized)

        self.assertEqual(len(doc["runs"]), 1)
        self.assertEqual(doc["runs"][0]["id"], "R01")
        self.assertEqual(doc["runs"][0]["counts"]["sessions"], 2)
        self.assertEqual(doc["runs"][0]["counts"]["active"], 1)
        self.assertEqual(len(doc["events"]), 20)
        self.assertEqual(doc["events"][0]["seq"], 25)
        self.assertEqual(doc["events"][-1]["seq"], 6)
        self.assertEqual(doc["events"][0]["subjects"], ["W01"])

        worker = next(s for s in doc["sessions"] if s["id"] == "W01")
        self.assertEqual(worker["parent"], "M01")
        self.assertEqual(worker["model"], "unknown")
        self.assertEqual(worker["effort"], "unknown")
        self.assertEqual(worker["runtime"], "active")
        self.assertEqual(worker["workflow"], "working")

        acct = doc["accounts"][0]
        self.assertEqual(acct["alias"], "C01")
        self.assertEqual(acct["availability"], "benched")
        self.assertEqual(acct["bench_reason"], "usage_limit")
        self.assertEqual(acct["sample_age_s"], 240)

    def test_expired_bench_and_partial_tables(self):
        conn = sqlite3.connect(":memory:")
        conn.executescript(
            """
            CREATE TABLE runs (
                id TEXT PRIMARY KEY,
                display_id TEXT UNIQUE NOT NULL,
                goal TEXT NOT NULL,
                base_ref TEXT NOT NULL,
                mode TEXT NOT NULL,
                phase TEXT NOT NULL
            );
            CREATE TABLE accounts (
                id TEXT PRIMARY KEY,
                ref TEXT UNIQUE NOT NULL,
                alias TEXT UNIQUE NOT NULL,
                provider TEXT NOT NULL
            );
            CREATE TABLE benches (
                id TEXT PRIMARY KEY,
                account_id TEXT NOT NULL,
                reason_code TEXT,
                deadline TEXT,
                estimate INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        conn.execute(
            "INSERT INTO runs VALUES ('r1', 'R01', 'SECRET-MARKER', '/secret/path', 'plan', 'open')"
        )
        conn.execute(
            "INSERT INTO accounts VALUES ('a1', 'ref-secret', 'X01', 'codex')"
        )
        conn.execute(
            "INSERT INTO benches VALUES ('b1', 'a1', 'usage_limit', '2026-12-21T14:00:00Z', 0)"
        )
        doc = build_from_store(conn, "2026-12-21T14:20:00Z")
        validate(doc)
        self.assertEqual(doc["accounts"][0]["availability"], "available")
        self.assertIsNone(doc["accounts"][0]["bench_reason"])
        self.assertIsNone(doc["accounts"][0]["bench_until"])
        self.assertNotIn("SECRET-MARKER", json.dumps(doc))


class TestPublish(unittest.TestCase):
    def test_permissions_and_generation_monotonicity(self):
        doc = _load_fixture("empty.json")
        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = Path(tmp) / "nested" / "public"
            old_umask = os.umask(0o077)
            try:
                out = publish(doc, pub_dir)
            finally:
                os.umask(old_umask)
            self.assertEqual(out, pub_dir / "snapshot.json")
            self.assertEqual(os.stat(pub_dir).st_mode & 0o777, 0o755)
            self.assertEqual(os.stat(out).st_mode & 0o777, 0o644)

            # Same generation must fail.
            with self.assertRaises(ValueError):
                publish(doc, pub_dir)

            # Lower generation must fail.
            lower = copy.deepcopy(doc)
            lower["generation"] = 0
            with self.assertRaises(ValueError):
                publish(lower, pub_dir)

            # Higher generation succeeds.
            higher = copy.deepcopy(doc)
            higher["generation"] = 2
            publish(higher, pub_dir)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["generation"], 2)

            # Invalid doc rejected before touching existing snapshot.
            bad = copy.deepcopy(higher)
            bad["generation"] = 3
            bad["extra"] = "bad"
            with self.assertRaises(ValueError):
                publish(bad, pub_dir)
            self.assertEqual(json.loads(out.read_text(encoding="utf-8"))["generation"], 2)

    def test_atomic_publish_reader_never_sees_partial_file(self):
        base = _load_fixture("fictional.json")
        with tempfile.TemporaryDirectory() as tmp:
            pub_dir = Path(tmp) / "pub"
            first = copy.deepcopy(base)
            first["generation"] = 1
            target = publish(first, pub_dir)

            stop = threading.Event()
            errors: list[str] = []
            seen_generations: list[int] = []

            def reader():
                last_gen = 0
                while not stop.is_set():
                    try:
                        raw = target.read_text(encoding="utf-8")
                        parsed = json.loads(raw)
                        gen = parsed["generation"]
                        if gen < last_gen:
                            errors.append(f"generation went backwards: {gen} < {last_gen}")
                            return
                        last_gen = gen
                        seen_generations.append(gen)
                    except Exception as exc:  # noqa: BLE001
                        errors.append(f"reader error: {exc!r}")
                        return

            t = threading.Thread(target=reader, daemon=True)
            t.start()
            try:
                for gen in range(2, 61):
                    nxt = copy.deepcopy(base)
                    nxt["generation"] = gen
                    publish(nxt, pub_dir)
            finally:
                stop.set()
                t.join(timeout=5)

            self.assertEqual(errors, [])
            self.assertTrue(len(seen_generations) > 0)
            self.assertEqual(
                [p.name for p in pub_dir.iterdir()],
                ["snapshot.json"],
            )


if __name__ == "__main__":
    unittest.main()

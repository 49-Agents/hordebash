"""Tests for hordebash.fleet.accounts and hordebash.fleet.schema_accounts (Piece 2C)."""

from __future__ import annotations

import builtins
import contextlib
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

from hordebash.fleet import accounts, sessions, snapshot
from hordebash.fleet.availability import Availability
from hordebash.fleet.config import Account, FleetSettings, load_settings
from hordebash.fleet.errors import INVALID_ARGUMENT, INVALID_SETTINGS, FleetError
from hordebash.fleet.models import LaunchChoice, resolve
from hordebash.fleet.schema import apply_schema
from hordebash.fleet.store import open_fleet_store


def _make_mem_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.execute("PRAGMA foreign_keys=ON")
    apply_schema(conn)
    conn.commit()
    return conn


def _completed(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


def _ok_probe(now: datetime):
    def probe_fn(account: Account, choice: LaunchChoice) -> Availability:
        return Availability(account.ref, True, "available", now, "ok")
    return probe_fn


class ConfigPaidRejectionTests(unittest.TestCase):
    def test_paid_and_api_entries_rejected_by_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cfg = root / "settings.json"
            for bad_payload in (
                {"accounts": [{"ref": "o1", "alias": "O01", "provider": "openai", "home": str(root / "o")}]},
                {"accounts": [{"ref": "c1", "alias": "C01", "provider": "claude-code", "home": str(root / "c"), "api_key": "sk-123"}]},
                {"accounts": [{"ref": "c1", "alias": "C01", "provider": "claude-code", "home": str(root / "c"), "token": "tok"}]},
                {"accounts": [{"ref": "c1", "alias": "C01", "provider": "claude-code", "home": str(root / "c"), "secret": "sec"}]},
            ):
                cfg.write_text(json.dumps(bad_payload), encoding="utf-8")
                with self.assertRaises(FleetError) as caught:
                    load_settings(str(cfg))
                self.assertEqual(caught.exception.code, INVALID_SETTINGS)

            with self.assertRaises(FleetError) as caught2:
                Account("k1", "K01", "claude-code", None, "api_key_acct", 0, ())
            self.assertEqual(caught2.exception.code, INVALID_SETTINGS)


class InventorySyncTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        self.conn = _make_mem_db()

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_two_homes_per_provider_plus_symlink_share_one_bench_identity(self):
        homes = {}
        for prov in ("claude-code", "codex", "gemini"):
            h1 = self.root / prov / "home-1"
            h2 = self.root / prov / "home-2"
            h1.mkdir(parents=True)
            h2.mkdir(parents=True)
            # Put credential files inside homes to prove sync_inventory never opens them.
            (h1 / "auth.json").write_text('{"token":"SECRET-CREDENTIAL"}', encoding="utf-8")
            (h2 / ".credentials.json").write_text('{"api_key":"SECRET-CREDENTIAL"}', encoding="utf-8")
            link = self.root / prov / "home-1-link"
            os.symlink(h1, link)
            homes[prov] = (h1, h2, link)

        settings1 = FleetSettings(
            fleet_dir=str(self.root / "fleet"),
            db_path=str(self.root / "fleet" / "fleet.sqlite3"),
            accounts=(
                Account("c1", "C01", "claude-code", str(homes["claude-code"][0]), None, 0, ()),
                Account("c2", "C02", "claude-code", str(homes["claude-code"][1]), None, 1, ()),
                Account("x1", "X01", "codex", str(homes["codex"][0]), None, 0, ()),
                Account("x2", "X02", "codex", str(homes["codex"][1]), None, 1, ()),
                Account("g1", "G01", "gemini", str(homes["gemini"][0]), None, 0, ()),
                Account("g2", "G02", "gemini", str(homes["gemini"][1]), None, 1, ()),
                Account("d1", "D01", "deepseek", None, "ds-a", 0, ()),
                Account("d2", "D02", "deepseek", None, "ds-b", 1, ()),
            ),
        )

        opened_files: list[str] = []
        real_open = builtins.open

        def spy_open(file, *args, **kwargs):
            opened_files.append(os.fspath(file))
            return real_open(file, *args, **kwargs)

        builtins.open = spy_open
        try:
            res1 = accounts.sync_inventory(self.conn, settings1, self.now)
        finally:
            builtins.open = real_open

        self.assertEqual(opened_files, [])
        bks = {item["ref"]: item["bench_key"] for item in res1["accounts"]}
        self.assertEqual(len(set(bks.values())), 8)

        # Now sync symlinked duplicate refs (via duck-typed settings object) alongside originals.
        dup_settings = SimpleNamespace(
            accounts=(
                Account("c1", "C01", "claude-code", str(homes["claude-code"][0]), None, 0, ()),
                Account("c1_dup", "C09", "claude-code", str(homes["claude-code"][2]), None, 2, ()),
                Account("x1", "X01", "codex", str(homes["codex"][0]), None, 0, ()),
                Account("x1_dup", "X09", "codex", str(homes["codex"][2]), None, 2, ()),
                Account("g1", "G01", "gemini", str(homes["gemini"][0]), None, 0, ()),
                Account("g1_dup", "G09", "gemini", str(homes["gemini"][2]), None, 2, ()),
                Account("d1", "D01", "deepseek", None, "ds-a", 0, ()),
                Account("d1_dup", "D09", "deepseek", None, "ds-a", 2, ()),
            )
        )
        res2 = accounts.sync_inventory(self.conn, dup_settings, self.now + timedelta(seconds=5))
        bks2 = {item["ref"]: item["bench_key"] for item in res2["accounts"]}
        self.assertEqual(bks2["c1"], bks2["c1_dup"])
        self.assertEqual(bks2["x1"], bks2["x1_dup"])
        self.assertEqual(bks2["g1"], bks2["g1_dup"])
        self.assertEqual(bks2["d1"], bks2["d1_dup"])

        # Benching x1 benches x1_dup too because they share one bench_key.
        bench = accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-dup-1",
            payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T16:00:00Z."}},
            backend="codex",
            now=self.now + timedelta(seconds=10),
        )
        self.assertIsNotNone(bench)
        choice = resolve("planner", "gpt-6.3-astra")
        sel = accounts.select_account(
            self.conn,
            choice,
            now=self.now + timedelta(seconds=15),
            probe_fn=_ok_probe(self.now + timedelta(seconds=15)),
        )
        self.assertEqual(sel["result"], "waiting_for_usage")
        self.assertEqual(sel["next_reset"], datetime(2026, 12, 21, 16, 0, 0, tzinfo=timezone.utc))

    def test_same_directory_for_different_providers_has_distinct_bench_key(self):
        shared = self.root / "shared"
        shared.mkdir()
        settings = FleetSettings(
            fleet_dir=str(self.root / "fleet"),
            db_path=str(self.root / "fleet" / "fleet.sqlite3"),
            accounts=(
                Account("c1", "C01", "claude-code", str(shared), None, 0, ()),
                Account("x1", "X01", "codex", str(shared), None, 0, ()),
            ),
        )
        res = accounts.sync_inventory(self.conn, settings, self.now)
        bks = {item["ref"]: item["bench_key"] for item in res["accounts"]}
        self.assertNotEqual(bks["c1"], bks["x1"])

    def test_no_paths_stored_in_snapshot_tables_except_alias(self):
        secret_home = self.root / "PRIVATE-PATH-SEGMENT" / "codex-home"
        secret_home.mkdir(parents=True)
        settings = FleetSettings(
            fleet_dir=str(self.root / "fleet"),
            db_path=str(self.root / "fleet" / "fleet.sqlite3"),
            accounts=(Account("x1", "X01", "codex", str(secret_home), None, 0, ()),),
        )
        accounts.sync_inventory(self.conn, settings, self.now)
        sessions.open_run(
            self.conn,
            request_id="req-open",
            run_id="run-1",
            goal="Goal",
            base_ref="HEAD",
            mode="build",
            manager={"name": "M", "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"},
        )
        accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-path-check",
            payload=f"Usage limit reached in {secret_home}/auth.json for user@example.com. Try again at 2026-12-21T16:00:00Z.",
            backend="codex",
            now=self.now,
            run_id="run-1",
        )
        accounts.record_sample(
            self.conn,
            account_ref="x1",
            scope="5h",
            used_fraction=0.5,
            reset_at="2026-12-21T16:00:00Z",
            source="app_server",
            observed_at=self.now,
        )

        for table in ("accounts", "benches", "samples", "events"):
            rows = self.conn.execute(f"SELECT * FROM {table}").fetchall()
            dumped = json.dumps(rows)
            self.assertNotIn("PRIVATE-PATH-SEGMENT", dumped)
            self.assertNotIn(str(self.root), dumped)
            self.assertNotIn("user@example.com", dumped)

        doc = snapshot.build_from_store(self.conn, self.now)
        snapshot.validate(doc)
        snap_text = json.dumps(doc)
        self.assertNotIn("PRIVATE-PATH-SEGMENT", snap_text)
        self.assertNotIn(str(self.root), snap_text)

    def test_live_addition_removal_and_alias_swap(self):
        h1 = self.root / "h1"
        h2 = self.root / "h2"
        h3 = self.root / "h3"
        for h in (h1, h2, h3):
            h.mkdir()

        s1 = FleetSettings(
            fleet_dir=str(self.root / "f"),
            db_path=str(self.root / "f" / "fleet.sqlite3"),
            accounts=(
                Account("x1", "X01", "codex", str(h1), None, 0, ()),
                Account("x2", "X02", "codex", str(h2), None, 1, ()),
            ),
        )
        accounts.sync_inventory(self.conn, s1, self.now)

        # Bench x1 and x2 -> waiting_for_usage.
        for ref, ev in (("x1", "ev-1"), ("x2", "ev-2")):
            accounts.record_limit(
                self.conn,
                account_ref=ref,
                event_id=ev,
                payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T16:00:00Z."}},
                backend="codex",
                now=self.now,
            )
        choice = resolve("planner", "gpt-6.3-astra")
        self.assertEqual(
            accounts.select_account(self.conn, choice, now=self.now, probe_fn=_ok_probe(self.now))["result"],
            "waiting_for_usage",
        )

        # Live addition of x3 and removal of x2, plus alias swap x1 -> X02.
        s2 = FleetSettings(
            fleet_dir=str(self.root / "f"),
            db_path=str(self.root / "f" / "fleet.sqlite3"),
            accounts=(
                Account("x1", "X02", "codex", str(h1), None, 0, ()),
                Account("x3", "X03", "codex", str(h3), None, 1, ()),
            ),
        )
        sync_res = accounts.sync_inventory(self.conn, s2, self.now + timedelta(minutes=1))
        self.assertEqual(sync_res["deactivated"], ["x2"])

        # Historical x2 row is kept (not deleted) and inactive.
        x2_row = self.conn.execute(
            "SELECT a.account_ref, ap.is_active FROM accounts a "
            "JOIN account_profiles ap ON ap.account_id = a.id WHERE a.account_ref = 'x2'"
        ).fetchone()
        self.assertEqual(x2_row, ("x2", 0))

        # New account x3 is immediately selectable.
        sel = accounts.select_account(
            self.conn,
            choice,
            now=self.now + timedelta(minutes=1),
            probe_fn=_ok_probe(self.now + timedelta(minutes=1)),
        )
        self.assertEqual(sel, {"account": "x3"})


class SelectionAndConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        self.conn = _make_mem_db()
        for name in ("h1", "h2", "h3"):
            (self.root / name).mkdir()
        self.settings = FleetSettings(
            fleet_dir=str(self.root / "f"),
            db_path=str(self.root / "f" / "fleet.sqlite3"),
            accounts=(
                Account("x-b", "X02", "codex", str(self.root / "h2"), None, 1, ()),
                Account("x-a2", "X03", "codex", str(self.root / "h3"), None, 0, ()),
                Account("x-a1", "X01", "codex", str(self.root / "h1"), None, 0, ()),
            ),
        )
        accounts.sync_inventory(self.conn, self.settings, self.now)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_selection_is_deterministic_sticky_and_allows_concurrency(self):
        choice = resolve("planner", "gpt-6.3-astra")

        # Deterministic: (order=0, ref="x-a1") beats (order=0, ref="x-a2") and (order=1, ref="x-b").
        sel = accounts.select_account(self.conn, choice, now=self.now, probe_fn=_ok_probe(self.now))
        self.assertEqual(sel, {"account": "x-a1"})

        # Sticky: current_ref="x-b" stays on x-b even though x-a1 has lower order.
        probed = []

        def tracking_probe(acct: Account, ch: LaunchChoice) -> Availability:
            probed.append(acct.ref)
            return Availability(acct.ref, True, "available", self.now, "ok")

        sel_sticky = accounts.select_account(
            self.conn, choice, current_ref="x-b", now=self.now, probe_fn=tracking_probe
        )
        self.assertEqual(sel_sticky, {"account": "x-b"})
        self.assertEqual(probed, ["x-b"])

        # Concurrent use allowed: active attempts on x-a1 do not make x-a1 unavailable.
        sessions.open_run(
            self.conn,
            request_id="req-open",
            run_id="run-1",
            goal="Goal",
            base_ref="HEAD",
            mode="build",
            manager={"name": "M", "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"},
        )
        s1 = sessions.start_session(
            self.conn,
            caller_id=self.conn.execute("SELECT root_session_id FROM runs WHERE id = 'run-1'").fetchone()[0],
            request_id="req-w1",
            run_id="run-1",
            role="worker",
            name="W1",
            brief="work",
        )
        acct_id = self.conn.execute("SELECT id FROM accounts WHERE account_ref = 'x-a1'").fetchone()[0]
        with self.conn:
            self.conn.execute(
                "INSERT INTO attempts(id, run_id, session_id, conversation_id, attempt_number, "
                "binding_generation, account_id, state, is_current, created_at, updated_at, revision) "
                "VALUES ('att-1', 'run-1', ?, NULL, 1, 1, ?, 'active', 1, ?, ?, 1)",
                (s1["session"]["id"], acct_id, self.now.isoformat(), self.now.isoformat()),
            )

        sel_concurrent = accounts.select_account(self.conn, choice, now=self.now, probe_fn=_ok_probe(self.now))
        self.assertEqual(sel_concurrent, {"account": "x-a1"})

        # When sticky current_ref="x-b" is benched, selection falls back to x-a1.
        accounts.record_limit(
            self.conn,
            account_ref="x-b",
            event_id="ev-xb",
            payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit. Try again at 2026-12-21T16:00:00Z."}},
            backend="codex",
            now=self.now,
        )
        sel_fallback = accounts.select_account(
            self.conn, choice, current_ref="x-b", now=self.now, probe_fn=_ok_probe(self.now)
        )
        self.assertEqual(sel_fallback, {"account": "x-a1"})

    def test_model_unavailable_never_substitutes_model(self):
        choice = resolve("planner", "gpt-6.3-astra", "xhigh")
        seen_choices = []

        def missing_probe(acct: Account, ch: LaunchChoice) -> Availability:
            seen_choices.append(ch)
            return Availability(acct.ref, False, "model_unavailable", self.now, f"{acct.ref} missing {ch.model}")

        res = accounts.select_account(self.conn, choice, now=self.now, probe_fn=missing_probe)
        self.assertEqual(res["result"], "model_unavailable")
        self.assertEqual(len(res["evidence"]), 3)
        self.assertTrue(all(c == choice for c in seen_choices))


class LimitClassificationAndResetTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        self.conn = _make_mem_db()
        for name in ("c1", "c2", "g1", "x1"):
            (self.root / name).mkdir()
        self.settings = FleetSettings(
            fleet_dir=str(self.root / "f"),
            db_path=str(self.root / "f" / "fleet.sqlite3"),
            accounts=(
                Account("c1", "C01", "claude-code", str(self.root / "c1"), None, 0, ()),
                Account("c2", "C02", "claude-code", str(self.root / "c2"), None, 1, ()),
                Account("g1", "G01", "gemini", str(self.root / "g1"), None, 0, ()),
                Account("x1", "X01", "codex", str(self.root / "x1"), None, 0, ()),
            ),
        )
        accounts.sync_inventory(self.conn, self.settings, self.now)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_only_usage_limit_benches_and_event_id_dedupes(self):
        sessions.open_run(
            self.conn,
            request_id="req-open",
            run_id="run-1",
            goal="Goal",
            base_ref="HEAD",
            mode="build",
            manager={"name": "M", "backend": "codex", "model": "gpt-6.3-astra", "effort": "xhigh"},
        )
        non_limit_cases = [
            ("g1", "gemini", {"code": -32000, "message": "Authentication required"}),  # auth_required
            ("x1", "codex", "SyntaxError: unexpected token"),  # unknown
            ("c1", "claude-code", "HTTP 429 Too Many Requests"),  # transient bare 429
            ("g1", "gemini", {"code": -32602, "message": "Unknown model id: foo"}),  # model_unavailable
            ("c1", "claude-code", {"type": "assistant", "content": "apiError: usage_limit_reached"}),  # assistant output
        ]
        for idx, (ref, backend, payload) in enumerate(non_limit_cases):
            res = accounts.record_limit(
                self.conn,
                account_ref=ref,
                event_id=f"non-limit-{idx}",
                payload=payload,
                backend=backend,
                now=self.now,
                run_id="run-1",
            )
            self.assertIsNone(res)

        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM benches").fetchone()[0], 0)

        # Real usage limit benches and emits account_benched event with typed data.
        b1 = accounts.record_limit(
            self.conn,
            account_ref="c1",
            event_id="ev-real-limit",
            payload={"apiError": "usage_limit_reached", "rate_limit_info": {"status": "rejected", "resetsAt": 1797868800}},
            backend="claude-code",
            now=self.now,
            run_id="run-1",
        )
        self.assertIsNotNone(b1)
        assert b1 is not None
        self.assertEqual(b1["reason_code"], "usage_limit")
        self.assertFalse(b1["is_estimate"])

        # Dedupe by event_id returns same bench without duplicating row or event.
        b1_dup = accounts.record_limit(
            self.conn,
            account_ref="c1",
            event_id="ev-real-limit",
            payload={"apiError": "usage_limit_reached", "rate_limit_info": {"status": "rejected", "resetsAt": 1797868800}},
            backend="claude-code",
            now=self.now + timedelta(seconds=10),
            run_id="run-1",
        )
        self.assertEqual(b1_dup["id"], b1["id"])
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM benches").fetchone()[0], 1)

        ev_rows = self.conn.execute(
            "SELECT action, subjects, data FROM events WHERE action = 'account_benched'"
        ).fetchall()
        self.assertEqual(len(ev_rows), 1)
        self.assertEqual(json.loads(ev_rows[0][1]), ["C01"])
        ev_data = json.loads(ev_rows[0][2])
        self.assertEqual(ev_data["reason_code"], "usage_limit")
        self.assertEqual(ev_data["limit_event_id"], "ev-real-limit")

    def test_confirmed_deadline_never_shortened_and_estimate_replaced(self):
        # 1. Confirmed deadline at +4h cannot be shortened by +2h confirmed or +1h estimate.
        b_4h = accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-4h",
            payload="You've hit your usage limit. Try again at 2026-12-21T18:00:00Z.",
            backend="codex",
            now=self.now,
        )
        self.assertFalse(b_4h["is_estimate"])

        b_2h = accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-2h",
            payload="You've hit your usage limit. Try again at 2026-12-21T16:00:00Z.",
            backend="codex",
            now=self.now,
        )
        self.assertEqual(b_2h["id"], b_4h["id"])

        b_est = accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-est",
            payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit."}},
            backend="codex",
            now=self.now,
        )
        self.assertEqual(b_est["id"], b_4h["id"])
        # Dedupe on ev-est still returns b_4h.
        self.assertEqual(
            accounts.record_limit(
                self.conn,
                account_ref="x1",
                event_id="ev-est",
                payload={"type": "turn.failed", "error": {"message": "You've hit your usage limit."}},
                backend="codex",
                now=self.now,
            )["id"],
            b_4h["id"],
        )

        choice_codex = resolve("planner", "gpt-6.3-astra")
        self.assertEqual(
            accounts.next_reset(self.conn, choice_codex, self.now),
            datetime(2026, 12, 21, 18, 0, 0, tzinfo=timezone.utc),
        )

        # 2. An existing estimated bench (+1h = 15:00) IS replaced by a confirmed +20m (14:20).
        b_g_est = accounts.record_limit(
            self.conn,
            account_ref="g1",
            event_id="ev-g-est",
            payload="Quota exceeded: usage limit reached",
            backend="gemini",
            now=self.now,
        )
        self.assertTrue(b_g_est["is_estimate"])

        b_g_conf = accounts.record_limit(
            self.conn,
            account_ref="g1",
            event_id="ev-g-conf",
            payload="RESOURCE_EXHAUSTED: Individual quota reached. Resets in 20m0s.",
            backend="gemini",
            now=self.now,
        )
        self.assertFalse(b_g_conf["is_estimate"])
        choice_gem = resolve("worker", "gemini-4-hydrogen", "high")
        self.assertEqual(
            accounts.next_reset(self.conn, choice_gem, self.now),
            datetime(2026, 12, 21, 14, 20, 0, tzinfo=timezone.utc),
        )

    def test_overlapping_windows_use_latest_reset_and_next_reset_uses_earliest_account(self):
        # c1 gets 5h (16:00) then weekly (Dec 25 00:00) -> effective for c1 is Dec 25.
        accounts.record_limit(
            self.conn,
            account_ref="c1",
            event_id="ev-c1-5h",
            payload="You've hit your usage limit · resets Dec 21, 2026 16:00 UTC",
            backend="claude-code",
            now=self.now,
        )
        accounts.record_limit(
            self.conn,
            account_ref="c1",
            event_id="ev-c1-wk",
            payload="You've hit your weekly limit · resets Dec 25, 2026 00:00 UTC",
            backend="claude-code",
            now=self.now,
        )
        # c2 gets 17:00.
        accounts.record_limit(
            self.conn,
            account_ref="c2",
            event_id="ev-c2-5h",
            payload="You've hit your usage limit · resets Dec 21, 2026 17:00 UTC",
            backend="claude-code",
            now=self.now,
        )

        choice = resolve("worker", "claude-sonnet-5-6")
        sel = accounts.select_account(self.conn, choice, now=self.now, probe_fn=_ok_probe(self.now))
        self.assertEqual(sel, {"result": "waiting_for_usage", "next_reset": datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc)})
        self.assertEqual(accounts.next_reset(self.conn, choice, self.now), datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc))

        # After c2 expires at 17:00, c2 is released and selected; c1 stays benched until Dec 25.
        released = accounts.release_expired(self.conn, datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc))
        self.assertEqual(released, 2)  # c1's 16:00 and c2's 17:00 both cleared; c1's Dec 25 remains.
        sel_after = accounts.select_account(
            self.conn,
            choice,
            now=datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc),
            probe_fn=_ok_probe(datetime(2026, 12, 21, 17, 0, 0, tzinfo=timezone.utc)),
        )
        self.assertEqual(sel_after, {"account": "c2"})

        # After Dec 25, c1 also expires, but sticky current_ref="c2" does NOT force move back!
        released2 = accounts.release_expired(self.conn, datetime(2026, 12, 25, 0, 5, 0, tzinfo=timezone.utc))
        self.assertEqual(released2, 1)
        sel_sticky = accounts.select_account(
            self.conn,
            choice,
            current_ref="c2",
            now=datetime(2026, 12, 25, 0, 5, 0, tzinfo=timezone.utc),
            probe_fn=_ok_probe(datetime(2026, 12, 25, 0, 5, 0, tzinfo=timezone.utc)),
        )
        self.assertEqual(sel_sticky, {"account": "c2"})

    def test_model_scoped_bench_leaves_other_models_available(self):
        accounts.record_limit(
            self.conn,
            account_ref="x1",
            event_id="ev-model-only",
            payload="You've hit your usage limit. Try again at 2026-12-21T16:00:00Z.",
            backend="codex",
            now=self.now,
            model="gpt-6.3-astra",
        )
        astra = resolve("planner", "gpt-6.3-astra", "xhigh")
        terra = resolve("planner", "gpt-6.1-terra", "max")
        self.assertEqual(
            accounts.select_account(self.conn, astra, now=self.now, probe_fn=_ok_probe(self.now))["result"],
            "waiting_for_usage",
        )
        self.assertEqual(
            accounts.select_account(self.conn, terra, now=self.now, probe_fn=_ok_probe(self.now)),
            {"account": "x1"},
        )


class RestartPersistenceTests(unittest.TestCase):
    def test_reopen_db_keeps_inventory_benches_and_samples(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db_path = str(root / "fleet" / "fleet.sqlite3")
            h1 = root / "x1"
            h2 = root / "x2"
            h1.mkdir()
            h2.mkdir()
            now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
            settings = FleetSettings(
                fleet_dir=str(root / "fleet"),
                db_path=db_path,
                accounts=(
                    Account("x1", "X01", "codex", str(h1), None, 0, ()),
                    Account("x2", "X02", "codex", str(h2), None, 1, ()),
                ),
            )
            conn1 = open_fleet_store(db_path)
            try:
                accounts.sync_inventory(conn1, settings, now)
                accounts.record_limit(
                    conn1,
                    account_ref="x1",
                    event_id="ev-persist",
                    payload="You've hit your usage limit. Try again at 2026-12-21T16:30:00Z.",
                    backend="codex",
                    now=now,
                )
                accounts.record_sample(
                    conn1,
                    account_ref="x1",
                    scope="5h",
                    used_fraction=1.0,
                    reset_at="2026-12-21T16:30:00Z",
                    source="app_server",
                    observed_at=now,
                )
            finally:
                conn1.close()

            conn2 = open_fleet_store(db_path)
            try:
                choice = resolve("planner", "gpt-6.3-astra")
                sel = accounts.select_account(
                    conn2, choice, now=now + timedelta(minutes=10), probe_fn=_ok_probe(now)
                )
                self.assertEqual(sel, {"account": "x2"})
                self.assertEqual(
                    accounts.next_reset(conn2, choice, now + timedelta(minutes=10)),
                    datetime(2026, 12, 21, 16, 30, 0, tzinfo=timezone.utc),
                )
                samples = accounts.latest_samples(conn2)
                self.assertEqual(len(samples), 1)
                self.assertEqual(samples[0]["account_ref"], "x1")
                self.assertEqual(samples[0]["used_fraction"], 1.0)
            finally:
                conn2.close()


class SamplingTests(unittest.TestCase):
    def setUp(self):
        self.conn = _make_mem_db()
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        (root / "x1").mkdir()
        settings = FleetSettings(
            fleet_dir=str(root / "f"),
            db_path=str(root / "f" / "fleet.sqlite3"),
            accounts=(Account("x1", "X01", "codex", str(root / "x1"), None, 0, ()),),
        )
        accounts.sync_inventory(self.conn, settings, self.now)

    def tearDown(self):
        self.conn.close()
        self.temp.cleanup()

    def test_record_and_latest_samples(self):
        accounts.record_sample(
            self.conn,
            account_ref="x1",
            scope="5h",
            used_fraction=0.25,
            reset_at="2026-12-21T17:00:00Z",
            source="app_server",
            observed_at=self.now,
        )
        accounts.record_sample(
            self.conn,
            account_ref="x1",
            scope="5h",
            used_fraction=0.0,
            reset_at="2026-12-21T19:00:00Z",
            source="app_server",
            observed_at=self.now + timedelta(minutes=5),
        )
        accounts.record_sample(
            self.conn,
            account_ref="x1",
            scope="weekly",
            used_fraction=None,
            reset_at=None,
            source="app_server",
            observed_at=self.now + timedelta(minutes=2),
        )
        latest = accounts.latest_samples(self.conn)
        self.assertEqual(len(latest), 2)
        by_scope = {s["scope"]: s for s in latest}
        self.assertEqual(by_scope["5h"]["used_fraction"], 0.0)
        self.assertEqual(by_scope["weekly"]["used_fraction"], None)

        with self.assertRaises(FleetError) as caught:
            accounts.record_sample(
                self.conn,
                account_ref="x1",
                scope="5h",
                used_fraction=1.2,
                reset_at=None,
                source="app_server",
                observed_at=self.now,
            )
        self.assertEqual(caught.exception.code, INVALID_ARGUMENT)

    def test_sample_codex_parses_rate_limits_without_printing(self):
        captured = {}

        def fake_runner(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            captured["input"] = kwargs.get("input", "")
            stdout = "\n".join([
                json.dumps({"id": 1, "result": {}}),
                json.dumps({
                    "id": 2,
                    "result": {
                        "rateLimits": {
                            "planType": "plus",
                            "primary": {"usedPercent": 42, "windowDurationMins": 300, "resetsAt": 1797887804},
                            "secondary": {"usedPercent": 15, "windowDurationMins": 10080, "resetsAt": 1798327161},
                        }
                    },
                }),
            ])
            return _completed(cmd, returncode=0, stdout=stdout)

        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            windows = accounts.sample_codex("/tmp/codex-home-1", runner=fake_runner)

        self.assertEqual(buf_out.getvalue(), "")
        self.assertEqual(buf_err.getvalue(), "")
        self.assertEqual(captured["cmd"], ["codex", "app-server"])
        self.assertEqual(captured["env"]["CODEX_HOME"], "/tmp/codex-home-1")
        self.assertIn("account/rateLimits/read", captured["input"])
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0]["scope"], "5h")
        self.assertEqual(windows[0]["used_fraction"], 0.42)
        self.assertEqual(windows[1]["scope"], "weekly")
        self.assertEqual(windows[1]["used_fraction"], 0.15)
        self.assertEqual(set(windows[0].keys()), {"scope", "used_fraction", "reset_at"})

        def timeout_runner(*args, **kwargs):
            raise subprocess.TimeoutExpired(cmd="codex", timeout=20)

        self.assertEqual(accounts.sample_codex("/tmp/codex-home-1", runner=timeout_runner), [])

    def test_sample_gemini_parses_only_window_fields_and_others_return_empty(self):
        captured = {}

        def fake_runner(cmd, **kwargs):
            captured["cmd"] = cmd
            captured["env"] = kwargs.get("env", {})
            payload = {
                "status": "ok",
                "command": {
                    "data": {
                        "email": "private@example.com",
                        "groups": [
                            {
                                "name": "Gemini Models",
                                "buckets": [
                                    {
                                        "window": "5h",
                                        "remaining_fraction": 0.98,
                                        "reset_time": "2026-12-21T19:00:00Z",
                                    },
                                    {
                                        "window": "weekly",
                                        "remaining_fraction": 0.75,
                                        "reset_time": "2026-12-25T00:00:00Z",
                                    },
                                ],
                            },
                            {
                                "name": "Unused Group",
                                "buckets": [
                                    {
                                        "window": "5h",
                                        "remaining_fraction": 1.0,
                                        "reset_time": "1970-01-01T00:00:00Z",
                                    }
                                ],
                            },
                        ],
                    }
                },
            }
            return _completed(cmd, returncode=0, stdout=json.dumps(payload))

        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            windows = accounts.sample_gemini("/tmp/agy-home-1", runner=fake_runner)

        self.assertEqual(buf_out.getvalue(), "")
        self.assertEqual(buf_err.getvalue(), "")
        self.assertEqual(captured["cmd"][1:], ["usage", "--json"])
        self.assertEqual(captured["env"]["HOME"], "/tmp/agy-home-1")
        self.assertEqual(len(windows), 2)
        self.assertEqual(windows[0], {"scope": "5h", "used_fraction": 0.02, "reset_at": "2026-12-21T19:00:00+00:00"})
        self.assertEqual(windows[1], {"scope": "weekly", "used_fraction": 0.25, "reset_at": "2026-12-25T00:00:00+00:00"})
        self.assertNotIn("private@example.com", json.dumps(windows))

        def forbidden_runner(*args, **kwargs):
            raise AssertionError("claude-code and deepseek must not execute a subprocess")

        self.assertEqual(accounts.sample_usage("claude-code", "/tmp/c1", runner=forbidden_runner), [])
        self.assertEqual(accounts.sample_usage("deepseek", None, runner=forbidden_runner), [])


if __name__ == "__main__":
    unittest.main()

"""Tests for hordebash.fleet.usage: how much of an account is used, told by the files and commands of its own client."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import types
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from hordebash.fleet import snapshot, usage

NOW = datetime.now(timezone.utc).replace(microsecond=0)
SOON = NOW + timedelta(hours=2)


def codex_says(used, week, reset=SOON):
    return json.dumps({"id": 2, "result": {"rateLimits": {"primary": {"usedPercent": used, "windowDurationMins": 300, "resetsAt": int(reset.timestamp())},
                                                          "secondary": {"usedPercent": week, "windowDurationMins": 10080, "resetsAt": int(reset.timestamp())}}}})


class UsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.codex, self.claude = Path(self.tmp.name, "codex"), Path(self.tmp.name, "claude")
        self.claude.mkdir()
        self.calls = []
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.executescript("CREATE TABLE accounts(id, provider, alias); CREATE TABLE account_profiles(account_id, home_path);"
                              "INSERT INTO accounts VALUES('x','codex','A01'),('c','claude-code','A02'),('d','deepseek','A03');")
        self.db.executemany("INSERT INTO account_profiles VALUES(?,?)", [("x", str(self.codex)), ("c", str(self.claude)), ("d", None)])

    def cache(self, percent, minutes_ago=0, reset=SOON):
        (self.claude / ".claude.json").write_text(json.dumps({"oauthAccount": {"emailAddress": "someone@example.com"}, "cachedUsageUtilization": {
            "fetchedAtMs": int((NOW - timedelta(minutes=minutes_ago)).timestamp() * 1000),
            "utilization": {"five_hour": None, "seven_day": {"utilization": percent, "resets_at": reset.isoformat()}}}}))

    def shown(self, reader):
        doc = snapshot.build_from_store(self.db, now=NOW, samples=reader.rows(self.db, NOW), emails=reader.emails)
        return {a["alias"]: ({w["scope"]: w["used"] for w in a["windows"]}, a["sample_age_s"]) for a in doc["accounts"]}, doc

    def client(self, turns=0, percent=34):
        def run(cmd, **kwargs):
            env = kwargs["env"]
            self.calls.append((cmd[-1] if "app-server" in cmd else cmd[2], env.get("CODEX_HOME") or env.get("CLAUDE_CONFIG_DIR")))
            if "app-server" in cmd and "account/read" in kwargs["input"]:
                return types.SimpleNamespace(stdout=json.dumps({"id": 2, "result": {"account": {"type": "chatgpt", "email": "me@example.com"}}}), returncode=0)
            if "app-server" in cmd:
                return types.SimpleNamespace(stdout=codex_says(40, 60), returncode=0)
            self.cache(percent)
            return types.SimpleNamespace(stdout=json.dumps({"num_turns": turns}), returncode=0)
        return run

    def settled(self, reader):
        self.shown(reader)
        reader.thread.join(5)
        reader.looked = float("-inf")
        return self.shown(reader)

    def test_asks_each_client_and_shows_numbers_and_the_address(self):
        self.cache(12, 50)
        reader = usage.Reader(self.client())
        seen, doc = self.settled(reader)
        self.assertEqual({k: v[0] for k, v in seen.items()}, {"A01": {"5h": .4, "weekly": .6}, "A02": {"weekly": .34}, "A03": {}})
        self.assertEqual(self.calls, [("app-server", str(self.codex))] * 2 + [("/usage", str(self.claude))])
        self.assertEqual(reader.muted, set())
        self.assertEqual([a["email"] for a in doc["accounts"]], ["me@example.com", "someone@example.com", None])
        self.assertEqual(json.dumps(doc).count("@"), 2)
        snapshot.validate(doc)

    def test_a_fresh_cache_is_enough(self):
        self.cache(12, 2)
        self.assertEqual(self.settled(usage.Reader(self.client()))[0]["A02"], ({"weekly": .12}, 120))
        self.assertEqual([c[0] for c in self.calls], ["app-server"] * 2)

    def test_never_asks_again_after_an_answer_took_a_model_turn(self):
        reader = usage.Reader(self.client(turns=1))
        self.settled(reader)
        self.assertEqual(reader.muted, {"c"})

    def test_a_window_that_started_anew_is_unknown_not_used_up(self):
        self.cache(97, 60, reset=NOW - timedelta(minutes=5))
        self.assertEqual(self.shown(usage.Reader(ask=False))[0]["A02"], ({}, None))

    def test_a_missing_client_leaves_the_rest_alone(self):
        run = self.client()

        def broken(cmd, **kwargs):
            if "/usage" in cmd:
                raise FileNotFoundError("claude")
            return run(cmd, **kwargs)
        seen = self.settled(usage.Reader(broken))[0]
        self.assertEqual((seen["A01"][0], seen["A02"]), ({"5h": .4, "weekly": .6}, ({}, None)))


if __name__ == "__main__":
    unittest.main()

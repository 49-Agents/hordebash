from __future__ import annotations

import contextlib
import io
import json
import os
import re
import subprocess
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from hordebash.fleet.availability import (
    Availability,
    choose_account,
    classify_error,
    owner_question,
    probe,
    reset_from,
)
from hordebash.fleet.config import Account
from hordebash.fleet.models import LaunchChoice, resolve

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "errors"


def _account(
    ref: str,
    provider: str,
    order: int = 0,
    home: str | None = None,
    selector: str | None = None,
    models: tuple[str, ...] = (),
) -> Account:
    return Account(
        ref=ref,
        alias=f"alias-{ref}",
        provider=provider,
        home=home if home is not None or selector is not None else f"/tmp/fake-{ref}",
        selector=selector,
        order=order,
        models=models,
    )


def _fake_completed(args, returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=args, returncode=returncode, stdout=stdout, stderr=stderr)


class FixtureSanityTests(unittest.TestCase):
    def test_error_fixtures_have_no_urls_emails_or_uuids(self):
        files = sorted(FIXTURES.iterdir())
        self.assertTrue(files)
        url_re = re.compile(r"https?://\S+", re.IGNORECASE)
        email_re = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
        uuid_re = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", re.I)
        for path in files:
            content = path.read_text(encoding="utf-8")
            with self.subTest(fixture=path.name):
                self.assertIsNone(url_re.search(content))
                self.assertIsNone(email_re.search(content))
                self.assertIsNone(uuid_re.search(content))


class ClassifyErrorTests(unittest.TestCase):
    def test_claude_1a_usage_limit_fixtures(self):
        records = json.loads((FIXTURES / "claude_usage_limit.json").read_text(encoding="utf-8"))
        self.assertEqual(len(records), 2)
        for record in records:
            self.assertEqual(classify_error("claude-code", record), "usage_limit")

    def test_claude_structured_usage_limit_rules(self):
        self.assertEqual(
            classify_error("claude-code", {"apiError": "usage_limit_reached"}),
            "usage_limit",
        )
        self.assertEqual(
            classify_error("claude-code", {"rate_limit_info": {"status": "rejected"}}),
            "usage_limit",
        )

    def test_claude_model_not_found_fixture(self):
        payload = json.loads((FIXTURES / "claude_model_not_found.json").read_text(encoding="utf-8"))
        text = (FIXTURES / "claude_model_not_found.txt").read_text(encoding="utf-8")
        self.assertEqual(classify_error("claude-code", payload), "model_unavailable")
        self.assertEqual(classify_error("claude-code", text), "model_unavailable")

    def test_codex_1a_usage_limit_fixture_and_rules(self):
        raw = (FIXTURES / "codex_usage_limit.jsonl").read_text(encoding="utf-8")
        self.assertEqual(classify_error("codex", raw), "usage_limit")
        turn_failed = json.loads(raw.splitlines()[-1])
        self.assertEqual(classify_error("codex", turn_failed), "usage_limit")
        for msg in (
            "Your workspace is out of credits.",
            "You've hit your usage limit. Try again later.",
            "usage limit exceeded",
        ):
            event = {"type": "turn.failed", "error": {"message": msg}}
            self.assertEqual(classify_error("codex", event), "usage_limit")

    def test_codex_model_not_found_fixture(self):
        raw = (FIXTURES / "codex_model_not_found.jsonl").read_text(encoding="utf-8")
        self.assertEqual(classify_error("codex", raw), "model_unavailable")
        turn_failed = json.loads(raw.splitlines()[-1])
        self.assertEqual(classify_error("codex", turn_failed), "model_unavailable")

    def test_gemini_usage_limit_and_auth_and_model_not_found(self):
        limit_text = (FIXTURES / "gemini_usage_limit.txt").read_text(encoding="utf-8")
        third_party = (FIXTURES / "gemini_third_party_usage_limit.txt").read_text(encoding="utf-8")
        auth_payload = json.loads((FIXTURES / "gemini_auth_required.json").read_text(encoding="utf-8"))
        model_payload = json.loads((FIXTURES / "agy_model_not_found.json").read_text(encoding="utf-8"))

        self.assertEqual(classify_error("gemini", limit_text), "usage_limit")
        self.assertEqual(classify_error("gemini", third_party), "usage_limit")
        self.assertEqual(classify_error("gemini", auth_payload), "auth_required")
        self.assertEqual(classify_error("gemini", "Authentication required"), "auth_required")
        self.assertEqual(classify_error("gemini", model_payload), "model_unavailable")

    def test_deepseek_structured_and_text_classification(self):
        self.assertEqual(classify_error("deepseek", {"code": "QUOTA", "message": "insufficient quota"}), "usage_limit")
        self.assertEqual(classify_error("deepseek", {"ready": False, "reason": "upstream_model_missing"}), "model_unavailable")
        self.assertEqual(classify_error("deepseek", {"ready": False, "reason": "invalid_api_key"}), "auth_required")
        self.assertEqual(classify_error("deepseek", {"code": "RATE_LIMIT", "status": 429}), "transient")
        self.assertEqual(classify_error("deepseek", {"ready": False, "reason": "upstream_unreachable"}), "transient")

    def test_bare_429_overloaded_timeouts_and_connection_errors_are_transient(self):
        transient_cases = [
            ("claude-code", "HTTP 429 Too Many Requests"),
            ("claude-code", {"apiErrorStatus": 429, "apiErrorType": "rate_limit_error", "isApiErrorMessage": True}),
            ("codex", "HTTP 429"),
            ("gemini", "transport error (ResourceExhausted, HTTP 429): RESOURCE_EXHAUSTED (code 429)"),
            ("claude-code", "API is overloaded, please retry"),
            ("codex", "Request timed out after 30s"),
            ("gemini", "ConnectionError: ECONNREFUSED 127.0.0.1"),
            ("deepseek", "ConnectionResetError: socket hang up"),
        ]
        for backend, payload in transient_cases:
            with self.subTest(backend=backend, payload=payload):
                self.assertEqual(classify_error(backend, payload), "transient")

    def test_quoted_quota_text_in_model_output_is_never_a_limit(self):
        assistant_payloads = [
            (
                "claude-code",
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "The log says apiError: usage_limit_reached"}],
                    },
                },
            ),
            (
                "claude-code",
                {
                    "type": "result",
                    "is_error": False,
                    "result": "You've hit your weekly limit · resets Dec 5, 7pm (America/New_York)",
                },
            ),
            (
                "codex",
                {
                    "type": "item.completed",
                    "item": {
                        "type": "agent_message",
                        "text": "Your workspace is out of credits. Add credits to continue.",
                    },
                },
            ),
            (
                "gemini",
                {
                    "method": "session/update",
                    "params": {
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "RESOURCE_EXHAUSTED: Individual quota reached"},
                        }
                    },
                },
            ),
            (
                "deepseek",
                {
                    "role": "assistant",
                    "content": "Quota exceeded example: insufficient quota",
                },
            ),
        ]
        for backend, payload in assistant_payloads:
            with self.subTest(backend=backend):
                self.assertNotEqual(classify_error(backend, payload), "usage_limit")
                self.assertEqual(classify_error(backend, payload), "unknown")

    def test_unknown_payload(self):
        self.assertEqual(classify_error("codex", ""), "unknown")
        self.assertEqual(classify_error("codex", "SyntaxError: unexpected token"), "unknown")
        self.assertEqual(classify_error("claude-code", {}), "unknown")


class ResetParsingTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 14, 0, 0, tzinfo=timezone.utc)

    def test_claude_epoch_resets_at_from_1a_fixture(self):
        records = json.loads((FIXTURES / "claude_usage_limit.json").read_text(encoding="utf-8"))
        d1, est1 = reset_from("claude-code", records[0], self.now)
        self.assertEqual(d1, datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc))
        self.assertFalse(est1)
        d2, est2 = reset_from("claude-code", records[1], self.now)
        self.assertEqual(d2, datetime(2026, 12, 18, 3, 0, 0, tzinfo=timezone.utc))
        self.assertFalse(est2)

    def test_claude_text_date_with_timezone(self):
        text = "You've hit your weekly limit · resets Dec 5, 7pm (America/New_York)"
        deadline, estimate = reset_from("claude-code", text, datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc))
        self.assertEqual(deadline, datetime(2026, 12, 6, 0, 0, 0, tzinfo=timezone.utc))
        self.assertFalse(estimate)

    def test_gemini_relative_duration_from_1a_fixtures(self):
        text1 = (FIXTURES / "gemini_usage_limit.txt").read_text(encoding="utf-8")
        d1, est1 = reset_from("gemini", text1, self.now)
        self.assertEqual(d1, self.now + timedelta(hours=4, minutes=5, seconds=45))
        self.assertFalse(est1)

        text2 = (FIXTURES / "gemini_third_party_usage_limit.txt").read_text(encoding="utf-8")
        d2, est2 = reset_from("gemini", text2, self.now)
        self.assertEqual(d2, self.now + timedelta(hours=3, minutes=9, seconds=38))
        self.assertFalse(est2)

    def test_try_again_at_date_formats(self):
        d1, est1 = reset_from("codex", "Usage limit reached. Please try again at Dec 21, 2026 8:30 PM UTC.", self.now)
        self.assertEqual(d1, datetime(2026, 12, 21, 20, 30, 0, tzinfo=timezone.utc))
        self.assertFalse(est1)

        d2, est2 = reset_from("codex", "You've hit your usage limit. Try again at 2026-12-21T22:15:30Z.", self.now)
        self.assertEqual(d2, datetime(2026, 12, 21, 22, 15, 30, tzinfo=timezone.utc))
        self.assertFalse(est2)

    def test_a_time_without_a_zone_is_this_computers_clock(self):
        self.addCleanup(time.tzset)
        now = datetime(2026, 12, 22, 18, 2, 32, tzinfo=timezone.utc)
        notice = "\u25a0 You've hit your usage limit. Upgrade to Pro or try again at {}."
        with mock.patch.dict(os.environ, {"TZ": "America/New_York"}):
            time.tzset()
            for said, meant in (("5:35 PM", datetime(2026, 12, 22, 22, 35, tzinfo=timezone.utc)),
                                ("9:00 AM", datetime(2026, 12, 23, 14, 0, tzinfo=timezone.utc)),          # already past today
                                ("Dec 26, 2026 7:00 PM", datetime(2026, 12, 27, 0, 0, tzinfo=timezone.utc)),
                                ("5:35 PM (UTC)", datetime(2026, 12, 23, 17, 35, tzinfo=timezone.utc))):
                with self.subTest(said):
                    self.assertEqual(reset_from("codex", notice.format(said), now), (meant, False))

    def test_unknown_reset_on_usage_limit_uses_one_hour_estimate(self):
        raw = (FIXTURES / "codex_usage_limit.jsonl").read_text(encoding="utf-8")
        deadline, estimate = reset_from("codex", raw, self.now)
        self.assertEqual(deadline, self.now + timedelta(hours=1))
        self.assertTrue(estimate)

        d2, est2 = reset_from("claude-code", {"apiError": "usage_limit_reached"}, self.now)
        self.assertEqual(d2, self.now + timedelta(hours=1))
        self.assertTrue(est2)

    def test_non_limit_returns_none(self):
        self.assertEqual(reset_from("codex", "HTTP 429", self.now), (None, False))
        model_err = (FIXTURES / "codex_model_not_found.jsonl").read_text(encoding="utf-8")
        self.assertEqual(reset_from("codex", model_err, self.now), (None, False))
        self.assertEqual(
            reset_from("claude-code", {"type": "assistant", "content": "Resets in 4h5m45s"}, self.now),
            (None, False),
        )


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 15, 0, 0, tzinfo=timezone.utc)

    def test_codex_probe_parses_model_list_and_efforts(self):
        choice = resolve("planner", "gpt-6.3-astra")
        account = _account("c1", "codex", home="/tmp/codex-home-1")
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
                        "data": [
                            {
                                "id": "gpt-6.3-astra",
                                "model": "gpt-6.3-astra",
                                "hidden": False,
                                "supportedReasoningEfforts": [
                                    {"reasoningEffort": "high"},
                                    {"reasoningEffort": "xhigh"},
                                ],
                            }
                        ],
                        "nextCursor": None,
                    },
                }),
            ])
            return _fake_completed(cmd, returncode=0, stdout=stdout)

        avail = probe(account, choice, runner=fake_runner, now=self.now)
        self.assertEqual(avail.account_ref, "c1")
        self.assertTrue(avail.available)
        self.assertEqual(avail.reason, "available")
        self.assertEqual(avail.observed_at, self.now)
        self.assertEqual(captured["cmd"], ["codex", "app-server"])
        self.assertEqual(captured["env"]["CODEX_HOME"], "/tmp/codex-home-1")
        self.assertIn('"method": "model/list"', captured["input"])

    def test_codex_probe_missing_model_or_effort(self):
        account = _account("c1", "codex", home="/tmp/codex-home-1")

        def missing_runner(cmd, **kwargs):
            return _fake_completed(cmd, stdout=json.dumps({"id": 2, "result": {"data": []}}))

        avail = probe(account, resolve("planner", "gpt-6.3-astra"), runner=missing_runner, now=self.now)
        self.assertIs(avail.available, False)
        self.assertEqual(avail.reason, "model_unavailable")

        def no_effort_runner(cmd, **kwargs):
            payload = {
                "id": 2,
                "result": {
                    "data": [{
                        "id": "gpt-6.3-astra",
                        "model": "gpt-6.3-astra",
                        "supportedReasoningEfforts": [{"reasoningEffort": "low"}],
                    }]
                },
            }
            return _fake_completed(cmd, stdout=json.dumps(payload))

        avail2 = probe(account, resolve("planner", "gpt-6.3-astra", "xhigh"), runner=no_effort_runner, now=self.now)
        self.assertIs(avail2.available, False)
        self.assertEqual(avail2.reason, "model_unavailable")

    def test_gemini_probe_parses_agy_models_and_errors(self):
        choice = resolve("worker", "gemini-4-hydrogen", "high")
        account = _account("g1", "gemini", home="/tmp/agy-home-1")
        seen = {}

        def ok_runner(cmd, **kwargs):
            seen["cmd"] = cmd
            seen["env"] = kwargs.get("env", {})
            out = "gemini-4-hydrogen-high\tGemini Hydrogen (High)\ngemini-4-hydrogen-low\tGemini Hydrogen (Low)\n"
            return _fake_completed(cmd, returncode=0, stdout=out)

        avail = probe(account, choice, runner=ok_runner, now=self.now)
        self.assertTrue(avail.available)
        self.assertEqual(seen["cmd"][1], "models")
        self.assertEqual(seen["env"]["HOME"], "/tmp/agy-home-1")

        missing_choice = resolve("worker", "gemini-4-carbon", "high")
        avail_missing = probe(account, missing_choice, runner=ok_runner, now=self.now)
        self.assertIs(avail_missing.available, False)
        self.assertEqual(avail_missing.reason, "model_unavailable")

        def unsigned_runner(cmd, **kwargs):
            return _fake_completed(
                cmd,
                returncode=1,
                stderr="Error: Please sign in to view available models. Launch the CLI without arguments to sign in.",
            )

        avail_auth = probe(account, choice, runner=unsigned_runner, now=self.now)
        self.assertIs(avail_auth.available, False)
        self.assertEqual(avail_auth.reason, "auth_required")

    def test_deepseek_probe_parses_json_and_never_prints(self):
        choice = resolve("worker", "deepseek-harness")
        account = _account("d1", "deepseek", selector="ds-default")

        def ready_runner(cmd, **kwargs):
            return _fake_completed(
                cmd,
                returncode=0,
                stdout=json.dumps({"ready": True, "reason": "ready", "secret": "sk-must-not-print"}),
            )

        buf_out, buf_err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(buf_out), contextlib.redirect_stderr(buf_err):
            avail = probe(account, choice, runner=ready_runner, now=self.now)
        self.assertEqual(buf_out.getvalue(), "")
        self.assertEqual(buf_err.getvalue(), "")
        self.assertTrue(avail.available)
        self.assertNotIn("sk-must-not-print", avail.evidence)

        for reason, expected_reason in (
            ("upstream_model_missing", "model_unavailable"),
            ("invalid_api_key", "auth_required"),
            ("upstream_unreachable", "transient"),
        ):
            def fail_runner(cmd, _reason=reason, **kwargs):
                return _fake_completed(cmd, returncode=1, stdout=json.dumps({"ready": False, "reason": _reason}))

            res = probe(account, choice, runner=fail_runner, now=self.now)
            self.assertIs(res.available, False)
            self.assertEqual(res.reason, expected_reason)

    def test_claude_probe_returns_unknown_for_catalog_and_false_outside(self):
        account = _account("a1", "claude-code", home="/tmp/claude-home-1")

        def forbidden_runner(*args, **kwargs):
            raise AssertionError("claude-code probe must not execute a subprocess")

        avail = probe(account, resolve("worker", "claude-sonnet-5-6"), runner=forbidden_runner, now=self.now)
        self.assertIsNone(avail.available)
        self.assertEqual(avail.reason, "unknown")

        non_catalog = LaunchChoice("worker", "claude-code", "claude-nonexistent-0", "xhigh", "named")
        avail_missing = probe(account, non_catalog, runner=forbidden_runner, now=self.now)
        self.assertIs(avail_missing.available, False)
        self.assertEqual(avail_missing.reason, "model_unavailable")


class ChooseAccountTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 15, 0, 0, tzinfo=timezone.utc)
        self.choice = resolve("planner", "gpt-6.3-astra")

    def test_first_eligible_in_order_ref_order_selected(self):
        a2 = _account("b-second", "codex", order=1)
        a1_tie = _account("a-tie", "codex", order=0)
        a1_other = _account("z-tie", "codex", order=0)
        other_backend = _account("claude-1", "claude-code", order=-5)

        seen_order = []

        def fake_probe(account, choice):
            seen_order.append(account.ref)
            return Availability(account.ref, True, "available", self.now, "ok")

        res = choose_account(
            self.choice,
            [a2, other_backend, a1_other, a1_tie],
            probe_fn=fake_probe,
            benches={},
            now=self.now,
        )
        self.assertEqual(res["result"], "selected")
        self.assertEqual(res["account"], a1_tie)
        self.assertEqual(seen_order, ["a-tie"])

    def test_accepts_unknown_probe_availability_none(self):
        choice = resolve("worker", "claude-opus-5-6")
        acct = _account("c1", "claude-code", order=0)
        res = choose_account(choice, [acct], probe_fn=probe, benches={}, now=self.now)
        self.assertEqual(res["result"], "selected")
        self.assertEqual(res["account"], acct)
        self.assertIsNone(res["availability"].available)

    def test_benched_skipped_and_expired_bench_eligible(self):
        a1 = _account("c1", "codex", order=0)
        a2 = _account("c2", "codex", order=1)
        a3 = _account("c3", "codex", order=2)

        def ok_probe(account, choice):
            return Availability(account.ref, True, "available", self.now, "ok")

        benches = {
            "c1": self.now + timedelta(minutes=30),
            "c2": self.now - timedelta(seconds=1),
        }
        res = choose_account(self.choice, [a1, a2, a3], probe_fn=ok_probe, benches=benches, now=self.now)
        self.assertEqual(res["result"], "selected")
        self.assertEqual(res["account"], a2)

    def test_all_benched_returns_waiting_for_usage_with_earliest_reset(self):
        a1 = _account("c1", "codex", order=0)
        a2 = _account("c2", "codex", order=1)
        t_later = self.now + timedelta(hours=2)
        t_earlier = self.now + timedelta(minutes=25)
        benches = {"c1": t_later, "c2": t_earlier}

        def never_called(*args):
            raise AssertionError("benched accounts should not be probed")

        res = choose_account(self.choice, [a1, a2], probe_fn=never_called, benches=benches, now=self.now)
        self.assertEqual(res, {"result": "waiting_for_usage", "next_reset": t_earlier})

    def test_all_missing_returns_model_unavailable_without_substitution(self):
        a1 = _account("c1", "codex", order=0)
        a2 = _account("c2", "codex", order=1)
        other = _account("g1", "gemini", order=0)
        probed_choices = []

        def missing_probe(account, choice):
            probed_choices.append(choice)
            return Availability(account.ref, False, "model_unavailable", self.now, f"{account.ref} missing {choice.model}")

        res = choose_account(self.choice, [a1, a2, other], probe_fn=missing_probe, benches={}, now=self.now)
        self.assertEqual(res["result"], "model_unavailable")
        self.assertEqual(len(res["evidence"]), 2)
        self.assertTrue(all(c == self.choice for c in probed_choices))

    def test_no_accounts_for_backend_returns_model_unavailable(self):
        other = _account("g1", "gemini", order=0)
        res = choose_account(self.choice, [other], probe_fn=probe, benches={}, now=self.now)
        self.assertEqual(res["result"], "model_unavailable")
        self.assertIn("no signed-in account", res["evidence"])


class OwnerQuestionTests(unittest.TestCase):
    def test_owner_question_strips_paths_emails_urls_ids_and_secrets(self):
        choice = resolve("planner", "gpt-6.3-astra", "xhigh")
        raw_evidence = [
            "Error for owner@example.com in /home/user/.codex-work/auth.json",
            "See https://example.com/status?token=secret123 id 00000000-1111-7222-8333-444444444444",
            "Bearer sk-ant-secretvalue12345 user-EXAMPLEexampleEXAMPLE00",
        ]
        q = owner_question(choice, raw_evidence)
        self.assertEqual(set(q.keys()), {"text", "requested"})
        self.assertEqual(
            q["requested"],
            {
                "role": "planner",
                "backend": "codex",
                "model": "gpt-6.3-astra",
                "effort": "xhigh",
                "source": "named",
            },
        )
        text = q["text"]
        self.assertIn("gpt-6.3-astra", text)
        self.assertIn("xhigh", text)
        for forbidden in (
            "owner@example.com",
            "/home/user/.codex-work",
            "https://example.com",
            "00000000-1111-7222-8333-444444444444",
            "sk-ant-secretvalue12345",
            "user-EXAMPLEexampleEXAMPLE00",
        ):
            self.assertNotIn(forbidden, text)


if __name__ == "__main__":
    unittest.main()

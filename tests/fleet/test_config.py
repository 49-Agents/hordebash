import builtins
import json
import os
import tempfile
import unittest
from pathlib import Path

from hordebash.fleet.config import (
    Account,
    DEFAULT_CLIENTS,
    FleetSettings,
    accounts_for,
    default_settings,
    load_settings,
)
from hordebash.fleet import errors
from hordebash.fleet.errors import FleetError, INVALID_SETTINGS


class ErrorTests(unittest.TestCase):
    EXPECTED_CODES = {
        "not_bound", "forbidden", "start_disabled", "model_unavailable", "waiting_for_usage",
        "release_required", "stale_release", "incomplete_result", "claim_expired",
        "idempotency_conflict", "continuity_error", "closed", "invalid_argument",
        "invalid_settings",
    }

    def test_code_constants_and_all_codes(self):
        self.assertEqual(errors.NOT_BOUND, "not_bound")
        self.assertEqual(errors.FORBIDDEN, "forbidden")
        self.assertEqual(errors.START_DISABLED, "start_disabled")
        self.assertEqual(errors.MODEL_UNAVAILABLE, "model_unavailable")
        self.assertEqual(errors.WAITING_FOR_USAGE, "waiting_for_usage")
        self.assertEqual(errors.RELEASE_REQUIRED, "release_required")
        self.assertEqual(errors.STALE_RELEASE, "stale_release")
        self.assertEqual(errors.INCOMPLETE_RESULT, "incomplete_result")
        self.assertEqual(errors.CLAIM_EXPIRED, "claim_expired")
        self.assertEqual(errors.IDEMPOTENCY_CONFLICT, "idempotency_conflict")
        self.assertEqual(errors.CONTINUITY_ERROR, "continuity_error")
        self.assertEqual(errors.CLOSED, "closed")
        self.assertEqual(errors.INVALID_ARGUMENT, "invalid_argument")
        self.assertEqual(errors.INVALID_SETTINGS, "invalid_settings")
        self.assertIsInstance(errors.ALL_CODES, frozenset)
        self.assertEqual(errors.ALL_CODES, frozenset(self.EXPECTED_CODES))

    def test_fleet_error_attributes_and_to_dict(self):
        error = FleetError("not_bound", "no registration")
        self.assertIsInstance(error, Exception)
        self.assertEqual(error.code, "not_bound")
        self.assertEqual(error.message, "no registration")
        self.assertIsNone(error.retry_after)
        self.assertIsNone(error.details)
        self.assertEqual(str(error), "no registration")
        self.assertEqual(error.to_dict(), {"code": "not_bound", "message": "no registration"})

    def test_fleet_error_to_dict_includes_optional_keys_only_when_set(self):
        error = FleetError("waiting_for_usage", "all accounts exhausted", retry_after="2026-12-21T15:00:00Z",
                           details={"earliest_reset": "2026-12-21T15:00:00Z"})
        self.assertEqual(error.to_dict(), {
            "code": "waiting_for_usage",
            "message": "all accounts exhausted",
            "retry_after": "2026-12-21T15:00:00Z",
            "details": {"earliest_reset": "2026-12-21T15:00:00Z"},
        })
        only_retry = FleetError("waiting_for_usage", "wait", retry_after="later")
        self.assertEqual(only_retry.to_dict(), {"code": "waiting_for_usage", "message": "wait",
                                                "retry_after": "later"})
        only_details = FleetError("model_unavailable", "gone", details={"requested": "x"})
        self.assertEqual(only_details.to_dict(), {"code": "model_unavailable", "message": "gone",
                                                  "details": {"requested": "x"}})


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.settings_file = self.root / "settings.json"
        self._env = {key: os.environ.get(key) for key in
                     ("HOME", "HORDEBASH_FLEET_SETTINGS", "HORDEBASH_STATE", "HORDEBASH_LOCAL_CONFIG")}
        os.environ["HOME"] = str(self.root / "home")
        os.environ.pop("HORDEBASH_FLEET_SETTINGS", None)

    def tearDown(self):
        for key, value in self._env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def write(self, data, path=None):
        path = path or self.settings_file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def load_error(self, data, path=None):
        target = self.write(data, path)
        with self.assertRaises(FleetError) as caught:
            load_settings(str(target))
        self.assertEqual(caught.exception.code, INVALID_SETTINGS)
        return caught.exception

    def sample_account(self, **overrides):
        item = {"ref": "c01", "alias": "C01", "provider": "claude-code", "home": str(self.root / "claude-a")}
        item.update(overrides)
        return item

    def test_missing_file_gives_defaults_with_no_accounts(self):
        settings = load_settings(str(self.root / "absent.json"))
        expected_dir = str(Path(os.environ["HOME"]) / ".hordebash" / "fleet")
        self.assertEqual(settings.fleet_dir, expected_dir)
        self.assertEqual(settings.db_path, os.path.join(expected_dir, "fleet.sqlite3"))
        self.assertEqual(settings.mcp_host, "127.0.0.1")
        self.assertEqual(settings.mcp_port, 2151)
        self.assertEqual(settings.web_host, "127.0.0.1")
        self.assertEqual(settings.web_port, 2150)
        self.assertEqual(settings.clients, {"claude-code": "claude", "codex": "codex",
                                            "gemini": "agy acp",
                                            "deepseek": "deep --hordebash"})
        self.assertEqual(settings.accounts, ())

    def test_env_overrides_settings_path(self):
        self.write({"fleet_dir": "~/override-fleet"})
        os.environ["HORDEBASH_FLEET_SETTINGS"] = str(self.settings_file)
        settings = load_settings()
        self.assertEqual(settings.fleet_dir, os.path.expanduser("~/override-fleet"))

    def test_expands_tilde_in_paths(self):
        self.write({"fleet_dir": "~/my-fleet", "db_path": "~/db/fleet.sqlite3",
                    "accounts": [self.sample_account(home="~/claude-a")]})
        settings = load_settings(str(self.settings_file))
        home = os.environ["HOME"]
        self.assertEqual(settings.fleet_dir, os.path.join(home, "my-fleet"))
        self.assertEqual(settings.db_path, os.path.join(home, "db", "fleet.sqlite3"))
        self.assertEqual(settings.accounts[0].home, os.path.join(home, "claude-a"))

    def test_default_db_path_follows_default_fleet_dir(self):
        self.write({})
        settings = load_settings(str(self.settings_file))
        home = os.environ["HOME"]
        fleet_dir = os.path.join(home, ".hordebash", "fleet")
        self.assertEqual(settings.db_path, os.path.join(fleet_dir, "fleet.sqlite3"))

    def test_clients_merge_with_defaults(self):
        self.write({"clients": {"codex": "/opt/codex", "custom": "run-me"}})
        settings = load_settings(str(self.settings_file))
        merged = dict(DEFAULT_CLIENTS)
        merged.update({"codex": "/opt/codex", "custom": "run-me"})
        self.assertEqual(settings.clients, merged)

    def test_accounts_parse_with_optional_order_and_models(self):
        self.write({"accounts": [
            {"ref": "c02", "alias": "C02", "provider": "claude-code", "home": str(self.root / "b"),
             "order": 2, "models": ["claude-opus-5-6"]},
            {"ref": "d01", "alias": "D01", "provider": "deepseek", "selector": "acct-a"},
        ]})
        settings = load_settings(str(self.settings_file))
        first, second = settings.accounts
        self.assertIsInstance(first, Account)
        self.assertEqual(first.models, ("claude-opus-5-6",))
        self.assertEqual(first.order, 2)
        self.assertIsNone(first.selector)
        self.assertEqual(second.selector, "acct-a")
        self.assertIsNone(second.home)
        self.assertEqual(second.order, 1)
        self.assertEqual(second.models, ())

    def test_dataclasses_are_frozen(self):
        settings = default_settings()
        with self.assertRaises(Exception):
            settings.db_path = "other"
        account = Account("c01", "C01", "claude-code", "/tmp/a", None, 0, ())
        with self.assertRaises(Exception):
            account.order = 5

    def test_unknown_provider_rejected(self):
        self.load_error({"accounts": [self.sample_account(provider="openai")]})
        self.load_error({"accounts": [self.sample_account(provider="claude")]})

    def test_missing_ref_alias_or_provider_rejected(self):
        self.load_error({"accounts": [self.sample_account(ref="")]})
        self.load_error({"accounts": [self.sample_account(alias="")]})
        item = self.sample_account()
        del item["alias"]
        self.load_error({"accounts": [item]})
        item = self.sample_account()
        del item["provider"]
        self.load_error({"accounts": [item]})
        item = self.sample_account()
        del item["ref"]
        self.load_error({"accounts": [item]})

    def test_duplicate_ref_rejected(self):
        self.load_error({"accounts": [
            self.sample_account(home=str(self.root / "a")),
            self.sample_account(home=str(self.root / "b")),
        ]})

    def test_duplicate_home_rejected(self):
        self.load_error({"accounts": [
            self.sample_account(ref="c01", home=str(self.root / "a")),
            self.sample_account(ref="c02", home=str(self.root / "a")),
        ]})

    def test_duplicate_home_via_symlink_rejected(self):
        real = self.root / "real-home"
        real.mkdir()
        os.symlink(real, self.root / "link-home")
        self.load_error({"accounts": [
            self.sample_account(ref="c01", home=str(real)),
            self.sample_account(ref="c02", home=str(self.root / "link-home")),
        ]})

    def test_same_home_for_different_providers_is_distinct(self):
        self.write({"accounts": [
            self.sample_account(ref="c01", provider="claude-code", home=str(self.root / "shared")),
            self.sample_account(ref="x01", provider="codex", home=str(self.root / "shared")),
        ]})
        settings = load_settings(str(self.settings_file))
        self.assertEqual(len(settings.accounts), 2)

    def test_duplicate_selector_rejected(self):
        self.load_error({"accounts": [
            {"ref": "d01", "alias": "D01", "provider": "deepseek", "selector": "acct-a"},
            {"ref": "d02", "alias": "D02", "provider": "deepseek", "selector": "acct-a"},
        ]})

    def test_same_selector_for_different_providers_is_distinct(self):
        self.write({"accounts": [
            {"ref": "d01", "alias": "D01", "provider": "deepseek", "selector": "acct-a"},
            {"ref": "x01", "alias": "X01", "provider": "codex", "selector": "acct-a"},
        ]})
        self.assertEqual(len(load_settings(str(self.settings_file)).accounts), 2)

    def test_account_needs_a_home_or_selector(self):
        item = self.sample_account()
        del item["home"]
        self.load_error({"accounts": [item]})

    def test_non_loopback_hosts_rejected(self):
        with self.assertRaises(FleetError) as caught:
            FleetSettings(fleet_dir="/f", db_path="/f/db", mcp_host="0.0.0.0")
        self.assertEqual(caught.exception.code, INVALID_SETTINGS)
        with self.assertRaises(FleetError) as caught:
            FleetSettings(fleet_dir="/f", db_path="/f/db", web_host="192.168.1.5")
        self.assertEqual(caught.exception.code, INVALID_SETTINGS)
        with self.assertRaises(FleetError) as caught:
            FleetSettings(fleet_dir="/f", db_path="/f/db", web_host="localhost")
        self.assertEqual(caught.exception.code, INVALID_SETTINGS)
        FleetSettings(fleet_dir="/f", db_path="/f/db", mcp_host="::1", web_host="127.0.0.1")

    def test_equal_ports_rejected(self):
        self.load_error({"mcp_port": 2200, "web_port": 2200})
        self.load_error({"mcp_port": 2150})
        self.load_error({"web_port": 2151})

    def test_unknown_top_level_keys_rejected(self):
        self.load_error({"accounts": [], "extra": True})
        self.load_error({"accounts": [], "mcp_ports": 1})

    def test_credential_keys_and_values_rejected(self):
        self.load_error({"accounts": [], "token": "x"})
        self.load_error({"accounts": [], "github_token": "x"})
        self.load_error({"accounts": [], "client_secret": "x"})
        self.load_error({"accounts": [], "db_password": "x"})
        self.load_error({"clients": {"codex": "codex --api_key abc"}})
        self.load_error({"accounts": [self.sample_account(api_key="abc")]})
        self.load_error({"accounts": [self.sample_account(home="/tmp/password-home")]})
        self.load_error({"accounts": [self.sample_account(alias="SECRET-one")]})
        self.load_error({"fleet_dir": "/tmp/token-dir"})

    def test_invalid_json_and_wrong_shapes_rejected(self):
        self.settings_file.write_text("{not json", encoding="utf-8")
        with self.assertRaises(FleetError) as caught:
            load_settings(str(self.settings_file))
        self.assertEqual(caught.exception.code, INVALID_SETTINGS)
        self.load_error([1, 2, 3])
        self.load_error({"accounts": {}})
        self.load_error({"clients": []})
        self.load_error({"mcp_port": "2151"})
        self.load_error({"fleet_dir": 5})
        self.load_error({"accounts": ["nope"]})
        self.load_error({"accounts": [self.sample_account(order="first")]})
        self.load_error({"accounts": [self.sample_account(models="claude-opus-5-6")]})

    def test_accounts_for_sorted_by_order_then_ref(self):
        self.write({"accounts": [
            {"ref": "c03", "alias": "C03", "provider": "claude-code", "home": str(self.root / "3"), "order": 2},
            {"ref": "c02", "alias": "C02", "provider": "claude-code", "home": str(self.root / "2"), "order": 1},
            {"ref": "c01", "alias": "C01", "provider": "claude-code", "home": str(self.root / "1"), "order": 1},
            {"ref": "x01", "alias": "X01", "provider": "codex", "home": str(self.root / "x"), "order": 0},
        ], "account_switching": True})
        settings = load_settings(str(self.settings_file))
        self.assertEqual([a.ref for a in accounts_for(settings, "claude-code")], ["c01", "c02", "c03"])
        self.assertEqual([a.ref for a in accounts_for(settings, "codex")], ["x01"])
        self.assertEqual(accounts_for(settings, "gemini"), [])
        self.assertEqual(accounts_for(settings, "deepseek"), [])

    def test_account_switching_is_off_unless_turned_on(self):
        two = [{"ref": "c01", "alias": "C01", "provider": "claude-code", "home": str(self.root / "1")},
               {"ref": "c02", "alias": "C02", "provider": "claude-code", "home": str(self.root / "2")}]
        message = self.load_error({"accounts": two})
        self.assertIn("switching between accounts is off", str(message))
        self.load_error({"accounts": two, "account_switching": "yes"})
        self.write({"accounts": two[:1]})
        self.assertEqual(len(load_settings(str(self.settings_file)).accounts), 1)
        self.write({"accounts": two, "account_switching": True})
        self.assertEqual(len(load_settings(str(self.settings_file)).accounts), 2)

    def test_legacy_env_vars_and_files_never_opened(self):
        legacy_state = self.root / "legacy-state.sqlite3"
        legacy_state.write_text("marker-state", encoding="utf-8")
        legacy_local = self.root / "legacy-local.json"
        legacy_local.write_text("marker-local", encoding="utf-8")
        os.environ["HORDEBASH_STATE"] = str(legacy_state)
        os.environ["HORDEBASH_LOCAL_CONFIG"] = str(legacy_local)
        os.environ["HORDEBASH_FLEET_SETTINGS"] = str(self.settings_file)
        self.write({"accounts": [self.sample_account()]})
        opened = []
        real_open = builtins.open

        def tracking_open(file, *args, **kwargs):
            opened.append(os.fspath(file))
            return real_open(file, *args, **kwargs)

        builtins.open = tracking_open
        try:
            settings = load_settings()
        finally:
            builtins.open = real_open
        self.assertEqual(len(settings.accounts), 1)
        self.assertEqual(opened, [str(self.settings_file)])
        self.assertNotIn(str(legacy_state), opened)
        self.assertNotIn(str(legacy_local), opened)
        self.assertEqual(legacy_state.read_text(encoding="utf-8"), "marker-state")
        self.assertEqual(legacy_local.read_text(encoding="utf-8"), "marker-local")

    def test_no_home_existence_or_signin_check(self):
        missing = str(self.root / "does-not-exist")
        self.write({"accounts": [self.sample_account(home=missing)]})
        settings = load_settings(str(self.settings_file))
        self.assertEqual(settings.accounts[0].home, missing)


if __name__ == "__main__":
    unittest.main()

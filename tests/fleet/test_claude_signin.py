import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from hordebash.fleet.availability import probe
from hordebash.fleet.config import Account
from hordebash.fleet.models import resolve

NOW = datetime(2027, 1, 5, tzinfo=timezone.utc)


class ClaudeSignInProbeTests(unittest.TestCase):
    def account(self, home):
        return Account("c1", "C01", "claude-code", str(home), None, 0, ())

    def check(self, prepare):
        with tempfile.TemporaryDirectory() as tmp:
            prepare(Path(tmp))
            return probe(self.account(tmp), resolve("worker", "claude-sonnet-5-6"), now=NOW)

    def test_empty_config_folder_is_not_signed_in(self):
        result = self.check(lambda home: None)
        self.assertIs(result.available, False)
        self.assertEqual(result.reason, "auth_required")
        self.assertIn("not signed in", result.evidence)

    def test_saved_credentials_count_as_signed_in(self):
        result = self.check(lambda home: (home / ".credentials.json").write_text("{}"))
        self.assertIsNone(result.available)

    def test_oauth_account_record_counts_as_signed_in(self):
        result = self.check(lambda home: (home / ".claude.json").write_text(json.dumps({"oauthAccount": {"x": 1}})))
        self.assertIsNone(result.available)

    def test_config_without_account_is_not_signed_in(self):
        result = self.check(lambda home: (home / ".claude.json").write_text(json.dumps({"theme": "dark"})))
        self.assertIs(result.available, False)


if __name__ == "__main__":
    unittest.main()

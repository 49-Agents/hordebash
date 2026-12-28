import os
import tempfile
import unittest
from unittest import mock

from hordebash.fleet import models
from hordebash.fleet.errors import FleetError, MODEL_UNAVAILABLE


class DeepSeekUnsupportedTests(unittest.TestCase):
    def test_deepseek_without_harness_gets_one_clear_error(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(
                os.environ, {"PATH": tmp, "HORDEBASH_FLEET_SETTINGS": os.path.join(tmp, "absent.json")}):
            choice = models.resolve("worker", "deepseek")
            with self.assertRaises(FleetError) as caught:
                models.check_supported(choice)
        self.assertEqual(caught.exception.code, MODEL_UNAVAILABLE)
        self.assertIn("not supported in this release", str(caught.exception))
        self.assertIn("separate DeepSeek harness", str(caught.exception))

    def test_other_backends_are_not_checked(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"PATH": tmp}):
            models.check_supported(models.resolve("worker", "claude-sonnet-5-6"))
            models.check_supported(models.resolve("planner", "gpt-6.3-astra"))

    def test_deepseek_with_harness_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            deep = os.path.join(tmp, "deep")
            with open(deep, "w") as handle:
                handle.write("#!/bin/sh\nexit 0\n")
            os.chmod(deep, 0o755)
            with mock.patch.dict(os.environ, {"PATH": tmp, "HORDEBASH_FLEET_SETTINGS": os.path.join(tmp, "absent.json")}):
                models.check_supported(models.resolve("worker", "deepseek"))


if __name__ == "__main__":
    unittest.main()

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hordebash import paths


class StateDirTests(unittest.TestCase):
    def home(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return Path(tmp.name)

    def test_new_install_uses_dot_hordebash(self):
        home = self.home()
        with mock.patch.dict(os.environ, {"HOME": str(home)}):
            self.assertEqual(paths.state_dir(), "~/.hordebash")


if __name__ == "__main__":
    unittest.main()

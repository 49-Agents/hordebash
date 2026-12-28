"""Put harmless stand-ins for the AI client commands on PATH, so tests do not depend on what is installed."""
import os
import tempfile
from pathlib import Path
from unittest import mock


def install(testcase, names=("codex", "claude")):
    tmp = tempfile.TemporaryDirectory()
    testcase.addCleanup(tmp.cleanup)
    for name in names:
        path = Path(tmp.name) / name
        path.write_text("#!/bin/sh\nexit 0\n")
        path.chmod(0o755)
    patch = mock.patch.dict(os.environ, {"PATH": tmp.name + os.pathsep + os.environ.get("PATH", "")})
    patch.start()
    testcase.addCleanup(patch.stop)
    return tmp.name

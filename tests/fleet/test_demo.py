import json
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from hordebash.fleet import demo, snapshot
from hordebash.fleet.viewer import create_viewer_server


class DemoTests(unittest.TestCase):
    def test_every_demo_fleet_is_valid_and_fresh(self):
        now = datetime(2027, 1, 5, 12, 0, 0, tzinfo=timezone.utc)
        for name in demo.DEMO_FIXTURES:
            doc = demo.demo_snapshot(name, now)
            snapshot.validate(doc)
            if name != "stale":
                self.assertEqual(doc["observed_at"], "2027-01-05T12:00:00Z")

    def test_unknown_fleet_is_refused(self):
        with self.assertRaises(ValueError):
            demo.demo_snapshot("../../etc/passwd")

    def test_page_and_snapshot_are_served(self):
        with tempfile.TemporaryDirectory() as tmp:
            demo.write_demo(Path(tmp))
            server = create_viewer_server(tmp, "127.0.0.1", 0)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_address[1]}"
                with urllib.request.urlopen(base + "/", timeout=5) as page:
                    self.assertEqual(page.status, 200)
                with urllib.request.urlopen(base + "/v1/snapshot", timeout=5) as snap:
                    self.assertEqual(json.loads(snap.read())["schema"], 1)
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()

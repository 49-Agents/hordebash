import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hordebash.fleet import publisher, snapshot


class FakeReader:
    emails = {"acc-1": "someone@example.com"}

    def rows(self, conn, now):
        return []


class PublisherEmailTests(unittest.TestCase):
    def publish(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fleet.sqlite3"
            sqlite3.connect(db).close()
            seen = {}

            def fake_build(conn, **kw):
                seen.update(kw)
                raise ValueError("stop here")

            with mock.patch.object(snapshot, "build_from_store", side_effect=fake_build), \
                    mock.patch.object(publisher.activity, "read", return_value=None):
                with self.assertRaises(ValueError):
                    publisher.run_once(db, Path(tmp) / "out", reader=FakeReader(), **kwargs)
            return seen

    def test_login_emails_stay_off_the_page_by_default(self):
        self.assertIsNone(self.publish()["emails"])

    def test_login_emails_shown_only_when_asked(self):
        self.assertEqual(self.publish(show_emails=True)["emails"], {"acc-1": "someone@example.com"})


if __name__ == "__main__":
    unittest.main()

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from kdcube_cli import window_lock

NOW = dt.datetime(2026, 12, 9, 14, 0, tzinfo=dt.timezone.utc)


class WindowLockTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = Path(self.tmp.name) / "devmain-watch"
        self.workdir = Path("/x/kdcube-runtime/demo-tenant__demo-project")

    def test_no_watch_folder_writes_nothing_and_creates_nothing(self):
        self.assertIsNone(window_lock.hold("start", self.workdir, watch_home=self.home, now=NOW, pid=7))
        self.assertFalse(self.home.exists())

    def test_writes_the_agreed_line_and_removes_it(self):
        self.home.mkdir()
        held = window_lock.hold("refresh-build", self.workdir, watch_home=self.home, now=NOW, pid=7)
        self.assertEqual(
            (self.home / "WINDOW").read_text(),
            "kdcube-cli refresh-build:demo-tenant__demo-project:pid7 2026-12-09T14:00:00Z 2026-12-09T16:00:00Z\n",
        )
        self.assertEqual(len((self.home / "WINDOW").read_text().split()), 4)
        self.assertTrue(held.release())
        self.assertFalse((self.home / "WINDOW").exists())

    def test_an_existing_lock_is_never_overwritten_or_removed(self):
        self.home.mkdir()
        theirs = "example-project item-1 2026-12-09T13:00:00Z 2026-12-09T15:00:00Z\n"
        (self.home / "WINDOW").write_text(theirs)
        self.assertIsNone(window_lock.hold("reload", self.workdir, watch_home=self.home, now=NOW, pid=7))
        self.assertEqual((self.home / "WINDOW").read_text(), theirs)

    def test_release_leaves_a_lock_replaced_by_someone_else(self):
        self.home.mkdir()
        held = window_lock.hold("start", self.workdir, watch_home=self.home, now=NOW, pid=7)
        (self.home / "WINDOW").write_text("other-project item-2 2026-12-09T14:05:00Z 2026-12-09T15:00:00Z\n")
        self.assertFalse(held.release())
        self.assertTrue((self.home / "WINDOW").exists())

    def test_a_failed_write_leaves_no_lock_and_does_not_raise(self):
        self.home.mkdir()
        real_write = window_lock.os.write

        def failing_write(fd, data):
            raise OSError(28, "No space left on device")

        window_lock.os.write = failing_write
        try:
            self.assertIsNone(window_lock.hold("start", self.workdir, watch_home=self.home, now=NOW, pid=7))
        finally:
            window_lock.os.write = real_write
        self.assertFalse((self.home / "WINDOW").exists())

    def test_release_after_the_lock_is_gone_is_harmless(self):
        self.home.mkdir()
        held = window_lock.hold("start", self.workdir, watch_home=self.home, now=NOW, pid=7)
        (self.home / "WINDOW").unlink()
        self.assertFalse(held.release())


if __name__ == "__main__":
    unittest.main()

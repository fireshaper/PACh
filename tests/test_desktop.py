"""PACh as a Windows program: which port it takes, its log, and that there is only ever one of it."""

import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from pathlib import Path

from pach import desktop

ROOT = Path(__file__).resolve().parent.parent


class DesktopTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "PACh"

    def taken(self, host="127.0.0.1"):
        s = socket.socket()
        self.addCleanup(s.close)
        s.bind((host, 0))
        s.listen()
        return s.getsockname()[1]

    def test_a_port_somebody_has_is_passed_over_and_the_one_found_is_kept(self):
        self.home.mkdir()
        for host in ("127.0.0.1", "0.0.0.0"):
            busy = self.taken(host)
            self.assertFalse(desktop.free(busy))
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            spare = s.getsockname()[1]
        self.assertEqual(desktop.pick_port(self.home, [busy, spare]), spare)
        self.assertEqual(desktop.saved_port(self.home), spare)
        self.assertEqual(desktop.pick_port(self.home, [busy]), spare)      # the one it had, before any other
        (self.home / "port.txt").write_text("nonsense")
        with self.assertRaisesRegex(RuntimeError, "in use by something else"):
            desktop.pick_port(self.home, [busy])

    def test_the_folder_is_known_by_the_same_name_before_and_after_it_is_made(self):
        before = desktop.marker(self.home)
        self.home.mkdir()
        self.assertEqual(desktop.marker(self.home), before)
        self.assertNotEqual(desktop.marker(self.home.with_name("Other")), before)

    def test_a_long_log_is_set_aside(self):
        self.home.mkdir()
        (self.home / "pach.log").write_text("x" * (desktop.LOG_KEPT + 1))
        desktop.open_log(self.home).close()
        self.assertEqual((self.home / "pach.log").stat().st_size, 0)
        self.assertTrue((self.home / "pach.old.log").exists())

    @unittest.skipUnless(sys.platform == "win32", "Windows only")
    def test_it_starts_once_and_stops_when_asked(self):
        go = lambda *more: subprocess.Popen([sys.executable, "-m", "pach.desktop", "--home", str(self.home), *more], cwd=ROOT)
        first = go("--quiet")
        self.addCleanup(first.kill)
        until = time.monotonic() + 20
        while not desktop.saved_port(self.home) and time.monotonic() < until:
            time.sleep(0.1)
        url = f"http://127.0.0.1:{desktop.saved_port(self.home)}/"
        self.assertTrue(desktop.answers(url, 20))
        with urllib.request.urlopen(url + "api/state", timeout=5) as r:
            self.assertIn(b"teo.json", r.read())
        self.assertEqual(go("--quiet").wait(20), 0)         # a second start finds the first and leaves it be
        self.assertIsNone(first.poll())
        self.assertEqual(go("--quit").wait(20), 0)
        self.assertEqual(first.wait(10), 0)
        self.assertIn("Stopping.", (self.home / "pach.log").read_text("utf-8"))
        self.assertEqual(go("--quit").wait(20), 0)          # nothing to stop is no trouble


if __name__ == "__main__":
    unittest.main()

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from mrouter.host_usage import FOLDER, read_host
from mrouter.pace import near_limit

MR = Path(__file__).resolve().parent.parent


class ClaudeStatusLineTest(unittest.TestCase):
    """Claude Code runs the script with a session's JSON on stdin; the fields are those its documentation lists."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = time.time()

    def limits(self, five_hour=23.5, seven_day=41.2):
        return {"five_hour": {"used_percentage": five_hour, "resets_at": int(self.now) + 3600},
                "seven_day": {"used_percentage": seven_day, "resets_at": int(self.now) + 3 * 86400}}

    def run_line(self, name="a", idle_s=0, **session):
        """Run it for a session whose transcript last changed `idle_s` ago. Returns what it printed."""
        transcript = self.root / (name + ".jsonl")
        transcript.write_text("{}\n")
        os.utime(transcript, (self.now - idle_s,) * 2)
        stdin = dict({"model": {"id": "claude-opus-5-5", "display_name": "Opus 5.5"},
                      "transcript_path": str(transcript)}, **session)
        r = subprocess.run([sys.executable, str(MR / "claude_statusline.py"), "--root", str(self.root)],
                           input=json.dumps(stdin), capture_output=True, text=True, timeout=60)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return r.stdout

    def reading(self):
        got, problems = read_host(self.root / "data" / FOLDER, time.time())
        self.assertEqual(problems, [])
        return got["claude"][0] if got else None

    def test_the_plans_limits_become_a_host_reading(self):
        self.assertEqual(self.run_line(rate_limits=self.limits()), "Opus 5.5  5h 24%  weekly 41%\n")
        u = self.reading()
        self.assertEqual((u.status, u.estimated), ("ok", False), u.detail)
        self.assertEqual([(w.name, round(w.used_fraction, 3), w.resets_at) for w in u.windows],
                         [("5h", 0.235, int(self.now) + 3600), ("weekly", 0.412, int(self.now) + 3 * 86400)])

    def test_a_redrawn_line_of_an_idle_session_is_no_fresh_reading(self):
        self.run_line(idle_s=3 * 3600, rate_limits=self.limits())
        self.assertEqual((self.reading().status, self.reading().detail),
                         ("unknown", "host reading is 3 h old, over its limit of 15 min"))

    def test_an_idle_session_does_not_replace_a_newer_reading(self):
        self.run_line("active", rate_limits=self.limits(seven_day=60))
        self.run_line("idle", idle_s=600, rate_limits=self.limits(seven_day=10))
        self.assertAlmostEqual(self.reading().windows[1].used_fraction, 0.6)
        self.run_line("active", rate_limits=self.limits(seven_day=61), idle_s=-1)  # its next reply does
        self.assertAlmostEqual(self.reading().windows[1].used_fraction, 0.61)

    def test_a_reading_dated_ahead_is_replaced(self):
        """Saved while the clock was wrong: kept, it would refuse every reading until that date."""
        self.run_line(rate_limits=self.limits(seven_day=60))
        path = self.root / "data/host-usage/claude-code.json"
        saved = json.loads(path.read_text())
        saved["pools"]["claude"]["observed_at"] = self.now + 86400
        path.write_text(json.dumps(saved))
        self.run_line(rate_limits=self.limits(seven_day=61))
        self.assertAlmostEqual(self.reading().windows[1].used_fraction, 0.61)

    def test_a_limit_that_has_reset_since_does_not_cost_the_reading_the_others(self):
        """A session left past its 5-hour reset still passes that window on. The figures are no newer than the
        reset, whatever has touched the transcript since."""
        limits = self.limits(seven_day=96)
        limits["five_hour"]["resets_at"] = int(self.now) - 600
        self.assertEqual(self.run_line(rate_limits=limits), "Opus 5.5  weekly 96%\n")
        u = self.reading()
        self.assertEqual((u.status, u.read_at), ("ok", int(self.now) - 600), u.detail)
        self.assertTrue(near_limit(u, self.now))  # by the weekly limit
        limits["five_hour"]["resets_at"] = int(self.now) - 7200
        self.run_line(rate_limits=limits)
        self.assertAlmostEqual(self.reading().read_at, int(self.now) - 600)  # the newer reading stays

    def test_a_limit_with_parts_missing_is_left_out(self):
        weekly = self.limits()["seven_day"]
        for odd in ({"used_percentage": None, "resets_at": None}, {"used_percentage": 0}, {}, None, "soon", 5,
                    {"used_percentage": "12", "resets_at": 1}):
            with self.subTest(odd):
                self.assertIn("weekly 41%", self.run_line(rate_limits={"five_hour": odd, "seven_day": weekly}))
                self.assertEqual([w.name for w in self.reading().windows], ["weekly"])
        self.assertEqual(self.run_line(rate_limits="none", model=None), "Claude\n")

    def test_a_session_without_limits_saves_nothing(self):
        """Before a session's first reply, and with an API key instead of a plan."""
        for more in ({}, {"rate_limits": None}, {"rate_limits": {}}):
            self.assertEqual(self.run_line(**more), "Opus 5.5\n")
        self.assertFalse((self.root / "data").exists())

    def test_one_window_may_be_missing(self):
        limits = self.limits()
        del limits["five_hour"]
        self.assertEqual(self.run_line(rate_limits=limits), "Opus 5.5  weekly 41%\n")
        self.assertEqual([w.name for w in self.reading().windows], ["weekly"])

    def test_more_than_the_limit_counts_as_all_of_it(self):
        self.run_line(rate_limits=self.limits(seven_day=103))
        self.assertEqual(self.reading().windows[1].used_fraction, 1.0)

    def test_the_line_still_shows_when_nothing_can_be_saved(self):
        (self.root / "data").write_text("a file where the folder should be")
        self.assertEqual(self.run_line(rate_limits=self.limits()), "Opus 5.5  5h 24%  weekly 41%\n")


if __name__ == "__main__":
    unittest.main()

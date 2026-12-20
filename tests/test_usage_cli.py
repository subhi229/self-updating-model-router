import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import usage
from mrouter.pace import SubscriptionUsage, Window

NOW = 1_800_000_000.0
WEEK = 10080 * 60


class UsageTableTest(unittest.TestCase):
    def test_table_shows_model_limits_and_route_pools(self):
        half = NOW + WEEK / 2
        res = {"claude": SubscriptionUsage("claude", "ok", [Window("weekly", 0.3, WEEK, half)], "", NOW,
                                           scoped={"fable": [Window("weekly", 0.92, WEEK, half)]}),
               "codex-personal": SubscriptionUsage("codex-personal", "unknown", [], "no usage reader", NOW),
               "antigravity-claude-gpt": SubscriptionUsage("antigravity-claude-gpt", "ok",
                                                           [Window("weekly", 0.62, WEEK, half)], "", NOW,
                                                           near_at=0.6)}
        out = usage.table(res, NOW, ["codex-personal"])
        self.assertEqual([line[:22].strip() for line in out],  # the name column
                         ["claude", "claude (fable)", "antigravity-claude-gpt", "codex-personal"])
        self.assertNotIn("NEAR LIMIT", out[0])
        self.assertIn("weekly 92%", out[1])
        self.assertIn("NEAR LIMIT", out[1])
        self.assertIn("NEAR LIMIT", out[2])  # its own threshold, 60%
        self.assertIn("no usage reader", out[3])


class UsageCliTest(unittest.TestCase):
    def test_reads_nothing_before_setup(self):
        """No catalog, no working routes: no login is read and nothing is sent anywhere."""
        with tempfile.TemporaryDirectory() as d:
            r = subprocess.run([sys.executable, str(Path(usage.__file__)), "--root", d], capture_output=True,
                               text=True, timeout=60)
            self.assertEqual(r.returncode, 6, r.stdout + r.stderr)
            self.assertIn("not set up", r.stderr)
            self.assertEqual(r.stdout, "")
            self.assertEqual(list(Path(d).iterdir()), [])  # not even a usage cache


if __name__ == "__main__":
    unittest.main()

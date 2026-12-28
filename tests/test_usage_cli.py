import json
import os
import subprocess
import sys
import tempfile
import time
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

    def test_a_row_says_what_its_figures_rest_on(self):
        weekly = Window("weekly", 0.4, WEEK, NOW + WEEK / 2)
        old = SubscriptionUsage("codex", "ok", [weekly], "", NOW, observed_at=NOW - 3 * 86400)
        self.assertTrue(usage.line("codex", old, NOW).endswith("(resets 2027-01-18)  (read 3 days ago)"))
        host = SubscriptionUsage("claude", "ok", [weekly], "host reading", NOW, estimated=True)
        self.assertTrue(usage.line("claude", host, NOW).endswith("  (host reading, estimated)"))

    def test_an_unknown_row_shows_a_limit_that_still_holds(self):
        full, half = (Window("weekly", used, WEEK, NOW + WEEK / 2) for used in (0.97, 0.5))
        row = usage.line("claude", SubscriptionUsage("claude", "unknown", [full], "HTTP 429", NOW), NOW)
        self.assertIn("unknown  HTTP 429  NEAR LIMIT, last seen: weekly 97% (resets 2027-01-18)", row)
        row = usage.line("claude", SubscriptionUsage("claude", "unknown", [half], "HTTP 429", NOW), NOW)
        self.assertTrue(row.endswith("HTTP 429"), row)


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

    def test_a_subscription_the_host_covers_is_not_read(self):
        catalog = json.loads((Path(__file__).parent / "fixtures" / "routes.json").read_text())
        for m in catalog["models"]:
            m["routes"] = [r for r in m["routes"] if r["provider"] == "claudeAgent"]
        now = time.time()
        window = {"remaining": 0.6, "window_minutes": 10080, "resets_at": now + 86400}
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / "data" / "host-usage").mkdir(parents=True)
            (root / "routes.json").write_text(json.dumps(catalog))
            (root / "data/host-usage/status.json").write_text(json.dumps({"version": 1, "pools": {
                "claude": {"observed_at": now, "confidence": "exact", "windows": [window]}}}))
            (root / "data/host-usage/broken.json").write_text("{")
            runs = [subprocess.run([sys.executable, str(Path(usage.__file__)), "--root", d, *more],
                                   env=dict(os.environ, HOME=d), capture_output=True, text=True, timeout=60)
                    for more in ((), ("--json",))]
            self.assertEqual([r.returncode for r in runs], [0, 0], runs)
            self.assertFalse((root / "data" / "usage.json").exists())  # nothing was read
        table, note = runs[0].stdout.splitlines()
        self.assertRegex(table, r"^claude +ok +pace .* weekly 40% .*\(host reading\)$")
        self.assertEqual(note, "note: data/host-usage/broken.json can't be used: not valid JSON")
        self.assertEqual(json.loads(runs[1].stdout)["claude"]["status"], "ok")  # stdout stays JSON
        self.assertEqual(runs[1].stderr.strip(), note)


if __name__ == "__main__":
    unittest.main()

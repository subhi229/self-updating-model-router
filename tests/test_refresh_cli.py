import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MR = Path(__file__).resolve().parent.parent
FIXTURE = MR / "tests/fixtures/aa-free-sample.json"


class RefreshCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copy(MR / "tests" / "fixtures" / "routes.json", self.root / "routes.json")
        self.inputs = tempfile.TemporaryDirectory()
        self.addCleanup(self.inputs.cleanup)

    def run_refresh(self, *args, env=None):
        return subprocess.run([sys.executable, str(MR / "refresh.py"), "--root", str(self.root), *args],
                              capture_output=True, text=True, timeout=60, env=env)

    def test_refresh_cli_with_input(self):
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 0, r.stderr)
        for f in ("scorecard.md", "data/aa-latest.json", "data/picks-latest.json", "changelog.md"):
            self.assertTrue((self.root / f).exists(), f)
        self.assertTrue(json.loads((self.root / "data/aa-latest.json").read_text())["_synthetic"])
        data = json.loads(FIXTURE.read_text())
        for it in data["data"]:
            if it["name"].startswith("Claude Haiku 5.5"):
                it["evaluations"]["artificial_analysis_intelligence_index"] = 99.0
        changed = self.root / "changed.json"
        changed.write_text(json.dumps(data))
        r = self.run_refresh("--input", str(changed), "--day", "2026-12-13")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = (self.root / "changelog.md").read_text()
        self.assertLess(log.index("## 2026-12-13"), log.index("## 2026-12-06"))
        entry = log.split("## 2026-12-13")[1].split("## 2026-12-06")[0]
        self.assertIn(" → ", entry)

    def write_input(self, name, data):
        """Input files live outside the root, so they never show up in a snapshot of it."""
        path = Path(self.inputs.name) / name
        path.write_text(json.dumps(data))
        return path

    def snapshot(self):
        return {p: p.read_bytes() for p in self.root.rglob("*") if p.is_file()}

    def test_refuses_unscorable_data_and_writes_nothing(self):
        refused = "refused: AA data has no scorable models for routes.json; nothing written"
        data = json.loads(FIXTURE.read_text())
        null_only = {"data": [it for it in data["data"] if it["name"].startswith("Null Model")]}
        opus = next(it for it in data["data"] if it["name"].startswith("Claude Opus 5.5"))
        opus["evaluations"]["artificial_analysis_intelligence_index"] = None
        bad_inputs = {"empty.json": {"data": []}, "null.json": null_only, "noscore.json": {"data": [opus]}}
        # Fresh root: no data dir, scorecard or changelog appears.
        path = self.write_input("empty.json", {"data": []})
        r = self.run_refresh("--input", str(path), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 3, r.stdout)
        self.assertIn(refused, r.stderr)
        self.assertEqual(sorted(p.name for p in self.root.iterdir()), ["routes.json"])
        # After a good run: every file is left exactly as it was.
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 0, r.stderr)
        before = self.snapshot()
        for name, bad in bad_inputs.items():
            r = self.run_refresh("--input", str(self.write_input(name, bad)), "--day", "2026-12-13")
            self.assertEqual(r.returncode, 3, name)
            self.assertIn(refused, r.stderr)
            self.assertEqual(self.snapshot(), before, name)

    def test_same_day_rerun_replaces_entry_and_diffs_against_base(self):
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 0, r.stderr)
        base_picks = (self.root / "data/picks-latest.json").read_text()
        data = json.loads(FIXTURE.read_text())
        for it in data["data"]:
            if it["name"].startswith("Claude Haiku 5.5"):
                it["evaluations"]["artificial_analysis_intelligence_index"] = 99.0
        changed = self.write_input("changed.json", data)
        r = self.run_refresh("--input", str(changed), "--day", "2026-12-13")
        self.assertEqual(r.returncode, 0, r.stderr)
        first = (self.root / "changelog.md").read_text()
        self.assertIn(" → ", first.split("## 2026-12-13")[1].split("## 2026-12-06")[0])
        # The post-ping rerun on the same day, same AA data: the AA-driven changes stay visible.
        r = self.run_refresh("--input", str(changed), "--day", "2026-12-13")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = (self.root / "changelog.md").read_text()
        self.assertEqual((log.count("## 2026-12-13"), log.count("## 2026-12-06")), (1, 1))
        self.assertEqual(log, first)
        self.assertEqual((self.root / "data/picks-2026-12-13-base.json").read_text(), base_picks)
        # A rerun that reverts the change: the day's entry is replaced, now with no changes against the base.
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-13")
        self.assertEqual(r.returncode, 0, r.stderr)
        log = (self.root / "changelog.md").read_text()
        self.assertEqual((log.count("## 2026-12-13"), log.count("## 2026-12-06")), (1, 1))
        entry = log.split("## 2026-12-13")[1].split("## 2026-12-06")[0]
        self.assertIn("Pick changes:\n- none\n", entry)
        self.assertLess(log.index("## 2026-12-13"), log.index("## 2026-12-06"))

    def test_refresh_no_key_exits_2(self):
        fake = self.root / "fakebin"
        fake.mkdir()
        sec = fake / "security"
        sec.write_text("#!/bin/sh\nexit 44\n")
        sec.chmod(0o755)
        env = {k: v for k, v in os.environ.items() if k != "AA_API_KEY"}
        env["PATH"] = f"{fake}{os.pathsep}{env.get('PATH', '')}"
        r = self.run_refresh(env=env)
        self.assertEqual(r.returncode, 2)
        self.assertIn("No Artificial Analysis API key", r.stderr + r.stdout)



class SavedTierTest(unittest.TestCase):
    def test_tier_sticks_between_refreshes(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("refresh_mod", MR / "refresh.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(mod.saved_tier(root), "free")
            (root / "data").mkdir()
            latest = root / "data" / "aa-latest.json"
            latest.write_text(json.dumps({"tier": "free", "requested_tier": "pro"}))
            self.assertEqual(mod.saved_tier(root), "pro")
            latest.write_text(json.dumps({"tier": "something-new"}))
            self.assertEqual(mod.saved_tier(root), "free")


if __name__ == "__main__":
    unittest.main()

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

    def test_a_day_with_no_pick_changes_adds_no_changelog_entry(self):
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 0, r.stderr)
        first = (self.root / "changelog.md").read_text()
        self.assertIn("## 2026-12-06\n", first)
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-07")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("0 pick changes", r.stdout)
        self.assertEqual((self.root / "changelog.md").read_text(), first)

    def test_dated_copies_older_than_30_days_are_removed(self):
        data = self.root / "data"
        for day in ("2026-11-01", "2026-11-02"):
            r = self.run_refresh("--input", str(FIXTURE), "--day", day)
            self.assertEqual(r.returncode, 0, r.stderr)
        # files the refresh did not write, however old their names look, are not its to remove
        kept = ["baseline-2026-10-01-picks.json", "routes-before-2026-10-01.json", "aa-2026-10-01-notes.json",
                "picks-2026-10-01.txt", "new-models.json"]
        for name in kept:
            (data / name).write_text("{}")
        dated = ["aa-%s.json", "picks-%s.json", "picks-%s-base.json"]
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-02")  # 31 and 30 days later
        self.assertEqual(r.returncode, 0, r.stderr)
        names = sorted(p.name for p in data.iterdir())
        for form in dated:
            self.assertNotIn(form % "2026-11-01", names)
            self.assertIn(form % "2026-11-02", names)
            self.assertIn(form % "2026-12-02", names)
        for name in kept + ["aa-latest.json", "picks-latest.json"]:
            self.assertIn(name, names)

    def with_new_models(self):
        """The fixture plus a new OpenAI model whose first AA row is its weakest effort, and a new Moonshot model
        that scores below every catalogued one. Neither is in routes.json."""
        data = json.loads(FIXTURE.read_text())

        def row(name, creator, score):
            return {"id": "id-" + name, "name": name, "release_date": "2026-12-11", "model_creator": {"name": creator},
                    "evaluations": {"artificial_analysis_intelligence_index": score}}

        data["data"] += [row("GPT-6.4 Astra (Low)", "OpenAI", 43.0), row("GPT-6.4 Astra (Max)", "OpenAI", 70.0),
                         row("Kimi K4", "Moonshot AI", 5.0)]
        r = self.run_refresh("--input", str(self.write_input("new.json", data)), "--day", "2026-12-14")
        self.assertEqual(r.returncode, 0, r.stderr)

    def coding_rows(self):
        text = (self.root / "scorecard.md").read_text()
        table = next(s for s in text.split("### ")[1:] if s.startswith("Coding"))
        return [l for l in table.splitlines() if l.startswith("| ") and not l.startswith("| Model")]

    def test_new_model_ranked_in_scorecard_at_its_best_score(self):
        self.with_new_models()
        rows = self.coding_rows()
        self.assertTrue(rows[0].startswith("| GPT-6.4 Astra | 70.0 (overall) |"), rows[0])
        self.assertTrue(rows[0].endswith("| not in routes.json |"), rows[0])

    def test_new_model_below_top_ten_still_ranked(self):
        self.with_new_models()
        rows = self.coding_rows()
        self.assertTrue(rows[-1].startswith("| Kimi K4 | 5.0 (overall) |"), rows[-1])

    def test_new_model_never_picked(self):
        self.with_new_models()
        text = (self.root / "scorecard.md").read_text()
        picks = text.split("## Picks")[1].split("## Rankings")[0]
        self.assertNotIn("GPT-6.4 Astra", picks)

    def test_new_models_named_above_picks(self):
        self.with_new_models()
        head = (self.root / "scorecard.md").read_text().split("## Picks")[0]
        self.assertIn("GPT-6.4 Astra", head)
        self.assertIn("Kimi K4", head)

    def old_copies(self, day="2026-10-01"):
        """The dated copies an earlier refresh left for `day`: rankings, picks, and the picks before it."""
        r = self.run_refresh("--input", str(FIXTURE), "--day", day)
        self.assertEqual(r.returncode, 0, r.stderr)
        return [self.root / "data" / (form % day) for form in ("aa-%s.json", "picks-%s.json", "picks-%s-base.json")]

    def test_the_clean_up_keeps_the_file_the_refresh_was_given(self):
        rankings, picks, _ = self.old_copies()
        r = self.run_refresh("--input", str(rankings), "--day", "2026-12-02")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(rankings.exists())
        self.assertFalse(picks.exists())  # the day's other copies go as usual

    def test_the_clean_up_keeps_what_the_latest_files_point_at(self):
        rankings, picks, base = self.old_copies()
        data = self.root / "data"
        for latest, target in (("aa-latest.json", rankings), ("picks-latest.json", picks)):
            (data / latest).unlink()
            (data / latest).symlink_to(target.name)  # the latest scores now live in the old copy
        link = data / "aa-2026-10-02.json"
        link.symlink_to("../routes.json")  # a link is not a copy this script wrote
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-02")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads((data / "aa-latest.json").read_text())["data"])
        self.assertTrue(json.loads((data / "picks-latest.json").read_text()))
        self.assertTrue(link.is_symlink())
        self.assertFalse(base.exists())

    def test_the_clean_up_leaves_a_name_that_only_starts_like_a_dated_copy(self):
        self.old_copies()
        odd = self.root / "data" / "aa-2026-10-01.json\n"
        odd.write_text("{}")
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-02")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(odd.exists())

    def test_a_day_in_the_future_removes_nothing(self):
        old = self.old_copies()
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2999-01-01")  # a mistyped year
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual([p.exists() for p in old], [True, True, True])

    def test_a_day_too_early_to_count_back_from_does_not_stop_the_refresh(self):
        r = self.run_refresh("--input", str(FIXTURE), "--day", "0001-01-01")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_a_data_folder_that_cannot_be_listed_does_not_stop_the_refresh(self):
        import importlib.util
        from unittest import mock
        spec = importlib.util.spec_from_file_location("refresh_mod", MR / "refresh.py")
        refresh = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(refresh)
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("not allowed")):
            refresh.remove_old_copies(self.root, "2026-12-02")

    def test_a_changelog_with_no_entry_yet_gets_its_first(self):
        log = self.root / "changelog.md"
        for day, start in (("2026-12-06", "# Model Router Changelog\n\n"),
                           ("2026-12-07", "# Model Router Changelog\n\nNotes of my own.\n")):
            log.write_text(start)
            r = self.run_refresh("--input", str(FIXTURE), "--day", day)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("## %s\n" % day, log.read_text())
        self.assertIn("Notes of my own.", log.read_text())

    def test_changelog_names_new_model_with_best_score(self):
        self.with_new_models()
        log = (self.root / "changelog.md").read_text()
        line = next(l for l in log.splitlines() if l.startswith("New AA models"))
        self.assertIn("GPT-6.4 Astra (overall 70)", line)
        self.assertNotIn("(Low)", line)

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

    def test_a_picks_file_cut_short_does_not_stop_the_refresh(self):
        self.assertEqual(self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06").returncode, 0)
        (self.root / "data/picks-latest.json").write_text('{"coding":')
        for _ in range(2):  # the day's base is taken from it: later runs that day must work too
            r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-13")
            self.assertEqual(r.returncode, 0, r.stderr)
        # nothing to compare the picks with, so no changes are logged; the day's picks are written whole
        self.assertNotIn("## 2026-12-13", (self.root / "changelog.md").read_text())
        self.assertEqual(json.loads((self.root / "data/picks-2026-12-13.json").read_text()),
                         json.loads((self.root / "data/picks-latest.json").read_text()))

    def test_an_input_file_that_cannot_be_read(self):
        for name, text in (("missing.json", None), ("short.json", '{"data": [')):
            path = Path(self.inputs.name) / name
            if text is not None:
                path.write_text(text)
            r = self.run_refresh("--input", str(path))
            self.assertEqual(r.returncode, 3, name)
            self.assertIn("can't read", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        self.assertFalse((self.root / "scorecard.md").exists())

    def test_an_invalid_catalog_is_named_without_a_traceback(self):
        (self.root / "routes.json").write_text("{")
        for source in (FIXTURE, self.root / "missing.json"):  # the catalog comes first, whatever the input
            r = self.run_refresh("--input", str(source))
            self.assertEqual(r.returncode, 1, r.stderr)
            self.assertTrue(r.stderr.startswith("routes.json is invalid: not valid JSON"), r.stderr)

    def test_saved_scores_that_are_not_scores_do_not_stop_a_refresh(self):
        (self.root / "data").mkdir()
        (self.root / "data" / "aa-latest.json").write_text("[]")
        r = self.run_refresh("--input", str(FIXTURE), "--day", "2026-12-06")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(json.loads((self.root / "data/aa-latest.json").read_text())["data"])

    def test_input_that_is_not_scores_is_refused(self):
        bad = self.root / "bad.json"
        for text in ("[]", '{"data": null}'):
            bad.write_text(text)
            r = self.run_refresh("--input", str(bad))
            self.assertEqual(r.returncode, 3, r.stderr)
            self.assertIn("nothing written", r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        self.assertFalse((self.root / "scorecard.md").exists())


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
            latest.write_text(json.dumps({"tier": "free", "requested_tier": "pro", "data": []}))
            self.assertEqual(mod.saved_tier(root), "pro")
            latest.write_text(json.dumps({"tier": "something-new", "data": []}))
            self.assertEqual(mod.saved_tier(root), "free")


if __name__ == "__main__":
    unittest.main()

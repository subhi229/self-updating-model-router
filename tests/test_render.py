import json
import unittest
from pathlib import Path

from mrouter.aa import AAModel, parse_models
from mrouter.policy import eligible, match_aa, match_efforts
from mrouter.render import diff_picks, picks_table, render_changelog_entry, render_scorecard
from mrouter.routes import load_routes

MR = Path(__file__).resolve().parent.parent
ATTRIBUTION = "Scores: Artificial Analysis (artificialanalysis.ai), free tier, fetched 2026-12-01."


class RenderTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.routes = load_routes(MR / "tests" / "fixtures" / "routes.json")
        raw = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())
        cls.aa = match_aa(cls.routes, parse_models(raw))
        cls.table = picks_table(cls.routes, cls.aa, 1796083200.0)
        cls.unmatched = [m.name for m in cls.routes.models if m.key not in cls.aa]
        cls.text = render_scorecard("2026-12-01T00:00:00Z", "free", cls.routes, cls.aa, cls.table,
                                    cls.unmatched, synthetic=True)

    def test_render_has_attribution_and_sections(self):
        self.assertIn(ATTRIBUTION, self.text)
        self.assertIn("Synthetic test data — run refresh.py with a real API key.", self.text)
        self.assertIn("Rankings use each model's AA row with the highest overall intelligence index, usually its "
                      "top effort; picks use its score at the effort it runs at.", self.text)
        for h in ("## Picks", "## Rankings", "## Unmatched"):
            self.assertIn(h, self.text)
        unmatched = self.text.split("## Unmatched")[1]
        self.assertIn("GPT-6.1 Sol", unmatched)
        self.assertIn("GPT-6 Astra", unmatched)

    def test_rankings_grouped_on_free(self):
        titles = [l for l in self.text.splitlines() if l.startswith("### ")]
        grouped = [t for t in titles if "Coding" in t]
        self.assertEqual(len(grouped), 1)
        for label in ("Research and fact-finding", "Long documents", "Screenshots and visuals"):
            self.assertIn(label, grouped[0])

    def test_fable_only_in_critical_picks(self):
        picks = self.text.split("## Picks")[1].split("## Rankings")[0]
        rows = [l for l in picks.splitlines() if l.startswith("| ") and "Fable" in l]
        self.assertTrue(rows)
        for row in rows:
            self.assertEqual(row.split("|")[2].strip(), "critical")

    def test_picks_use_per_effort_scores(self):
        raw = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())
        for effort, score, cost in (("Low", 33.4, 1.2), ("Medium", 45.4, 2.2), ("High", 50.4, 3.2), ("Xhigh", 56.4, 5.2)):
            raw["data"].append({"name": "Claude Opus 5.5 (%s, Default Fallback)" % effort,
                                "evaluations": {"artificial_analysis_intelligence_index": score},
                                "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": cost}}})
        models = parse_models(raw)
        table = picks_table(self.routes, match_aa(self.routes, models), 1796083200.0,
                            match_efforts(self.routes, models))
        self.assertEqual(self.table["coding"]["hard"]["claude-code"], "Claude Opus 5.5 via claudeAgent (high)")
        self.assertEqual(table["coding"]["hard"]["claude-code"], "Claude Sonnet 5.5 via claudeAgent (high)")
        self.assertEqual(table["coding"]["routine"]["claude-code"], "Claude Opus 5.5 via claudeAgent (high)")

    def test_rankings_scale_elo_like_picks(self):
        from mrouter.scoring import ELO_KEY, TASK_TYPES
        from tests.test_policy import catalog
        routes = catalog()
        aa_rows = [AAModel(id=f"{n}-{e}", slug=n, name=f"{n} ({e})", base_name=n.lower(), creator="c",
                           intelligence=50.0, capabilities={}, benchmarks={ELO_KEY: elo}, cost_per_task=1.0,
                           cost_estimated=False, price_in=None, price_out=None)
                   for n, e, elo in (("Claude Opus", "High", 1200.0), ("Claude Opus", "Low", 1000.0),
                                     ("GPT Sol", "High", 1300.0))]
        aa_by_key, efforts = match_aa(routes, aa_rows), match_efforts(routes, aa_rows)
        opus = next(c for c in eligible(TASK_TYPES["analysis"], "hard", routes, aa_by_key, "t3",
                                        efforts_by_key=efforts) if c.model.key == "opus")
        text = render_scorecard("2026-12-01T00:00:00Z", "pro", routes, aa_by_key,
                                picks_table(routes, aa_by_key, 1796083200.0, efforts), [], efforts_by_key=efforts)
        self.assertIn(f"| Claude Opus | {opus.score:.1f} (benchmarks)", text)

    def test_diff_picks(self):
        new = json.loads(json.dumps(self.table))
        old_cell = new["research"]["hard"]["t3"]
        new["research"]["hard"]["t3"] = "Gemini 4 Neon via antigravity (high)"
        self.assertEqual(diff_picks(self.table, new),
                         [f"research/hard (t3): {old_cell} → Gemini 4 Neon via antigravity (high)"])

    def test_changelog_entry_lists_new_names(self):
        e = render_changelog_entry("2026-12-06", [], [], ["Kimi K4"])
        self.assertIn("Kimi K4", e)
        self.assertNotIn("Kimi K4", render_changelog_entry("2026-12-06", [], [], []))


class NewAANamesTest(unittest.TestCase):
    @staticmethod
    def item(name, date, creator="Moonshot AI"):
        return {"id": "id-" + name, "name": name, "release_date": date, "model_creator": {"name": creator}}

    def names(self, *extra):
        import sys
        sys.path.insert(0, str(MR))
        from refresh import new_aa_names
        routes = load_routes(MR / "tests" / "fixtures" / "routes.json")
        raw = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())
        raw["data"] = raw["data"] + list(extra)
        return new_aa_names(routes, raw, match_aa(routes, parse_models(raw)))

    def test_newer_moonshot_flagged_older_not(self):
        got = self.names(self.item("Kimi K4", "2026-12-01"), self.item("Kimi K2", "2026-01-01"))
        self.assertEqual(got, ["Kimi K4"])

    def test_effort_variants_single_entry(self):
        got = self.names(self.item("Kimi K4 (high)", "2026-12-01"), self.item("Kimi K4 (low)", "2026-12-01"))
        self.assertEqual(len(got), 1)

    def test_zhipu_alias(self):
        got = self.names(self.item("GLM-6", "2026-12-01", creator="Z AI"))
        self.assertEqual(got, ["GLM-6"])


if __name__ == "__main__":
    unittest.main()

import unittest

from mrouter.aa import AAModel
from mrouter.scoring import ELO_KEY, TASK_TYPES, elo_range, task_score


def mk(intel=40.0, caps=None, bench=None):
    return AAModel(id="x", slug="x", name="X", base_name="X", creator="c",
                   intelligence=intel, capabilities=caps or {}, benchmarks=bench or {},
                   cost_per_task=None, cost_estimated=False, price_in=None, price_out=None)


class ScoringTests(unittest.TestCase):
    def test_free_capability_mean(self):
        m = mk(caps={"finance": 60, "strategy_ops": 50, "economics": 40})
        self.assertEqual(task_score(m, TASK_TYPES["analysis"]), (50.0, "capabilities"))

    def test_overall_fallback(self):
        self.assertEqual(task_score(mk(intel=42.0), TASK_TYPES["coding"]), (42.0, "overall"))

    def test_partial_capabilities(self):
        m = mk(caps={"healthcare": 70, "engineering": None})
        self.assertEqual(task_score(m, TASK_TYPES["science"]), (70.0, "capabilities"))

    def test_pro_benchmarks_normalised(self):
        m = mk(bench={"terminalbench_v4_1": 0.6, "frontiercode_v2_0": 0.8})
        score, src = task_score(m, TASK_TYPES["coding"])
        self.assertAlmostEqual(score, 70.0)
        self.assertEqual(src, "benchmarks")

    def test_elo_scaled(self):
        m = mk(caps={"strategy_ops": 50}, bench={"ifbench": 0.7, "gdpval_aa_elo": 1500})
        score, src = task_score(m, TASK_TYPES["writing"], (1000, 2000))
        self.assertAlmostEqual(score, 56.67, delta=0.01)
        self.assertEqual(src, "benchmarks")

    def test_elo_skipped_without_range(self):
        m = mk(caps={"finance": 60}, bench={"gdpval_aa_elo": 1500})
        self.assertEqual(task_score(m, TASK_TYPES["analysis"]), (60.0, "capabilities"))

    def test_elo_range(self):
        a, b, c = mk(bench={ELO_KEY: 1100.0}), mk(bench={ELO_KEY: 1300.0}), mk()
        self.assertEqual(elo_range([a, b, c]), (1100.0, 1300.0))
        self.assertIsNone(elo_range([a, c]))  # one Elo can't be scaled

    def test_eligible_uses_gdpval_with_pro_data(self):
        from mrouter.policy import eligible
        from mrouter.routes import ModelEntry, Route, Routes
        route = Route("codex", "m", None, {"low": "", "medium": "", "high": "", "max": ""}, "max", {}, "ok", None)
        models = [ModelEntry(k, k, "v", [k], False, 100000, False, False, [route]) for k in ("lo", "hi")]
        aa = {"lo": mk(bench={ELO_KEY: 1000.0, "ifbench": 0.5}), "hi": mk(bench={ELO_KEY: 1200.0, "ifbench": 0.5})}
        cands = eligible(TASK_TYPES["writing"], "hard", Routes(models, []), aa, "t3")
        self.assertEqual({c.model.key: c.score for c in cands}, {"lo": 25.0, "hi": 75.0})

    def test_types_present(self):
        self.assertEqual(list(TASK_TYPES), ["coding", "research", "science", "writing",
                         "analysis", "legal", "long-docs", "visual", "quick"])


if __name__ == "__main__":
    unittest.main()

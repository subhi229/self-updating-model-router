import json
import tempfile
import unittest
from pathlib import Path

from mrouter.aa import EFFORTS
from mrouter.routes import LEVELS, Route, load_routes, pool_of, save_routes, subscription_of, options_for

ROUTES_JSON = Path(__file__).resolve().parent / "fixtures" / "routes.json"
EXAMPLE_JSON = Path(__file__).resolve().parent.parent / "routes.example.json"


def _all():
    return load_routes(ROUTES_JSON)


def _route(provider, model):
    for m in _all().models:
        for r in m.routes:
            if r.provider == provider and r.model == model:
                return r
    raise KeyError((provider, model))


class RoutesTest(unittest.TestCase):
    def test_round_trip(self):
        routes = load_routes(ROUTES_JSON)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "r.json"
            save_routes(routes, out)
            self.assertEqual(json.loads(out.read_text()), json.loads(ROUTES_JSON.read_text()))
            self.assertTrue(out.read_text().endswith("\n"))

    def test_every_route_maps_all_levels(self):
        for m in _all().models:
            for r in m.routes:
                self.assertEqual(set(r.effort_values), set(LEVELS), (m.key, r.provider))
                self.assertIn(r.max_level, LEVELS)

    def test_no_forbidden_values(self):
        for m in _all().models:
            for r in m.routes:
                for v in list(r.effort_values.values()) + list(r.fixed_options.values()):
                    self.assertNotIn(v, ("ultra", "ultrathink"))
                self.assertIsNot(r.fixed_options.get("fastMode"), True)
                self.assertIsNot(r.fixed_options.get("ultracode"), True)
                self.assertFalse(r.model.startswith("opencode/"))
                self.assertNotEqual(r.model, "default")
                self.assertNotIn("orchestrator", r.model)

    def test_fast_mode_pinned_off(self):
        seen = 0
        for m in _all().models:
            for r in m.routes:
                if (r.provider, r.model) in (
                    ("cursor", "grok-4.7"),
                    ("claudeAgent", "claude-opus-5-5"),
                    ("claudeAgent", "claude-fable-5-2"),
                ):
                    seen += 1
                    self.assertIs(r.fixed_options["fastMode"], False)
        self.assertEqual(seen, 3)

    def test_subscription_of(self):
        expected = {"claudeAgent": "claude", "codex": "codex", "cursor": "cursor",
                    "opencode": "opencode-go", "antigravity": "antigravity"}
        for prov, sub in expected.items():
            r = _route("claudeAgent", "claude-opus-5-5")
            r.provider = prov
            self.assertEqual(subscription_of(r), sub)

    def test_pool_of_splits_antigravity_by_model_family(self):
        cases = [("antigravity", "gemini-4-neon", "antigravity-gemini"),
                 ("antigravity", "gemini-4-carbon", "antigravity-gemini"),
                 ("antigravity", "claude-opus-5-5", "antigravity-claude-gpt"),
                 ("antigravity", "claude-sonnet-5-5", "antigravity-claude-gpt"),
                 ("claudeAgent", "claude-opus-5-5", "claude"),
                 ("codex", "gpt-6.2-sol", "codex"),
                 ("opencode", "opencode-go/gemini-4-argon", "opencode-go")]
        for prov, model, pool in cases:
            self.assertEqual(pool_of(_route(prov, model)), pool, (prov, model))

    def test_a_route_can_draw_from_its_own_pool(self):
        # A second account on a provider: a T3 provider instance id, with its own usage pool.
        r = Route("codex_1a2b", "gpt-6.2-sol", "reasoningEffort", {}, "max", {}, "ok", None, pool="codex-personal")
        self.assertEqual((subscription_of(r), pool_of(r)), ("codex-personal", "codex-personal"))
        self.assertEqual(_route("codex", "gpt-6.2-sol").pool, "")  # catalogs without the field still load

    def test_pool_settings_round_trip_and_empty_fields_stay_out(self):
        data = json.loads(ROUTES_JSON.read_text())
        data["pools"] = {"antigravity-claude-gpt": {"near_limit": 0.6, "max_age_s": 60}}
        data["models"][0]["routes"][0]["pool"] = "claude-team"
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "in.json", Path(d) / "out.json"
            src.write_text(json.dumps(data))
            routes = load_routes(src)
            self.assertEqual(routes.pools, {"antigravity-claude-gpt": {"near_limit": 0.6, "max_age_s": 60}})
            save_routes(routes, out)
            self.assertEqual(json.loads(out.read_text()), data)
            # Without settings or route pools, nothing new is written (test_round_trip covers the file itself).
            routes.pools = {}
            routes.models[0].routes[0].pool = ""
            save_routes(routes, out)
            saved = json.loads(out.read_text())
            self.assertNotIn("pools", saved)
            self.assertFalse(any("pool" in r for m in saved["models"] for r in m["routes"]))

    def test_options_for(self):
        self.assertEqual(options_for(_route("antigravity", "claude-opus-5-5"), "max"),
                         {"thought_level": "high"})
        self.assertEqual(options_for(_route("claudeAgent", "claude-opus-5-5"), "max"),
                         {"effort": "max", "fastMode": False})
        self.assertEqual(options_for(_route("opencode", "opencode-go/mimo-v2.6-pro"), "high"), {})
        self.assertEqual(options_for(_route("claudeAgent", "claude-opus-5-5"), "xhigh"),
                         {"effort": "xhigh", "fastMode": False})
        self.assertEqual(options_for(_route("antigravity", "gemini-4-neon"), "xhigh"), {"thought_level": "xhigh"})
        self.assertEqual(options_for(_route("opencode", "opencode-go/glm-5.4"), "xhigh"), {"variant": "high"})

    def test_levels_are_aa_effort_names(self):
        self.assertEqual(LEVELS, ("low", "medium", "high", "xhigh", "max"))
        self.assertEqual(LEVELS, EFFORTS)

    def test_catalogs_without_xhigh_still_load(self):
        # routes.json files written before the xhigh level: xhigh where max's value is xhigh, otherwise high's
        # value, and the file is saved back unchanged.
        old = {"low": "low", "medium": "medium", "high": "high", "max": "max"}
        r = Route("claudeAgent", "m", "effort", dict(old), "max", {}, "ok", None)
        self.assertEqual(options_for(r, "xhigh"), {"effort": "high"})
        self.assertEqual(options_for(r, "max"), {"effort": "max"})
        r = Route("antigravity", "gemini-4-neon", "thought_level", dict(old, max="xhigh"), "high", {}, "ok", None)
        self.assertEqual(options_for(r, "xhigh"), {"thought_level": "xhigh"})
        self.assertNotIn("xhigh", r.effort_values)
        budgets = {"low": "1024", "medium": "4096", "high": "16384", "max": "65536"}
        r = Route("antigravity", "m", "thinking_budget", budgets, "max", {}, "ok", None)
        self.assertEqual(options_for(r, "xhigh"), {"thinking_budget": "16384"})  # never the max budget

    def test_catalog_contents(self):
        by = {m.key: m for m in _all().models}
        self.assertTrue(by["fable-5.2"].premium)
        self.assertTrue(by["kimi-k3.1-pro"].scarce)
        for k in ("deepseek-v4-pro", "deepseek-v4.1-flash", "longcat-2.5"):
            self.assertTrue(by[k].routes)
            self.assertTrue(all(r.status == "blocked" for r in by[k].routes), k)
        self.assertEqual(by["gpt-6.1-sol"].aa_names, ["gpt 6.1 sol"])
        self.assertEqual(by["gpt-6-astra"].aa_names, ["gpt 6 astra"])
        fables = [m for m in by.values() if "fable" in m.key]
        self.assertGreaterEqual(len(fables), 3)
        self.assertTrue(all(m.premium for m in fables))


if __name__ == "__main__":
    unittest.main()

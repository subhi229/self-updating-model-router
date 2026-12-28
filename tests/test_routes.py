import json
import tempfile
import unittest
from pathlib import Path

from mrouter.aa import EFFORTS
from mrouter.routes import (LEVELS, Route, RoutesError, load_routes, never_route, options_for, pool_of,
                            save_routes, subscription_of)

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

    def test_usage_settings_round_trip_and_nothing_is_allowed_by_default(self):
        data = json.loads(ROUTES_JSON.read_text())
        with tempfile.TemporaryDirectory() as d:
            src, out = Path(d) / "in.json", Path(d) / "out.json"
            for usage, logins, skips in (({"logins": ["claude"], "unknown": "skip"}, ("claude",), True),
                                         ({"logins": [], "unknown": "neutral"}, (), False)):
                src.write_text(json.dumps(dict(data, usage=usage)))
                routes = load_routes(src)
                self.assertEqual((routes.logins, routes.skips_unknown_usage), (logins, skips))
                save_routes(routes, out)
                self.assertEqual(json.loads(out.read_text())["usage"], usage)  # an empty list is an answer: kept
        self.assertEqual((_all().logins, _all().skips_unknown_usage), ((), False))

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


class SaveTest(unittest.TestCase):
    def test_a_failed_save_keeps_the_old_catalog(self):
        routes = load_routes(ROUTES_JSON)
        with tempfile.TemporaryDirectory() as d:
            out = Path(d) / "routes.json"
            save_routes(routes, out)
            before = out.read_text()
            routes.models[0].routes[0].note = "provider said \udcff"  # can't be encoded: the write fails
            with self.assertRaises(UnicodeEncodeError):
                save_routes(routes, out)
            self.assertEqual(out.read_text(), before)


class InvalidCatalogTest(unittest.TestCase):
    """A catalog the scripts can't use is refused when it is loaded, with where and why."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "routes.json"
        self.data = json.loads(ROUTES_JSON.read_text())
        self.model = next(m for m in self.data["models"] if m["key"] == "opus-5.5")
        self.route = self.model["routes"][0]

    def error(self, text=None):
        self.path.write_text(json.dumps(self.data) if text is None else text)
        with self.assertRaises(RoutesError) as cm:
            load_routes(self.path)
        return str(cm.exception)

    def test_half_a_file(self):
        text = ROUTES_JSON.read_text()
        self.assertIn("not valid JSON", self.error(text[:len(text) // 2]))
        self.assertIn("not valid JSON", self.error(""))

    def test_not_a_catalog(self):
        self.assertIn("models", self.error("[]"))
        self.assertIn("models", self.error('{"never_route": []}'))

    def test_a_missing_field_names_the_model(self):
        del self.model["vision"]
        self.assertEqual(self.error(), "model opus-5.5: missing vision")

    def test_an_unknown_field_names_the_route(self):
        self.route["efort_option"] = "effort"
        self.assertEqual(self.error(), "model opus-5.5, route claudeAgent claude-opus-5-5: unknown field efort_option")

    def test_a_second_account_needs_a_pool(self):
        self.route["provider"] = "codex_1a2b"
        self.assertIn('route codex_1a2b claude-opus-5-5: provider codex_1a2b is not built in, so the route needs '
                      'a "pool"', self.error())
        self.route["pool"] = "codex-personal"
        self.path.write_text(json.dumps(self.data))
        load_routes(self.path)

    def test_effort_values_need_every_level(self):
        del self.route["effort_values"]["medium"]
        self.assertIn("route claudeAgent claude-opus-5-5: effort_values has no medium", self.error())

    def test_effort_values_before_xhigh_are_fine(self):
        del self.route["effort_values"]["xhigh"]
        self.path.write_text(json.dumps(self.data))
        load_routes(self.path)

    def test_a_fixed_effort_route_needs_no_values(self):
        self.route["effort_option"], self.route["effort_values"] = None, {}
        self.path.write_text(json.dumps(self.data))
        load_routes(self.path)

    def test_max_level_and_status_must_be_known(self):
        self.route["max_level"] = "ultra"
        self.assertIn("max_level ultra is not one of low, medium, high, xhigh, max", self.error())
        self.route["max_level"], self.route["status"] = "max", "working"
        self.assertIn("status working is not one of ok, failed, blocked, unchecked", self.error())

    def test_wrong_types(self):
        self.model["aa_names"] = "claude opus 5.5"
        self.assertIn("model opus-5.5: aa_names must be a list of names", self.error())
        self.model["aa_names"], self.model["context_tokens"] = [], "1m"
        self.assertIn("model opus-5.5: context_tokens must be a whole number", self.error())
        self.model["context_tokens"], self.model["routes"] = 1000000, {}
        self.assertIn("model opus-5.5: routes must be a list", self.error())


    def test_a_whole_number_written_as_a_decimal_is_fine(self):
        self.model["context_tokens"] = 1000000.0  # also how JSON reads 1e6
        self.path.write_text(json.dumps(self.data))
        m = next(m for m in load_routes(self.path).models if m.key == "opus-5.5")
        self.assertEqual((m.context_tokens, type(m.context_tokens)), (1000000, int))
        self.model["context_tokens"] = 1000000.5
        self.assertIn("context_tokens must be a whole number", self.error())

    def test_a_fixed_effort_route_written_with_nulls_or_an_empty_name_is_fine(self):
        for option, values in ((None, None), ("", {})):
            self.route["effort_option"], self.route["effort_values"] = option, values
            self.path.write_text(json.dumps(self.data))
            r = next(m for m in load_routes(self.path).models if m.key == "opus-5.5").routes[0]
            self.assertEqual(options_for(r, "high"), {"fastMode": False}, (option, values))
            self.assertEqual(r.effort_values, {})

    def test_a_model_needs_a_key_of_its_own(self):
        self.model["key"] = None
        self.assertIn("key must be a name", self.error())
        self.model["key"] = "sonnet-5.5"
        self.assertEqual(self.error(), "model sonnet-5.5: its key is used by two models")

    def test_more_wrong_types(self):
        self.route["pool"] = ["a"]
        self.assertIn("route claudeAgent claude-opus-5-5: pool must be a name", self.error())
        del self.route["pool"]
        self.model["vision"] = "false"
        self.assertIn("model opus-5.5: vision, premium and scarce must be true or false", self.error())
        self.model["vision"] = True
        self.data["pools"] = {"claude": {"max_age_s": "5m"}}
        self.assertEqual(self.error(), "pools: claude max_age_s must be a number")
        self.data["pools"] = {"claude": 60}
        self.assertEqual(self.error(), "pools: claude must be an object of settings")

    def test_usage_settings_that_would_do_nothing_are_errors(self):
        # A misspelt safety setting must not pass for one that is on.
        for usage, said in (
                ([], "usage must be an object of settings"),
                ({"unkown": "skip"}, "usage: unknown setting unkown (settings: logins, unknown)"),
                ({"unknown": "refuse"}, "usage: unknown must be neutral or skip"),
                ({"unknown": ["skip"]}, "usage: unknown must be neutral or skip"),
                ({"logins": "claude"}, "usage: logins must be a list of subscriptions"),
                ({"logins": ["claude", 3]}, "usage: logins must be a list of subscriptions"),
                ({"logins": ["codex"]}, "usage: logins can't include codex (choose from claude, opencode-go, "
                                        "antigravity)")):
            self.data["usage"] = usage
            self.assertEqual(self.error(), said)


class NeverRouteTest(unittest.TestCase):
    """The never-route rules hold whatever the catalog says: such a route loads as blocked."""

    def load(self, **changes):
        data = json.loads(ROUTES_JSON.read_text())
        route = next(m for m in data["models"] if m["key"] == "glm-5.4")["routes"][0]
        self.assertEqual((route["provider"], route["model"], route["status"]), ("opencode", "opencode-go/glm-5.4", "ok"))
        route.update(changes)
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "routes.json").write_text(json.dumps(data))
            routes = load_routes(Path(d) / "routes.json")
        return next(m for m in routes.models if m.key == "glm-5.4").routes[0]

    def test_ordinary_routes_are_left_alone(self):
        self.assertEqual((self.load().status, never_route(self.load())), ("ok", ""))
        self.assertEqual([r for m in _all().models for r in m.routes if never_route(r)], [])

    def test_pay_as_you_go_free_and_orchestrator_models(self):
        for model in ("opencode/glm-5.4", "openrouter/glm-5.4", "opencode-go/glm-5.4-free",
                      "opencode-go/glm-contributor"):
            r = self.load(model=model)
            self.assertEqual((r.status, r.note), ("blocked", "never routed: not a subscription model"), model)
        r = self.load(provider="antigravity", model="gemini-pro-orchestrator-2")
        self.assertEqual(r.status, "blocked")
        r = self.load(provider="cursor", model="default")
        self.assertEqual(r.status, "blocked")

    def test_never_route_settings(self):
        r = self.load(fixed_options={"fastMode": True})
        self.assertEqual((r.status, r.note), ("blocked", "never routed: fastMode is on"))
        r = self.load(fixed_options={"ultracode": True})
        self.assertEqual((r.status, r.note), ("blocked", "never routed: ultracode is on"))
        values = {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "ultra"}
        r = self.load(effort_values=values)
        self.assertEqual((r.status, r.note), ("blocked", "never routed: it sends ultra"))

    def test_an_effort_option_cannot_switch_a_barred_mode_on(self):
        r = self.load(effort_option="fastMode", effort_values={lvl: True for lvl in LEVELS},
                      fixed_options={"fastMode": False})
        self.assertEqual((r.status, r.note), ("blocked", "never routed: fastMode is on"))

    def test_a_second_account_keeps_its_providers_rules(self):
        r = self.load(provider="cursor_1a2b", pool="cursor-two", model="default")
        self.assertEqual((r.status, r.note), ("blocked", "never routed: not a subscription model"))
        r = self.load(provider="opencode_1a2b", pool="opencode-two", model="openrouter/anthropic/claude-opus-5-5")
        self.assertEqual(r.status, "blocked")
        self.assertEqual(self.load(provider="opencode_1a2b", pool="opencode-two").status, "ok")

    def test_an_unchecked_one_is_blocked_too_so_setup_never_pings_it(self):
        self.assertEqual(self.load(model="opencode/glm-5.4", status="unchecked").status, "blocked")


if __name__ == "__main__":
    unittest.main()

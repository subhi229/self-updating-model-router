import unittest

from mrouter.aa import AAModel
from mrouter.pace import SubscriptionUsage, Window
from mrouter.policy import best_route, choose, council, eligible, match_aa, named_pick
from mrouter.routes import LEVELS, ModelEntry, Route, Routes
from mrouter.scoring import TASK_TYPES

NOW = 1_800_000_000
WEEK = 7 * 86400
CODING = TASK_TYPES["coding"]
DEEP_NOTE = "OpenCode privacy: EU/US hosting only"


def route(provider, model, max_level="max", option="effort", status="ok", note=""):
    values = {lvl: lvl for lvl in LEVELS}
    if max_level == "high":
        values["max"] = "high"
    return Route(provider, model, option, values, max_level, {}, status, "2026-12-06", note)


def entry(key, name, vendor, routes, vision=True, ctx=1_000_000, premium=False, scarce=False):
    return ModelEntry(key, name, vendor, [name.lower()], vision, ctx, premium, scarce, routes)


def catalog():
    """6 models across 4 subscriptions: one premium (fable), one scarce (kimi), one blocked-only (deep)."""
    return Routes(models=[
        entry("opus", "Claude Opus", "anthropic",
              [route("claudeAgent", "claude-opus"),
               route("antigravity", "claude-opus", "high", "thought_level")]),
        entry("fable", "Claude Fable", "anthropic", [route("claudeAgent", "claude-fable")],
              premium=True),
        entry("sol", "GPT Sol", "openai", [route("codex", "gpt-sol", option="reasoningEffort")],
              ctx=500_000),
        entry("neon", "Gemini Neon", "google",
              [route("antigravity", "gemini-neon", "high", "thought_level")]),
        entry("kimi", "Kimi Pro", "moonshot",
              [route("opencode", "opencode-go/kimi", option="variant")],
              vision=False, scarce=True),
        entry("deep", "DeepSeek Pro", "deepseek",
              [route("opencode", "opencode-go/deepseek", option="variant",
                     status="blocked", note=DEEP_NOTE)]),
    ], never_route=[])


def aa(name, intel, cost=1.0):
    return AAModel(id=name, slug=name, name=name, base_name=name.lower(), creator="c",
                   intelligence=intel, capabilities={}, benchmarks={}, cost_per_task=cost,
                   cost_estimated=False, price_in=None, price_out=None)


BASE = {"opus": (58.0, 2.0), "fable": (65.0, 5.0), "sol": (62.0, 1.5),
        "neon": (61.0, 0.4), "kimi": (50.0, 0.3), "deep": (60.0, 0.2)}


def aa_for(**changes):
    return {key: aa(key, *changes.get(key, val)) for key, val in BASE.items()}


def usage(**subs):
    """subs: name -> pace (half-way through a week) or (used_fraction, elapsed_fraction)."""
    out = {}
    for name, v in subs.items():
        sub = name.replace("_", "-")
        used, elapsed = (v * 0.5, 0.5) if isinstance(v, float) else v
        w = Window("weekly", used, WEEK, NOW + (1 - elapsed) * WEEK)
        out[sub] = SubscriptionUsage(sub, "ok", [w], "", NOW)
    return out


def keys(items):
    return [x.model_key if hasattr(x, "model_key") else x.model.key for x in items]


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.routes = catalog()

    def model(self, key):
        return next(m for m in self.routes.models if m.key == key)

    def cands(self, difficulty, aa_by_key=None, task=CODING, env="t3", **kw):
        return eligible(task, difficulty, self.routes, aa_by_key or aa_for(), env, **kw)

    def test_match_aa_takes_best_variant(self):
        rows = [aa("GPT Sol", 50.0), aa("GPT Sol", None), aa("GPT Sol", 59.0),
                aa("Gemini Neon", None), aa("Unlisted Model", 70.0)]
        got = match_aa(self.routes, rows)
        self.assertEqual(sorted(got), ["neon", "sol"])
        self.assertEqual(got["sol"].intelligence, 59.0)
        self.assertIsNone(got["neon"].intelligence)

    def test_hard_band_balances_by_pace(self):
        u = usage(codex=1.2, antigravity_gemini=0.3, claude=0.1)
        picks, alts, warnings = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        self.assertEqual(keys(picks), ["neon"])
        self.assertEqual(picks[0].provider, "antigravity")
        self.assertEqual(picks[0].options, {"thought_level": "high"})
        self.assertEqual(picks[0].reason,
                         "score 61 (overall); within 3 of top 62; antigravity-gemini pace 0.30")
        self.assertEqual(picks[0].subscription, "antigravity-gemini")
        self.assertEqual(keys(alts), ["sol"])  # opus at 58 is outside the 3-point band
        self.assertEqual(warnings, [])

    def test_routine_band_and_cost_tiebreak(self):
        u = usage(codex=0.42, antigravity_gemini=0.44, claude=0.9)
        picks, _, _ = choose(CODING, "routine", self.cands("routine"), u, NOW, "t3")
        self.assertEqual(keys(picks), ["neon"])  # pace 0.44 ties 0.42 in one bucket; neon is cheaper
        self.assertAlmostEqual(picks[0].pace, 0.44)
        self.assertEqual(picks[0].options, {"thought_level": "medium"})
        self.assertIn("within 5 of top 62", picks[0].reason)

    def test_critical_takes_top_including_premium(self):
        picks, _, _ = choose(CODING, "critical", self.cands("critical"), {}, NOW, "t3")
        self.assertEqual(keys(picks), ["fable"])
        self.assertEqual(picks[0].options, {"effort": "max"})
        self.assertIn("top score", picks[0].reason)
        hard = self.cands("hard")
        self.assertNotIn("fable", keys(hard))
        picks, alts, _ = choose(CODING, "hard", hard, {}, NOW, "t3")
        self.assertNotIn("fable", keys(picks) + keys(alts))

    def test_scarce_only_hard_or_critical(self):
        self.assertNotIn("kimi", keys(self.cands("quick")))
        self.assertNotIn("kimi", keys(self.cands("routine")))
        self.assertIn("kimi", keys(self.cands("hard")))
        self.assertIn("kimi", keys(self.cands("critical")))

    def test_quick_floor(self):
        aa_by_key = {"sol": aa("sol", 24.0, 0.1), "neon": aa("neon", 25.0, 3.0)}
        u = usage(codex=0.1, antigravity_gemini=0.9)
        cands = self.cands("quick", aa_by_key, task=TASK_TYPES["quick"])
        self.assertEqual(keys(cands), ["sol", "neon"])
        picks, alts, _ = choose(TASK_TYPES["quick"], "quick", cands, u, NOW, "t3", count=2)
        self.assertEqual(keys(picks), ["neon", "neon"])  # pool exhausted: wraps around
        self.assertEqual(alts, [])
        self.assertEqual(picks[0].options, {"thought_level": "low"})
        self.assertIn("cheapest above floor", picks[0].reason)

    def test_count_spreads_subscriptions(self):
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.5)  # opencode-go unknown
        cands = self.cands("critical", aa_for(opus=(64.0, 2.0)))
        picks, alts, _ = choose(CODING, "critical", cands, u, NOW, "t3", count=3)
        self.assertEqual(keys(picks), ["fable", "sol", "neon"])  # opus skipped: claude used
        self.assertEqual(len({p.subscription for p in picks}), 3)
        self.assertEqual(keys(alts), ["kimi", "opus"])  # unused subscription first
        self.assertEqual(alts[0].usage_status, "unknown")
        self.assertTrue(alts[0].reason.endswith("opencode-go pace 1.00 (unknown)"))

    def test_all_near_limit_still_picks(self):
        # A near-limit subscription is skipped when others qualify.
        u = usage(codex=(0.92, 0.99), antigravity_gemini=1.2, claude=0.2)
        picks, _, warnings = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        self.assertEqual((keys(picks), warnings), (["neon"], []))
        # Every subscription at 95%: still one pick, with a warning.
        u = usage(claude=1.9, codex=1.9, antigravity_gemini=1.9, antigravity_claude_gpt=1.9, opencode_go=1.9)
        picks, _, warnings = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        self.assertEqual(len(picks), 1)
        self.assertEqual(warnings, ["all candidates near limit"])
        # Only the band's subscriptions near limit: the band still yields a pick.
        u = usage(codex=1.9, antigravity_gemini=1.9, claude=0.2)
        picks, _, warnings = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        self.assertIn(keys(picks)[0], ("sol", "neon"))
        self.assertEqual(warnings, ["all candidates near limit"])

    def test_null_scores_and_costs(self):
        cands = self.cands("routine", aa_for(opus=(None, 2.0), sol=(62.0, None), neon=(61.0, 1.0)))
        self.assertEqual(keys(cands), ["sol", "neon"])
        self.assertIsNone(cands[0].cost)
        u = usage(codex=0.42, antigravity_gemini=0.44, claude=0.1)
        picks, alts, _ = choose(CODING, "routine", cands, u, NOW, "t3")
        self.assertEqual(keys(picks), ["neon"])
        self.assertEqual(keys(alts), ["sol"])

    def test_route_choice_by_pace_and_level(self):
        opus = self.model("opus")
        u = usage(claude=0.8, antigravity_claude_gpt=0.3)
        self.assertEqual(best_route(opus, "high", "t3", u, NOW).provider, "antigravity")
        self.assertEqual(best_route(opus, "max", "t3", u, NOW).provider, "claudeAgent")
        # Claude near its limit (low pace late in the window): skipped unless it is the only route.
        u = usage(claude=(0.92, 0.99), antigravity_claude_gpt=1.2)
        self.assertEqual(best_route(opus, "high", "t3", u, NOW).provider, "antigravity")
        self.assertEqual(best_route(opus, "max", "t3", u, NOW).provider, "claudeAgent")

    def test_antigravity_pools_balance_separately(self):
        opus = self.model("opus")
        # A near-limit Gemini pool does not push Opus off Antigravity's untouched Claude and GPT pool.
        u = usage(claude=0.9, antigravity_gemini=(0.95, 0.5), antigravity_claude_gpt=0.0)
        self.assertEqual(best_route(opus, "high", "t3", u, NOW).provider, "antigravity")
        # A near-limit Claude and GPT pool sends Opus home but leaves Neon's Gemini pool clear.
        u = usage(claude=0.9, antigravity_gemini=0.1, antigravity_claude_gpt=(0.95, 0.5))
        self.assertEqual(best_route(opus, "high", "t3", u, NOW).provider, "claudeAgent")
        picks, _, _ = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        self.assertEqual((keys(picks), picks[0].subscription), (["neon"], "antigravity-gemini"))

    def test_exclude_one_antigravity_pool(self):
        opus = self.model("opus")
        u = usage(claude=0.9, antigravity_claude_gpt=0.1)
        self.assertNotIn("neon", keys(self.cands("hard", exclude_subscriptions=["antigravity-gemini"])))
        self.assertEqual(best_route(opus, "high", "t3", u, NOW,
                                    exclude_subscriptions=["antigravity-gemini"]).provider, "antigravity")
        self.assertEqual(best_route(opus, "high", "t3", u, NOW,
                                    exclude_subscriptions=["antigravity-claude-gpt"]).provider, "claudeAgent")
        self.assertIn("neon", keys(self.cands("hard", exclude_subscriptions=["antigravity-claude-gpt"])))
        # "antigravity" excludes both pools.
        self.assertEqual(best_route(opus, "high", "t3", u, NOW,
                                    exclude_subscriptions=["antigravity"]).provider, "claudeAgent")
        self.assertNotIn("neon", keys(self.cands("hard", exclude_subscriptions=["antigravity"])))

    def test_count_spreads_across_both_antigravity_pools(self):
        u = usage(claude=1.5, codex=1.5, antigravity_gemini=0.1, antigravity_claude_gpt=0.1)
        cands = self.cands("hard", aa_for(opus=(61.0, 2.0)))
        picks, _, _ = choose(CODING, "hard", cands, u, NOW, "t3", count=2)
        self.assertEqual([(p.model_key, p.provider, p.subscription) for p in picks],
                         [("neon", "antigravity", "antigravity-gemini"),
                          ("opus", "antigravity", "antigravity-claude-gpt")])

    def test_env_claude_code(self):
        u = usage(claude=0.9, antigravity_gemini=0.1, codex=0.1)
        cands = self.cands("hard", env="claude-code")
        self.assertEqual(keys(cands), ["opus"])
        picks, _, _ = choose(CODING, "hard", cands, u, NOW, "claude-code")
        self.assertEqual([p.provider for p in picks], ["claudeAgent"])
        self.assertEqual(keys(self.cands("critical", env="claude-code")), ["opus", "fable"])

    def test_vision_and_context_filters(self):
        self.assertIn("kimi", keys(self.cands("hard")))
        self.assertNotIn("kimi", keys(self.cands("hard", task=TASK_TYPES["visual"])))
        self.assertNotIn("kimi", keys(self.cands("hard", vision=True)))
        big = keys(self.cands("hard", min_context=600_000))
        self.assertNotIn("sol", big)
        self.assertIn("opus", big)

    def test_council_three_vendors(self):
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.5)
        picks, warnings = council(CODING, self.cands("hard"), u, NOW, "t3")
        self.assertEqual(keys(picks), ["opus", "sol", "neon"])
        self.assertEqual(warnings, [])
        for p in picks:
            self.assertEqual(list(p.options.values()), ["high"])
        picks, _ = council(CODING, self.cands("critical"), u, NOW, "t3")
        self.assertEqual(keys(picks), ["opus", "sol", "neon"])  # premium excluded
        no_google = [c for c in self.cands("hard") if c.model.vendor != "google"]
        picks, warnings = council(CODING, no_google, u, NOW, "t3")
        self.assertEqual((keys(picks), warnings), (["opus", "sol", "kimi"], []))
        two = [c for c in no_google if c.model.key != "kimi"]
        picks, warnings = council(CODING, two, u, NOW, "t3")
        self.assertEqual((keys(picks), warnings),
                         (["opus", "sol"], ["council has fewer than 3 vendors"]))

    def test_council_critical_allows_premium_at_max(self):
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.5)
        picks, warnings = council(CODING, self.cands("critical"), u, NOW, "t3", difficulty="critical")
        self.assertEqual((keys(picks), warnings), (["fable", "sol", "neon"], []))
        self.assertEqual([p.options for p in picks],
                         [{"effort": "max"}, {"reasoningEffort": "max"}, {"thought_level": "high"}])
        for d in ("quick", "routine", "hard"):  # below critical: hard council, premium dropped, high effort
            picks, _ = council(CODING, self.cands("critical"), u, NOW, "t3", difficulty=d)
            self.assertEqual(keys(picks), ["opus", "sol", "neon"], d)
            for p in picks:
                self.assertEqual(list(p.options.values()), ["high"], d)

    def test_council_respects_exclusions(self):
        u = usage(antigravity_gemini=0.2, claude=0.8)
        cands = self.cands("hard", exclude_subscriptions=["antigravity"])
        self.assertEqual(keys(cands), ["opus", "sol", "kimi"])
        picks, _ = council(CODING, cands, u, NOW, "t3", exclude_subscriptions=["antigravity"])
        self.assertEqual(keys(picks), ["opus", "sol", "kimi"])
        self.assertNotIn("antigravity", [p.provider for p in picks])

    def test_named_pick(self):
        p = named_pick(self.routes, "fable", "routine", "t3", {}, NOW)
        self.assertEqual((p.model_key, p.provider, p.options), ("fable", "claudeAgent",
                                                                {"effort": "medium"}))
        self.assertEqual(named_pick(self.routes, "CLAUDE fable", "routine", "t3", {}, NOW).model_key,
                         "fable")
        with self.assertRaises(LookupError) as cm:
            named_pick(self.routes, "deep", "routine", "t3", {}, NOW)
        msg = str(cm.exception)
        self.assertTrue(msg.startswith("named model unavailable: DeepSeek Pro ("), msg)
        self.assertIn(DEEP_NOTE, msg)

    def test_named_pick_resolution(self):
        def key_of(query):
            return named_pick(self.routes, query, "routine", "t3", {}, NOW).model_key
        self.assertEqual(key_of("Fable"), "fable")    # exact key, any case
        self.assertEqual(key_of("gemini"), "neon")    # one partial match
        with self.assertRaises(LookupError) as cm:
            key_of("Claude")
        self.assertEqual(str(cm.exception),
                         "named model ambiguous: Claude matches Claude Opus, Claude Fable")
        with self.assertRaises(LookupError) as cm:
            key_of("llama")
        self.assertTrue(str(cm.exception).startswith("named model unavailable: llama"))

    def test_named_pick_by_t3_model_id(self):
        def key_of(query):
            return named_pick(self.routes, query, "hard", "t3", {}, NOW).model_key
        self.assertEqual(key_of("claude-opus"), "opus")          # a route's model id
        self.assertEqual(key_of("CLAUDE-OPUS"), "opus")          # any case
        self.assertEqual(key_of("opencode-go/kimi"), "kimi")

    def test_named_pick_provider_prefix(self):
        u = usage(claude=0.1, antigravity_claude_gpt=0.9)  # pace alone would choose claudeAgent
        p = named_pick(self.routes, "antigravity:claude-opus", "hard", "t3", u, NOW)
        self.assertEqual((p.model_key, p.provider, p.options),
                         ("opus", "antigravity", {"thought_level": "high"}))
        p = named_pick(self.routes, "antigravity:opus", "critical", "t3", u, NOW)  # no max route: stays put
        self.assertEqual((p.provider, p.options), ("antigravity", {"thought_level": "high"}))
        u = usage(claude=0.9, antigravity_claude_gpt=0.1)
        self.assertEqual(named_pick(self.routes, "claude:opus", "hard", "t3", u, NOW).provider, "claudeAgent")
        self.assertEqual(named_pick(self.routes, "claudeAgent:Claude Opus", "hard", "t3", u, NOW).provider,
                         "claudeAgent")
        self.assertEqual(named_pick(self.routes, "chatgpt:gpt-sol", "hard", "t3", {}, NOW).provider, "codex")
        with self.assertRaises(LookupError) as cm:
            named_pick(self.routes, "codex:claude-opus", "hard", "t3", {}, NOW)
        self.assertEqual(str(cm.exception), "named model unavailable: Claude Opus (codex: no route)")
        with self.assertRaises(LookupError) as cm:
            named_pick(self.routes, "antigravity:claude-opus", "hard", "claude-code", {}, NOW)
        self.assertEqual(str(cm.exception),
                         "named model unavailable: Claude Opus (antigravity: no ok route usable in claude-code)")
        with self.assertRaises(LookupError) as cm:
            named_pick(self.routes, "opencode:deep", "hard", "t3", {}, NOW)
        self.assertEqual(str(cm.exception),
                         f"named model unavailable: DeepSeek Pro (opencode blocked: {DEEP_NOTE})")

    def test_named_pick_prefers_aa_backed_match(self):
        self.model("deep").aa_names = []  # "Pro" matches Kimi Pro and DeepSeek Pro; only Kimi has AA names
        self.assertEqual(named_pick(self.routes, "pro", "hard", "t3", {}, NOW).model_key, "kimi")
        self.model("kimi").aa_names = []  # neither AA-backed: still ambiguous, listing all matches
        with self.assertRaises(LookupError) as cm:
            named_pick(self.routes, "pro", "hard", "t3", {}, NOW)
        self.assertEqual(str(cm.exception), "named model ambiguous: pro matches Kimi Pro, DeepSeek Pro")

    def test_named_pick_family_resolves_to_top_score(self):
        self.routes.models.append(entry("opus-old", "Claude Opus Old", "anthropic", [route("claudeAgent", "claude-opus-old")]))
        scores = {"opus": aa("opus", 58.0), "opus-old": aa("opus-old", 40.0)}
        def pick(aa_by_key):
            return named_pick(self.routes, "claude op", "hard", "t3", {}, NOW, aa_by_key=aa_by_key).model_key
        self.assertEqual(pick(scores), "opus")
        scores = {"opus": aa("opus", 40.0), "opus-old": aa("opus-old", 58.0)}
        self.assertEqual(pick(scores), "opus-old")
        scores = {"opus": aa("opus", 50.0), "opus-old": aa("opus-old", 50.0)}
        self.assertEqual(pick(scores), "opus")  # tie: catalog order
        scores = {"opus": aa("opus", None), "opus-old": aa("opus-old", 30.0)}
        self.assertEqual(pick(scores), "opus-old")  # unscored candidates are skipped
        for unscored in (None, {"opus": aa("opus", None)}):  # no scores: the old rule, so still ambiguous
            with self.assertRaises(LookupError) as cm:
                pick(unscored)
            self.assertEqual(str(cm.exception),
                             "named model ambiguous: claude op matches Claude Opus, Claude Opus Old")


if __name__ == "__main__":
    unittest.main()

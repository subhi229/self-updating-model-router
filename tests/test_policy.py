import unittest
from dataclasses import replace

from mrouter.aa import AAModel
from mrouter.pace import SubscriptionUsage, Window
from mrouter.policy import (best_route, choose, choose_faster, council, eligible, match_aa, match_efforts,
                            named_pick)
from mrouter.routes import LEVELS, ModelEntry, Route, Routes
from mrouter.scoring import TASK_TYPES

NOW = 1_800_000_000
WEEK = 7 * 86400
CODING = TASK_TYPES["coding"]
DEEP_NOTE = "OpenCode privacy: EU/US hosting only"


def route(provider, model, max_level="max", option="effort", status="ok", note="", pool=""):
    values = {lvl: lvl for lvl in LEVELS}
    if max_level == "high":
        values["xhigh"] = values["max"] = "high"
    return Route(provider, model, option, values, max_level, {}, status, "2026-12-06", note, pool)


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
        self.assertEqual(picks[0].options, {"effort": "xhigh"})  # max only when named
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
        self.assertEqual(best_route(opus, "xhigh", "t3", u, NOW).provider, "claudeAgent")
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

    def test_council_critical_allows_premium_at_xhigh(self):
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.5)
        picks, warnings = council(CODING, self.cands("critical"), u, NOW, "t3", difficulty="critical")
        self.assertEqual((keys(picks), warnings), (["fable", "sol", "neon"], []))
        self.assertEqual([p.options for p in picks],
                         [{"effort": "xhigh"}, {"reasoningEffort": "xhigh"}, {"thought_level": "high"}])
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

    def test_named_pick_effort(self):
        self.assertEqual(named_pick(self.routes, "opus", "critical", "t3", {}, NOW).options, {"effort": "xhigh"})
        p = named_pick(self.routes, "opus", "routine", "t3", {}, NOW, effort="max")  # max only this way
        self.assertEqual((p.provider, p.options, p.level), ("claudeAgent", {"effort": "max"}, "max"))
        u = usage(claude=0.9, antigravity_claude_gpt=0.1)
        p = named_pick(self.routes, "opus", "critical", "t3", u, NOW, effort="medium")
        self.assertEqual((p.provider, p.options, p.level), ("antigravity", {"thought_level": "medium"}, "medium"))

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



def scoped_usage(plan_used, fable_used, elapsed=0.5):
    """Claude usage with a Fable-only weekly cap, as the Claude reader returns it."""
    end = NOW + (1 - elapsed) * WEEK
    return {"claude": SubscriptionUsage("claude", "ok", [Window("weekly", plan_used, WEEK, end)], "", NOW,
                                        scoped={"fable": [Window("weekly", fable_used, WEEK, end)]})}


class UsageLimitTests(unittest.TestCase):
    def setUp(self):
        self.routes = catalog()

    def cands(self, difficulty):
        return eligible(CODING, difficulty, self.routes, aa_for(), "t3")

    def test_a_model_scoped_limit_counts_only_for_that_models_routes(self):
        u = scoped_usage(0.10, 0.40)  # the plan paces at 0.2, Fable's own cap at 0.8
        fable = named_pick(self.routes, "fable", "hard", "t3", u, NOW)
        self.assertAlmostEqual(fable.pace, 0.8)
        self.assertTrue(fable.reason.endswith("claude pace 0.80 (fable limit 40%)"), fable.reason)
        opus = named_pick(self.routes, "claude:opus", "hard", "t3", u, NOW)
        self.assertAlmostEqual(opus.pace, 0.2)
        self.assertTrue(opus.reason.endswith("claude pace 0.20"), opus.reason)

    def test_a_scoped_limit_that_has_reset_is_not_named(self):
        u = scoped_usage(0.10, 0.95)
        later = u["claude"].windows[0].resets_at + 60
        p = named_pick(self.routes, "fable", "hard", "t3", u, later)
        self.assertNotIn("fable limit", p.reason)
        self.assertFalse(p.near_limit)

    def test_critical_moves_off_a_model_near_its_scoped_limit(self):
        picks, _, _ = choose(CODING, "critical", self.cands("critical"), scoped_usage(0.10, 0.40), NOW, "t3")
        self.assertEqual(keys(picks), ["fable"])
        picks, alts, warnings = choose(CODING, "critical", self.cands("critical"), scoped_usage(0.10, 0.92),
                                       NOW, "t3")
        self.assertEqual(keys(picks), ["sol"])  # the next best score; the plan itself is far from its limit
        self.assertNotIn("fable", keys(alts))
        self.assertEqual(warnings, [])
        self.assertFalse(picks[0].near_limit)

    def test_named_pick_flags_a_near_limit_route(self):
        u = scoped_usage(0.10, 0.92)
        p = named_pick(self.routes, "fable", "critical", "t3", u, NOW)
        self.assertEqual(p.provider, "claudeAgent")  # a named pick still runs; pick.py warns
        self.assertTrue(p.near_limit)
        self.assertFalse(named_pick(self.routes, "claude:opus", "critical", "t3", u, NOW).near_limit)

    def test_a_small_pool_counts_as_near_its_limit_sooner(self):
        u = usage(claude=0.9, antigravity_claude_gpt=(0.65, 0.99))  # paces 0.9 and 0.66
        self.assertEqual(named_pick(self.routes, "opus", "hard", "t3", u, NOW).provider, "antigravity")
        u["antigravity-claude-gpt"].near_at = 0.6
        p = named_pick(self.routes, "opus", "hard", "t3", u, NOW)
        self.assertEqual((p.provider, p.near_limit), ("claudeAgent", False))

    def test_a_second_account_is_its_own_pool(self):
        sol = next(m for m in self.routes.models if m.key == "sol")
        sol.routes.append(route("codex_1a2b", "gpt-sol", option="reasoningEffort", pool="codex-personal"))
        u = usage(codex=1.6, claude=1.2, antigravity_gemini=1.4)  # no reading for codex-personal
        picks, _, _ = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3")
        p = picks[0]
        self.assertEqual((p.model_key, p.provider, p.subscription), ("sol", "codex_1a2b", "codex-personal"))
        self.assertTrue(p.reason.endswith("codex-personal pace 1.00 (unknown)"), p.reason)
        picks, _, _ = choose(CODING, "hard", self.cands("hard"), u, NOW, "t3",
                             exclude_subscriptions=("codex-personal",))
        self.assertEqual(keys(picks), ["neon"])
        # Hosts that run one provider can't reach another account's instance.
        self.assertEqual(named_pick(self.routes, "sol", "hard", "codex", u, NOW).provider, "codex")
        # The retry step names the pick's provider: an instance id works as a prefix, in any case.
        p = named_pick(self.routes, "codex_1a2b:gpt-sol", "hard", "t3", {}, NOW)
        self.assertEqual((p.provider, p.subscription), ("codex_1a2b", "codex-personal"))
        self.assertEqual(named_pick(self.routes, "CODEX_1A2B:sol", "hard", "t3", u, NOW).provider, "codex_1a2b")


def rows(name, **levels):
    """AA rows for one model, one per effort it was run at: levels maps effort -> (intelligence, cost per task)."""
    return [AAModel(id=f"{name}-{lvl}", slug=name, name=f"{name} ({lvl.title()})", base_name=name.lower(),
                    creator="c", intelligence=i, capabilities={}, benchmarks={}, cost_per_task=c,
                    cost_estimated=False, price_in=None, price_out=None)
            for lvl, (i, c) in levels.items()]


# Made-up per-effort scores: Opus collapses below xhigh, Sol holds up at medium, max costs a lot for little.
OPUS = dict(low=(28.0, 1.1), medium=(38.0, 2.2), high=(44.0, 3.3), xhigh=(57.0, 5.5), max=(58.0, 9.9))
SOL = dict(low=(40.0, 0.15), medium=(51.0, 0.35), high=(54.0, 0.5), xhigh=(55.0, 0.65), max=(56.0, 0.9))
NEON = dict(low=(43.0, 0.8), medium=(54.0, 1.7), high=(59.0, 3.4), xhigh=(61.0, 6.1))
FABLE = dict(low=(53.0, 2.9), medium=(55.0, 3.6), high=(61.0, 8.5), xhigh=(61.0, 14.0), max=(64.0, 25.0))


class EffortTests(unittest.TestCase):
    """Each model is scored at the effort it would run at, and runs at the cheapest effort that clears the bar."""

    def setUp(self):
        self.routes = catalog()

    def choose(self, difficulty, data, u, task=CODING, env="t3"):
        aa_rows = [r for name, levels in data.items() for r in rows(name, **levels)]
        cands = eligible(task, difficulty, self.routes, match_aa(self.routes, aa_rows), env,
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        return choose(task, difficulty, cands, u, NOW, env)

    def test_routine_drops_a_model_that_collapses_at_routine_effort(self):
        # Opus's best score (58) is in the routine band, but it scores 44 at most up to high: out.
        u = usage(claude=0.1, codex=0.5, antigravity_gemini=0.5)
        picks, alts, _ = self.choose("routine", {"Claude Opus": OPUS, "GPT Sol": SOL, "Gemini Neon": NEON}, u)
        self.assertEqual((keys(picks), picks[0].options, picks[0].score), (["sol"], {"reasoningEffort": "medium"}, 51.0))
        self.assertEqual(picks[0].level, "medium")
        self.assertIn("score 51 (overall, at medium)", picks[0].reason)
        self.assertEqual(keys(alts), ["neon"])

    def test_hard_never_runs_above_high(self):
        # Opus would clear the bar (3 below Neon's 59 at high) only at xhigh, which hard doesn't use.
        u = usage(claude=0.1, antigravity_claude_gpt=0.0, codex=0.5, antigravity_gemini=0.5)
        picks, alts, _ = self.choose("hard", {"Claude Opus": OPUS, "GPT Sol": SOL, "Gemini Neon": NEON}, u)
        self.assertEqual((keys(picks), picks[0].options, picks[0].score), (["neon"], {"thought_level": "high"}, 59.0))
        self.assertEqual(alts, [])  # Sol tops out at 54 at high

    def test_routine_and_hard_never_run_at_low(self):
        # Low often costs more in retries than it saves, so only quick work runs at it.
        sol = dict(SOL, low=(52.0, 0.1))
        for difficulty in ("routine", "hard"):
            picks, _, _ = self.choose(difficulty, {"GPT Sol": sol}, {})
            self.assertEqual((picks[0].level, picks[0].options), ("medium", {"reasoningEffort": "medium"}))

    def test_a_lower_effort_that_clears_the_bar_is_used(self):
        neon = dict(NEON, medium=(57.0, 1.7))
        u = usage(antigravity_gemini=0.1, codex=0.5, claude=0.5)
        picks, _, _ = self.choose("hard", {"Gemini Neon": neon, "GPT Sol": SOL}, u)
        self.assertEqual((keys(picks), picks[0].options), (["neon"], {"thought_level": "medium"}))

    def test_cheaper_higher_effort_beats_a_costlier_lower_one(self):
        # Some models cost more per task at low effort than at medium.
        neon = dict(low=(56.0, 7.0), medium=(57.0, 6.4), high=(59.0, 7.6))
        picks, _, _ = self.choose("quick", {"Gemini Neon": neon}, {}, task=TASK_TYPES["quick"])
        self.assertEqual((keys(picks), picks[0].options), (["neon"], {"thought_level": "medium"}))

    def test_critical_runs_at_xhigh(self):
        # Fable scores 64 at max, but critical runs at xhigh, even though high scores the same there.
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.5)
        picks, alts, _ = self.choose("critical", {"Claude Fable": FABLE, "Claude Opus": OPUS, "GPT Sol": SOL,
                                                  "Gemini Neon": NEON}, u)
        self.assertEqual((keys(picks), picks[0].options, picks[0].score), (["fable"], {"effort": "xhigh"}, 61.0))
        self.assertEqual(keys(alts), ["neon", "sol"])  # Neon's route stops at high (59); unused subscriptions first

    def test_critical_prefers_a_healthy_route_to_a_near_limit_one(self):
        # Opus scores more on Claude (xhigh) than on Antigravity (capped at high), but Claude is near its limit.
        u = usage(claude=(0.95, 0.5), antigravity_claude_gpt=0.1)
        picks, _, warnings = self.choose("critical", {"Claude Opus": OPUS}, u)
        self.assertEqual((picks[0].provider, picks[0].options, picks[0].score),
                         ("antigravity", {"thought_level": "high"}, 44.0))
        self.assertEqual(warnings, [])

    def test_missing_effort_row_scores_at_the_next_lower_effort(self):
        # AA ran Sol only at low and max. Routine runs it at medium, scored as low (conservative) and costed as max,
        # so Neon (0.5 a task) comes first.
        picks, alts, _ = self.choose("routine", {"GPT Sol": dict(low=(50.0, 0.1), max=(60.0, 0.9)),
                                                 "Gemini Neon": dict(medium=(52.0, 0.5), high=(53.0, 0.6))}, {})
        self.assertEqual((keys(picks), keys(alts)), (["neon"], ["sol"]))
        self.assertEqual((alts[0].level, alts[0].score), ("medium", 50.0))
        self.assertIn("score 50 (overall, low's score: no AA row at medium)", alts[0].reason)

    def test_council_scores_a_missing_effort_from_the_next_lower_one(self):
        neon = {k: v for k, v in NEON.items() if k != "high"}
        data = {"Claude Opus": OPUS, "GPT Sol": SOL, "Gemini Neon": neon}
        aa_rows = [r for name, levels in data.items() for r in rows(name, **levels)]
        cands = eligible(CODING, "hard", self.routes, match_aa(self.routes, aa_rows), "t3",
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        picks, warnings = council(CODING, cands, {}, NOW, "t3")
        self.assertEqual((keys(picks), warnings), (["opus", "sol", "neon"], []))
        self.assertEqual((picks[2].level, picks[2].score), ("high", 54.0))

    def test_ranked_picks_never_send_max(self):
        # A route whose provider takes only "max" (like Kimi K3) is left to named picks.
        for r in self.routes.models[4].routes:
            r.effort_values.update({lvl: "max" for lvl in LEVELS})
        u = usage(opencode_go=0.1, codex=0.5)
        for difficulty in ("routine", "hard", "critical"):
            picks, alts, _ = self.choose(difficulty, {"Kimi Pro": dict(max=(61.0, 0.3)), "GPT Sol": SOL}, u)
            self.assertEqual((keys(picks), keys(alts)), (["sol"], []), difficulty)
        self.assertEqual(named_pick(self.routes, "kimi", "hard", "t3", {}, NOW).options, {"variant": "max"})

    def test_the_ceiling_applies_to_what_the_route_sends(self):
        # Some providers have no high setting, so the catalog maps high to their xhigh. Hard work runs at medium there.
        for r in self.routes.models[4].routes:
            r.effort_values.update(high="xhigh", xhigh="xhigh", max="xhigh")
        u = usage(opencode_go=0.1)
        picks, _, _ = self.choose("hard", {"Kimi Pro": dict(max=(61.0, 0.3))}, u)
        self.assertEqual((picks[0].level, picks[0].options), ("medium", {"variant": "medium"}))
        picks, _, _ = self.choose("hard", {"Kimi Pro": dict(medium=(58.0, 0.2), high=(61.0, 0.3))}, u)
        self.assertEqual((picks[0].level, picks[0].options, picks[0].score), ("medium", {"variant": "medium"}, 58.0))
        # Kimi runs hard at medium (60), so 60 sets the bar, not Sol's 45 at high.
        picks, alts, _ = self.choose("hard", {"Kimi Pro": dict(medium=(60.0, 0.5), high=(65.0, 0.8)),
                                              "GPT Sol": dict(medium=(40.0, 0.2), high=(45.0, 0.3))},
                                     usage(opencode_go=0.5, codex=0.1))
        self.assertEqual((keys(picks), keys(alts)), (["kimi"], []))

    def test_band_uses_the_next_effort_in_range_when_none_is_scored_at_its_own(self):
        # AA ran Sol only at high and max: routine has no medium score to measure against, so it measures at high.
        picks, _, _ = self.choose("routine", {"GPT Sol": dict(high=(54.0, 0.5), max=(56.0, 0.9))}, {})
        self.assertEqual((keys(picks), picks[0].level, picks[0].score), (["sol"], "high", 54.0))

    def test_task_score_counts_on_a_row_without_an_overall_score(self):
        legal = TASK_TYPES["legal"]
        aa_rows = [AAModel(id=f"sol-{e}", slug="sol", name=f"GPT Sol ({e.title()})", base_name="gpt sol", creator="c",
                           intelligence=i, capabilities={"legal": v}, benchmarks={}, cost_per_task=1.0,
                           cost_estimated=False, price_in=None, price_out=None)
                   for e, i, v in (("high", None, 40.0), ("max", 60.0, 90.0))]
        cands = eligible(legal, "hard", self.routes, match_aa(self.routes, aa_rows), "t3",
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        picks, _, _ = choose(legal, "hard", cands, {}, NOW, "t3")
        self.assertEqual((picks[0].level, picks[0].score), ("high", 40.0))

    def test_provider_values_that_are_not_effort_names_score_by_level(self):
        # A provider that takes a thinking budget: AA's rows are still named by effort.
        for r in self.routes.models[3].routes:
            r.effort_values.update(low="1024", medium="4096", high="16384", xhigh="16384", max="16384")
        picks, _, _ = self.choose("hard", {"Gemini Neon": NEON}, {})
        self.assertEqual((picks[0].options, picks[0].score), ({"thought_level": "16384"}, 59.0))
        self.assertIn("(overall, at high)", picks[0].reason)
        # Critical sends the same budget as high, so it gets high's score, not xhigh's.
        picks, _, _ = self.choose("critical", {"Gemini Neon": NEON}, {})
        self.assertEqual((picks[0].level, picks[0].options, picks[0].score), ("xhigh", {"thought_level": "16384"}, 59.0))

    def test_routine_and_hard_never_send_low_where_the_route_offers_more(self):
        # A provider with no medium setting: the catalog maps medium to its low. Routine and hard send high instead.
        for r in self.routes.models[2].routes:
            r.effort_values.update(medium="low")
        sol = dict(low=(59.0, 0.1), high=(60.0, 0.5))
        for difficulty in ("routine", "hard"):
            picks, _, _ = self.choose(difficulty, {"GPT Sol": sol}, {})
            self.assertEqual((picks[0].level, picks[0].options), ("high", {"reasoningEffort": "high"}), difficulty)

    def test_a_route_that_runs_above_the_own_effort_does_not_set_the_bar(self):
        # Sol's provider has no medium, so routine runs it at high (70). The bar stays at medium's best (Neon 62).
        for r in self.routes.models[2].routes:
            r.effort_values.update(medium="low")
        picks, _, _ = self.choose("routine", {"GPT Sol": dict(low=(50.0, 0.1), medium=(60.0, 0.2), high=(70.0, 0.3)),
                                              "Gemini Neon": dict(medium=(62.0, 0.5), high=(66.0, 0.8))},
                                  usage(antigravity_gemini=0.1, codex=0.5))
        self.assertEqual((keys(picks), picks[0].level), (["neon"], "medium"))
        # A provider with no medium that maps it up to high: Sol's medium is really high (70), so it doesn't count.
        for r in self.routes.models[2].routes:
            r.effort_values.update(medium="high")
        picks, _, _ = self.choose("routine", {"GPT Sol": dict(medium=(60.0, 0.2), high=(70.0, 0.3)),
                                              "Gemini Neon": dict(medium=(62.0, 0.5), high=(64.0, 0.8))},
                                  usage(antigravity_gemini=0.1, codex=0.5))
        self.assertEqual((keys(picks), picks[0].level), (["neon"], "medium"))

    def test_budget_routes_keep_to_the_range_too(self):
        # Low and medium send the same budget, so medium is really low: routine and hard send high's budget.
        for r in self.routes.models[2].routes:
            r.effort_values.update(low="1024", medium="1024", high="16384", xhigh="16384", max="16384")
        sol = dict(low=(59.0, 0.1), high=(60.0, 0.5))
        for difficulty in ("routine", "hard"):
            picks, _, _ = self.choose(difficulty, {"GPT Sol": sol}, {})
            self.assertEqual((picks[0].level, picks[0].options), ("high", {"reasoningEffort": "16384"}), difficulty)

    def test_effort_rows_count_whatever_order_aa_lists_them_in(self):
        legal = TASK_TYPES["legal"]

        def row(e, v):
            return AAModel(id=f"sol-{e}", slug="sol", name=f"GPT Sol ({e.title()})", base_name="gpt sol", creator="c",
                           intelligence=None, capabilities={} if v is None else {"legal": v}, benchmarks={},
                           cost_per_task=1.0, cost_estimated=False, price_in=None, price_out=None)

        for aa_rows in ([row("low", None), row("medium", 75.0), row("high", 80.0)],
                        [row("high", 80.0), row("medium", 75.0), row("low", None)],
                        [row("low", None), row("high", 80.0)], [row("high", 80.0), row("low", None)]):
            cands = eligible(legal, "hard", self.routes, match_aa(self.routes, aa_rows), "t3",
                             efforts_by_key=match_efforts(self.routes, aa_rows))
            picks, _, _ = choose(legal, "hard", cands, {}, NOW, "t3")
            self.assertEqual((keys(picks), picks[0].level, picks[0].score), (["sol"], "high", 80.0))

    def test_next_level_is_the_next_effort_that_changes_what_is_sent(self):
        r = self.routes
        self.assertEqual(named_pick(r, "neon", "routine", "t3", {}, NOW).next_level, "high")
        self.assertIsNone(named_pick(r, "neon", "hard", "t3", {}, NOW).next_level)  # its route stops at high
        self.assertEqual(named_pick(r, "opus", "hard", "t3", {}, NOW).next_level, "xhigh")
        self.assertIsNone(named_pick(r, "opus", "critical", "t3", {}, NOW).next_level)  # never max
        self.assertIsNone(named_pick(r, "opus", "hard", "t3", {}, NOW, effort="max").next_level)
        picks, _, _ = self.choose("routine", {"GPT Sol": SOL}, {})
        self.assertEqual((picks[0].level, picks[0].next_level), ("medium", "high"))

    def test_quick_floor_uses_the_score_at_the_effort_used(self):
        sol = dict(low=(20.0, 0.1), medium=(30.0, 0.3))
        u = usage(codex=0.1, antigravity_gemini=0.5)
        picks, _, _ = self.choose("quick", {"GPT Sol": sol, "Gemini Neon": NEON}, u, task=TASK_TYPES["quick"])
        self.assertEqual((keys(picks), picks[0].options), (["sol"], {"reasoningEffort": "medium"}))

    def test_model_with_one_scored_effort_keeps_the_difficulty_effort(self):
        u = usage(opencode_go=0.1, codex=0.5)
        picks, _, _ = self.choose("hard", {"Kimi Pro": dict(max=(61.0, 0.3)), "GPT Sol": SOL}, u)
        self.assertEqual((keys(picks), picks[0].options, picks[0].score), (["kimi"], {"variant": "high"}, 61.0))
        self.assertIn("score 61 (overall);", picks[0].reason)

    def test_match_efforts(self):
        routes = catalog()
        aa_rows = (rows("Claude Opus", **OPUS) + rows("Kimi Pro", max=(50.0, 1.0), low=(None, 1.0))
                   + rows("GPT Sol", high=(55.0, 0.6), xhigh=(56.0, 0.7))
                   + [AAModel(id="x", slug="x", name="GPT Sol (Special Edition, xhigh)", base_name="gpt sol",
                              creator="c", intelligence=50.0, capabilities={}, benchmarks={}, cost_per_task=1.0,
                              cost_estimated=False, price_in=None, price_out=None),
                      AAModel(id="y", slug="y", name="Claude Opus (Non-reasoning, High)",
                              base_name="claude opus", creator="c", intelligence=20.0, capabilities={},
                              benchmarks={}, cost_per_task=1.0, cost_estimated=False, price_in=None,
                              price_out=None)])
        got = match_efforts(routes, aa_rows)
        self.assertEqual(sorted(got), ["kimi", "opus", "sol"])  # rows without an overall score are kept
        self.assertIsNone(got["kimi"]["low"].intelligence)
        cands = eligible(CODING, "hard", routes, match_aa(routes, aa_rows), "t3", efforts_by_key=got)
        self.assertEqual({c.model.key: sorted(c.efforts) for c in cands if c.model.key == "kimi"},
                         {"kimi": []})  # Kimi has one scored effort: not per-effort
        self.assertEqual(sorted(got["opus"]), sorted(LEVELS))
        self.assertEqual(got["opus"]["high"].intelligence, 44.0)  # the non-reasoning row is not an effort
        self.assertEqual(got["sol"]["xhigh"].intelligence, 56.0)  # duplicates: the best-scoring row


class SharedAANameTests(unittest.TestCase):
    """AA's "Qwen4 Max" and "Qwen4" both normalize to "qwen4": each model is scored by its own rows."""

    def rows(self):
        def r(name, intel):
            return replace(aa(name, intel), base_name="qwen4")
        return [r("Qwen4 Max (High)", 41.0), r("Qwen4 Max (Low)", 30.0), r("Qwen4 (High)", 75.0), r("Qwen4 (Low)", 70.0)]

    def routes(self, name):
        m = ModelEntry("q", name, "alibaba", ["qwen4"], True, 1_000_000, False, False,
                       [route("opencode", "opencode-go/q", option="variant")])
        return Routes(models=[m], never_route=[])

    def test_the_models_own_rows_score_it(self):
        self.assertEqual(match_aa(self.routes("Qwen4 Max"), self.rows())["q"].name, "Qwen4 Max (High)")
        self.assertEqual(match_aa(self.routes("Qwen4"), self.rows())["q"].name, "Qwen4 (High)")
        efforts = match_efforts(self.routes("Qwen4 Max"), self.rows())["q"]
        self.assertEqual({e: a.name for e, a in efforts.items()},
                         {"high": "Qwen4 Max (High)", "low": "Qwen4 Max (Low)"})

    def test_a_name_aa_spells_another_way_keeps_every_row(self):
        self.assertEqual(match_aa(self.routes("Qwen 4 Maximum"), self.rows())["q"].name, "Qwen4 (High)")


    def test_another_name_for_the_same_model_still_scores_it(self):
        # AA lists Hy4 under two names; each has rows of its own, and both are the model's
        m = ModelEntry("hy", "Hy4", "tencent", ["hy4", "tencent hy4"], True, 1_000_000, False, False,
                       [route("opencode", "opencode-go/hy4", option="variant")])
        rows = [replace(aa("Tencent Hy4 (High)", 71.0), base_name="tencent hy4"),
                replace(aa("Hy4 (Low)", 35.0), base_name="hy4")]
        routes = Routes(models=[m], never_route=[])
        self.assertEqual(match_aa(routes, rows)["hy"].name, "Tencent Hy4 (High)")
        self.assertEqual(sorted(a.name for a in match_efforts(routes, rows)["hy"].values()),
                         ["Hy4 (Low)", "Tencent Hy4 (High)"])

    def test_a_variant_named_in_parentheses_is_a_model_of_its_own(self):
        rows = [replace(aa("Gemini Helium", 77.0), base_name="gemini helium"),
                replace(aa("Gemini Helium (Lite)", 31.0), base_name="gemini helium")]

        def score(name):
            m = ModelEntry("h", name, "google", ["gemini helium"], True, 1_000_000, False, False,
                           [route("antigravity", "gemini-h", "high", "thought_level")])
            return match_aa(Routes(models=[m], never_route=[]), rows)["h"].intelligence
        self.assertEqual((score("Gemini Helium"), score("Gemini Helium (Lite)")), (77.0, 31.0))


class CouncilLimitTests(unittest.TestCase):
    def setUp(self):
        self.routes = catalog()

    def council(self, fable_used):
        cands = eligible(CODING, "critical", self.routes, aa_for(), "t3")
        u = dict(scoped_usage(0.10, fable_used), **usage(codex=0.5, antigravity_gemini=0.5))
        return council(CODING, cands, u, NOW, "t3", difficulty="critical")

    def test_a_member_near_its_limit_gives_way_to_the_vendors_next(self):
        picks, warnings = self.council(0.40)
        self.assertEqual((keys(picks), warnings), (["fable", "sol", "neon"], []))
        picks, warnings = self.council(0.95)  # Fable's own cap is nearly used; Opus has room
        self.assertEqual((keys(picks), warnings), (["opus", "sol", "neon"], []))
        self.assertFalse(picks[0].near_limit)

    def test_the_reason_says_when_a_higher_scorer_was_passed_over(self):
        picks, _ = self.council(0.40)
        self.assertIn("; top anthropic score; ", picks[0].reason)
        picks, _ = self.council(0.95)
        self.assertIn("; top anthropic score clear of its usage limit; ", picks[0].reason)
        self.assertIn("; top openai score; ", picks[1].reason)

    def test_a_vendor_with_no_member_clear_of_its_limit_warns(self):
        self.routes.models = [m for m in self.routes.models if m.key != "opus"]
        picks, warnings = self.council(0.95)
        self.assertEqual(keys(picks), ["fable", "sol", "neon"])
        self.assertEqual(warnings, ["Claude Fable is near its usage limit on claude"])


def timed(aa_rows, seconds, estimated=False):
    """Give each AA row a time per task: seconds maps "Name (Effort)" -> seconds."""
    return [replace(r, task_seconds=seconds.get(r.name), time_estimated=estimated) for r in aa_rows]


# Made-up scores and times. effort -> (score, cost per task)
SOL_F = {"medium": (54.0, 1.0), "high": (58.0, 2.0), "xhigh": (59.0, 4.0)}
NEON_F = {"medium": (52.0, 0.5), "high": (57.0, 1.0), "xhigh": (59.0, 3.0)}  # its route stops at high
OPUS_F = {"medium": (45.0, 2.0), "high": (48.0, 4.0), "xhigh": (60.0, 9.0)}
SECONDS = {"GPT Sol (Medium)": 180.0, "GPT Sol (High)": 300.0, "GPT Sol (Xhigh)": 440.0,
           "Gemini Neon (Medium)": 440.0, "Gemini Neon (High)": 800.0, "Gemini Neon (Xhigh)": 1200.0,
           "Claude Opus (Medium)": 480.0, "Claude Opus (High)": 660.0, "Claude Opus (Xhigh)": 1100.0}
ALL_F = {"Claude Opus": OPUS_F, "GPT Sol": SOL_F, "Gemini Neon": NEON_F}
EVEN = dict(claude=0.5, codex=0.5, antigravity_gemini=0.5, antigravity_claude_gpt=0.5)


class FasterTests(unittest.TestCase):
    """On request, a pick moves to the best-scoring model and effort that is at least 1.5 times faster."""

    def setUp(self):
        self.routes = catalog()

    def run_faster(self, difficulty, seconds=SECONDS, estimated=False, u=None, count=1, task=CODING, extra=(),
                   **data):
        """(the normal choice, the faster choice), both as (picks, alternates, warnings). `extra`: more AA rows."""
        aa_rows = [r for name, levels in (data or ALL_F).items() for r in rows(name, **levels)] + list(extra)
        aa_rows = timed(aa_rows, seconds, estimated) if isinstance(seconds, dict) else seconds(aa_rows)
        cands = eligible(task, difficulty, self.routes, match_aa(self.routes, aa_rows), "t3",
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        u = usage(**EVEN) if u is None else u
        return choose(task, difficulty, cands, u, NOW, "t3", count), \
            choose_faster(task, difficulty, cands, u, NOW, "t3", count)

    def test_critical_moves_to_the_best_score_at_least_1_5x_faster(self):
        # normal: Opus at xhigh (60, 1100 s). Sol at xhigh scores 59 and takes 440 s: 2.5x faster, 1 point lower.
        (normal, _, _), (picks, _, warnings) = self.run_faster("critical")
        self.assertEqual((keys(normal), normal[0].level), (["opus"], "xhigh"))
        self.assertEqual((keys(picks), picks[0].level, picks[0].score), (["sol"], "xhigh", 59.0))
        self.assertEqual((picks[0].speedup, picks[0].speed_estimated), (2.5, False))
        self.assertEqual(picks[0].reason, "score 59 (overall, at xhigh); 2.5x faster than Claude Opus at xhigh, "
                                          "1 point lower; codex pace 0.50")
        self.assertEqual(warnings, [])

    def test_a_lower_effort_of_the_same_model_counts(self):
        # only Sol: normal is Sol at xhigh (440 s); Sol at high (300 s) is 1.47x, not enough; medium (180 s) is 2.4x
        _, (picks, _, _) = self.run_faster("critical", **{"GPT Sol": SOL_F})
        self.assertEqual((keys(picks), picks[0].level, picks[0].options), (["sol"], "medium", {"reasoningEffort": "medium"}))
        self.assertIn("2.4x faster than GPT Sol at xhigh, 5 points lower", picks[0].reason)
        self.assertEqual(picks[0].speedup, 2.4)

    def test_gives_up_no_more_than_the_limit(self):
        # as above, but Sol at medium scores 52: 7 below 59, over critical's 6
        sol = dict(SOL_F, medium=(52.0, 1.0))
        (normal, _, _), (picks, _, warnings) = self.run_faster("critical", **{"GPT Sol": sol})
        self.assertEqual((keys(picks), picks[0].level, picks[0].reason), (keys(normal), "xhigh", normal[0].reason))
        self.assertEqual(warnings, ["no faster pick: nothing at least 1.5x faster within 6 points of GPT Sol at xhigh"])
        self.assertIsNone(picks[0].speedup)

    def test_each_difficulty_has_its_own_limit(self):
        # Sol at medium (the normal pick) against Neon at medium, ten times faster and a set number of points lower
        seconds = dict(SECONDS, **{"Gemini Neon (Medium)": 18.0})
        for difficulty, limit in (("routine", 10), ("hard", 6)):
            for lower, moves in ((limit, True), (limit + 1, False)):
                data = {"GPT Sol": {"medium": (54.0, 0.1), "high": (54.0, 2.0)},
                        "Gemini Neon": {"medium": (54.0 - lower, 0.5), "high": (54.0 - lower, 9.0)}}
                (normal, _, _), (picks, _, _) = self.run_faster(difficulty, seconds=seconds, **data)
                self.assertEqual((keys(normal), normal[0].level), (["sol"], "medium"), (difficulty, lower))
                self.assertEqual(keys(picks), ["neon"] if moves else ["sol"], (difficulty, lower))

    def test_the_fastest_pick_stays_with_a_warning(self):
        (normal, _, _), (picks, _, warnings) = self.run_faster("routine", **{"GPT Sol": SOL_F})
        self.assertEqual((keys(picks), picks[0].level), (["sol"], "medium"))
        self.assertEqual(warnings, ["no faster pick: nothing at least 1.5x faster within 10 points of GPT Sol at medium"])

    def test_an_option_without_timing_is_skipped(self):
        seconds = {k: v for k, v in SECONDS.items() if not k.startswith("GPT Sol")}
        _, (picks, _, warnings) = self.run_faster("critical", seconds=seconds)
        # Sol can't be compared. Neon's route stops at high (57, 800 s), only 1.4x faster than Opus: nothing qualifies
        self.assertEqual((keys(picks), picks[0].level), (["opus"], "xhigh"))
        self.assertEqual(warnings, ["no faster pick: nothing at least 1.5x faster within 6 points of Claude Opus at xhigh"])

    def test_no_timing_for_the_normal_pick(self):
        seconds = {k: v for k, v in SECONDS.items() if not k.startswith("Claude Opus")}
        (normal, alts, _), faster = self.run_faster("critical", seconds=seconds)
        self.assertEqual(faster, (normal, alts, ["no faster pick: no timing for Claude Opus at xhigh"]))

    def test_estimated_timings_are_marked(self):
        _, (picks, _, _) = self.run_faster("critical", estimated=True)
        self.assertIn("; about 2.5x faster than Claude Opus at xhigh (estimated), 1 point lower; ", picks[0].reason)
        self.assertEqual((picks[0].speedup, picks[0].speed_estimated), (2.5, True))

    # Opus at high made good enough to count: 57 in 660 s is 1.7x faster than Opus at xhigh and 3 points lower.
    # Sol at xhigh scores more (59) and is faster still (2.5x).
    OPUS_HIGH_COUNTS = dict(ALL_F, **{"Claude Opus": dict(OPUS_F, high=(57.0, 4.0))})

    def test_with_estimated_times_the_same_model_at_a_lower_effort_comes_first(self):
        # an estimate compares a model with itself far better than with another model
        _, (picks, alts, warnings) = self.run_faster("critical", estimated=True, **self.OPUS_HIGH_COUNTS)
        self.assertEqual((keys(picks), picks[0].level, picks[0].options), (["opus"], "high", {"effort": "high"}))
        self.assertIn("; about 1.7x faster than Claude Opus at xhigh (estimated), 3 points lower; ", picks[0].reason)
        self.assertEqual((picks[0].speedup, picks[0].speed_estimated), (1.7, True))
        self.assertEqual((keys(alts)[0], warnings), ("sol", []))

    def test_with_exact_times_the_better_score_wins_over_the_same_model(self):
        _, (picks, alts, _) = self.run_faster("critical", **self.OPUS_HIGH_COUNTS)
        self.assertEqual((keys(picks), picks[0].level), (["sol"], "xhigh"))
        self.assertIn("opus", keys(alts))

    def test_with_estimated_times_another_model_is_used_when_the_same_model_has_no_faster_setting(self):
        # Opus at high scores 48 here, 12 below its xhigh: over the limit, so the pick moves to Sol as before
        _, (picks, _, warnings) = self.run_faster("critical", estimated=True)
        self.assertEqual((keys(picks), picks[0].level, warnings), (["sol"], "xhigh", []))

    def test_the_same_model_at_a_higher_effort_gets_no_preference(self):
        # normal: Sol at medium (54, 180 s). Sol at high (55, 100 s) and Neon at high (57, 80 s) are both faster.
        # Only a lower effort of the usual model goes first, so here the better score wins, estimated or exact.
        data = {"GPT Sol": {"medium": (54.0, 0.1), "high": (55.0, 2.0)},
                "Gemini Neon": {"medium": (50.0, 0.5), "high": (57.0, 9.0)}}
        seconds = dict(SECONDS, **{"GPT Sol (High)": 100.0, "Gemini Neon (High)": 80.0})
        for estimated in (True, False):
            (normal, _, _), (picks, _, _) = self.run_faster("routine", seconds=seconds, estimated=estimated, **data)
            self.assertEqual((keys(normal), normal[0].level), (["sol"], "medium"))
            self.assertEqual((keys(picks), picks[0].level), (["neon"], "high"), estimated)

    def test_with_estimated_times_several_picks_start_with_the_same_model(self):
        _, (picks, _, _) = self.run_faster("critical", estimated=True, count=2, **self.OPUS_HIGH_COUNTS)
        self.assertEqual([(p.model_key, p.level) for p in picks], [("opus", "high"), ("sol", "xhigh")])

    def test_an_estimated_time_is_never_compared_with_an_exact_one(self):
        # Opus's times are exact and Sol's estimated: an estimate runs several times too long, so the two say nothing
        def mixed(aa_rows):
            return [replace(r, task_seconds=SECONDS[r.name], time_estimated=r.name.startswith("GPT Sol"))
                    for r in aa_rows]
        _, (picks, _, warnings) = self.run_faster("critical", seconds=mixed)
        self.assertEqual(keys(picks), ["opus"])
        self.assertEqual(len(warnings), 1)

    def test_equal_scores_go_to_the_lower_usage_pace_then_the_faster(self):
        # Neon at high also scores 59 here, in 300 s to Sol's 440 s: with even usage the faster one wins
        data = dict(ALL_F, **{"Gemini Neon": dict(NEON_F, high=(59.0, 1.0))})
        seconds = dict(SECONDS, **{"Gemini Neon (High)": 300.0})
        _, (picks, alts, _) = self.run_faster("critical", seconds=seconds, **data)
        self.assertEqual((keys(picks), picks[0].options, keys(alts)), (["neon"], {"thought_level": "high"}, ["sol"]))
        self.assertEqual(picks[0].level, "high")  # its route sends high for xhigh too: the lower level is named
        # with Neon's pool busy, Sol wins on usage pace though it is slower
        u = usage(claude=0.5, codex=0.2, antigravity_gemini=0.9, antigravity_claude_gpt=0.5)
        _, (picks, alts, _) = self.run_faster("critical", seconds=seconds, u=u, **data)
        self.assertEqual((keys(picks), keys(alts)), (["sol"], ["neon"]))

    def test_a_higher_scoring_faster_option_says_so(self):
        # hard takes the cheapest model in the band: Neon at high (57, 800 s). Sol at high scores 58 in 300 s.
        (normal, _, _), (picks, _, _) = self.run_faster("hard")
        self.assertEqual((keys(normal), normal[0].level, normal[0].score), (["neon"], "high", 57.0))
        self.assertEqual((keys(picks), picks[0].level), (["sol"], "high"))
        self.assertIn("2.7x faster than Gemini Neon at high, 1 point higher", picks[0].reason)

    def test_the_trade_is_worded_in_whole_points(self):
        for sol, words in (({"xhigh": (60.0, 4.0)}, "same score"),
                           ({"high": (56.0, 2.0), "xhigh": (57.0, 4.0)}, "3 points lower")):
            _, (picks, _, _) = self.run_faster("critical", **dict(ALL_F, **{"GPT Sol": dict(SOL_F, **sol)}))
            self.assertIn("; 2.5x faster than Claude Opus at xhigh, %s; " % words, picks[0].reason)
        _, (picks, _, _) = self.run_faster("hard", **dict(ALL_F, **{"GPT Sol": dict(SOL_F, high=(60.0, 2.0))}))
        self.assertIn("; 2.7x faster than Gemini Neon at high, 3 points higher; ", picks[0].reason)

    def test_count_repeats_the_options_when_they_run_out(self):
        _, (picks, alts, _) = self.run_faster("critical", count=3)
        self.assertEqual((keys(picks), alts), (["sol", "sol", "sol"], []))
        self.assertTrue(all(p.speedup == 2.5 for p in picks))

    def test_count_spreads_the_options_across_subscriptions(self):
        # by score: Sol (59), Sol Mini (58), Neon (57). Both Sols draw on Codex, so the second pick is Neon.
        self.routes.models.append(entry("mini", "GPT Sol Mini", "openai",
                                        [route("codex", "gpt-sol-mini", option="reasoningEffort")]))
        data = dict(ALL_F, **{"GPT Sol Mini": {"high": (50.0, 0.5), "xhigh": (58.0, 1.0)}})
        seconds = dict(SECONDS, **{"GPT Sol Mini (High)": 200.0, "GPT Sol Mini (Xhigh)": 400.0,
                                   "Gemini Neon (High)": 700.0})
        _, (picks, alts, _) = self.run_faster("critical", seconds=seconds, count=2, **data)
        self.assertEqual((keys(picks), keys(alts)), (["sol", "neon"], ["mini"]))

    def test_never_runs_at_low_or_max(self):
        sol = dict(SOL_F, low=(58.5, 0.2), max=(59.0, 9.0))
        seconds = dict(SECONDS, **{"GPT Sol (Low)": 30.0, "GPT Sol (Max)": 20.0})
        _, (picks, _, _) = self.run_faster("critical", seconds=seconds, **{"GPT Sol": sol})
        self.assertEqual(picks[0].level, "medium")

    def quick(self, sol_low_seconds):
        # normal: the cheapest above the floor of 25, Sol at medium (180 s). Neon at low is fast but scores 24.
        data = {"GPT Sol": {"low": (26.0, 0.9), "medium": (28.0, 0.1)},
                "Gemini Neon": {"low": (24.0, 5.0), "medium": (40.0, 6.0)}}
        seconds = {"GPT Sol (Low)": sol_low_seconds, "GPT Sol (Medium)": 180.0,
                   "Gemini Neon (Low)": 10.0, "Gemini Neon (Medium)": 170.0}
        (normal, _, _), faster = self.run_faster("quick", seconds=seconds, task=TASK_TYPES["quick"], **data)
        self.assertEqual((keys(normal), normal[0].level), (["sol"], "medium"))
        return faster

    def test_quick_work_may_run_at_low(self):
        picks, _, _ = self.quick(60.0)
        self.assertEqual((keys(picks), picks[0].level, picks[0].speedup), (["sol"], "low", 3.0))

    def test_quick_work_keeps_its_floor(self):
        # Sol at low is only 1.2x faster. Neon at low is 18x faster and within 5 points, but below the floor.
        picks, _, warnings = self.quick(150.0)
        self.assertEqual((keys(picks), picks[0].level), (["sol"], "medium"))
        self.assertEqual(warnings, ["no faster pick: nothing at least 1.5x faster within 5 points of GPT Sol at medium"])

    def test_an_option_near_its_usage_limit_is_left_out_while_another_qualifies(self):
        # Sol (59) is near Codex's limit. Neon at high (57, 700 s) is 1.6x faster than Opus and clear of its limit.
        u = usage(claude=0.5, codex=(0.95, 0.5), antigravity_gemini=0.5, antigravity_claude_gpt=0.5)
        seconds = dict(SECONDS, **{"Gemini Neon (High)": 700.0})
        _, (picks, alts, warnings) = self.run_faster("critical", seconds=seconds, u=u)
        self.assertEqual((keys(picks), picks[0].near_limit, keys(alts), warnings), (["neon"], False, [], []))

    def test_the_only_faster_option_is_used_though_near_its_limit(self):
        # Sol is the only faster option, and Codex is near its limit: it is picked, and a warning says so
        u = usage(claude=0.5, codex=(0.95, 0.5), antigravity_gemini=0.5, antigravity_claude_gpt=0.5)
        _, (picks, _, warnings) = self.run_faster("critical", u=u)
        self.assertEqual((keys(picks), picks[0].near_limit, picks[0].speedup), (["sol"], True, 2.5))
        self.assertEqual(warnings, ["GPT Sol is near its usage limit on codex"])

    def test_a_model_runs_on_its_route_clear_of_the_limit(self):
        # Opus at medium is a faster option on both its routes. Claude is near its limit, at a lower pace than
        # Antigravity: the option is the Antigravity route.
        data = dict(ALL_F, **{"Claude Opus": dict(OPUS_F, medium=(56.0, 2.0))})
        seconds = dict(SECONDS, **{"Claude Opus (Medium)": 200.0})
        u = usage(claude=(0.92, 0.99), codex=0.5, antigravity_gemini=0.5, antigravity_claude_gpt=(0.6, 0.4))
        (normal, _, _), (picks, alts, _) = self.run_faster("hard", seconds=seconds, u=u, **data)
        # Neon itself at medium (52, 440 s) is a faster option too
        self.assertEqual((keys(normal), keys(picks), keys(alts)), (["neon"], ["sol"], ["opus", "neon"]))
        self.assertEqual((alts[0].provider, alts[0].near_limit, alts[0].speedup), ("antigravity", False, 4.0))

    def test_when_every_route_is_near_its_limit_a_faster_one_is_still_picked(self):
        near = (0.95, 0.5)
        u = usage(claude=near, codex=near, antigravity_gemini=near, antigravity_claude_gpt=near)
        (normal, _, normal_warnings), (picks, _, warnings) = self.run_faster("critical", u=u)
        self.assertEqual((keys(normal), normal_warnings), (["opus"], ["all candidates near limit"]))
        self.assertEqual((keys(picks), picks[0].near_limit), (["sol"], True))
        self.assertEqual(warnings, ["GPT Sol is near its usage limit on codex"])

    NOTHING_FASTER_THAN_OPUS = ["no faster pick: nothing at least 1.5x faster within 6 points of Claude Opus at xhigh"]

    def test_an_effort_aa_skipped_has_no_time(self):
        # AA ran Sol at low (30 s) and max (440 s) only. From medium to xhigh it scores as low did, and how long
        # it takes there is unknown: low's time would make it look 37 times faster than Opus, max's 2.5 times.
        data = {"Claude Opus": OPUS_F, "GPT Sol": {"low": (58.0, 0.2), "max": (59.0, 4.0)}}
        seconds = dict(SECONDS, **{"GPT Sol (Low)": 30.0, "GPT Sol (Max)": 440.0})
        _, (picks, _, warnings) = self.run_faster("critical", seconds=seconds, **data)
        self.assertEqual((keys(picks), picks[0].speedup, warnings), (["opus"], None, self.NOTHING_FASTER_THAN_OPUS))

    def test_a_row_aa_did_not_score_still_times_its_own_effort(self):
        # AA ran Sol at low (59, 100 s) and at xhigh, where it has a time (990 s) and no score. Critical runs Sol
        # at xhigh with low's score. That takes xhigh's 990 s, 1.1x faster than Opus, and never low's 100 s.
        data = {"Claude Opus": OPUS_F, "GPT Sol": {"low": (59.0, 0.2), "xhigh": (None, 4.0)}}
        seconds = dict(SECONDS, **{"GPT Sol (Low)": 100.0, "GPT Sol (Xhigh)": 990.0})
        (normal, _, _), (picks, _, warnings) = self.run_faster("critical", seconds=seconds, **data)
        self.assertEqual(keys(normal), ["opus"])
        self.assertEqual((keys(picks), picks[0].speedup, warnings), (["opus"], None, self.NOTHING_FASTER_THAN_OPUS))

    def test_the_normal_pick_is_timed_at_its_own_effort(self):
        # AA ran Opus at high (100 s), xhigh (110 s, no score) and max (900 s). Critical runs it at xhigh with
        # high's score. That takes 110 s, and never max's 900 s, which would make Sol (440 s) look twice as fast.
        opus = {"high": (60.0, 4.0), "xhigh": (None, 9.0), "max": (61.0, 20.0)}
        seconds = dict(SECONDS, **{"Claude Opus (High)": 100.0, "Claude Opus (Xhigh)": 110.0,
                                   "Claude Opus (Max)": 900.0})
        (normal, _, _), (picks, _, warnings) = self.run_faster("critical", seconds=seconds,
                                                              **{"Claude Opus": opus, "GPT Sol": SOL_F})
        self.assertEqual((keys(normal), normal[0].provider, normal[0].level), (["opus"], "claudeAgent", "xhigh"))
        self.assertEqual((keys(picks), picks[0].speedup, warnings), (["opus"], None, self.NOTHING_FASTER_THAN_OPUS))

    def test_a_model_aa_ran_at_one_effort_has_no_time_at_another(self):
        # AA ran Sol at low only (59, 100 s). Critical runs it at xhigh with that score, in an unknown time.
        data = {"Claude Opus": OPUS_F, "GPT Sol": {"low": (59.0, 0.2)}}
        seconds = dict(SECONDS, **{"GPT Sol (Low)": 100.0})
        _, (picks, _, warnings) = self.run_faster("critical", seconds=seconds, **data)
        self.assertEqual((keys(picks), picks[0].speedup, warnings), (["opus"], None, self.NOTHING_FASTER_THAN_OPUS))

    def test_a_time_with_no_effort_named_counts_at_every_effort(self):
        # AA ran Sol one way and named no effort: the one time it has (440 s) is its time whatever the route sends
        seconds = dict(SECONDS, **{"GPT Sol": 440.0})
        _, (picks, _, _) = self.run_faster("critical", seconds=seconds, extra=[aa("GPT Sol", 58.0, 4.0)],
                                           **{"Claude Opus": OPUS_F})
        self.assertEqual((keys(picks), picks[0].level, picks[0].speedup), (["sol"], "xhigh", 2.5))

    def no_effort_neon(self):
        self.routes.models[3] = entry("neon", "Gemini Neon", "google",
                                      [route("antigravity", "gemini-neon", option=None)])

    def test_a_route_that_sets_no_effort_has_no_time_for_a_model_timed_at_each_effort(self):
        # Neon's route sets no effort, so nothing says which of AA's efforts it runs at. Its best row's time
        # (300 s here) would put it ahead of Sol (440 s) at the same score.
        self.no_effort_neon()
        seconds = dict(SECONDS, **{"Gemini Neon (Xhigh)": 300.0})
        _, (picks, alts, _) = self.run_faster("critical", seconds=seconds)
        self.assertEqual((keys(picks), keys(alts)), (["sol"], []))

    def test_a_normal_pick_on_such_a_route_has_no_timing(self):
        self.no_effort_neon()
        data = dict(ALL_F, **{"Gemini Neon": dict(NEON_F, xhigh=(62.0, 3.0))})
        (normal, _, _), (picks, _, warnings) = self.run_faster("critical", **data)
        self.assertEqual((keys(normal), normal[0].options, keys(picks)), (["neon"], {}, ["neon"]))
        self.assertEqual(warnings, ["no faster pick: no timing for Gemini Neon"])  # no "at xhigh": it sends none

    def test_a_normal_pick_that_sends_no_effort_is_named_without_one(self):
        # AA ran Neon one way (62, 1200 s) and its route sets no effort
        self.no_effort_neon()
        seconds = dict(SECONDS, **{"Gemini Neon": 1200.0})
        (normal, _, _), (picks, _, _) = self.run_faster("critical", seconds=seconds, extra=[aa("Gemini Neon", 62.0, 3.0)],
                                                        **{"Claude Opus": OPUS_F, "GPT Sol": SOL_F})
        self.assertEqual((keys(normal), keys(picks)), (["neon"], ["sol"]))
        self.assertIn("; 2.7x faster than Gemini Neon, 3 points lower; ", picks[0].reason)

    def test_a_route_that_can_only_send_less_than_medium_is_left_out(self):
        # This Sol route sends low for every level up to xhigh. A normal pick takes what a route has; a faster
        # pick never drops to low outside quick work, however fast (30 s) and well scored (58) low is.
        values = dict({lvl: "low" for lvl in LEVELS}, max="max")
        self.routes.models[2] = entry("sol", "GPT Sol", "openai", [Route(
            "codex", "gpt-sol", "reasoningEffort", values, "max", {}, "ok", "2026-12-06", "", "")], ctx=500_000)
        data = {"Claude Opus": OPUS_F, "GPT Sol": dict(SOL_F, low=(58.0, 0.2))}
        seconds = dict(SECONDS, **{"GPT Sol (Low)": 30.0})
        _, (picks, _, warnings) = self.run_faster("critical", seconds=seconds, **data)
        self.assertEqual((keys(picks), picks[0].speedup, warnings), (["opus"], None, self.NOTHING_FASTER_THAN_OPUS))

    def test_exactly_1_5_times_faster_is_enough(self):
        # 301.2 / 200.8 is 1.5, and computes to 1.4999999999999998
        data = {"Claude Opus": OPUS_F, "GPT Sol": {"high": (50.0, 2.0), "xhigh": (59.0, 4.0)}}
        for sol_seconds, moves in ((200.8, True), (201.5, False)):
            seconds = {"Claude Opus (Xhigh)": 301.2, "GPT Sol (Xhigh)": sol_seconds}
            _, (picks, _, _) = self.run_faster("critical", seconds=seconds, **data)
            self.assertEqual((keys(picks), picks[0].speedup), (["sol"], 1.5) if moves else (["opus"], None), sol_seconds)

    def test_exactly_the_limit_in_points_is_allowed(self):
        # 64.4 - 6 computes to 58.400000000000006
        for sol_score, moves in ((58.4, True), (58.3, False)):
            data = {"Claude Opus": dict(OPUS_F, xhigh=(64.4, 9.0)), "GPT Sol": {"high": (50.0, 2.0), "xhigh": (sol_score, 4.0)}}
            _, (picks, _, _) = self.run_faster("critical", **data)
            self.assertEqual(keys(picks), ["sol"] if moves else ["opus"], sol_score)

    def test_the_better_score_wins_by_less_than_a_point(self):
        # Sol (58.49) and Neon (57.51) both print as 58. Neon's pool has the lower usage pace, which only decides
        # between equal scores.
        data = {"Claude Opus": OPUS_F, "GPT Sol": dict(SOL_F, xhigh=(58.49, 4.0)),
                "Gemini Neon": dict(NEON_F, high=(57.51, 1.0))}
        seconds = dict(SECONDS, **{"Gemini Neon (High)": 300.0})
        u = usage(claude=0.5, codex=0.5, antigravity_gemini=0.2, antigravity_claude_gpt=0.5)
        _, (picks, alts, _) = self.run_faster("critical", seconds=seconds, u=u, **data)
        self.assertEqual((keys(picks), keys(alts)), (["sol"], ["neon"]))

    def test_the_points_given_up_are_rounded_once(self):
        # 60.5 to 55.5 is 5 points. The two scores round to 60 and 56.
        data = {"Claude Opus": dict(OPUS_F, xhigh=(60.5, 9.0)), "GPT Sol": {"high": (50.0, 2.0), "xhigh": (55.5, 4.0)}}
        _, (picks, _, _) = self.run_faster("critical", **data)
        self.assertIn("; 2.5x faster than Claude Opus at xhigh, 5 points lower; ", picks[0].reason)

    def test_quick_work_gives_up_at_most_5_points(self):
        # normal: Sol at medium, the cheapest (40, 180 s). Neon at medium is ten times faster.
        seconds = {"GPT Sol (Low)": 170.0, "GPT Sol (Medium)": 180.0, "Gemini Neon (Low)": 10.0,
                   "Gemini Neon (Medium)": 18.0}
        for lower, moves in ((5, True), (6, False)):
            data = {"GPT Sol": {"low": (40.0, 0.9), "medium": (40.0, 0.1)},
                    "Gemini Neon": {"low": (20.0, 9.0), "medium": (40.0 - lower, 5.0)}}
            (normal, _, _), (picks, _, _) = self.run_faster("quick", seconds=seconds, task=TASK_TYPES["quick"], **data)
            self.assertEqual((keys(normal), normal[0].level), (["sol"], "medium"), lower)
            self.assertEqual(keys(picks), ["neon"] if moves else ["sol"], lower)

    def test_a_host_that_runs_one_provider_gets_only_its_routes(self):
        # In Claude Code only the claudeAgent route can run. Opus at medium (56, 200 s) is the faster option, and
        # its Antigravity route, though at a lower usage pace, is not offered.
        aa_rows = timed([r for name, levels in dict(ALL_F, **{"Claude Opus": dict(OPUS_F, medium=(56.0, 2.0))}).items()
                         for r in rows(name, **levels)], dict(SECONDS, **{"Claude Opus (Medium)": 200.0}))
        cands = eligible(CODING, "critical", self.routes, match_aa(self.routes, aa_rows), "claude-code",
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        u = usage(claude=0.9, codex=0.5, antigravity_gemini=0.5, antigravity_claude_gpt=0.1)
        picks, alts, _ = choose_faster(CODING, "critical", cands, u, NOW, "claude-code")
        self.assertEqual((keys(picks), picks[0].provider, picks[0].level, picks[0].speedup, alts),
                         (["opus"], "claudeAgent", "medium", 5.5, []))

    def test_an_effort_above_every_row_aa_ran_has_no_time(self):
        # AA ran Sol up to high. Critical runs it at xhigh, which takes longer than high by an unknown amount.
        sol = {"medium": (54.0, 1.0), "high": (58.0, 2.0)}
        _, (picks, _, warnings) = self.run_faster("critical", **{"GPT Sol": sol})
        self.assertEqual((picks[0].level, picks[0].score), ("xhigh", 58.0))
        self.assertEqual(warnings, ["no faster pick: no timing for GPT Sol at xhigh"])

    def test_a_model_aa_ran_at_one_effort_is_timed_by_that_row(self):
        # Opus has one row, so it runs at the difficulty's own effort with that row's numbers
        opus = {"xhigh": (60.0, 9.0)}
        data = {"Claude Opus": opus, "GPT Sol": {"xhigh": (58.0, 4.0)}}
        (normal, _, _), (picks, _, _) = self.run_faster("critical", **data)
        self.assertEqual(keys(normal), ["opus"])
        self.assertEqual((keys(picks), picks[0].level, picks[0].speedup), (["sol"], "xhigh", 2.5))

    def test_excluded_subscriptions_stay_excluded(self):
        aa_rows = timed([r for name, levels in ALL_F.items() for r in rows(name, **levels)], SECONDS)
        cands = eligible(CODING, "critical", self.routes, match_aa(self.routes, aa_rows), "t3",
                         efforts_by_key=match_efforts(self.routes, aa_rows))
        picks, _, warnings = choose_faster(CODING, "critical", cands, usage(**EVEN), NOW, "t3",
                                           exclude_subscriptions=("codex",))
        self.assertEqual((keys(picks), len(warnings)), (["opus"], 1))

    def test_nothing_to_pick_from_is_still_nothing(self):
        self.assertEqual(choose_faster(CODING, "hard", [], usage(**EVEN), NOW, "t3"), ([], [], []))

    def test_the_normal_choice_is_untouched(self):
        for difficulty in ("quick", "routine", "hard", "critical"):
            with_times, _ = self.run_faster(difficulty)
            aa_rows = [r for name, levels in ALL_F.items() for r in rows(name, **levels)]  # no timing at all
            cands = eligible(CODING, difficulty, self.routes, match_aa(self.routes, aa_rows), "t3",
                             efforts_by_key=match_efforts(self.routes, aa_rows))
            self.assertEqual(choose(CODING, difficulty, cands, usage(**EVEN), NOW, "t3"), with_times, difficulty)


if __name__ == "__main__":
    unittest.main()

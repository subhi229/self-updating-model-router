import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

try:
    import fcntl  # noqa: F401
    HAS_FCNTL = True
except ImportError:
    HAS_FCNTL = False

MR = Path(__file__).resolve().parent.parent
FETCHED = "2026-12-01T00:00:00Z"
FETCHED_EPOCH = 1796083200  # 2026-12-01T00:00:00Z
PROVIDERS = {"claudeAgent", "codex", "cursor", "opencode", "antigravity"}


def window(frac):
    return {"name": "weekly", "used_fraction": frac, "window_seconds": 604800,
            "resets_at": FETCHED_EPOCH + 3 * 86400}


class PickCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        (self.root / "data").mkdir()
        shutil.copy(MR / "tests" / "fixtures" / "routes.json", self.root / "routes.json")
        sample = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())
        (self.root / "data/aa-latest.json").write_text(json.dumps(
            {"tier": "free", "fetched_at": FETCHED, "data": sample["data"]}))
        usage = {sub: {"subscription": sub, "status": "ok", "windows": [window(0.3)],
                       "detail": "", "read_at": FETCHED_EPOCH}
                 for sub in ("claude", "codex", "antigravity-gemini", "antigravity-claude-gpt")}
        usage["cursor"] = {"subscription": "cursor", "status": "unknown", "windows": [],
                           "detail": "no reader", "read_at": FETCHED_EPOCH}
        (self.root / "data/usage.json").write_text(json.dumps({"read_at": FETCHED_EPOCH, "usage": usage}))

    def run_pick(self, *args, now=FETCHED_EPOCH + 3600):
        return subprocess.run([sys.executable, str(MR / "pick.py"), "--root", str(self.root),
                               "--now", str(now), *args], capture_output=True, text=True, timeout=60)

    def test_basic_json_pick(self):
        r = self.run_pick("--type", "research", "--difficulty", "hard", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(len(out["picks"]), 1)
        self.assertIn(out["picks"][0]["provider"], PROVIDERS)
        self.assertEqual(out["aa_fetched"], "2026-12-01")
        for p in out["picks"] + out["alternates"]:
            self.assertNotIn(p["options"].get("effort"), ("ultrathink",))
            self.assertNotIn(p["options"].get("reasoningEffort"), ("ultra",))
            self.assertIsNot(p["options"].get("fastMode"), True)
        self.assertEqual(set(out["usage"]["claude"]), {"status", "pace", "detail"})

    def test_text_output(self):
        r = self.run_pick("--type", "coding", "--difficulty", "routine")
        self.assertEqual(r.returncode, 0, r.stderr)
        first = r.stdout.splitlines()[0]
        self.assertTrue(first.startswith("coding/routine → "), first)
        self.assertIn(" via ", first)
        self.assertIn(" options {", first)

    def test_named_unavailable_exits_3(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "deepseek-v4-pro")
        self.assertEqual(r.returncode, 3)
        self.assertIn("named model unavailable: DeepSeek V4 Pro", r.stderr)

    def test_named_ambiguous_exits_3(self):
        path = self.root / "routes.json"  # a family with no AA scores stays ambiguous
        data = json.loads(path.read_text())
        for m in data["models"]:
            if m["key"].startswith("gemini-4"):
                m["aa_names"] = []
        path.write_text(json.dumps(data))
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "Gemini")
        self.assertEqual(r.returncode, 3)
        self.assertIn("named model ambiguous: Gemini matches", r.stderr)

    def test_family_name_resolves_to_top_scorer(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "Astra", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["picks"][0]["model_key"], "gpt-6.2-astra")

    def test_missing_aa_exits_4(self):
        (self.root / "data/aa-latest.json").unlink()
        r = self.run_pick("--type", "coding", "--difficulty", "hard")
        self.assertEqual(r.returncode, 4)
        self.assertIn("no AA data: run refresh.py first", r.stderr)

    def test_stale_warning(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--json",
                          now=FETCHED_EPOCH + 20 * 86400)
        out = json.loads(r.stdout)
        self.assertTrue(any("days old" in w for w in out["warnings"]), out["warnings"])

    def test_usage_unknown_warning(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--json")
        out = json.loads(r.stdout)
        unknown = [w for w in out["warnings"] if w.startswith("usage unknown for")]
        self.assertEqual(len(unknown), 1, out["warnings"])
        self.assertIn("cursor", unknown[0])
        self.assertNotIn("antigravity", unknown[0])  # both pools have usage in the fixture
        self.assertEqual(unknown[0], "usage unknown for cursor (no reader); opencode-go (not read)")

    def set_usage(self, **pools):
        """Change the saved usage of `pools` (opencode_go: opencode-go)."""
        path = self.root / "data/usage.json"
        data = json.loads(path.read_text())
        for name, more in pools.items():
            pool = name.replace("_", "-")
            base = {"subscription": pool, "status": "ok", "windows": [window(0.3)], "detail": "",
                    "read_at": FETCHED_EPOCH}
            data["usage"][pool] = dict(base, **more)
        path.write_text(json.dumps(data))

    def set_catalog(self, **settings):
        path = self.root / "routes.json"
        path.write_text(json.dumps(dict(json.loads(path.read_text()), **settings)))

    def host(self, **pools):
        folder = self.root / "data" / "host-usage"
        folder.mkdir(exist_ok=True)
        (folder / "host.json").write_text(json.dumps({"version": 1, "pools": pools}))

    def test_a_reading_from_the_host_counts(self):
        left = {"remaining": 0.4, "window_minutes": 10080, "resets_at": FETCHED_EPOCH + 3 * 86400}
        self.host(cursor={"observed_at": FETCHED_EPOCH + 3500, "windows": [left]})
        (self.root / "data/host-usage/half.json").write_text("{")
        out = json.loads(self.run_pick("--type", "coding", "--difficulty", "hard", "--json").stdout)
        self.assertEqual((out["usage"]["cursor"]["status"], out["usage"]["cursor"]["detail"]),
                         ("ok", "host reading, estimated"))
        self.assertIn("usage unknown for opencode-go (not read)", out["warnings"])
        self.assertIn("data/host-usage/half.json can't be used: not valid JSON", out["warnings"])

    def test_a_pick_says_what_its_usage_figure_rests_on(self):
        self.set_usage(codex={"observed_at": FETCHED_EPOCH - 2 * 86400}, claude={"estimated": True})
        for model, said in (("codex:gpt-6.2-astra", "codex pace 0.52 (read 2 days ago)"),
                            ("claude:claude-opus-5-5", "claude pace 0.52 (estimated)")):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", model)
            self.assertIn("; " + said, r.stdout.splitlines()[0])

    def pools_of(self, *args):
        """(subscriptions of the picks, warnings) of a run that asks for more picks than there are."""
        r = self.run_pick("--type", "coding", "--difficulty", "quick", "--count", "12", "--json", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        return {p["subscription"] for p in out["picks"] + out["alternates"]}, out["warnings"]

    def test_skip_leaves_out_subscriptions_whose_usage_is_not_known(self):
        self.set_usage(claude={"estimated": True}, codex={"observed_at": FETCHED_EPOCH - 9 * 86400, "windows": [
            dict(window(0.3), resets_at=FETCHED_EPOCH - 2 * 86400)]})
        everything, _ = self.pools_of()
        self.assertTrue({"claude", "codex", "cursor", "opencode-go"} <= everything, everything)
        self.set_catalog(usage={"unknown": "skip"})
        known, warnings = self.pools_of()
        self.assertEqual(known, {"antigravity-gemini", "antigravity-claude-gpt"})
        self.assertIn("usage not known, so left out: claude (an estimate); codex (read 9 days ago, before its limits "
                      "reset); cursor (no reader); opencode-go (not read)", warnings)
        self.assertFalse([w for w in warnings if w.startswith("usage unknown")], warnings)
        _, warnings = self.pools_of("--exclude-subscription", "cursor")
        self.assertNotIn("cursor", " ".join(warnings))  # the user left it out, not the router

    def test_skip_is_not_fooled_by_two_readings_that_each_say_too_little(self):
        """A Codex log from before its limits reset, and a host's estimate."""
        self.set_catalog(usage={"unknown": "skip"})
        self.set_usage(codex={"observed_at": FETCHED_EPOCH - 9 * 86400, "windows": [
            dict(window(0.3), resets_at=FETCHED_EPOCH - 2 * 86400)]})
        left = {"remaining": 0.4, "window_minutes": 10080, "resets_at": FETCHED_EPOCH + 3 * 86400}
        for confidence, known in (("estimated", False), ("wrong", False), ("exact", True)):
            self.host(codex={"observed_at": FETCHED_EPOCH + 3500, "confidence": confidence, "windows": [left]})
            self.assertEqual("codex" in self.pools_of()[0], known, confidence)

    def test_skip_refuses_when_no_subscriptions_usage_is_known(self):
        unknown = {"status": "unknown", "windows": [], "detail": "HTTP 500"}
        self.set_usage(claude=unknown, codex=unknown, antigravity_gemini=unknown, antigravity_claude_gpt=unknown)
        args = ("--type", "coding", "--difficulty", "hard")
        self.assertEqual(self.run_pick(*args).returncode, 0)  # neutral, the default
        self.set_catalog(usage={"unknown": "skip"})
        for more in ((), ("--council",)):
            r = self.run_pick(*args, *more)
            self.assertEqual((r.returncode, r.stdout), (7, ""), r.stderr)
            self.assertIn("claude, codex, antigravity-gemini, antigravity-claude-gpt (HTTP 500)", r.stderr)
            self.assertIn("don't use another model instead", r.stderr)
        r = self.run_pick(*args, "--model", "claude:claude-opus-5-5", "--json")  # the user's own choice stands
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue([w for w in json.loads(r.stdout)["warnings"] if w.startswith("usage unknown for claude")])

    def test_skip_keeps_an_unchecked_plan_out_of_a_council(self):
        args = ("--council", "--type", "coding", "--difficulty", "hard", "--json")
        self.set_usage(codex={"status": "unknown", "windows": [], "detail": "HTTP 500"})

        def pools():
            r = self.run_pick(*args)
            self.assertEqual(r.returncode, 0, r.stderr)
            return {p["subscription"] for p in json.loads(r.stdout)["picks"]}
        self.assertIn("codex", pools())
        self.set_catalog(usage={"unknown": "skip"})
        self.assertNotIn("codex", pools())

    def test_skip_never_ends_in_a_code_that_allows_another_model(self):
        """Exits 4 and 5 send the caller to the scorecard, whose models nobody checked the usage of."""
        self.set_catalog(usage={"unknown": "skip"})
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--min-context", "99000000")
        self.assertEqual(r.returncode, 7)
        self.assertIn("no eligible candidates for coding/hard", r.stderr)
        self.assertNotIn("left out", r.stderr)  # the filter left nothing, not the unknown usage
        (self.root / "data/aa-latest.json").unlink()
        r = self.run_pick("--type", "coding", "--difficulty", "hard")
        self.assertEqual(r.returncode, 7)
        self.assertIn("no AA data: run refresh.py first", r.stderr)

    def test_a_refusal_names_the_host_file_that_cannot_be_used(self):
        """It may be why the usage isn't known."""
        self.set_catalog(usage={"unknown": "skip"})
        self.host()
        (self.root / "data/host-usage/claude-code.json").write_text("{")
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--exclude-subscription", "codex",
                          "--exclude-subscription", "antigravity", "--exclude-subscription", "claude")
        self.assertEqual((r.returncode, r.stdout), (7, ""))
        self.assertIn("warning: data/host-usage/claude-code.json can't be used: not valid JSON\n", r.stderr)

    def test_skip_runs_a_named_model_where_the_usage_is_known(self):
        """The user named the model, not the plan. With no such route, or a named one, it still runs."""
        self.set_usage(claude={"status": "unknown", "windows": [], "detail": "HTTP 500"},
                       antigravity_claude_gpt={"windows": [window(0.7)]})

        def pool(model):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", model, "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            return json.loads(r.stdout)["picks"][0]["subscription"]
        self.assertEqual(pool("opus-5.5"), "claude")  # neutral beats 70% used
        self.set_catalog(usage={"unknown": "skip"})
        self.assertEqual(pool("opus-5.5"), "antigravity-claude-gpt")
        self.assertEqual(pool("claude:claude-opus-5-5"), "claude")
        self.set_usage(antigravity_claude_gpt={"status": "unknown", "windows": [], "detail": "HTTP 500"})
        self.assertEqual(pool("opus-5.5"), "claude")

    def test_council_flag(self):
        r = self.run_pick("--council", "--type", "analysis", "--difficulty", "hard", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        picks = json.loads(r.stdout)["picks"]
        self.assertEqual(len(picks), 3)
        routes = json.loads((MR / "tests" / "fixtures" / "routes.json").read_text())
        models = routes["models"] if isinstance(routes, dict) else routes
        vendor = {m["key"]: m["vendor"] for m in models}
        self.assertEqual(len({vendor[p["model_key"]] for p in picks}), 3)

    def test_council_critical(self):
        r = self.run_pick("--council", "--type", "visual", "--difficulty", "critical", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["difficulty"], "critical")
        self.assertIn("fable-5.2", [p["model_key"] for p in out["picks"]])  # premium allowed at critical
        models = {m["key"]: m for m in json.loads((MR / "tests" / "fixtures" / "routes.json").read_text())["models"]}
        for p in out["picks"]:
            route = next(x for x in models[p["model_key"]]["routes"]
                         if x["provider"] == p["provider"] and x["model"] == p["t3_model"])
            self.assertEqual(p["options"][route["effort_option"]], route["effort_values"]["xhigh"], p)
        r = self.run_pick("--council", "--type", "visual", "--difficulty", "critical")
        lines = [l for l in r.stdout.splitlines() if " → " in l]
        self.assertEqual(len(lines), 3)
        for l in lines:
            self.assertTrue(l.startswith("visual/critical → "), l)

    def add_opus_efforts(self):
        """Give Opus 5.5 AA rows at four more efforts; the fixture only has its max row (59.4)."""
        path = self.root / "data/aa-latest.json"
        raw = json.loads(path.read_text())
        for effort, score, cost in (("Low", 33.4, 1.2), ("Medium", 45.4, 2.2), ("High", 50.4, 3.2), ("Xhigh", 56.4, 5.2)):
            raw["data"].append({"id": "opus-" + effort, "name": "Claude Opus 5.5 (%s, Default Fallback)" % effort,
                                "slug": "claude-opus-5-5", "model_creator": {"name": "Anthropic"},
                                "evaluations": {"artificial_analysis_intelligence_index": score},
                                "artificial_analysis_intelligence_index_cost": {"cost_per_task": {"total_cost": cost}},
                                "pricing": {}})
        path.write_text(json.dumps(raw))

    def test_scores_each_model_at_its_effort(self):
        # Without per-effort rows Opus would run routine at medium on its max score (59.4). Scored per effort it
        # needs high (50.4) to stay within 5 of Sonnet's 55.4, and high is cheaper than Sonnet.
        self.add_opus_efforts()
        r = self.run_pick("--type", "coding", "--difficulty", "routine", "--env", "claude-code", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        p = json.loads(r.stdout)["picks"][0]
        self.assertEqual((p["model_key"], p["options"], p["level"], p["next_level"], p["score"]),
                         ("opus-5.5", {"effort": "high", "fastMode": False}, "high", "xhigh", 50.4))
        self.assertIn("(overall, at high)", p["reason"])
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--env", "claude-code", "--json")
        self.assertEqual(json.loads(r.stdout)["picks"][0]["model_key"], "sonnet-5.5")  # Opus is out of band at high

    def test_effort_flag_names_an_effort(self):
        r = self.run_pick("--model", "opus-5.5", "--type", "coding", "--difficulty", "routine",
                          "--effort", "max", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        p = json.loads(r.stdout)["picks"][0]
        self.assertEqual((p["options"]["effort"], p["level"]), ("max", "max"))
        r = self.run_pick("--model", "opus-5.5", "--type", "coding", "--difficulty", "critical", "--json")
        self.assertEqual(json.loads(r.stdout)["picks"][0]["options"]["effort"], "xhigh")
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--effort", "max")
        self.assertEqual(r.returncode, 2)
        self.assertIn("--effort needs --model", r.stderr)

    def test_council_below_critical_is_labelled_hard(self):
        r = self.run_pick("--council", "--type", "analysis", "--difficulty", "routine", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["difficulty"], "hard")
        self.assertNotIn("fable-5.2", [p["model_key"] for p in out["picks"]])
        r = self.run_pick("--council", "--type", "analysis", "--difficulty", "quick")
        for l in [l for l in r.stdout.splitlines() if " → " in l]:
            self.assertTrue(l.startswith("analysis/hard → "), l)

    def test_named_by_t3_model_id(self):
        for query, key in (("claude-opus-5-5", "opus-5.5"), ("opencode-go/kimi-k3.1-pro", "kimi-k3.1-pro")):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", query, "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads(r.stdout)["picks"][0]["model_key"], key)

    def test_named_with_provider_prefix(self):
        # claude and antigravity have equal pace here, so without the prefix catalog order picks claudeAgent.
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "claude-opus-5-5", "--json")
        self.assertEqual(json.loads(r.stdout)["picks"][0]["provider"], "claudeAgent")
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "antigravity:claude-opus-5-5",
                          "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        pick = json.loads(r.stdout)["picks"][0]
        self.assertEqual((pick["model_key"], pick["provider"]), ("opus-5.5", "antigravity"))
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "codex:claude-opus-5-5")
        self.assertEqual(r.returncode, 3)
        self.assertIn("named model unavailable: Claude Opus 5.5 (codex", r.stderr)

    def test_synthetic_warning(self):
        warning = "AA data is synthetic test data: run refresh.py with a real key"
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--json")
        self.assertNotIn(warning, json.loads(r.stdout)["warnings"])
        path = self.root / "data/aa-latest.json"
        raw = json.loads(path.read_text())
        raw["_synthetic"] = True
        path.write_text(json.dumps(raw))
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--json")
        self.assertIn(warning, json.loads(r.stdout)["warnings"])
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "opus-5.5")
        self.assertIn("warning: " + warning, r.stdout)

    def test_bad_args_rejected(self):
        for bad in (("--count", "0"), ("--count", "-2"), ("--exclude-subscription", "chatgpt")):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", *bad)
            self.assertEqual(r.returncode, 2, bad)
            self.assertIn("error:", r.stderr)
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--exclude-subscription", "opencode-go",
                          "--exclude-subscription", "antigravity", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        for p in json.loads(r.stdout)["picks"]:
            self.assertNotIn(p["provider"], ("opencode", "antigravity"))

    def test_exclude_one_antigravity_pool(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "antigravity:claude-opus-5-5",
                          "--json")
        self.assertEqual(json.loads(r.stdout)["picks"][0]["subscription"], "antigravity-claude-gpt")
        r = self.run_pick("--type", "science", "--difficulty", "hard", "--count", "3",
                          "--exclude-subscription", "antigravity-gemini", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        for p in out["picks"] + out["alternates"]:
            self.assertNotEqual(p["subscription"], "antigravity-gemini")

    def edit_routes(self, change):
        path = self.root / "routes.json"
        data = json.loads(path.read_text())
        change(data)
        path.write_text(json.dumps(data))

    def test_pool_settings_from_routes_json(self):
        named = ("--type", "coding", "--difficulty", "hard", "--model", "antigravity:claude-opus-5-5", "--json")
        out = json.loads(self.run_pick(*named).stdout)
        self.assertFalse(out["picks"][0]["near_limit"])  # 30% used: clear of the usual 90%
        self.edit_routes(lambda d: d.update(pools={"antigravity-claude-gpt": {"near_limit": 0.25}}))
        out = json.loads(self.run_pick(*named).stdout)
        self.assertTrue(out["picks"][0]["near_limit"])
        self.assertIn("Claude Opus 5.5 is near its usage limit on antigravity-claude-gpt", out["warnings"])

    def test_a_second_accounts_pool(self):
        def add_instance(d):
            sol = next(m for m in d["models"] if any(r["provider"] == "codex" for r in m["routes"]))
            r = dict(next(r for r in sol["routes"] if r["provider"] == "codex"), provider="codex_1a2b",
                     pool="codex-personal")
            sol["routes"].append(r)
        self.edit_routes(add_instance)
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--json")
        unknown = [w for w in json.loads(r.stdout)["warnings"] if w.startswith("usage unknown for")]
        self.assertIn("codex-personal", unknown[0])
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--count", "4",
                          "--exclude-subscription", "codex-personal", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertNotIn("codex-personal", {p["subscription"] for p in out["picks"] + out["alternates"]})
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--exclude-subscription", "codex-work")
        self.assertEqual(r.returncode, 2)
        self.assertIn("codex-personal", r.stderr)  # the error lists the names that work

    def test_env_claude_code(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--env", "claude-code",
                          "--count", "2", "--json")
        out = json.loads(r.stdout)
        self.assertTrue(out["picks"])
        for p in out["picks"] + out["alternates"]:
            self.assertEqual(p["provider"], "claudeAgent")


    def test_not_set_up(self):
        (self.root / "routes.json").unlink()
        r = self.run_pick("--type", "coding", "--difficulty", "routine")
        self.assertEqual(r.returncode, 6)
        self.assertIn("not set up", r.stderr)

    def test_unknown_usage_warning_only_for_reachable_subscriptions(self):
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--env", "claude-code", "--json")
        out = json.loads(r.stdout)
        self.assertFalse([w for w in out["warnings"] if w.startswith("usage unknown")], out["warnings"])

    def test_named_family_skips_unreachable_top_scorer(self):
        path = self.root / "routes.json"
        data = json.loads(path.read_text())
        for m in data["models"]:
            if m["key"] == "gemini-4-neon":  # the top-scoring Gemini
                for rt in m["routes"]:
                    rt["status"] = "failed"
        path.write_text(json.dumps(data))
        r = self.run_pick("--type", "research", "--difficulty", "hard", "--model", "Gemini", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(json.loads(r.stdout)["picks"][0]["model_key"], "gemini-4-carbon")
        # naming the unreachable model itself still stops
        r = self.run_pick("--type", "research", "--difficulty", "hard", "--model", "gemini-4-neon")
        self.assertEqual(r.returncode, 3)

    def test_one_provider_hosts(self):
        for env, provider in (("codex", "codex"), ("claude-code", "claudeAgent"), ("antigravity", "antigravity")):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", "--count", "2", "--env", env, "--json")
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertTrue(out["picks"], env)
            self.assertEqual({p["provider"] for p in out["picks"] + out["alternates"]}, {provider}, env)

    def test_an_invalid_catalog_is_named_without_a_traceback(self):
        text = (self.root / "routes.json").read_text()
        (self.root / "routes.json").write_text(text[:len(text) // 2])
        r = self.run_pick("--type", "coding", "--difficulty", "hard")
        self.assertEqual(r.returncode, 1)
        self.assertTrue(r.stderr.startswith("routes.json is invalid: not valid JSON"), r.stderr)
        self.assertNotIn("Traceback", r.stderr)

    def test_an_invalid_catalog_is_named_before_missing_scores(self):
        (self.root / "routes.json").write_text("{")
        (self.root / "data/aa-latest.json").unlink()
        r = self.run_pick("--type", "coding", "--difficulty", "hard")
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(r.stderr.startswith("routes.json is invalid: not valid JSON"), r.stderr)

    def test_scores_with_no_data_list_count_as_missing(self):
        for text in ("[]", '{"tier": "free", "fetched_at": "%s", "data": null}' % FETCHED):
            (self.root / "data/aa-latest.json").write_text(text)
            r = self.run_pick("--type", "coding", "--difficulty", "hard")
            self.assertEqual(r.returncode, 4, r.stderr)
            self.assertNotIn("Traceback", r.stderr)

    def test_scores_cut_short_count_as_missing(self):
        (self.root / "data/aa-latest.json").write_text('{"tier": "free", "fetched_at": "2026-12')
        r = self.run_pick("--type", "coding", "--difficulty", "hard")
        self.assertEqual(r.returncode, 4, r.stderr)
        self.assertIn("no AA data", r.stderr)

    def test_a_never_route_model_in_the_catalog_is_not_picked(self):
        data = json.loads((self.root / "routes.json").read_text())
        for m in data["models"]:
            for rt in m["routes"]:
                if rt["provider"] == "opencode":
                    rt["model"] = rt["model"].replace("opencode-go/", "opencode/")  # pay-as-you-go
        (self.root / "routes.json").write_text(json.dumps(data))
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--env", "opencode")
        self.assertEqual(r.returncode, 5, r.stdout + r.stderr)
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "glm-5.4")
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIn("never routed: not a subscription model", r.stderr)

    def test_named_model_that_does_not_fit_the_task_warns(self):
        r = self.run_pick("--type", "visual", "--difficulty", "hard", "--model", "glm-5.4")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("warning: GLM-5.4 can't see images", r.stdout)
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "glm-5.4", "--vision",
                          "--min-context", "2000000")
        self.assertIn("warning: GLM-5.4 can't see images", r.stdout)
        self.assertIn("warning: GLM-5.4 takes 1000000 tokens, fewer than --min-context 2000000", r.stdout)
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--model", "glm-5.4", "--min-context", "500000")
        self.assertNotIn("warning: GLM-5.4", r.stdout)

    def edit_rows(self, change):
        """Change each saved AA row in this test's data: change(row) edits it in place."""
        path = self.root / "data/aa-latest.json"
        raw = json.loads(path.read_text())
        for it in raw["data"]:
            change(it)
        path.write_text(json.dumps(raw))

    def add_timing(self, seconds_for):
        """Made-up exact times per task, as the paid data has them: seconds_for(row name) -> seconds or None."""
        def change(it):
            if seconds_for(it["name"]) is not None:
                it["performance_v3"] = {"time_per_task_seconds": seconds_for(it["name"])}
        self.edit_rows(change)

    def critical(self, *args):
        return self.run_pick("--type", "coding", "--difficulty", "critical", *args)

    def critical_pick_run_at_xhigh(self):
        """The critical pick's name, with its AA row renamed as run at xhigh, the effort the pick sends. The
        sample's row was run at max, and a time measured there says nothing of xhigh."""
        base = json.loads(self.critical("--json").stdout)["picks"][0]["model_name"]

        def change(it):
            if it["name"].startswith(base):
                it["name"] = base + " (xhigh)"
        self.edit_rows(change)
        return base

    def slow_normal_pick(self):
        """The critical pick takes 3000 s a task and every other model 300 s. Returns its name."""
        base = self.critical_pick_run_at_xhigh()
        self.add_timing(lambda name: 3000.0 if name.startswith(base) else 300.0)
        return base

    def test_faster_does_not_use_a_time_measured_at_another_effort(self):
        # the sample's row for the critical pick was run at max, and the pick runs at xhigh
        normal = self.critical()
        base = json.loads(self.critical("--json").stdout)["picks"][0]["model_name"]
        self.add_timing(lambda name: 3000.0 if name.startswith(base) else 300.0)
        r = self.critical("--faster")
        self.assertEqual(r.stdout.splitlines()[:2], normal.stdout.splitlines()[:2])
        self.assertIn("warning: no faster pick: no timing for %s at xhigh\n" % base, r.stdout)

    def test_faster_without_timing_keeps_the_pick_and_warns(self):
        normal = self.run_pick("--type", "coding", "--difficulty", "hard")
        r = self.run_pick("--type", "coding", "--difficulty", "hard", "--faster")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(r.stdout.splitlines()[:2], normal.stdout.splitlines()[:2])
        self.assertIn("warning: no faster pick: no timing for GPT-6.2 Astra at high\n", r.stdout)

    def test_faster_names_the_trade(self):
        normal = json.loads(self.critical("--json").stdout)["picks"][0]
        base = self.slow_normal_pick()
        r = self.critical("--faster", "--json")
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        pick = out["picks"][0]
        self.assertTrue(out["faster"])
        self.assertNotEqual(pick["model_name"], base)
        self.assertEqual((pick["speedup"], pick["speed_estimated"]), (10.0, False))
        lower = round(normal["score"]) - round(pick["score"])
        self.assertTrue(0 < lower <= 6, lower)
        self.assertIn("; 10.0x faster than %s at xhigh, %d points lower; " % (base, lower), pick["reason"])
        self.assertNotIn("no faster pick", " ".join(out["warnings"]))

    def test_faster_text_line_states_the_trade(self):
        base = self.slow_normal_pick()
        lines = self.critical("--faster").stdout.splitlines()
        self.assertRegex(lines[0], r"^coding/critical → .* — score \d+ \(overall\); 10\.0x faster than %s at xhigh, "
                                   r"\d points lower; " % base)
        self.assertNotIn(base, lines[0].split(" via ")[0])
        self.assertTrue(lines[1].startswith("alternates: "), lines[1])

    def test_faster_with_estimated_times_says_so(self):
        base = self.critical_pick_run_at_xhigh()

        def change(it):  # the free data: an output speed and no time per task
            it["performance_v3"] = {"mean_output_tokens_per_second": 1.0 if it["name"].startswith(base) else 1000.0}
        self.edit_rows(change)
        pick = json.loads(self.critical("--faster", "--json").stdout)["picks"][0]
        self.assertNotEqual(pick["model_name"], base)
        self.assertTrue(pick["speed_estimated"])
        self.assertGreaterEqual(pick["speedup"], 1.5)
        self.assertRegex(pick["reason"], r"; about [\d.]+x faster than %s at xhigh \(estimated\), " % base)

    def test_faster_with_count(self):
        self.slow_normal_pick()
        out = json.loads(self.critical("--faster", "--count", "2", "--json").stdout)
        self.assertEqual([p["speedup"] for p in out["picks"]], [10.0, 10.0])
        self.assertEqual(len({p["subscription"] for p in out["picks"]}), 2)

    def test_a_normal_pick_ignores_timing(self):
        before = self.critical().stdout
        self.slow_normal_pick()
        self.assertEqual(self.critical().stdout, before)
        out = json.loads(self.critical("--json").stdout)
        self.assertFalse(out["faster"])
        self.assertEqual((out["picks"][0]["speedup"], out["picks"][0]["speed_estimated"]), (None, False))

    def test_faster_is_refused_with_a_council_or_a_named_model(self):
        for extra, words in ((["--council"], "--faster can't be used with --council"),
                             (["--model", "Gemini"], "--faster can't be used with --model: a named model runs as "
                                                     "named, and only the user lowers its --effort")):
            r = self.run_pick("--type", "coding", "--difficulty", "hard", "--faster", *extra)
            self.assertEqual(r.returncode, 2, extra)
            self.assertIn(words + "\n", r.stderr)
            self.assertEqual(r.stdout, "")

    def test_empty_model_name_is_refused(self):
        for extra in (["--model", ""], ["--model", "  "], ["--faster", "--model", ""]):
            with self.subTest(extra=extra):
                r = self.run_pick("--type", "coding", "--difficulty", "hard", *extra)
                self.assertEqual(r.returncode, 2)
                self.assertIn("--model needs a model name\n", r.stderr)
                self.assertEqual(r.stdout, "")


class AutoRefreshTest(unittest.TestCase):
    """pick.py re-fetches old scores itself; these tests stub the refresh so no network call is made."""

    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("pick_mod", MR / "pick.py")
        self.pick = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.pick)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.calls = []

    def fake_run(self, rc):
        def run(cmd, **kw):
            self.calls.append(cmd)
            return subprocess.CompletedProcess(cmd, rc, "", "")
        return run

    def test_data_age_days(self):
        self.assertEqual(self.pick.data_age_days({"fetched_at": FETCHED}, FETCHED_EPOCH + 8 * 86400 + 5), 8)
        self.assertIsNone(self.pick.data_age_days({}, FETCHED_EPOCH))

    def test_scores_a_day_old_are_fetched_again(self):
        self.assertTrue(self.pick.needs_refresh({"fetched_at": FETCHED}, FETCHED_EPOCH + 86400))

    def test_scores_fetched_today_are_kept(self):
        self.assertFalse(self.pick.needs_refresh({"fetched_at": FETCHED}, FETCHED_EPOCH + 86400 - 1))

    def test_a_day_is_24_hours_from_the_fetch_not_the_next_midnight(self):
        late, fetched = {"fetched_at": "2026-12-01T23:59:59Z"}, FETCHED_EPOCH + 86399
        self.assertFalse(self.pick.needs_refresh(late, fetched + 2))  # two seconds into the next day
        self.assertFalse(self.pick.needs_refresh(late, fetched + 86400 - 1))
        self.assertTrue(self.pick.needs_refresh(late, fetched + 86400))
        self.assertEqual(self.pick.saved_age_text(late, fetched + 86400 + 3600), "1 day old")
        self.assertEqual(self.pick.data_age_days(late, fetched + 14 * 86400 - 1), 13)

    def test_a_date_with_no_time_counts_from_midnight(self):
        self.assertFalse(self.pick.needs_refresh({"fetched_at": "2026-12-01"}, FETCHED_EPOCH + 86400 - 1))
        self.assertTrue(self.pick.needs_refresh({"fetched_at": "2026-12-01"}, FETCHED_EPOCH + 86400))

    def test_missing_or_undated_scores_are_fetched(self):
        self.assertTrue(self.pick.needs_refresh(None, FETCHED_EPOCH))
        self.assertTrue(self.pick.needs_refresh({}, FETCHED_EPOCH))

    def test_the_refresh_note_says_how_old_the_saved_scores_were(self):
        day = 86400
        self.assertEqual(self.pick.saved_age_text(None, FETCHED_EPOCH), "missing")
        self.assertEqual(self.pick.saved_age_text({}, FETCHED_EPOCH), "not dated")
        self.assertEqual(self.pick.saved_age_text({"fetched_at": FETCHED}, FETCHED_EPOCH + day), "1 day old")
        self.assertEqual(self.pick.saved_age_text({"fetched_at": FETCHED}, FETCHED_EPOCH + 3 * day), "3 days old")

    def test_refresh_runs_once_per_window(self):
        from unittest import mock
        now = FETCHED_EPOCH + 30 * 86400
        with mock.patch.object(self.pick.subprocess, "run", self.fake_run(0)):
            self.assertTrue(self.pick.auto_refresh(self.root, now))
            cmd = self.calls[0]
            self.assertEqual(Path(cmd[1]).name, "refresh.py")
            self.assertEqual(cmd[2:], ["--root", str(self.root)])
            marker = self.root / "data" / ".last-auto-refresh"
            self.assertTrue(marker.exists())
            # a second pick soon after does not try again
            self.assertFalse(self.pick.auto_refresh(self.root, marker.stat().st_mtime + 60))
            self.assertEqual(len(self.calls), 1)
            # after the retry window it may try again
            later = marker.stat().st_mtime + self.pick.AUTO_REFRESH_RETRY_S + 1
            self.assertTrue(self.pick.auto_refresh(self.root, later))
            self.assertEqual(len(self.calls), 2)

    @unittest.skipUnless(HAS_FCNTL, "no file locks on this system")
    def test_a_pick_started_beside_another_waits_and_uses_its_scores(self):
        import threading
        from unittest import mock
        sys.path.insert(0, str(MR))
        from mrouter.files import locked
        data = self.root / "data"
        data.mkdir()
        saved = data / "aa-latest.json"
        saved.write_text(json.dumps({"fetched_at": FETCHED, "data": [{}]}))
        now, done = FETCHED_EPOCH + 2 * 86400, []
        with mock.patch.object(self.pick.subprocess, "run", self.fake_run(0)):
            with locked(data / ".auto-refresh.lock"):  # another pick is fetching
                waiting = threading.Thread(target=lambda: done.append(self.pick.auto_refresh(self.root, now)))
                waiting.start()
                waiting.join(0.5)
                self.assertTrue(waiting.is_alive(), "it fetched without waiting its turn")
                saved.write_text(json.dumps({"fetched_at": "2026-12-03T00:00:00Z", "data": [{}]}))
            waiting.join(20)
        self.assertEqual((done, self.calls), ([False], []))

    def test_failed_refresh_reports_false(self):
        from unittest import mock
        with mock.patch.object(self.pick.subprocess, "run", self.fake_run(2)):
            self.assertFalse(self.pick.auto_refresh(self.root, FETCHED_EPOCH))


REFRESH_STUB = '''import json, sys, time
from pathlib import Path
root = Path(sys.argv[sys.argv.index("--root") + 1])
(root / "refresh-ran").write_text("")
if (root / "refresh-fails").exists():
    sys.exit(3)
path = root / "data" / "aa-latest.json"
raw = json.loads(path.read_text())
raw["fetched_at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
path.write_text(json.dumps(raw))
'''


class AutoRefreshCliTest(unittest.TestCase):
    """A real pick, on the real clock, fetches scores a day old before it picks. The pick runs from a copy of the
    skill whose refresh.py is a stub, so nothing is fetched; usage comes from a fresh cache, so nothing is read."""

    def setUp(self):
        import time
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        top = Path(self.tmp.name)
        self.skill, self.root = top / "skill", top / "root"
        shutil.copytree(MR / "mrouter", self.skill / "mrouter", ignore=shutil.ignore_patterns("__pycache__"))
        shutil.copy(MR / "pick.py", self.skill / "pick.py")
        (self.skill / "refresh.py").write_text(REFRESH_STUB)
        (self.root / "data").mkdir(parents=True)
        shutil.copy(MR / "tests" / "fixtures" / "routes.json", self.root / "routes.json")
        now = time.time()
        self.old_day = time.strftime("%Y-%m-%d", time.gmtime(now - 2 * 86400 - 60))
        sample = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())
        (self.root / "data/aa-latest.json").write_text(json.dumps({
            "tier": "free", "data": sample["data"],
            "fetched_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now - 2 * 86400 - 60))}))
        sys.path.insert(0, str(MR))
        from mrouter.usage_sources import POOLS_OF, SUBSCRIPTIONS
        names = set(SUBSCRIPTIONS) | {pool for pools in POOLS_OF.values() for pool in pools}
        usage = {n: {"subscription": n, "status": "ok", "detail": "", "read_at": now,
                     "windows": [{"name": "weekly", "used_fraction": 0.3, "window_seconds": 604800,
                                  "resets_at": now + 3 * 86400}]} for n in names}
        (self.root / "data/usage.json").write_text(json.dumps({"read_at": now, "key": [], "usage": usage}))

    def run_pick(self, *args, **env):
        base = {k: v for k, v in os.environ.items() if k != "MODEL_ROUTER_NO_AUTO_REFRESH"}
        base["HOME"] = self.tmp.name  # no credentials there, should a usage reader ever run
        ran, usage = self.root / "refresh-ran", self.root / "data/usage.json"
        if ran.exists():
            ran.unlink()
        before = usage.read_bytes()
        r = subprocess.run([sys.executable, str(self.skill / "pick.py"), "--root", str(self.root), "--type", "coding",
                            "--difficulty", "hard", "--json", *args], capture_output=True, text=True, timeout=60,
                           env=dict(base, **env))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(usage.read_bytes(), before, "a usage reader ran")
        return json.loads(r.stdout)["aa_fetched"], r.stderr, ran.exists()

    def test_scores_two_days_old_are_fetched_and_the_pick_uses_the_new_ones(self):
        fetched, err, ran = self.run_pick()
        self.assertTrue(ran)
        self.assertIn("refreshed Artificial Analysis scores (saved ones were 2 days old)", err)
        saved = json.loads((self.root / "data/aa-latest.json").read_text())["fetched_at"][:10]
        self.assertEqual(fetched, saved)
        self.assertNotEqual(fetched, self.old_day)
        fetched, err, ran = self.run_pick()  # the next pick finds them fresh
        self.assertEqual((fetched, ran), (saved, False))
        self.assertNotIn("refreshed", err)

    def test_a_fetch_that_fails_leaves_the_saved_scores_and_waits_before_trying_again(self):
        (self.root / "refresh-fails").write_text("")
        fetched, err, ran = self.run_pick()
        self.assertEqual((fetched, ran), (self.old_day, True))
        self.assertNotIn("refreshed", err)
        self.assertEqual(self.run_pick()[2], False)

    def test_a_pick_told_not_to_fetch_does_not(self):
        self.assertEqual(self.run_pick("--no-auto-refresh")[::2], (self.old_day, False))
        self.assertEqual(self.run_pick(MODEL_ROUTER_NO_AUTO_REFRESH="1")[::2], (self.old_day, False))


if __name__ == "__main__":
    unittest.main()

"""setup_router.py new and map: list the models AA has that routes.json lacks, and add the routes T3 offers for them."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(MR))

from mrouter.aa import parse_models  # noqa: E402
from mrouter.mapping import to_look_up  # noqa: E402
from mrouter.routes import load_routes  # noqa: E402

FIXTURES = MR / "tests" / "fixtures"
DAY = "2026-12-20"
NOON = 1797768000  # 2026-12-20T12:00:00Z


def row(name, creator, day, score):
    return {"id": "id-" + name, "name": name, "slug": name.lower().replace(" ", "-"), "release_date": day,
            "model_creator": {"name": creator}, "evaluations": {"artificial_analysis_intelligence_index": score}}


# Models AA lists that the fixture catalog lacks, each released after its vendor's newest catalogued model.
NEW_ROWS = [
    row("Gemini Helium (High)", "Google", "2026-12-18", 55.0),
    row("Claude Fable 5.3 (Max)", "Anthropic", "2026-12-15", 63.0),
    row("Qwen4.1 Plus (Max)", "Alibaba", "2026-12-10", 41.0),
    row("GPT-6.4 Astra (High)", "OpenAI", "2026-12-11", 60.0),
    row("Gemini Krypton (High)", "Google", "2026-12-19", 50.0),
    # A newer snapshot of a catalogued model, which its provider serves under the old model id.
    row("Qwen3.8 Flash 1214 (High)", "Alibaba", "2026-12-14", 40.0),
]
NEW_NAMES = ["Gemini Helium", "Claude Fable 5.3", "Qwen4.1 Plus", "GPT-6.4 Astra", "Gemini Krypton",
             "Qwen3.8 Flash 1214"]


def opt(option_id, *values):
    return {"id": option_id, "values": list(values), "default": values[0]}


def offer(model_id, label, *options):
    out = {"id": model_id, "label": label}
    if options:
        out["options"] = list(options)
    return out


def provider(instance, models, driver=None, enabled=True):
    """One provider of an orchestrator_capabilities result."""
    return {"providerInstanceId": instance, "driverKind": driver or instance, "displayName": instance,
            "models": models, "canRunChildTask": enabled,
            "constraints": [] if enabled else ["Provider instance is disabled."]}


def capabilities(*providers):
    return {"parentThreadId": "thread:x", "providers": list(providers), "features": {}}


HELIUM = capabilities(
    provider("cursor", [offer("gemini-helium", "Gemini Helium", dict(opt("contextWindow", "300k", "1m"), default="1m"),
                              opt("reasoning_effort", "minimal", "low", "medium", "high", "xhigh"))]),
    provider("antigravity", [offer("gemini-helium", "Gemini Helium"),
                             offer("gemini-helium-contributor", "Gemini Helium")]),
    provider("kiro", [offer("gemini-helium", "Gemini Helium", opt("effort", "low", "high"))], enabled=False),
    provider("pi", [offer("gemini-helium", "Gemini Helium", opt("effort", "low", "high"))]),
)
FABLE = capabilities(provider("claudeAgent", [offer(
    "claude-fable-5-3", "Claude Fable 5.3", opt("effort", "low", "medium", "high", "xhigh", "max", "ultrathink"),
    opt("ultracode", False, True), opt("fastMode", False, True))]))
QWEN = capabilities(
    provider("opencode", [
        offer("opencode-go/qwen4.1-plus", "Qwen4.1 Plus", opt("variant", "t3:default", "low", "high", "max")),
        offer("opencode-go/qwen4.1-plus-fast", "Qwen4.1 Plus Fast", opt("variant", "t3:default", "low", "high")),
        offer("opencode/qwen4.1-plus", "Qwen4.1 Plus", opt("variant", "low", "high")),
        offer("opencode/qwen4.1-plus-free", "Qwen4.1 Plus Free"),
        offer("opencode-go/qwen3.8-flash", "Qwen3.8 Flash 1214", opt("variant", "low", "high")),
    ]),
    provider("cursor", [offer("qwen4-max", "Qwen4 Max", opt("reasoning_effort", "low", "medium", "high")),
                        offer("composer-3", "Composer 3")]),
)
GPT = [
    capabilities(provider("codex", [offer("gpt-6.4-astra", "GPT-6.4 Astra",
                                          opt("reasoningEffort", "low", "medium", "high", "xhigh", "ultra"))])),
    capabilities(provider("codex_1a2b", [offer("gpt-6.4-astra", "GPT-6.4 Astra",
                                               opt("reasoningEffort", "low", "medium", "high", "xhigh"))],
                          driver="codex"),
                 provider("codex_9z", [offer("gpt-6.4-astra", "GPT-6.4 Astra",
                                             opt("reasoningEffort", "low", "high"))], driver="codex")),
]


class MapCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        catalog = json.loads((FIXTURES / "routes.json").read_text())
        # A second ChatGPT account, reached through its own T3 provider instance.
        astra = next(m for m in catalog["models"] if m["key"] == "gpt-6.3-astra")
        astra["routes"].append(dict(astra["routes"][0], provider="codex_1a2b", pool="codex-personal"))
        (self.root / "routes.json").write_text(json.dumps(catalog, indent=2) + "\n")
        self.before = (self.root / "routes.json").read_text()
        aa = json.loads((FIXTURES / "aa-free-sample.json").read_text())
        aa["data"] += NEW_ROWS
        aa["fetched_at"] = DAY + "T06:00:00Z"
        (self.root / "data").mkdir()
        (self.root / "data" / "aa-latest.json").write_text(json.dumps(aa))
        self.env = dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), AA_API_KEY="")

    def run_setup(self, *args):
        return subprocess.run([sys.executable, str(MR / "setup_router.py"), "--root", str(self.root), *args],
                              capture_output=True, text=True, timeout=60, env=self.env)

    def write(self, name, data):
        path = self.root / name
        path.write_text(json.dumps(data))
        return str(path)

    def map(self, *docs):
        files = [self.write("caps-%d.json" % i, d) for i, d in enumerate(docs)]
        r = self.run_setup("map", *files, "--day", DAY)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def pick(self, *args, now=NOON):
        r = subprocess.run([sys.executable, str(MR / "pick.py"), "--root", str(self.root), "--now", str(now),
                            "--type", "coding", "--difficulty", "hard", *args],
                           capture_output=True, text=True, timeout=60, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout

    def told(self, *args, now=NOON):
        """The new models a pick names, from its `new models:` line."""
        lines = [x for x in self.pick(*args, now=now).splitlines() if x.startswith("new models: ")]
        self.assertLessEqual(len(lines), 1)
        return lines[0][len("new models: "):].split(", ") if lines else []

    def entry(self, key):
        data = json.loads((self.root / "routes.json").read_text())
        return next((m for m in data["models"] if m["key"] == key), None)

    def route(self, key, provider_id):
        return next(r for r in self.entry(key)["routes"] if r["provider"] == provider_id)

    def test_new_lists_models_missing_from_routes(self):
        r = self.run_setup("new")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertCountEqual(r.stdout.splitlines(), NEW_NAMES)

    def test_new_and_map_need_scores(self):
        (self.root / "data" / "aa-latest.json").unlink()
        for args in (("new",), ("map", self.write("c.json", HELIUM))):
            r = self.run_setup(*args)
            self.assertEqual(r.returncode, 4, args)
            self.assertIn("refresh.py", r.stderr)

    def test_new_entry_with_a_route_per_provider(self):
        out = self.map(HELIUM)
        m = self.entry("gemini-helium")
        self.assertEqual((m["name"], m["vendor"], m["aa_names"]), ("Gemini Helium", "google", ["gemini helium"]))
        # No family yet: vision and context come from the vendor's newest model.
        self.assertEqual((m["vision"], m["context_tokens"], m["premium"], m["scarce"]), (True, 1000000, False, False))
        self.assertEqual(sorted((r["provider"], r["model"]) for r in m["routes"]),
                         [("antigravity", "gemini-helium"), ("cursor", "gemini-helium")])
        cursor = self.route("gemini-helium", "cursor")
        self.assertEqual(cursor["effort_option"], "reasoning_effort")
        self.assertEqual(cursor["effort_values"],
                         {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "xhigh"})
        self.assertEqual((cursor["max_level"], cursor["fixed_options"]), ("xhigh", {}))
        self.assertEqual((cursor["status"], cursor["checked"], cursor["note"]),
                         ("unchecked", None, "added automatically " + DAY))
        self.assertNotIn("pool", cursor)
        # Antigravity offers no thinking level for it: a fixed-effort route.
        ag = self.route("gemini-helium", "antigravity")
        self.assertEqual((ag["effort_option"], ag["max_level"], ag["fixed_options"]), (None, "max", {}))
        self.assertEqual(set(ag["effort_values"].values()), {""})
        self.assertIn("Gemini Helium", out)

    def test_family_settings_and_pinned_options(self):
        self.map(FABLE)
        m = self.entry("claude-fable-5.3")
        self.assertEqual((m["premium"], m["vision"], m["context_tokens"]), (True, True, 1000000))
        r = self.route("claude-fable-5.3", "claudeAgent")
        self.assertEqual(r["effort_values"],
                         {"low": "low", "medium": "medium", "high": "high", "xhigh": "xhigh", "max": "max"})
        self.assertEqual((r["max_level"], r["fixed_options"]), ("max", {"ultracode": False, "fastMode": False}))

    def test_missing_levels_take_the_nearest_lower_value(self):
        self.map(QWEN)
        m = self.entry("qwen4.1-plus")
        # The family (Qwen3.7 Plus), not the vendor's newest model (Qwen3.8 Flash, 256k), sets the context.
        self.assertEqual((m["vision"], m["context_tokens"]), (False, 1000000))
        self.assertEqual([(r["provider"], r["model"]) for r in m["routes"]], [("opencode", "opencode-go/qwen4.1-plus")])
        r = m["routes"][0]
        self.assertEqual(r["effort_values"], {"low": "low", "medium": "low", "high": "high", "xhigh": "high", "max": "max"})
        self.assertEqual(r["max_level"], "max")

    def test_never_routes_pay_as_you_go_free_or_contributor_models(self):
        self.map(QWEN, HELIUM)
        models = [r["model"] for m in json.loads((self.root / "routes.json").read_text())["models"] for r in m["routes"]]
        for bad in ("opencode/qwen4.1-plus", "opencode/qwen4.1-plus-free", "gemini-helium-contributor",
                    "opencode-go/qwen4.1-plus-fast"):
            self.assertNotIn(bad, models)

    def test_adds_a_provider_route_to_a_catalogued_model(self):
        self.map(QWEN)
        r = self.route("qwen4-max", "cursor")
        self.assertEqual(r["effort_values"], {"low": "low", "medium": "medium", "high": "high", "xhigh": "high", "max": "high"})
        self.assertEqual((r["max_level"], r["status"]), ("high", "unchecked"))
        self.assertEqual(self.route("qwen4-max", "opencode")["status"], "ok")

    def test_newer_version_under_a_models_only_route_takes_over_the_entry(self):
        out = self.map(QWEN)
        m = self.entry("qwen3.8-flash")
        self.assertEqual((m["name"], m["aa_names"]),
                         ("Qwen3.8 Flash 1214", ["qwen3.8 flash", "qwen3.8 flash next", "qwen3.8 flash 1214"]))
        self.assertEqual([(r["model"], r["status"]) for r in m["routes"]], [("opencode-go/qwen3.8-flash", "ok")])
        self.assertIsNone(self.entry("qwen3.8-flash-1214"))
        self.assertIn("Qwen3.8 Flash is now Qwen3.8 Flash 1214", out)

    def test_entry_scored_by_its_newest_aa_name(self):
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        for r in aa["data"]:
            if r["name"] == "Qwen3.8-Flash-Next":
                r["evaluations"]["artificial_analysis_intelligence_index"] = 99.0  # the old version scored higher
        path.write_text(json.dumps(aa))
        self.map(QWEN)
        sys.path.insert(0, str(MR))
        from mrouter.aa import parse_models
        from mrouter.policy import match_aa
        from mrouter.routes import load_routes
        best = match_aa(load_routes(self.root / "routes.json"), parse_models(aa))["qwen3.8-flash"]
        self.assertEqual(best.name, "Qwen3.8 Flash 1214 (High)")

    def test_relabelled_route_of_a_model_with_other_routes_is_left_alone(self):
        before = self.entry("gpt-6.3-astra")
        out = self.map(capabilities(
            provider("codex", [offer("gpt-6.3-astra", "GPT-6.4 Astra", opt("reasoningEffort", "low", "high"))]),
            provider("codex_1a2b", [offer("gpt-6.4-astra", "GPT-6.4 Astra", opt("reasoningEffort", "low", "high"))],
                     driver="codex")))
        self.assertEqual(self.entry("gpt-6.3-astra"), before)
        self.assertEqual([r["provider"] for r in self.entry("gpt-6.4-astra")["routes"]], ["codex_1a2b"])
        self.assertIn("not changed", out)

    def test_second_account_routes_copy_its_pool(self):
        self.map(*GPT)
        m = self.entry("gpt-6.4-astra")
        self.assertEqual(sorted((r["provider"], r.get("pool", "")) for r in m["routes"]),
                         [("codex", ""), ("codex_1a2b", "codex-personal")])
        self.assertEqual(self.route("gpt-6.4-astra", "codex")["effort_values"]["max"], "xhigh")
        self.assertEqual((m["vision"], m["context_tokens"], m["premium"]), (True, 1000000, False))

    def test_only_providers_in_use(self):
        self.map(HELIUM)
        self.assertNotIn("kiro", [r["provider"] for r in self.entry("gemini-helium")["routes"]])
        self.assertNotIn("pi", [r["provider"] for r in self.entry("gemini-helium")["routes"]])

    def test_unoffered_models_listed_as_still_unmapped(self):
        out = self.map(HELIUM, FABLE, QWEN, *GPT)
        self.assertIn("still unmapped: Gemini Krypton", out)
        self.assertEqual(self.run_setup("new").stdout.splitlines(), ["Gemini Krypton"])

    def test_two_offers_for_one_model_are_skipped(self):
        out = self.map(capabilities(provider("cursor", [offer("gemini-krypton", "Gemini Krypton"),
                                                        offer("gemini-krypton-exp", "Gemini Krypton")])))
        self.assertIsNone(self.entry("gemini-krypton"))
        self.assertIn("skipped cursor: 2 offers for Gemini Krypton (gemini-krypton, gemini-krypton-exp)", out)
        unmapped = next(l for l in out.splitlines() if l.startswith("still unmapped: "))
        self.assertNotIn("Gemini Krypton", unmapped)  # the skipped line explains it

    def add_rows(self, *rows):
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        aa["data"] += list(rows)
        path.write_text(json.dumps(aa))

    def test_mapping_a_newer_model_keeps_older_new_ones_listed(self):
        self.map(capabilities(provider("cursor", [offer("gemini-krypton", "Gemini Krypton")])))
        listed = self.run_setup("new").stdout.splitlines()
        self.assertIn("Gemini Helium", listed)
        self.assertNotIn("Gemini Krypton", listed)

    def test_vendor_learnt_from_catalogued_models(self):
        """AA renames creators (Moonshot AI became Kimi): a creator whose models are catalogued keeps its vendor."""
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        for r in aa["data"]:
            if r["model_creator"]["name"] == "Moonshot AI":
                r["model_creator"]["name"] = "Moonshot Labs"
        aa["data"].append(row("Kimi K4 (High)", "Moonshot Labs", "2026-12-11", 50.0))
        path.write_text(json.dumps(aa))
        self.assertIn("Kimi K4", self.run_setup("new").stdout.splitlines())
        self.map(capabilities(provider("opencode", [offer("opencode-go/kimi-k4", "Kimi K4")])))
        self.assertEqual(self.entry("kimi-k4")["vendor"], "moonshot")

    def test_catalogued_model_gains_its_aa_name(self):
        """Even an older AA listing: Qwen3.8 Max had no AA name, and AA lists it now."""
        self.add_rows(row("Qwen3.8 Max (High)", "Alibaba", "2026-10-01", 45.0))
        out = self.map(capabilities(provider("cursor", [offer("qwen3.8-max", "Qwen3.8 Max")])))
        m = self.entry("qwen3.8-max")
        self.assertEqual(m["aa_names"], ["qwen3.8"])  # AA's name without its trailing "Max", as for every entry
        self.assertEqual(sorted(r["provider"] for r in m["routes"]), ["cursor", "opencode"])
        self.assertIn("Qwen3.8 Max now matches", out)

    def test_alias_names_match_offers(self):
        """Hy4's AA name is "Tencent Hy4"."""
        self.map(capabilities(provider("cursor", [offer("tencent-hy4", "Tencent Hy4")])))
        self.assertEqual([r["provider"] for r in self.entry("hy4")["routes"]].count("cursor"), 1)

    def test_relabel_never_goes_back_or_across_families(self):
        self.add_rows(row("Qwen3.8 Flash 1017 (High)", "Alibaba", "2026-10-17", 30.0))
        out = self.map(capabilities(
            provider("opencode", [offer("opencode-go/qwen3.8-flash", "Qwen3.8 Flash 1017", opt("variant", "low", "high"))]),
            provider("claudeAgent", [offer("claude-opus-5", "Claude Fable 5.3", opt("effort", "low", "high"))])))
        self.assertEqual(self.entry("qwen3.8-flash")["name"], "Qwen3.8 Flash")
        self.assertEqual((self.entry("opus-5")["name"], self.entry("opus-5")["premium"]), ("Claude Opus 5", False))
        self.assertEqual(out.count("not changed"), 2)

    def test_relabel_keeps_old_names_and_settles_in_one_run(self):
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        for r in aa["data"]:
            if r["name"] == "Qwen3.8-Flash-Next":
                r["release_date"] = "2026-12-01"
        aa["data"] += [row("Qwen3.8 Flash (High)", "Alibaba", "2026-09-01", 30.0)]
        path.write_text(json.dumps(aa))
        caps = capabilities(
            provider("opencode", [offer("opencode-go/qwen3.8-flash", "Qwen3.8 Flash 1214", opt("variant", "low", "high"))]),
            provider("cursor", [offer("qwen3.8-flash", "Qwen3.8 Flash"), offer("qwen3.8-flash-next", "Qwen3.8 Flash Next")]))
        self.map(caps)
        m = self.entry("qwen3.8-flash")
        self.assertEqual(m["aa_names"], ["qwen3.8 flash", "qwen3.8 flash next", "qwen3.8 flash 1214"])
        self.assertEqual([r["provider"] for r in m["routes"]], ["opencode"])  # cursor serves older versions
        after = (self.root / "routes.json").read_text()
        self.assertIn("nothing to add", self.map(caps))
        self.assertEqual((self.root / "routes.json").read_text(), after)

    def test_effort_option_known_on_the_same_provider_first(self):
        self.map(capabilities(provider("codex", [offer("gpt-6.4-astra", "GPT-6.4 Astra", opt("variant", "low", "high"),
                                                       opt("reasoningEffort", "low", "high"))])))
        self.assertEqual(self.route("gpt-6.4-astra", "codex")["effort_option"], "reasoningEffort")

    def test_label_naming_a_variant_beats_a_matching_id(self):
        self.map(capabilities(provider("cursor", [offer("gemini-helium", "Gemini Helium (Lite)")])))
        self.assertIsNone(self.entry("gemini-helium"))

    def test_context_from_the_default_window(self):
        caps = opt("contextWindow", "128k", "256k")
        self.map(capabilities(provider("cursor", [offer("gemini-helium", "Gemini Helium", caps)])))
        self.assertEqual(self.entry("gemini-helium")["context_tokens"], 128000)

    def test_no_route_with_a_smaller_window_than_the_model_needs(self):
        out = self.map(capabilities(provider("cursor", [offer("gemini-4-argon", "Gemini 4 Argon", opt("contextWindow", "32k"))])))
        self.assertNotIn("cursor", [r["provider"] for r in self.entry("gemini-4-argon")["routes"]])
        self.assertIn("skipped cursor gemini-4-argon", out)

    def test_opencode_pay_as_you_go_ids_never_routed_anywhere(self):
        self.map(capabilities(provider("cursor", [offer("opencode/gemini-helium", "Gemini Helium")])))
        self.assertIsNone(self.entry("gemini-helium"))

    def test_rows_without_a_creator(self):
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        for r in aa["data"]:
            if r["name"].startswith("Gemini 4 Argon"):
                r["model_creator"] = {"name": ""}
        aa["data"] += [dict(row("Mystery 1", "x", "2026-12-12", 40.0), model_creator={"name": None}),
                       dict(row("Mystery 2", "x", "2026-12-12", 40.0), model_creator={"name": ""})]
        path.write_text(json.dumps(aa))
        r = self.run_setup("new")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("Mystery 1", r.stdout)
        self.assertNotIn("Mystery 2", r.stdout)

    def test_contributor_label_is_never_routed(self):
        self.map(capabilities(provider("cursor", [offer("gemini-helium", "Gemini Helium (Contributor)")])))
        self.assertIsNone(self.entry("gemini-helium"))

    def test_only_opencode_go_models_on_opencode(self):
        self.map(capabilities(provider("opencode", [offer("openrouter/google/gemini-helium", "Gemini Helium")])))
        self.assertIsNone(self.entry("gemini-helium"))

    def test_effort_comes_from_the_effort_option(self):
        self.map(capabilities(provider("codex", [offer("gpt-6.4-astra", "GPT-6.4 Astra", opt("verbosity", "low", "medium", "high"),
                                                       opt("reasoningEffort", "low", "high"))])))
        r = self.route("gpt-6.4-astra", "codex")
        self.assertEqual(r["effort_option"], "reasoningEffort")
        self.assertEqual(r["effort_values"], {"low": "low", "medium": "low", "high": "high", "xhigh": "high", "max": "high"})

    def test_offer_defaulting_to_a_never_route_setting_is_skipped(self):
        out = self.map(capabilities(provider("claudeAgent", [offer("claude-fable-5-3", "Claude Fable 5.3",
                                                                   {"id": "effort", "values": ["ultrathink"], "default": "ultrathink"})])))
        self.assertIsNone(self.entry("claude-fable-5.3"))
        self.assertIn("skipped claudeAgent claude-fable-5-3", out)

    def test_variant_labels_stay_apart(self):
        self.add_rows(row("Qwen4.2 Max (High)", "Alibaba", "2026-12-12", 47.0))
        self.map(capabilities(provider("cursor", [offer("gemini-helium-lite", "Gemini Helium (Lite)")]),
                              provider("opencode", [offer("opencode-go/qwen4.2", "Qwen4.2")])))
        self.assertIsNone(self.entry("gemini-helium"))
        self.assertIsNone(self.entry("qwen4.2-max"))

    def test_malformed_offers_are_ignored(self):
        bad = [capabilities(provider("cursor", [None, {"id": 5}, "x", {"id": "gemini-helium", "label": "Gemini Helium",
                                                                         "options": [None, {"values": ["high"]}, "y",
                                                                                     opt("contextWindow", "1" * 400)]}])),
               {"providers": [{"providerInstanceId": [], "models": []}]}]
        self.map(bad, FABLE)
        self.assertIsNotNone(self.entry("claude-fable-5.3"))
        self.assertIsNone(self.route("gemini-helium", "cursor")["effort_option"])

    def edit_aa(self, change):
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        change(aa)
        path.write_text(json.dumps(aa))
        return aa

    def test_max_and_base_models_stay_apart_across_runs(self):
        """AA's names "Qwen4.2 Max" and "Qwen4.2" normalize alike."""
        self.add_rows(row("Qwen4.2 Max (High)", "Alibaba", "2026-12-12", 47.0),
                      row("Qwen4.2 (High)", "Alibaba", "2026-12-12", 34.0))
        caps = capabilities(provider("opencode", [offer("opencode-go/qwen4.2-max", "Qwen4.2 Max", opt("variant", "low", "high"))]),
                            provider("cursor", [offer("qwen4.2", "Qwen4.2")]))
        self.map(caps)
        self.assertEqual([r["provider"] for r in self.entry("qwen4.2-max")["routes"]], ["opencode"])
        self.assertIn("nothing to add", self.map(caps))
        self.assertEqual([r["provider"] for r in self.entry("qwen4.2-max")["routes"]], ["opencode"])

    def test_unscored_newer_name_keeps_the_scored_one(self):
        aa = self.edit_aa(lambda aa: aa["data"].append(dict(row("Hy4 (High)", "Tencent", "2026-12-18", 0.0),
                                                            evaluations={"artificial_analysis_intelligence_index": None})))
        sys.path.insert(0, str(MR))
        from mrouter.aa import parse_models
        from mrouter.policy import match_aa
        from mrouter.routes import load_routes
        best = match_aa(load_routes(self.root / "routes.json"), parse_models(aa))["hy4"]
        self.assertEqual(best.name, "Tencent Hy4 (High)")

    def test_vendors_first_aa_name_and_new_model_in_one_run(self):
        def only_two_alibaba_rows(aa):
            aa["data"] = [r for r in aa["data"] if r["model_creator"]["name"] not in ("Alibaba", "Qwen")]
            aa["data"] += [row("Qwen3.8 Max (High)", "Alibaba", "2026-12-01", 45.0)]
        self.edit_aa(only_two_alibaba_rows)  # no catalogued Alibaba model has an AA name yet
        self.add_rows(row("Qwen4.1 Plus (Max)", "Alibaba", "2026-12-10", 41.0))
        self.assertIn("Qwen4.1 Plus", self.run_setup("new").stdout.splitlines())
        self.map(QWEN)
        self.assertIsNotNone(self.entry("qwen4.1-plus"))

    def test_relabel_needs_release_dates(self):
        def undate_next(aa):
            for r in aa["data"]:
                if r["name"] == "Qwen3.8-Flash-Next":
                    r["release_date"] = None
            aa["data"].append(row("Qwen3.8 Flash 1017 (High)", "Alibaba", "2026-10-17", 30.0))
        self.edit_aa(undate_next)
        out = self.map(capabilities(provider("opencode", [offer("opencode-go/qwen3.8-flash", "Qwen3.8 Flash 1017",
                                                                opt("variant", "low", "high"))])))
        self.assertEqual(self.entry("qwen3.8-flash")["name"], "Qwen3.8 Flash")
        self.assertIn("not changed", out)

    def test_placeholder_release_date(self):
        def placeholder(aa):  # on every catalogued Alibaba model, so it is the vendor's newest date
            for r in aa["data"]:
                if r["model_creator"]["name"] == "Alibaba" and r not in NEW_ROWS:
                    r["release_date"] = "0001-01-01"
        self.edit_aa(placeholder)
        self.assertEqual(self.run_setup("new").returncode, 0)
        self.map(QWEN)
        self.map(QWEN)

    def test_second_run_changes_nothing_and_backs_up_once(self):
        self.map(HELIUM, FABLE, QWEN, *GPT)
        after = (self.root / "routes.json").read_text()
        backups = sorted(p.name for p in (self.root / "data").glob("routes-before-*.json"))
        self.assertEqual(backups, ["routes-before-%s.json" % DAY])
        self.assertEqual((self.root / "data" / backups[0]).read_text(), self.before)
        out = self.map(HELIUM, FABLE, QWEN, *GPT)
        self.assertEqual((self.root / "routes.json").read_text(), after)
        self.assertIn("nothing to add", out)

    def test_nothing_offered_writes_nothing(self):
        out = self.map(capabilities(provider("cursor", [offer("composer-3", "Composer 3")])))
        self.assertEqual((self.root / "routes.json").read_text(), self.before)
        self.assertEqual(list((self.root / "data").glob("routes-before-*.json")), [])
        self.assertIn("nothing to add", out)

    def test_reads_a_list_of_results(self):
        self.map([HELIUM, FABLE])
        self.assertIsNotNone(self.entry("gemini-helium"))
        self.assertIsNotNone(self.entry("claude-fable-5.3"))

    def test_bad_file_changes_nothing(self):
        bad = self.root / "bad.json"
        bad.write_text("{not json")
        r = self.run_setup("map", self.write("ok.json", HELIUM), str(bad), "--day", DAY)
        self.assertEqual(r.returncode, 1)
        self.assertIn("bad.json", r.stderr)
        self.assertEqual((self.root / "routes.json").read_text(), self.before)

    def test_mapped_models_leave_the_new_list_in_the_scorecard(self):
        self.map(HELIUM, FABLE, QWEN, *GPT)
        r = subprocess.run([sys.executable, str(MR / "refresh.py"), "--root", str(self.root), "--input",
                            str(self.root / "data" / "aa-latest.json"), "--day", DAY],
                           capture_output=True, text=True, timeout=60, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        head = (self.root / "scorecard.md").read_text().split("## Picks")[0]
        self.assertIn("Gemini Krypton", head)
        self.assertNotIn("Gemini Helium", head)


    def test_map_with_no_files_still_records_a_models_aa_name(self):
        """No new models, so nothing to look up: a catalogued model AA now lists must still be matched."""
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        aa["data"] = [x for x in aa["data"] if x not in NEW_ROWS] + [row("Qwen3.8 Max (High)", "Alibaba", "2026-10-01", 45.0)]
        path.write_text(json.dumps(aa))
        self.assertEqual(self.run_setup("new").stdout, "")
        r = self.run_setup("map", "--day", DAY)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("Qwen3.8 Max now matches", r.stdout)
        self.assertEqual(self.entry("qwen3.8-max")["aa_names"], ["qwen3.8"])
        r = self.run_setup("map", "--day", DAY)
        self.assertEqual((r.returncode, r.stdout.strip()), (0, "nothing to add"))

    def test_a_pick_names_new_models_nobody_has_looked_up(self):
        self.assertCountEqual(self.told(), NEW_NAMES)
        self.assertCountEqual(json.loads(self.pick("--json"))["new_models"], NEW_NAMES)

    def test_looking_for_new_models_leaves_the_loaded_catalog_alone(self):
        """A pick scores models with the catalog as saved: an AA name only `map` would learn must not slip in."""
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        aa["data"].append(row("Qwen3.8 Max (High)", "Alibaba", "2026-10-01", 45.0))
        routes = load_routes(self.root / "routes.json")
        names = to_look_up(self.root / "data" / "new-models.json", routes, parse_models(aa), DAY)
        self.assertCountEqual(names, NEW_NAMES)
        self.assertEqual(next(m for m in routes.models if m.key == "qwen3.8-max").aa_names, [])

    def test_only_t3_code_is_told_about_new_models(self):
        """Other hosts can't ask their providers what they offer, so there is nothing for them to do."""
        self.assertEqual(self.told("--env", "claude-code"), [])
        self.assertEqual(json.loads(self.pick("--json", "--env", "claude-code"))["new_models"], [])

    def test_models_map_looked_up_are_left_alone_for_a_week(self):
        self.map(HELIUM)
        rest = [n for n in NEW_NAMES if n != "Gemini Helium"]
        self.assertEqual(self.told(), [])
        self.assertEqual(self.told(now=NOON + 7 * 86400), [])
        self.assertCountEqual(self.told(now=NOON + 8 * 86400), rest)  # a provider may offer them by now

    def test_map_with_no_files_counts_as_a_look_up(self):
        """An agent that can't ask its providers runs map alone, and picks stop naming the models."""
        self.map()
        self.assertEqual(self.told(), [])

    def test_a_model_released_after_the_look_up_is_named(self):
        self.map(HELIUM)
        path = self.root / "data" / "aa-latest.json"
        aa = json.loads(path.read_text())
        aa["data"].append(row("Gemini Xenon (High)", "Google", "2026-12-21", 58.0))
        path.write_text(json.dumps(aa))
        self.assertEqual(self.told(now=NOON + 86400), ["Gemini Xenon"])

    def test_an_unreadable_look_up_record_counts_as_none(self):
        self.map(HELIUM)
        record = self.root / "data" / "new-models.json"
        self.assertTrue(record.exists())
        for junk in ("{not json", "[1, 2]", json.dumps({"gemini krypton": 5})):
            record.write_text(junk)
            self.assertIn("Gemini Krypton", self.told(), junk)


if __name__ == "__main__":
    unittest.main()

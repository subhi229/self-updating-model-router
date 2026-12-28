import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

MR = Path(__file__).resolve().parent.parent


class SetupCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        shutil.copy(MR / "routes.example.json", self.root / "routes.example.json")
        # an empty config dir, no env key and an empty Keychain, so `check` never looks at the developer's real key
        keychain = self.root / "bin" / "security"
        keychain.parent.mkdir()
        keychain.write_text("#!/bin/sh\nexit 44\n")
        keychain.chmod(0o755)
        self.env = dict(os.environ, XDG_CONFIG_HOME=str(self.root / "config"), AA_API_KEY="",
                        PATH="%s%s%s" % (keychain.parent, os.pathsep, os.environ.get("PATH", "")))

    def run_setup(self, *args):
        return subprocess.run([sys.executable, str(MR / "setup_router.py"), "--root", str(self.root), *args],
                              capture_output=True, text=True, timeout=60, env=self.env)

    def routes(self):
        return json.loads((self.root / "routes.json").read_text())

    def test_example_catalog_is_unverified(self):
        data = json.loads((MR / "routes.example.json").read_text())
        for m in data["models"]:
            for r in m["routes"]:
                self.assertEqual((r["status"], r["checked"], r["note"]), ("unchecked", None, ""), m["key"])

    def test_example_matches_test_catalog(self):
        """routes.example.json is the test catalog with every route reset to unchecked."""
        ex = json.loads((MR / "routes.example.json").read_text())
        fx = json.loads((MR / "tests" / "fixtures" / "routes.json").read_text())
        for d in (ex, fx):
            for m in d["models"]:
                for r in m["routes"]:
                    r["status"], r["checked"], r["note"] = "unchecked", None, ""
        self.assertEqual(ex, fx)

    def test_init_all_and_refuses_overwrite(self):
        r = self.run_setup("init")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.routes(), json.loads((self.root / "routes.example.json").read_text()))
        r = self.run_setup("init")
        self.assertEqual(r.returncode, 1)
        self.assertIn("already exists", r.stderr)
        self.assertEqual(self.run_setup("init", "--force").returncode, 0)

    def test_init_keeps_only_named_providers(self):
        r = self.run_setup("init", "--providers", "claudeAgent", "codex")
        self.assertEqual(r.returncode, 0, r.stderr)
        provs = {rt["provider"] for m in self.routes()["models"] for rt in m["routes"]}
        self.assertEqual(provs, {"claudeAgent", "codex"})
        self.assertTrue(all(m["routes"] for m in self.routes()["models"]))

    def test_list_and_mark(self):
        self.run_setup("init", "--providers", "claudeAgent")
        r = self.run_setup("list", "--json")
        rows = json.loads(r.stdout)
        opus = next(x for x in rows if x["model"] == "claude-opus-5-5")
        self.assertEqual(opus["ping_options"], {"fastMode": False, "effort": "low"})
        r = self.run_setup("mark", "claudeAgent", "claude-opus-5-5", "ok", "--day", "2026-12-09")
        self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_setup("mark", "claudeAgent", "claude-haiku-4-5", "failed", "--note", "model not found")
        self.assertEqual(r.returncode, 0, r.stderr)
        got = {rt["model"]: rt for m in self.routes()["models"] for rt in m["routes"]}
        self.assertEqual((got["claude-opus-5-5"]["status"], got["claude-opus-5-5"]["checked"]), ("ok", "2026-12-09"))
        self.assertEqual((got["claude-haiku-4-5"]["status"], got["claude-haiku-4-5"]["note"]),
                         ("failed", "model not found"))
        ok_rows = json.loads(self.run_setup("list", "--status", "ok", "--json").stdout)
        self.assertEqual([x["model"] for x in ok_rows], ["claude-opus-5-5"])
        self.assertEqual(self.run_setup("mark", "codex", "nope", "ok").returncode, 1)

    def test_mark_a_second_accounts_route(self):
        self.run_setup("init", "--providers", "codex")
        data = self.routes()
        first = data["models"][0]["routes"][0]
        data["models"][0]["routes"].append(dict(first, provider="codex_1a2b", pool="codex-personal"))
        (self.root / "routes.json").write_text(json.dumps(data))
        r = self.run_setup("mark", "codex_1a2b", first["model"], "ok", "--day", "2026-12-16")
        self.assertEqual(r.returncode, 0, r.stderr)
        mine = [rt for rt in self.routes()["models"][0]["routes"] if rt["provider"] == "codex_1a2b"]
        self.assertEqual([(rt["status"], rt["checked"]) for rt in mine], [("ok", "2026-12-16")])
        self.assertEqual(self.routes()["models"][0]["routes"][0]["status"], "unchecked")  # the main account's
        r = self.run_setup("mark", "codex_9z", first["model"], "ok")
        self.assertEqual(r.returncode, 1)
        self.assertIn("no route codex_9z", r.stderr)

    def test_check_reports_missing_pieces(self):
        r = self.run_setup("check", "--json")
        self.assertEqual(r.returncode, 1)
        out = json.loads(r.stdout)
        self.assertFalse(out["ready"])
        self.assertEqual((out["routes"], out["scores_fetched"]), ("missing", "never"))
        self.assertEqual(len(out["todo"]), 3 if out["aa_key"] == "missing" else 2)

    def test_check_asks_to_add_xhigh_values(self):
        self.run_setup("init", "--providers", "claudeAgent")
        data = self.routes()
        for m in data["models"]:
            for rt in m["routes"]:
                rt["status"] = "ok"
                rt["effort_values"].pop("xhigh", None)
        (self.root / "routes.json").write_text(json.dumps(data))
        out = json.loads(self.run_setup("check", "--json").stdout)
        self.assertFalse([t for t in out["todo"] if "xhigh" in t])  # the catalog still works: a note, not a to-do
        n = sum(1 for m in data["models"] for rt in m["routes"] if rt["effort_option"])
        self.assertEqual([x for x in out["notes"] if "xhigh" in x],
                         ["%d routes have no xhigh effort value, so they send their high value at xhigh: refresh the "
                          "router to add them (README, Updating)" % n])

    def test_check_notes_pool_settings_that_match_no_pool(self):
        self.run_setup("init", "--providers", "claudeAgent", "codex")
        data = self.routes()
        data["pools"] = {"antigravity-claude": {"near_limit": 0.6}, "claude": {"max_age_s": 60},
                         "codex-personal": {"near_limit": 0.5}}
        codex = next(m for m in data["models"] if any(r["provider"] == "codex" for r in m["routes"]))
        codex["routes"].append(dict(codex["routes"][0], provider="codex_1a2b", pool="codex-personal"))
        (self.root / "routes.json").write_text(json.dumps(data))
        out = json.loads(self.run_setup("check", "--json").stdout)
        self.assertEqual(out["notes"], ["routes.json pools: no pool named antigravity-claude (pools: claude, codex, "
                                        "cursor, opencode-go, antigravity-gemini, antigravity-claude-gpt, "
                                        "codex-personal)"])

    def usage_rows(self, *args):
        """`setup_router.py usage`: {subscription: its row}."""
        r = self.run_setup("usage", *args)
        self.assertEqual(r.returncode, 0, r.stderr)
        rows = {x.split()[0]: x for x in r.stdout.splitlines() if x.startswith("  ")}
        self.assertEqual(list(rows), ["claude", "opencode-go", "antigravity"])
        return rows

    def test_usage_says_what_each_login_is_and_where_it_goes(self):
        self.run_setup("init")
        before = self.routes()
        rows = self.usage_rows()
        for name, host in (("claude", "api.anthropic.com"), ("opencode-go", "opencode.ai"),
                           ("antigravity", "googleapis.com")):
            self.assertIn(" off ", rows[name])
            self.assertIn(host, rows[name])
        self.assertEqual(self.routes(), before)  # looking changes nothing
        cost = "While one is off, the router can't balance that plan"
        self.assertIn(cost, self.run_setup("usage").stdout)

    def test_usage_allows_and_denies_logins(self):
        self.run_setup("init")
        rows = self.usage_rows("--allow", "antigravity", "claude")
        self.assertEqual([n for n, x in rows.items() if " allowed " in x], ["claude", "antigravity"])
        self.assertEqual(self.routes()["usage"], {"logins": ["claude", "antigravity"]})
        self.usage_rows("--deny", "claude", "--unknown", "skip")
        self.assertEqual(self.routes()["usage"], {"logins": ["antigravity"], "unknown": "skip"})
        self.usage_rows("--deny", "antigravity")
        self.assertEqual(self.routes()["usage"], {"logins": [], "unknown": "skip"})  # settled: none

    def test_usage_refuses_what_it_does_not_know(self):
        self.assertEqual(self.run_setup("usage").returncode, 6)  # not set up
        self.run_setup("init")
        for args in (("--allow", "cursor"), ("--unknown", "ignore"), ("--allow", "claude", "--deny", "claude")):
            r = self.run_setup("usage", *args)
            self.assertEqual(r.returncode, 2, args)
            self.assertNotIn("usage", self.routes())

    def test_check_asks_about_logins_until_the_user_has_decided(self):
        """It is a step of the setup, so `check` isn't "ready" before it: an agent stops there."""
        def asked():
            out = json.loads(self.run_setup("check", "--json").stdout)
            return out, [x for x in out["todo"] if "saved login" in x]
        self.run_setup("init")
        key = self.root / "config" / "model-router" / "aa-api-key"
        key.parent.mkdir(parents=True)
        key.write_text("made-up\n")
        (self.root / "data").mkdir(exist_ok=True)
        (self.root / "data/aa-latest.json").write_text(json.dumps(
            {"tier": "free", "fetched_at": date.today().isoformat(), "data": []}))
        self.run_setup("mark", "codex", "gpt-6.2-astra", "ok")
        self.assertEqual((asked()[1], self.run_setup("check").returncode), ([], 0))  # Codex usage needs none: ready
        self.run_setup("mark", "claudeAgent", "claude-opus-5-5", "ok")
        out, [item] = asked()
        self.assertEqual((out["usage"], out["ready"]), ({"logins": [], "unknown": "neutral"}, False))
        self.assertIn("claude", item)
        self.assertNotIn("antigravity", item)  # no working route draws on it
        for choice, logins, said in (("--deny", [], "none"), ("--allow", ["claude"], "claude")):
            self.run_setup("usage", choice, "claude")
            out, items = asked()
            self.assertEqual((out["usage"]["logins"], items, out["ready"]), (logins, [], True))
            self.assertIn("saved logins opened to read usage: %s\n" % said, self.run_setup("check").stdout)

    def test_check_with_key_file(self):
        key = self.root / "config" / "model-router" / "aa-api-key"
        key.parent.mkdir(parents=True)
        key.write_text("secret-value\n")
        r = self.run_setup("check")
        self.assertIn("key file", r.stdout)
        self.assertNotIn("secret-value", r.stdout + r.stderr)

    def test_marks_run_at_the_same_time_are_all_recorded(self):
        self.run_setup("init")
        rows = json.loads(self.run_setup("list", "--json").stdout)[:16]
        cmd = [sys.executable, str(MR / "setup_router.py"), "--root", str(self.root), "mark"]
        procs = [subprocess.Popen(cmd + [x["provider"], x["model"], "ok"], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.PIPE, text=True) for x in rows]
        errors = [p.communicate(timeout=60)[1] for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * len(procs), errors)
        ok = {(rt["provider"], rt["model"]) for m in self.routes()["models"] for rt in m["routes"]
              if rt["status"] == "ok"}
        self.assertEqual(ok, {(x["provider"], x["model"]) for x in rows})

    def test_a_note_that_cannot_be_written_does_not_wipe_the_catalog(self):
        self.run_setup("init", "--providers", "codex")
        model = self.routes()["models"][0]["routes"][0]["model"]
        cmd = [sys.executable.encode(), str(MR / "setup_router.py").encode(), b"--root", str(self.root).encode(),
               b"mark", b"codex", model.encode(), b"failed", b"--note", b"provider said \xff\xfe"]
        r = subprocess.run(cmd, capture_output=True, timeout=60, env=self.env)
        self.assertEqual(r.returncode, 0, r.stderr)
        first = self.routes()["models"][0]["routes"][0]
        self.assertEqual(first["status"], "failed")
        self.assertTrue(first["note"].startswith("provider said "))

    def test_list_leaves_out_never_route_models_and_mark_refuses_them(self):
        self.run_setup("init", "--providers", "opencode")
        data = self.routes()
        route = data["models"][0]["routes"][0]
        route["model"] = "opencode/pay-as-you-go"
        (self.root / "routes.json").write_text(json.dumps(data))
        rows = json.loads(self.run_setup("list", "--json").stdout)
        self.assertNotIn("opencode/pay-as-you-go", [x["model"] for x in rows])
        self.assertTrue(rows)
        r = self.run_setup("mark", "opencode", "opencode/pay-as-you-go", "ok")
        self.assertEqual(r.returncode, 1)
        self.assertIn("never routed: not a subscription model", r.stderr)
        self.assertEqual(self.routes()["models"][0]["routes"][0]["status"], "unchecked")

    def test_an_invalid_catalog_is_named_without_a_traceback(self):
        self.run_setup("init", "--providers", "codex")
        text = (self.root / "routes.json").read_text()
        (self.root / "routes.json").write_text(text[:len(text) // 2])
        for args in (["list"], ["new"], ["mark", "codex", "gpt-6.2-astra", "ok"]):
            r = self.run_setup(*args)
            self.assertEqual(r.returncode, 1, args)
            self.assertTrue(r.stderr.startswith("routes.json is invalid: not valid JSON"), r.stderr)
            self.assertNotIn("Traceback", r.stderr)
        self.assertEqual((self.root / "routes.json").read_text(), text[:len(text) // 2])  # left for the user to fix

    def test_an_invalid_catalog_is_named_before_missing_scores(self):
        self.run_setup("init", "--providers", "codex")
        (self.root / "routes.json").write_text("{")
        r = self.run_setup("map")  # no scores saved either: the catalog is what the user has to fix first
        self.assertEqual(r.returncode, 1, r.stderr)
        self.assertTrue(r.stderr.startswith("routes.json is invalid: not valid JSON"), r.stderr)

    def test_init_force_keeps_the_users_settings(self):
        """It is how new models arrive outside T3 Code. Which logins are allowed isn't its to change."""
        self.run_setup("init", "--providers", "claudeAgent")
        self.run_setup("usage", "--allow", "claude", "--unknown", "skip")
        data = dict(self.routes(), pools={"claude": {"near_limit": 0.8}})
        (self.root / "routes.json").write_text(json.dumps(data))
        r = self.run_setup("init", "--force", "--providers", "codex")
        self.assertIn("kept your usage and pools settings", r.stdout)
        new = self.routes()
        self.assertEqual((new["usage"], new["pools"]), (data["usage"], data["pools"]))
        self.assertEqual({x["provider"] for m in new["models"] for x in m["routes"]}, {"codex"})

    def test_init_force_keeps_settings_out_of_a_broken_catalog_or_says_they_are_gone(self):
        """It is the way out of one, and must not turn skip mode off in silence."""
        self.run_setup("init")
        example, settings = self.routes(), {"logins": ["claude"], "unknown": "skip"}
        small = {"claude": {"near_limit": 0.8}}
        for old, kept, said in (
                (dict(example, models=[{"key": "x"}], usage=settings, pools=small),
                 {"usage": settings, "pools": small}, "kept your usage and pools settings"),
                (dict(example, usage={"logins": ["cursor"]}, pools=small), {"pools": small},
                 "didn't keep your usage settings (usage: logins can't include cursor"),
                (dict(example, usage=settings, pools=["claude"]), {"usage": settings},
                 "didn't keep your pools settings (pools must be an object"),
                ("{", {}, "couldn't read the old routes.json: any usage and pools settings in it are gone"),
                ([], {}, "couldn't read the old routes.json: any usage and pools settings in it are gone")):
            with self.subTest(said):
                (self.root / "routes.json").write_text(old if isinstance(old, str) else json.dumps(old))
                r = self.run_setup("init", "--force")
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertIn(said, r.stdout)
                self.assertEqual({k: v for k, v in self.routes().items() if k in ("usage", "pools")}, kept)

    def test_check_says_when_plans_are_left_out(self):
        self.run_setup("init")
        said = "plans whose usage isn't known: left out of picks"
        self.assertNotIn(said, self.run_setup("check").stdout)
        self.run_setup("usage", "--unknown", "skip")
        self.assertIn(said, self.run_setup("check").stdout)

    def test_init_force_that_fails_keeps_the_old_catalog(self):
        self.run_setup("init", "--providers", "codex")
        before = (self.root / "routes.json").read_text()
        example = json.loads((self.root / "routes.example.json").read_text())
        example["models"][0]["name"] = "Bad \udcff"  # can't be written as text
        (self.root / "routes.example.json").write_text(json.dumps(example))
        r = self.run_setup("init", "--force")
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual((self.root / "routes.json").read_text(), before)

    def test_mark_skips_a_never_route_copy_of_the_route(self):
        self.run_setup("init", "--providers", "claudeAgent")
        data = self.routes()
        first = data["models"][0]["routes"][0]
        fast = dict(first, fixed_options={"fastMode": True})
        data["models"][1]["routes"].append(fast)
        (self.root / "routes.json").write_text(json.dumps(data))
        r = self.run_setup("mark", first["provider"], first["model"], "ok")
        self.assertEqual(r.returncode, 0, r.stderr)
        after = self.routes()
        self.assertEqual(after["models"][0]["routes"][0]["status"], "ok")
        self.assertEqual(after["models"][1]["routes"][-1]["status"], "blocked")

    def test_check_treats_scores_with_no_data_list_as_missing(self):
        self.run_setup("init", "--providers", "codex")
        (self.root / "data").mkdir(exist_ok=True)
        (self.root / "data" / "aa-latest.json").write_text('{"fetched_at": "2026-12-19T00:00:00Z", "data": null}')
        out = json.loads(self.run_setup("check", "--json").stdout)
        self.assertEqual(out["scores_fetched"], "never")

    def test_check_reports_an_invalid_catalog(self):
        self.run_setup("init", "--providers", "codex")
        data = self.routes()
        data["models"][0]["routes"].append(dict(data["models"][0]["routes"][0], provider="codex_1a2b"))
        (self.root / "routes.json").write_text(json.dumps(data))
        r = self.run_setup("check", "--json")
        self.assertEqual(r.returncode, 1, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["routes"], "invalid")
        self.assertFalse(out["ready"])
        self.assertTrue([t for t in out["todo"] if t.startswith("fix routes.json: model ") and '"pool"' in t],
                        out["todo"])

    def test_check_does_not_ask_for_xhigh_where_high_already_sends_it(self):
        self.run_setup("init", "--providers", "codex")
        data = self.routes()
        rt = data["models"][0]["routes"][0]
        rt["status"] = "ok"
        rt["effort_values"] = {"low": "low", "medium": "medium", "high": "xhigh", "max": "xhigh"}
        (self.root / "routes.json").write_text(json.dumps(data))
        self.assertEqual(json.loads(self.run_setup("check", "--json").stdout)["notes"], [])

    def test_check_treats_unreadable_scores_as_missing(self):
        self.run_setup("init", "--providers", "codex")
        (self.root / "data").mkdir(exist_ok=True)
        (self.root / "data" / "aa-latest.json").write_text('{"fetched_at": "2026-12')
        r = self.run_setup("check", "--json")
        self.assertEqual(r.returncode, 1, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["scores_fetched"], "never")
        self.assertIn("fetch scores: refresh.py", out["todo"])


if __name__ == "__main__":
    unittest.main()

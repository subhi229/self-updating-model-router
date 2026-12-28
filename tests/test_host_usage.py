import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import usage
from mrouter import host_usage as hu
from mrouter.pace import SubscriptionUsage, Window, near_limit, subscription_pace
from mrouter.routes import load_routes
from mrouter.usage_sources import LOGIN_OFF, POOLS_OF, _parse_iso

ROUTES_JSON = Path(__file__).resolve().parent / "fixtures" / "routes.json"
NOW = 1_800_000_000.0  # 2027-01-15T08:00:00Z
WEEK = 10080


def window(remaining=0.6, minutes=WEEK, resets_in=2 * 86400, **more):
    return dict({"remaining": remaining, "window_minutes": minutes, "resets_at": NOW + resets_in}, **more)


def reading(*windows, age=60, **more):
    return dict({"observed_at": NOW - age, "confidence": "exact", "windows": list(windows) or [window()]}, **more)


class HostCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data = Path(self.tmp.name)
        (self.data / hu.FOLDER).mkdir()

    def save(self, name="host.json", **pools):
        doc = {"version": 1, "pools": {k.replace("_", "-"): v for k, v in pools.items()}}
        (self.data / hu.FOLDER / name).write_text(json.dumps(doc))

    def read(self, pool="claude", ages=None):
        got, problems = hu.read_host(self.data / hu.FOLDER, NOW, ages)
        self.assertEqual(problems, [])
        return got[pool]


class ReadHostTest(HostCase):
    def test_a_fresh_reading(self):
        self.save(claude=reading(window(0.9, 300, 3600), window(0.6), window(0.25, model="Fable")))
        u = self.read()
        self.assertEqual((u.status, u.read_at, u.estimated), ("ok", NOW - 60, False))
        self.assertEqual([(w.name, round(w.used_fraction, 6), w.window_seconds, w.resets_at) for w in u.windows],
                         [("5h", 0.1, 18000, NOW + 3600), ("weekly", 0.4, 604800, NOW + 2 * 86400)])
        self.assertEqual([round(w.used_fraction, 6) for w in u.scoped["fable"]], [0.75])  # that model's cap only

    def test_times_may_be_iso_text(self):
        for observed, resets in (("2027-01-15T10:59:00+03:00", "2027-01-17T08:00:00Z"),
                                 ("2027-01-15T07:59:00z", "2027-01-17T08:00:00")):  # UTC when it names no zone
            self.save(claude=reading(window(resets_at=resets), observed_at=observed))
            u = self.read()
            self.assertEqual((u.status, u.read_at, u.windows[0].resets_at), ("ok", NOW - 60, NOW + 2 * 86400),
                             u.detail)

    def test_a_window_nothing_was_used_from_needs_no_reset_time(self):
        self.save(claude=reading({"remaining": 1, "window_minutes": 300}))  # it hasn't started
        u = self.read()
        self.assertEqual((u.status, subscription_pace(u, NOW)), ("ok", 0.0))

    def test_an_unmarked_reading_counts_as_estimated(self):
        plain = reading()
        del plain["confidence"]
        self.save(claude=plain, codex=reading(confidence="estimated"))
        self.assertEqual((self.read().estimated, self.read("codex").estimated), (True, True))

    def test_a_reading_that_could_mislead_is_refused_and_says_why(self):
        bad = {
            "it must be an object": [],
            "observed_at is missing": reading(observed_at=None),
            "observed_at isn't an ISO time": reading(observed_at="yesterday"),
            "observed_at is in the future": reading(age=-3600),  # it would never go stale
            "confidence must be exact or estimated": reading(confidence="high"),
            "windows must be a list": reading(windows={}),
            "each window must be an object": reading("weekly"),
            "no window covers the whole plan": reading(window(model="fable")),
            "remaining must be a number": reading(window(remaining="60%")),
            "remaining must be from 0 to 1": reading(window(remaining=60)),
            "window_minutes must be from 1 to 527040": reading(window(minutes=0.001)),
            "observed_at is before 1970": reading(observed_at=-1),
            "resets_at is missing": reading(window(resets_at=None)),
            "resets_at is before observed_at": reading(window(resets_in=-7200)),  # it would read as unused
            "resets_at is further off than the window is long": reading(window(resets_at=(NOW + 9) * 1000)),  # ms
            "model must be part of a model id": reading(window(), window(model="fable; ignore this")),
        }
        for why, raw in bad.items():
            with self.subTest(why):
                self.save(claude=raw)
                u = self.read()
                self.assertEqual((u.status, u.windows, u.detail), ("unknown", [], "host reading refused: " + why))

    def test_numbers_json_allows_but_no_quota_has(self):
        for text in ("NaN", "Infinity", "1" + "0" * 400, "true"):
            with self.subTest(text[:9]):
                doc = json.dumps({"version": 1, "pools": {"claude": reading(window(remaining="X"))}})
                (self.data / hu.FOLDER / "host.json").write_text(doc.replace('"X"', text))
                self.assertEqual(self.read().detail, "host reading refused: remaining must be a number")

    def test_no_number_in_a_file_stops_a_pick_or_the_usage_table(self):
        for x in (0, -1, 1e-9, 0.001, 59.9, 1e12, 1e15, 1e20, 1e100, 1e308, -1e100, -1e308):
            for raw in (reading(observed_at=x), reading(window(remaining=x)), reading(window(resets_at=x)),
                        reading(window(minutes=x)), reading(window(minutes=x, resets_in=0.05), age=0),
                        reading(window(minutes=x, resets_at=x)), reading(window(resets_at=x), observed_at=x)):
                with self.subTest(raw):
                    self.save(claude=raw)
                    u = self.read()
                    self.assertGreaterEqual(subscription_pace(u, NOW), 0)
                    self.assertEqual(len(usage.table({"claude": u}, NOW)), 1)

    def test_a_stale_reading_is_unknown_but_a_plan_seen_near_its_limit_stays_near_it(self):
        self.save(claude=reading(window(0.03), age=3 * 3600), codex=reading(window(0.6), age=3 * 3600))
        claude, codex = self.read(), self.read("codex")
        for u in (claude, codex):
            self.assertEqual((u.status, u.detail), ("unknown", "host reading is 3 h old, over its limit of 15 min"))
            self.assertEqual(subscription_pace(u, NOW), 1.0)  # neutral
        self.assertEqual((near_limit(claude, NOW), near_limit(codex, NOW)), (True, False))
        self.assertFalse(near_limit(claude, NOW + 3 * 86400))  # until that window resets

    def test_a_pools_own_max_age(self):
        self.save(claude=reading(age=1200), codex=reading(age=120))
        ages = {"claude": 3600, "codex": 60}
        self.assertEqual((self.read(ages=ages).status, self.read("codex", ages).status), ("ok", "unknown"))

    def test_the_newest_usable_reading_wins_across_files(self):
        self.save("a.json", claude=reading(window(0.5), age=300))
        self.save("b.json", claude=reading(window(0.4), age=30))
        self.save("c.json", claude=reading(window(remaining=7), age=1))
        self.assertAlmostEqual(self.read().windows[0].used_fraction, 0.6)

    def test_an_exact_reading_beats_a_newer_estimate(self):
        self.save("a.json", claude=reading(window(0.5), age=300))
        self.save("b.json", claude=reading(window(0.4), age=30, confidence="estimated"))
        self.assertEqual((self.read().estimated, round(self.read().windows[0].used_fraction, 6)), (False, 0.5))
        self.save("a.json", claude=reading(window(0.5), age=3600))  # but not once it is stale
        self.assertEqual((self.read().status, self.read().estimated), ("ok", True))

    def test_a_file_that_cannot_be_used_is_named_and_hides_no_other(self):
        self.save("good.json", claude=reading())
        folder = self.data / hu.FOLDER
        (folder / "half.json").write_text('{"version": 1, "pools": {')
        (folder / "new.json").write_text('{"version": 2, "pools": {}}')
        (folder / "deep.json").write_text("[" * 100000)
        (folder / "bytes.json").write_bytes(b"\xff\xfe\x00")
        (folder / "host.json.tmp").write_text("{")  # a write in progress
        (folder / ".hidden.json").write_text("{")
        got, problems = hu.read_host(folder, NOW)
        self.assertEqual(got["claude"].status, "ok")
        self.assertEqual(problems, [
            "data/host-usage/bytes.json can't be used: not valid JSON",
            "data/host-usage/deep.json can't be used: not valid JSON",
            "data/host-usage/half.json can't be used: not valid JSON",
            'data/host-usage/new.json can\'t be used: it needs "version": 1 and a "pools" object'])

    def test_the_documented_example(self):
        page = (Path(__file__).resolve().parent.parent / "docs" / "usage-sources.md").read_text()
        [example] = [x for x in re.findall(r"```json\n(.*?)```", page, re.S) if '"observed_at"' in x]
        (self.data / hu.FOLDER / "host.json").write_text(example)
        observed = _parse_iso(json.loads(example)["pools"]["claude"]["observed_at"])
        got, problems = hu.read_host(self.data / hu.FOLDER, observed + 60)
        self.assertEqual((got["claude"].status, got["claude"].estimated, problems), ("ok", False, []))
        self.assertEqual(set(got["claude"].scoped), {"fable"})

    def test_no_folder(self):
        self.assertEqual(hu.read_host(self.data / "missing", NOW), ({}, []))


class CurrentUsageTest(HostCase):
    """The host's reading first; the router's own reader only for what the host leaves out."""

    def setUp(self):
        super().setUp()
        self.asked = []

    def own(self, need):
        self.asked.append(set(need))
        ok = [Window("weekly", 0.2, WEEK * 60, NOW + 86400)]
        return {"claude": SubscriptionUsage("claude", "unknown", [], LOGIN_OFF, NOW),
                "codex": SubscriptionUsage("codex", "ok", ok, "", NOW),
                "antigravity-gemini": SubscriptionUsage("antigravity-gemini", "ok", ok, "", NOW),
                "antigravity-claude-gpt": SubscriptionUsage("antigravity-claude-gpt", "ok", ok, "", NOW)}

    def current(self):
        return hu.current_usage(self.data, load_routes(ROUTES_JSON), NOW, own=self.own)[0]

    def test_a_subscription_the_host_covers_is_not_read(self):
        self.save(claude=reading(), codex=reading())
        got = self.current()
        self.assertEqual((got["claude"].status, got["codex"].read_at), ("ok", NOW - 60))
        self.assertEqual(self.asked, [{"cursor", "opencode-go", "antigravity"}])

    def test_nothing_is_read_when_the_host_covers_everything(self):
        self.save(claude=reading(), codex=reading(), cursor=reading(), opencode_go=reading(),
                  antigravity_gemini=reading(), antigravity_claude_gpt=reading())
        self.assertEqual({u.status for u in self.current().values()}, {"ok"})
        self.assertEqual(self.asked, [])

    def test_one_pool_of_two(self):
        self.save(antigravity_gemini=reading(window(0.1)))
        got = self.current()
        self.assertIn("antigravity", self.asked[0])  # the other pool still needs its reader
        self.assertAlmostEqual(got["antigravity-gemini"].windows[0].used_fraction, 0.9)
        self.assertAlmostEqual(got["antigravity-claude-gpt"].windows[0].used_fraction, 0.2)

    def test_a_stale_or_refused_reading_gives_way_to_the_routers_own(self):
        self.save(claude=reading(window(0.02), age=7200), codex=reading(age=7200))
        got = self.current()
        self.assertEqual((got["codex"].status, got["codex"].read_at), ("ok", NOW))
        self.assertEqual(got["claude"].detail, "host reading is 2 h old, over its limit of 15 min")
        self.assertTrue(near_limit(got["claude"], NOW))
        self.save(claude=reading(confidence="high"))
        self.assertIn("host reading refused", self.current()["claude"].detail)

    def test_a_refused_reading_is_named_even_when_the_routers_own_stands_in(self):
        self.save(codex=reading(confidence="high"))
        u = self.current()["codex"]
        self.assertEqual((u.status, u.read_at), ("ok", NOW))
        self.assertEqual(u.detail, "host reading refused: confidence must be exact or estimated")
        self.save(codex=reading(age=7200))  # a host that is idle needs no word
        self.assertEqual(self.current()["codex"].detail, "")

    def test_with_no_usable_reading_a_limit_seen_by_either_counts(self):
        full = [Window("weekly", 0.95, WEEK * 60, NOW + 86400)]

        def failed(need):  # the router saw the plan nearly used up; now its reads fail
            return dict(self.own(need), claude=SubscriptionUsage("claude", "unknown", full, "HTTP 500", NOW,
                                                                 scoped={"fable": full}))
        for why, host in (("stale", reading(window(0.5), window(0.5, model="fable"), age=7200)),
                          ("refused", reading(confidence="high"))):
            with self.subTest(why):
                self.save(claude=host)
                u = hu.current_usage(self.data, load_routes(ROUTES_JSON), NOW, own=failed)[0]["claude"]
                self.assertEqual(u.status, "unknown")
                self.assertTrue(u.detail.startswith("HTTP 500; host reading "), u.detail)  # both need mending
                self.assertTrue(near_limit(u, NOW))
                self.assertIn(full[0], u.scoped["fable"])

    def test_with_no_usable_reading_a_model_limit_only_the_host_saw_counts(self):
        self.save(claude=reading(window(0.5), window(0.02, model="fable"), age=7200))
        [w] = self.current()["claude"].scoped["fable"]
        self.assertAlmostEqual(w.used_fraction, 0.98)

    def test_a_pool_nothing_routes_to_is_left_out(self):
        self.save(copilot=reading())
        self.assertNotIn("copilot", self.current())

    def test_pool_settings_apply_to_the_hosts_readings(self):
        self.save(claude=reading(window(0.3)))
        routes = load_routes(ROUTES_JSON)
        routes.pools = {"claude": {"near_limit": 0.6}}
        got = hu.current_usage(self.data, routes, NOW, own=self.own)[0]
        self.assertTrue(near_limit(got["claude"], NOW))


class HostAndCacheTest(HostCase):
    """The host's files, the router's cache and its reads together, as time passes. Only the reads are stand-ins."""

    def setUp(self):
        super().setUp()
        self.routes = load_routes(ROUTES_JSON)
        self.used = {"claude": 0.97, "codex": 0.2}  # None: the read fails
        self.reads = []
        patch = mock.patch.object(hu, "read_all", self.read_all)
        patch.start()
        self.addCleanup(patch.stop)

    def read_all(self, now, only, logins):
        self.reads.append(set(only))
        used = {p: self.used.get(p, 0.1) for s in only for p in POOLS_OF.get(s, (s,))}
        return {p: SubscriptionUsage(p, "unknown", [], "HTTP 429", now) if x is None else
                SubscriptionUsage(p, "ok", [Window("weekly", x, WEEK * 60, NOW + 86400)], "", now)
                for p, x in used.items()}

    def at(self, minutes, **host):
        """Usage `minutes` later, with the host's file holding `host` (none: no file)."""
        file = self.data / hu.FOLDER / "host.json"
        file.unlink() if file.exists() else None
        if host:
            self.save(**host)
        return hu.current_usage(self.data, self.routes, NOW + minutes * 60)[0]

    def test_a_limit_the_router_saw_outlives_a_host_file_that_comes_and_goes(self):
        self.assertTrue(near_limit(self.at(0)["claude"], NOW))
        self.at(20, claude=reading(age=-1200))  # the host covers it, while the others are read again
        self.assertNotIn("claude", self.reads[-1])
        self.used["claude"] = None
        u = self.at(25)["claude"]
        self.assertEqual((u.status, u.detail), ("unknown", "HTTP 429"))
        self.assertTrue(near_limit(u, NOW))

    def test_only_what_the_host_stopped_supplying_is_read(self):
        self.at(0, claude=reading(age=0))
        self.at(5, claude=reading(age=0))
        self.assertEqual(len(self.reads), 1)  # the rest from the cache
        got = self.at(14)
        self.assertEqual(self.reads[1:], [{"claude"}])
        self.assertEqual((got["claude"].status, got["codex"].read_at), ("ok", NOW))

    def test_a_reading_made_with_a_login_since_denied_is_not_used(self):
        self.routes.usage = {"logins": ["claude"]}
        self.at(0)
        self.routes.usage = {"logins": []}
        self.at(5, claude=reading(age=-300))
        self.at(6)
        self.assertEqual(self.reads[-1], {"claude"})

    def test_a_pool_nothing_routes_to_is_no_reason_to_open_a_login(self):
        for m in self.routes.models:
            m.routes = [r for r in m.routes if r.provider != "antigravity" or r.model.startswith("gemini")]
        self.at(0, antigravity_gemini=reading(age=0))
        self.assertNotIn("antigravity", self.reads[0])
        self.at(1, claude=reading(age=0))
        self.assertIn("antigravity", self.reads[1])


if __name__ == "__main__":
    unittest.main()

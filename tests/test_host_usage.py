import json
import re
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

import usage
from mrouter import host_usage as hu
from mrouter.pace import SubscriptionUsage, Window, about, doubt, near_limit, subscription_pace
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
        [u] = got[pool]
        return u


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

    def test_every_files_reading_is_given(self):
        self.save("a.json", claude=reading(window(0.5)))
        self.save("b.json", claude=reading(window(0.4)), codex=reading(confidence="high"))
        got, _ = hu.read_host(self.data / hu.FOLDER, NOW)
        self.assertEqual({pool: [u.status for u in us] for pool, us in got.items()},
                         {"claude": ["ok", "ok"], "codex": ["unknown"]})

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
        self.assertEqual([u.status for u in got["claude"]], ["ok"])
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
        [claude] = got["claude"]
        self.assertEqual((claude.status, claude.estimated, problems), ("ok", False, []))
        self.assertEqual(set(claude.scoped), {"fable"})

    def test_no_folder(self):
        self.assertEqual(hu.read_host(self.data / "missing", NOW), ({}, []))


class CurrentUsageTest(HostCase):
    """The host's readings and the router's own, as one picture of each plan."""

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

    def test_the_hosts_reading_counts_where_the_router_has_none(self):
        self.save(claude=reading(), antigravity_gemini=reading(window(0.1)))
        got = self.current()
        self.assertEqual((got["claude"].status, got["claude"].detail), ("ok", "host reading"))  # its login is off
        self.assertAlmostEqual(got["antigravity-gemini"].windows[0].used_fraction, 0.2)  # the router's is newer
        self.assertAlmostEqual(got["antigravity-claude-gpt"].windows[0].used_fraction, 0.2)

    def both(self, own, host, own_age=0, **more):
        """Codex usage from the router's own reading of `own` ({window name: used}) and the host's of `host`."""
        minutes = {"5h": 300, "weekly": WEEK}
        u = SubscriptionUsage("codex", "ok", [Window(k, v, minutes[k] * 60, NOW + 3600) for k, v in own.items()], "",
                              NOW, observed_at=NOW - own_age, scoped=more.pop("scoped", {}))
        self.save(codex=reading(*[window(1 - v, minutes[k], 3600) for k, v in host.items()], **more))
        got = hu.current_usage(self.data, load_routes(ROUTES_JSON), NOW, own=lambda need: {"codex": u})[0]["codex"]
        return got, {w.name: round(w.used_fraction, 6) for w in got.windows}

    def test_two_usable_readings_are_one_picture_of_the_plan(self):
        day = 86400
        for what, own, host, more, want in (
                ("the newer figure counts", {"weekly": 0.2}, {"weekly": 0.4}, {"own_age": 2 * day}, {"weekly": 0.4}),
                ("also when it is lower", {"weekly": 0.95}, {"weekly": 0.1}, {"own_age": 2 * day}, {"weekly": 0.1}),
                ("and when it is the router's", {"weekly": 0.3}, {"weekly": 0.1}, {}, {"weekly": 0.3}),
                ("a limit only one of them gives is kept", {"weekly": 0.95}, {"5h": 0.1}, {"own_age": 600},
                 {"5h": 0.1, "weekly": 0.95}),
                ("an estimate hides no exact figure", {"weekly": 0.95}, {"weekly": 0.4},
                 {"own_age": 600, "confidence": "estimated"}, {"weekly": 0.95}),
                ("but counts when it is higher", {"weekly": 0.2}, {"weekly": 0.95},
                 {"own_age": 2 * day, "confidence": "estimated"}, {"weekly": 0.95})):
            with self.subTest(what):
                got, used = self.both(own, host, **more)
                self.assertEqual((got.status, got.estimated, used), ("ok", False, want))

    def test_an_older_reading_that_saw_the_limit_near_is_not_lost_behind_the_routers_older_one(self):
        """Codex's own figure stands for days: a stale host reading can still be the newer of the two."""
        got, used = self.both({"weekly": 0.2}, {"weekly": 0.95}, own_age=2 * 86400, age=1200)
        self.assertEqual((got.status, used, near_limit(got, NOW)), ("ok", {"weekly": 0.95}, True))
        self.assertEqual(about(got, NOW), "host reading")  # the figure isn't 2 days old

    def test_a_limit_that_has_reset_is_not_carried_over(self):
        self.save(codex=reading(window(0.9, 300, 3600)))
        old = SubscriptionUsage("codex", "ok", [Window("weekly", 0.95, WEEK * 60, NOW - 60)], "", NOW,
                                observed_at=NOW - 86400)
        got = hu.current_usage(self.data, load_routes(ROUTES_JSON), NOW, own=lambda names: {"codex": old})[0]
        self.assertEqual([w.name for w in got["codex"].windows], ["5h"])

    def test_a_models_own_limit_survives_a_host_that_does_not_give_it(self):
        """Claude Code's status line leaves out Fable's cap."""
        cap = [Window("weekly", 0.97, WEEK * 60, NOW + 3600)]
        got, used = self.both({"weekly": 0.2}, {"weekly": 0.3}, own_age=600, scoped={"fable": cap})
        self.assertEqual((used, got.scoped), ({"weekly": 0.3}, {"fable": cap}))

    def merged(self, *host, own=None, pool="codex"):
        """The usage of `pool` from one host file for each reading in `host`, and the router's `own`."""
        for i, raw in enumerate(host):
            self.save("%d.json" % i, **{pool: raw})
        own = own or SubscriptionUsage(pool, "unknown", [], LOGIN_OFF, NOW)
        u = hu.current_usage(self.data, load_routes(ROUTES_JSON), NOW, own=lambda names: {pool: own})[0][pool]
        for f in (self.data / hu.FOLDER).iterdir():
            f.unlink()
        return u

    def codex(self, used=0.4, resets_in=86400, age=3 * 86400):
        return SubscriptionUsage("codex", "ok", [Window("weekly", used, WEEK * 60, NOW + resets_in)], "", NOW,
                                 observed_at=NOW - age)

    def test_usage_is_known_only_from_an_exact_figure_for_a_limit_still_open(self):
        """What `usage --unknown skip` goes by. Two readings that each say too little don't add up to enough."""
        log = self.codex(resets_in=-3600, age=8 * 86400)
        reset = "read 8 days ago, before its limits reset"
        old = "host reading is 20 min old, over its limit of 15 min"
        for what, host, own, why in (
                ("a log whose limits have reset, and an estimate", reading(confidence="estimated"), log, "an estimate"),
                ("and a refused reading", reading(confidence="high"), log, reset),
                ("and a stale one", reading(age=1200), log, reset + "; " + old),
                ("a status line whose only limit has reset", reading(window(0.6, 300, -300), age=600), None,
                 "read 10 min ago, before its limits reset"),
                ("a failed read, and an estimate", reading(confidence="estimated"),
                 replace(self.codex(age=3600), status="unknown", detail="HTTP 500"), "an estimate"),
                ("a log whose limits have reset, and an exact reading", reading(), log, ""),
                ("a log with an open limit, and an estimate", reading(confidence="estimated"), self.codex(), ""),
                ("a log with an open limit, and a refused reading", reading(confidence="high"), self.codex(), "")):
            with self.subTest(what):
                self.assertEqual(doubt(self.merged(host, own=own), NOW), why)

    def test_a_refused_reading_changes_no_pace(self):
        for own in (self.codex(resets_in=-3600, age=8 * 86400), self.codex()):
            u = self.merged(reading(confidence="high"), own=own)
            self.assertEqual((u.status, u.windows), ("ok", own.windows))
            self.assertEqual(subscription_pace(u, NOW), subscription_pace(own, NOW))

    def test_two_limits_of_the_same_length_both_count(self):
        month = 30 * 1440
        for limits in ((window(0.8, month), window(0.03, month)), (window(0.03, month), window(0.8, month))):
            u = self.merged(reading(*limits), pool="cursor")
            self.assertEqual((len(u.windows), near_limit(u, NOW)), (2, True))
            u = self.merged(reading(*limits), own=self.codex())
            self.assertEqual((len(u.windows), near_limit(u, NOW)), (3, True))
            u = self.merged(reading(*limits), reading(window(0.9, month), age=30, confidence="estimated"))
            self.assertEqual((len(u.windows), near_limit(u, NOW)), (2, True))  # lower than one of the exact figures

    def test_a_combined_figure_says_what_it_rests_on(self):
        estimate = dict(confidence="estimated")
        five = window(0.9, 300, 3600)
        for what, host, own, says in (
                ("the host's alone", reading(), self.codex(), "host reading"),
                ("the router's alone", reading(window(0.9), **estimate), self.codex(), "read 3 days ago"),
                ("the host's for one limit", reading(five), self.codex(), "partly host reading, read 3 days ago"),
                ("its estimate for one limit", reading(five, **estimate), self.codex(),
                 "partly host estimate, read 3 days ago"),  # not "estimated": the plan's usage is known
                ("a higher estimate", reading(window(0.2), **estimate), self.codex(), "host estimate"),
                ("an estimate alone", reading(**estimate), None, "host reading, estimated")):
            with self.subTest(what):
                self.assertEqual(about(self.merged(host, own=own), NOW), says)

    def test_several_files_add_up_like_the_routers_own_reading(self):
        def used(*host):
            u = self.merged(*host)
            return u.status, u.estimated, [round(w.used_fraction, 6) for w in u.windows]
        estimate = dict(confidence="estimated")
        self.assertEqual(used(reading(window(0.5), age=300), reading(window(0.4), age=30)), ("ok", False, [0.6]))
        self.assertEqual(used(reading(window(0.4), age=30), reading(window(0.5), age=300)), ("ok", False, [0.6]))
        both = reading(window(0.5)), reading(window(0.4), **estimate)  # seen at the same moment
        self.assertEqual((used(*both), used(*both[::-1])), (("ok", False, [0.5]),) * 2)
        # an estimate lowers no exact figure, not even a stale one, whose limit can't have come back
        self.assertEqual(used(reading(window(0.5)), reading(window(0.7), age=30, **estimate)), ("ok", False, [0.5]))
        self.assertEqual(used(reading(window(0.03), age=1200), reading(window(0.7), **estimate)), ("ok", True, [0.97]))
        self.assertEqual(used(reading(window(0.5)), reading(window(0.4), age=30, **estimate)), ("ok", False, [0.6]))
        u = self.merged(reading(window(), window(0.02, model="fable"), age=300), reading(age=30))
        self.assertAlmostEqual(u.scoped["fable"][0].used_fraction, 0.98)  # the newer file doesn't give that cap
        u = self.merged(reading(), reading(window(remaining=7)))
        self.assertEqual((u.status, u.detail),
                         ("ok", "host reading, host reading refused: remaining must be from 0 to 1"))

    def test_a_reading_dated_ahead_counts_as_the_oldest(self):
        """The computer's clock was wrong when it was taken."""
        [w] = self.merged(reading(window(0.9)), own=self.codex(0.95, age=-86400)).windows
        self.assertAlmostEqual(w.used_fraction, 0.1)

    def test_a_stale_or_refused_reading_gives_way_to_the_routers_own(self):
        self.save(claude=reading(window(0.02), age=7200), codex=reading(age=7200))
        got = self.current()
        self.assertEqual((got["codex"].status, got["codex"].detail), ("ok", ""))
        self.assertEqual(got["claude"].detail, "host reading is 2 h old, over its limit of 15 min")
        self.assertTrue(near_limit(got["claude"], NOW))
        self.save(claude=reading(confidence="high"))
        self.assertIn("host reading refused", self.current()["claude"].detail)

    def test_a_refused_reading_is_named_even_when_the_routers_own_stands_in(self):
        self.save(codex=reading(confidence="high"))
        u = self.current()["codex"]
        self.assertEqual(u.status, "ok")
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

    def read_all(self, now, only, logins, accounts):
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
        self.used["claude"] = None
        for minutes in (20, 40):  # it can't read the plan any more, and the host saw that it was topped up
            u = self.at(minutes, claude=reading(window(0.9), age=-(minutes - 5) * 60))["claude"]
            self.assertEqual((u.status, near_limit(u, NOW)), ("ok", False))
        u = self.at(45)["claude"]
        self.assertEqual((u.status, u.detail), ("unknown", "HTTP 429"))
        self.assertTrue(near_limit(u, NOW))  # all the router itself has seen

    def test_a_failed_refresh_keeps_when_a_limit_was_seen(self):
        self.at(0)
        self.used["claude"] = None
        self.save(claude=reading(window(0.9), age=600))  # older than what the router saw
        u = hu.current_usage(self.data, self.routes, NOW + 300, refresh=True)[0]["claude"]
        self.assertTrue(near_limit(u, NOW))

    def test_a_host_file_changes_nothing_about_what_is_read(self):
        """The permission alone decides which logins are opened."""
        self.at(0, claude=reading(age=0))
        self.at(5, claude=reading(age=0))
        self.at(14)
        self.assertEqual(len(self.reads), 1)
        self.assertIn("claude", self.reads[0])

    def test_a_reading_made_with_a_login_since_denied_is_not_used(self):
        self.routes.usage = {"logins": ["claude"]}
        self.at(0)
        self.routes.usage = {"logins": []}
        self.at(5, claude=reading(age=-300))
        self.at(6)
        self.assertEqual(len(self.reads), 2)  # again, without the login


if __name__ == "__main__":
    unittest.main()

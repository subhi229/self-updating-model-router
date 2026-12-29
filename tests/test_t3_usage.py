import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from mrouter import host_usage as hu
from mrouter import t3_usage as t3
from mrouter import usage_sources as us
from mrouter.pace import doubt, near_limit, subscription_pace
from mrouter.routes import load_routes

NOW = 1_800_000_000.0
DAY = 86400
WEEK = 10080
ROUTES_JSON = Path(__file__).parent / "fixtures" / "routes.json"


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def window(name, used, days=3.5, **more):
    return dict({"id": name, "kind": "weekly", "label": name, "usedPercent": used, "resetsAt": iso(NOW + days * DAY),
                 "windowDurationMins": WEEK}, **more)


class T3Case(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)

    def save(self, *windows, instance="cursor", driver="cursor", age=60, limits=(), **more):
        doc = {"instanceId": instance, "driver": driver, "enabled": True,
               "usageLimits": dict({"checkedAt": iso(NOW - age), "windows": list(windows)}, **dict(limits))}
        (self.folder / (instance + ".json")).write_text(json.dumps(dict(doc, **more)))

    def read(self, instance="cursor", pool="cursor"):
        return t3.read_t3(instance, pool, NOW, self.folder)


class ReadT3Test(T3Case):
    def test_cursor_plan_usage(self):
        self.save(window("totalPercentUsed", 15, kind="monthly"), window("autoPercentUsed", 15, kind="monthly"))
        u = self.read()
        [w] = u.windows
        self.assertEqual((u.status, u.subscription, w.name), ("ok", "cursor", "weekly"))
        self.assertAlmostEqual(subscription_pace(u, NOW), 0.3)
        self.assertEqual(u.observed_at, NOW - 60)
        self.assertEqual(u.scoped, {})  # its own models' share is the whole plan's: nothing to add

    def test_cursor_allowances_count_for_their_own_models(self):
        self.save(window("totalPercentUsed", 40), window("autoPercentUsed", 10), window("apiPercentUsed", 100))
        u = self.read()
        self.assertEqual([w.used_fraction for w in u.windows], [0.4])
        self.assertEqual({k: ws[0].used_fraction for k, ws in u.scoped.items()},
                         {"grok": 0.1, "composer": 0.1, "gpt": 1.0, "claude": 1.0, "gemini": 1.0, "muse": 1.0})

    def test_allowances_without_a_total_count_for_the_plan(self):
        self.save(window("autoPercentUsed", 10), window("apiPercentUsed", 95))
        u = self.read()
        self.assertEqual((u.status, near_limit(u, NOW), u.scoped), ("ok", True, {}))

    def test_a_cap_on_one_model_is_not_the_plans(self):
        self.save(window("seven_day", 20), window("seven_day_fable", 95), window("extra", 99, modelIds=["Sonnet-X"]),
                  instance="claude_2", driver="claudeAgent")
        u = self.read("claude_2", "claude-second")
        self.assertEqual([w.used_fraction for w in u.windows], [0.2])
        self.assertEqual(set(u.scoped), {"fable", "sonnet-x"})
        self.assertFalse(near_limit(u, NOW))

    def test_a_window_with_no_length_takes_it_from_its_kind(self):
        w = window("go_monthly", 50, days=9, kind="monthly")
        del w["windowDurationMins"]
        self.save(w)
        self.assertEqual([(x.name, x.window_seconds) for x in self.read().windows], [("monthly", 30 * DAY)])

    def test_a_window_not_started_yet_is_unused(self):
        w = window("primary", 0)
        del w["resetsAt"]
        self.save(w)
        self.assertEqual((self.read().status, subscription_pace(self.read(), NOW)), ("ok", 0.0))

    def test_windows_that_cant_be_right_are_left_out(self):
        no_reset = window("a", 50)
        del no_reset["resetsAt"]
        bad = [no_reset, window("b", 150), window("c", "50"), window("d", True), window("e", 5, days=30),
               window("f", 5, windowDurationMins=-1), window("g", 5, resetsAt="soon"), "x"]
        self.save(*bad)
        self.assertEqual((self.read().status, self.read().windows), ("unknown", []))
        self.save(window("primary", 30), *bad)
        self.assertEqual([w.used_fraction for w in self.read().windows], [0.3])

    def test_an_account_t3_cant_read_says_so(self):
        self.save(instance="codex_2", driver="codex", limits={"unavailable": {"reason": "unsupported"}})
        u = self.read("codex_2", "codex-second")
        self.assertEqual((u.status, u.subscription, u.detail), ("unknown", "codex-second", t3.NO_LIMITS))

    def test_unusable_files_are_unknown(self):
        self.assertEqual(self.read().detail, t3.NO_FILE)
        for text in ("", "[]", "{", '{"instanceId": "cursor"}', '{"instanceId": "cursor", "usageLimits": []}'):
            (self.folder / "cursor.json").write_text(text)
            self.assertEqual(self.read().status, "unknown", text)
        self.save(window("totalPercentUsed", 5), age=-3600)  # dated ahead
        self.assertEqual(self.read().status, "unknown")
        self.save(window("totalPercentUsed", 5), enabled=False)
        self.assertEqual(self.read().detail, t3.TURNED_OFF)
        self.save(window("totalPercentUsed", 5), instanceId="other")
        self.assertEqual(self.read().status, "unknown")

    def test_an_instance_name_cant_leave_the_folder(self):
        self.save(window("totalPercentUsed", 5))
        (self.folder / "sub").mkdir()
        self.assertEqual(t3.read_t3("../cursor", "x", NOW, self.folder / "sub").detail, t3.NO_FILE)

    def test_an_old_reading_stands_until_its_limits_reset(self):
        self.save(window("totalPercentUsed", 50), age=2 * DAY)
        self.assertEqual(doubt(self.read(), NOW), "")
        self.save(window("totalPercentUsed", 50, days=-1), age=2 * DAY)
        self.assertIn("before its limits reset", doubt(self.read(), NOW))


class RoutedT3Test(T3Case):
    """From routes.json to a reading, through the router's own readers."""

    def setUp(self):
        super().setUp()
        patch = mock.patch.object(t3, "CACHES", self.folder)
        patch.start()
        self.addCleanup(patch.stop)

    def usage(self, *seconds):
        routes = load_routes(ROUTES_JSON)
        astra = next(m for m in routes.models if any(r.provider == "codex" for r in m.routes))
        route = next(r for r in astra.routes if r.provider == "codex")
        for provider, pool in seconds:
            astra.routes.append(type(route)(**dict(vars(route), provider=provider, pool=pool, status="ok")))
        with tempfile.TemporaryDirectory() as d, mock.patch.object(us, "codex_session_dirs", return_value=[]):
            return hu.current_usage(Path(d), routes, NOW)[0]

    def test_cursor_and_a_second_account_are_read_from_their_own_files(self):
        self.save(window("totalPercentUsed", 15))
        self.save(window("primary", 70), instance="codex_2", driver="codex")
        got = self.usage(("codex_2", "codex-second"))
        self.assertEqual([(got[p].status, got[p].windows[0].used_fraction) for p in ("cursor", "codex-second")],
                         [("ok", 0.15), ("ok", 0.7)])
        self.assertEqual(got["codex"].status, "unknown")  # the first account's reading is its own

    def test_a_pool_over_two_instances_is_not_read_from_one_of_them(self):
        self.save(window("primary", 70), instance="codex_2", driver="codex")
        got = self.usage(("codex_2", "shared"), ("codex_3", "shared"))
        self.assertEqual((got["shared"].status, got["shared"].detail), ("unknown", "no usage reader"))


if __name__ == "__main__":
    unittest.main()

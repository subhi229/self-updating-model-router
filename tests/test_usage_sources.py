import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from mrouter import login_usage
from mrouter import usage_sources as us
from mrouter.pace import SubscriptionUsage, Window, near_limit

FIX = Path(__file__).parent / "fixtures"


def ok(name):
    return lambda now: SubscriptionUsage(name, "ok", [Window("weekly", 0.1, 100, now + 50)], "", now)


class CodexTest(unittest.TestCase):
    def test_read_codex_fixture(self):
        with tempfile.TemporaryDirectory() as d:
            day = Path(d) / "2026" / "12" / "06"
            day.mkdir(parents=True)
            shutil.copy(FIX / "codex-session.jsonl", day / "rollout-x.jsonl")
            u = us.read_codex(Path(d), time.time())
        self.assertEqual(u.status, "ok")
        self.assertEqual(len(u.windows), 1)
        self.assertEqual(u.windows[0].name, "weekly")
        self.assertAlmostEqual(u.windows[0].used_fraction, 0.21)
        self.assertEqual(u.windows[0].resets_at, 1796888678)

    def test_read_codex_none(self):
        with tempfile.TemporaryDirectory() as d:
            u = us.read_codex(Path(d), time.time())
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "no recent Codex session")

    def test_read_codex_skips_null_rate_limits(self):
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "rollout-a.jsonl"
            good = (FIX / "codex-session.jsonl").read_text().strip()
            f.write_text(good + "\n" + json.dumps({"payload": {"rate_limits": None}}) + "\n")
            u = us.read_codex(Path(d), time.time())
        self.assertEqual(u.status, "ok")

    def session(self, path, read_at, used, changed_at=None, ms=250):
        """A Codex session file whose last usage reading was taken at `read_at`, last written at `changed_at`."""
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S.", time.gmtime(read_at)) + "%03dZ" % ms
        limits = {"primary": {"used_percent": used, "window_minutes": 10080, "resets_at": read_at + 86400},
                  "secondary": None}
        lines = [json.dumps({"timestamp": stamp, "type": "event_msg",
                             "payload": {"type": "token_count", "rate_limits": limits}})]
        if changed_at:  # a later event that carries no usage
            lines.append(json.dumps({"timestamp": "x", "type": "event_msg", "payload": {"type": "turn_aborted"}}))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(lines) + "\n")
        os.utime(path, (changed_at or read_at,) * 2)

    def test_read_codex_reads_archived_sessions_too(self):
        # T3 Code moves a finished delegate's session to archived_sessions.
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            self.session(home / "sessions" / "2026" / "rollout-live.jsonl", now - 7200, 10.0)
            self.session(home / "archived_sessions" / "rollout-done.jsonl", now - 600, 40.0)
            u = us.read_codex(us.codex_session_dirs({"CODEX_HOME": d}), now)
        self.assertEqual((u.status, [w.used_fraction for w in u.windows]), ("ok", [0.40]))

    def test_read_codex_says_when_the_reading_was_taken(self):
        now = float(int(time.time()))
        with tempfile.TemporaryDirectory() as d:
            self.session(Path(d) / "rollout-a.jsonl", now - 13 * 86400, 40.0, ms=0)
            u = us.read_codex(Path(d), now)
        self.assertEqual((u.status, u.observed_at, u.read_at), ("ok", now - 13 * 86400, now))

    def test_read_codex_takes_the_newest_reading_not_the_newest_file(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            # An old session written to again, with no new reading, after a newer session's reading.
            self.session(Path(d) / "rollout-old.jsonl", now - 7200, 5.0, changed_at=now - 60)
            self.session(Path(d) / "rollout-new.jsonl", now - 600, 98.0)
            u = us.read_codex(Path(d), now)
        self.assertEqual([w.used_fraction for w in u.windows], [0.98])

    def test_read_codex_reads_a_file_whose_change_time_was_rounded_down(self):
        # Some filesystems keep whole seconds: a file can look older than the reading in it by part of a second.
        now = float(int(time.time()))
        with tempfile.TemporaryDirectory() as d:
            self.session(Path(d) / "rollout-a.jsonl", now - 600, 40.0, ms=900)  # the newest reading, in a file
            os.utime(Path(d) / "rollout-a.jsonl", (now - 600,) * 2)             # stamped with the whole second
            self.session(Path(d) / "rollout-b.jsonl", now - 600, 10.0, changed_at=now - 599.5, ms=100)
            u = us.read_codex(Path(d), now)
        self.assertEqual([w.used_fraction for w in u.windows], [0.40])

    def test_codex_session_dirs(self):
        dirs = us.codex_session_dirs({"CODEX_HOME": "/x/codex"})
        self.assertEqual(dirs, [Path("/x/codex/sessions"), Path("/x/codex/archived_sessions")])
        self.assertEqual(us.codex_session_dirs({})[0], Path.home() / ".codex" / "sessions")


class ParseIsoTest(unittest.TestCase):
    def test_fractions_of_a_second_of_any_length(self):
        # Python before 3.11 reads only 3 or 6 digits; services send 1 to 9.
        whole = us._parse_iso("2026-12-12T10:00:00Z")
        for text, frac in (("2026-12-12T10:00:00.5Z", 0.5), ("2026-12-12T13:00:00.12345+03:00", 0.12345),
                           ("2026-12-12T10:00:00.123456789Z", 0.123456), ("2026-12-12T10:00:00.250Z", 0.25)):
            self.assertAlmostEqual(us._parse_iso(text), whole + frac, places=5, msg=text)

class UnsupportedTest(unittest.TestCase):
    def test_cursor_unsupported(self):
        u = us.read_cursor(1.0)
        self.assertEqual(u.status, "unknown")
        self.assertTrue(u.detail.startswith("not supported:"))


class LoginGateTest(unittest.TestCase):
    """Reading Claude, OpenCode Go or Antigravity usage opens a saved login, so each needs the user's permission."""

    def test_without_permission_the_login_code_is_not_even_loaded(self):
        code = ("import sys, time; from mrouter import usage_sources as us\n"
                "got = us.read_all(time.time(), only=set(us.LOGIN_SUBSCRIPTIONS))\n"
                "assert {u.status for u in got.values()} == {'unknown'}, got\n"
                "assert {u.detail for u in got.values()} == {us.LOGIN_OFF}, got\n"
                "print(' '.join(sorted(got)), 'mrouter.login_usage' in sys.modules)")
        r = subprocess.run([sys.executable, "-c", code], cwd=Path(__file__).resolve().parent.parent,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.stdout.split(), ["antigravity-claude-gpt", "antigravity-gemini", "claude", "opencode-go",
                                            "False"], r.stderr)

    def test_only_the_allowed_subscriptions_get_their_reader(self):
        readers = us.default_readers(("claude",))
        self.assertIs(readers["claude"], login_usage.READERS["claude"])
        for name in ("opencode-go", "antigravity"):
            self.assertIsNot(readers[name], login_usage.READERS[name])
        self.assertEqual(set(login_usage.READERS), set(us.LOGIN_SUBSCRIPTIONS))
        self.assertEqual(set(readers), set(us.SUBSCRIPTIONS))

    def test_a_changed_permission_is_not_answered_from_the_cache(self):
        calls = []

        def reader(now, only=None):
            calls.append(only)
            return {"claude": ok("claude")(now)}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            for t, key in ((1000.0, ("claude",)), (1010.0, ("claude",)), (1020.0, ()), (1030.0, ())):
                us.cached_usage(p, t, reader=reader, only={"claude"}, key=key)
            self.assertEqual(len(calls), 2)  # read again once, when the permission went
            # A cache from a version that had no permissions holds readings made without one.
            old = json.loads(p.read_text())
            del old["key"]
            p.write_text(json.dumps(old))
            us.cached_usage(p, 1040.0, reader=reader, only={"claude"}, key=())
            self.assertEqual(len(calls), 3)


class ReadAllTest(unittest.TestCase):
    def test_read_all_only_runs_named_readers(self):
        ran = []

        def reader(name):
            def f(now):
                ran.append(name)
                return SubscriptionUsage(name, "ok", [], "", now)
            return f
        readers = {n: reader(n) for n in ("claude", "codex", "opencode-go")}
        r = us.read_all(1000.0, readers=readers, only={"codex"})
        self.assertEqual((set(r), ran), ({"codex"}, ["codex"]))

    def test_cached_usage_rereads_when_a_subscription_is_missing(self):
        calls = []

        def reader(now, only=None):
            calls.append(only)
            return {s: SubscriptionUsage(s, "ok", [], "", now) for s in (only or ("claude",))}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            self.assertEqual(set(us.cached_usage(p, 1000.0, reader=reader, only={"claude"})), {"claude"})
            self.assertEqual(set(us.cached_usage(p, 1010.0, reader=reader, only={"claude"})), {"claude"})
            self.assertEqual(len(calls), 1)  # served from the cache
            got = us.cached_usage(p, 1020.0, reader=reader, only={"claude", "codex"})
            self.assertEqual((set(got), len(calls)), ({"claude", "codex"}, 2))

    def test_cached_usage_serves_a_subscriptions_pools_from_the_cache(self):
        calls = []

        def reader(now, only=None):
            calls.append(only)
            return {p: SubscriptionUsage(p, "ok", [], "", now) for p in us.POOLS_OF["antigravity"]}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            for t in (1000.0, 1010.0):
                got = us.cached_usage(p, t, reader=reader, only={"antigravity"})
                self.assertEqual(set(got), set(us.POOLS_OF["antigravity"]))
            self.assertEqual(calls, [{"antigravity"}])  # second call served from the cache

    def test_read_all_marks_a_pool_without_a_reader_unknown(self):
        r = us.read_all(1000.0, readers={"codex": ok("codex")}, only={"codex", "codex-personal"})
        self.assertEqual(r["codex"].status, "ok")
        self.assertEqual((r["codex-personal"].status, r["codex-personal"].detail), ("unknown", "no usage reader"))

    def test_cached_usage_caches_a_pool_without_a_reader(self):
        calls = []

        def reader(now, only=None):
            calls.append(only)
            return us.read_all(now, readers={"codex": ok("codex")}, only=only)
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            for t in (1000.0, 1010.0):
                got = us.cached_usage(p, t, reader=reader, only={"codex", "codex-personal"})
                self.assertEqual(set(got), {"codex", "codex-personal"})
            self.assertEqual(len(calls), 1)  # not re-read on every pick

    def test_cached_usage_rereads_only_pools_past_their_own_max_age(self):
        calls = []

        def reader(now, only=None):
            calls.append(set(only))
            out = {"claude": SubscriptionUsage("claude", "ok", [], "", now)}
            out.update({p: SubscriptionUsage(p, "ok", [], "", now) for p in us.POOLS_OF["antigravity"]})
            return {k: v for k, v in out.items() if k in {p for s in only for p in us.POOLS_OF.get(s, (s,))}}
        only = {"claude", "antigravity"}
        ages = {"antigravity-claude-gpt": 60}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            us.cached_usage(p, 1000.0, reader=reader, only=only, max_age_by_pool=ages)
            us.cached_usage(p, 1050.0, reader=reader, only=only, max_age_by_pool=ages)
            self.assertEqual(len(calls), 1)  # within 60 s: from the cache
            got = us.cached_usage(p, 1100.0, reader=reader, only=only, max_age_by_pool=ages)
            self.assertEqual(calls[1], {"antigravity"})  # only the subscription that owns the stale pool
            self.assertEqual(got["antigravity-claude-gpt"].read_at, 1100.0)
            self.assertEqual(got["claude"].read_at, 1000.0)
            # The rest of the cache keeps its age: everything is re-read once the normal TTL has passed.
            got = us.cached_usage(p, 1000.0 + us.USAGE_TTL_S + 1, reader=reader, only=only, max_age_by_pool=ages)
            self.assertEqual(calls[2], only)

    def test_cache_keeps_scoped_limits(self):
        def reader(now, only=None):
            w = Window("weekly", 0.5, 604800, now + 1000)
            return {"claude": SubscriptionUsage("claude", "ok", [w], "", now, scoped={"fable": [w]})}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            us.cached_usage(p, 1000.0, reader=reader, only={"claude"})
            got = us.cached_usage(p, 1010.0, reader=None, only={"claude"})  # must come from the cache
            self.assertEqual(got["claude"].scoped, {"fable": [Window("weekly", 0.5, 604800, 2000.0)]})

    def test_read_all_isolates_failures(self):
        def boom(now):
            raise RuntimeError("bad")

        def slow(now):
            time.sleep(10)
        t0 = time.time()
        r = us.read_all(t0, readers={"claude": boom, "codex": slow, "cursor": ok("cursor")})
        self.assertLess(time.time() - t0, 7)
        self.assertEqual([r[k].status for k in ("claude", "codex", "cursor")],
                         ["unknown", "unknown", "ok"])

    def test_read_all_expands_antigravity_pools(self):
        def ag(now):
            return {p: ok(p)(now) for p in set(us.POOLS_OF["antigravity"])}
        r = us.read_all(1.0, readers={"antigravity": ag, "codex": ok("codex")})
        self.assertEqual(set(r), set(us.POOLS_OF["antigravity"]) | {"codex"})
        self.assertEqual({u.status for u in r.values()}, {"ok"})

    def test_failed_antigravity_reader_marks_both_pools_unknown(self):
        def boom(now):
            raise RuntimeError("bad")
        r = us.read_all(1.0, readers={"antigravity": boom})
        self.assertEqual(set(r), set(us.POOLS_OF["antigravity"]))
        self.assertEqual({u.status for u in r.values()}, {"unknown"})


class PoolSettingsTest(unittest.TestCase):
    def test_settings_set_a_pools_threshold_and_max_age(self):
        settings = {"antigravity-claude-gpt": {"near_limit": 0.6, "max_age_s": 60}, "claude": {"max_age_s": 300}}
        u = {p: ok(p)(1.0) for p in ("claude", "antigravity-claude-gpt")}
        got = us.with_pool_settings(u, settings)
        self.assertEqual((got["antigravity-claude-gpt"].near_at, got["claude"].near_at), (0.6, 0.9))
        self.assertEqual(u["antigravity-claude-gpt"].near_at, 0.9)  # the input is left alone
        self.assertEqual(us.max_ages(settings), {"antigravity-claude-gpt": 60, "claude": 300})


class CacheTest(unittest.TestCase):
    def test_cache_ttl(self):
        calls = []

        def reader(now, only):
            calls.append(now)
            return {"codex": ok("codex")(now)}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / "usage.json"
            us.cached_usage(p, 1000.0, {"codex"}, reader=reader)
            self.assertEqual(len(calls), 1)
            r = us.cached_usage(p, 1100.0, {"codex"}, reader=reader)
            self.assertEqual(len(calls), 1)
            self.assertEqual(r["codex"].status, "ok")
            us.cached_usage(p, 1100.0, {"codex"}, refresh=True, reader=reader)
            self.assertEqual(len(calls), 2)
            us.cached_usage(p, 1100.0 + us.USAGE_TTL_S + 1, {"codex"}, reader=reader)
            self.assertEqual(len(calls), 3)
            us.cached_usage(p, 1100.0, {"codex"}, reader=reader)  # the clock was set back: its age isn't known
            self.assertEqual(len(calls), 4)

    def test_a_longer_limit_for_a_pool_does_not_keep_the_routers_own_reading_longer(self):
        """`max_age_s` above 15 minutes is for readings from the host."""
        calls = []

        def reader(now, only):
            calls.append(now)
            return {"codex": ok("codex")(now)}
        with tempfile.TemporaryDirectory() as d:
            for t in (1000.0, 1000.0 + us.USAGE_TTL_S + 1):
                us.cached_usage(Path(d) / "usage.json", t, {"codex"}, reader=reader, max_age_by_pool={"codex": 7200})
        self.assertEqual(len(calls), 2)

    def test_cache_keeps_when_a_figure_was_current_and_whether_it_is_an_estimate(self):
        def reader(now, only=None):
            return {"codex": SubscriptionUsage("codex", "ok", [], "", now, estimated=True, observed_at=500.0)}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            us.cached_usage(p, 1000.0, reader=reader, only={"codex"})
            u = us.cached_usage(p, 1010.0, reader=None, only={"codex"})["codex"]  # must come from the cache
        self.assertEqual((u.observed_at, u.estimated), (500.0, True))

    def test_a_failed_save_keeps_the_last_cache(self):
        """Parallel picks read the cache while another saves it, so it is replaced whole or not at all."""
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "usage.json"
            def read(now):
                us.cached_usage(p, now, {"codex"}, refresh=True, reader=lambda now, only: {"codex": ok("codex")(now)})
            read(1000.0)
            before = p.read_text()
            with mock.patch("os.replace", side_effect=OSError("disk full")):
                read(1001.0)
            self.assertEqual(p.read_text(), before)
            self.assertEqual([f.name for f in Path(d).iterdir()], ["usage.json"])


class FailedReadTest(unittest.TestCase):
    """A read that fails resets nothing: a plan last seen near its limit is near it until that window resets."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "usage.json"
        self.full = [Window("5h", 0.99, 18000, 2500.0), Window("weekly", 0.97, 604800, 9000.0)]
        self.read(1000.0, SubscriptionUsage("claude", "ok", self.full, "", 1000.0, scoped={"fable": self.full}))

    def read(self, now, answer=None, **more):
        failed = SubscriptionUsage("claude", "unknown", [], "HTTP 429", now)
        return us.cached_usage(self.path, now, reader=lambda now, only=None: {"claude": answer or failed},
                               only={"claude"}, **more)["claude"]

    def test_the_limit_holds_through_failed_reads_until_it_resets(self):
        for now, left in ((2000.0, self.full), (3000.0, self.full[1:]), (4000.0, self.full[1:])):
            u = self.read(now)
            self.assertEqual((u.status, u.detail, u.read_at), ("unknown", "HTTP 429", now))
            self.assertEqual((u.windows, u.scoped), (left, {"fable": left}))
            self.assertTrue(near_limit(u, now))
        u = self.read(9500.0)
        self.assertEqual((u.windows, u.scoped, near_limit(u, 9500.0)), ([], {}, False))

    def test_on_every_way_a_reading_is_replaced(self):
        for why, more in (("asked for", {"refresh": True}), ("its own max age", {"max_age_by_pool": {"claude": 5}}),
                          ("its login is no longer allowed", {"key": ("codex",)})):
            with self.subTest(why):
                self.setUp()
                u = self.read(1010.0, **more)
                self.assertEqual((u.status, u.windows), ("unknown", self.full))

    def test_a_new_reading_replaces_it(self):
        fresh = SubscriptionUsage("claude", "ok", [Window("weekly", 0.01, 604800, 700000.0)], "", 2000.0)
        self.assertEqual(self.read(2000.0, fresh).windows, fresh.windows)


if __name__ == "__main__":
    unittest.main()

import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mrouter import usage_sources as us
from mrouter.pace import SubscriptionUsage, Window

FIX = Path(__file__).parent / "fixtures"


def ok(name):
    return lambda now: SubscriptionUsage(name, "ok", [Window("weekly", 0.1, 100, now + 50)], "", now)


class FakeResp:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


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


class OpenCodeTest(unittest.TestCase):
    def test_read_opencode_fixture(self):
        body = (FIX / "opencode-usage.json").read_bytes()
        seen = {}

        def opener(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            seen["url"] = req.full_url
            return FakeResp(body)
        now = 1796500000.0
        u = us.read_opencode_go(Path("/nonexistent"), now, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(u.status, "ok")
        self.assertEqual(seen["auth"], "Bearer k")
        self.assertEqual(seen["url"], "https://opencode.ai/zen/go/v1/usage")
        by = {w.name: w for w in u.windows}
        self.assertEqual(set(by), {"5h", "weekly", "monthly"})
        self.assertAlmostEqual(by["5h"].used_fraction, 0.125)
        self.assertEqual(by["5h"].window_seconds, 300 * 60)
        self.assertEqual(by["weekly"].window_seconds, 10080 * 60)
        self.assertEqual(by["monthly"].window_seconds, 43200 * 60)
        self.assertEqual(by["weekly"].resets_at, 1796860800.0)
        self.assertNotIn("k", u.detail)

    def test_opencode_unknown_without_key(self):
        u = us.read_opencode_go(Path("/nonexistent"), 1.0, key_lookup=lambda p: None)
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "no OpenCode Go API key")

    def test_opencode_rejected_key(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        u = us.read_opencode_go(Path("/x"), 1.0, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "not supported: OpenCode Go key rejected")


class OpenCodeKeyTest(unittest.TestCase):
    def test_find_key_ignores_opencode_db(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            con = sqlite3.connect(str(d / "opencode.db"))
            con.execute("CREATE TABLE credential (type TEXT, key TEXT, integration TEXT)")
            con.execute("INSERT INTO credential VALUES ('key', 'fake-db-key', 'opencode')")
            con.commit()
            con.close()
            with mock.patch.object(us, "OPENCODE_DIR", d), \
                    mock.patch.object(us, "_key_from_keychain", lambda: None), \
                    mock.patch.dict(os.environ):
                os.environ.pop("OPENCODE_API_KEY", None)
                self.assertIsNone(us.find_opencode_key(d / "settings.json"))
                (d / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "fake-auth-key"}}))
                self.assertEqual(us.find_opencode_key(d / "settings.json"), "fake-auth-key")


class ClaudeTest(unittest.TestCase):
    NOW = 1796000000.0

    def _tok(self, expires_ms=None):
        oauth = {"accessToken": "fake-token-123"}
        if expires_ms is not None:
            oauth["expiresAt"] = expires_ms
        return lambda: json.dumps({"claudeAiOauth": oauth})

    def _opener(self, data, seen=None):
        def op(req, timeout=None):
            if seen is not None:
                seen["req"], seen["timeout"] = req, timeout
            return FakeResp(json.dumps(data).encode())
        return op

    def test_claude_login_sources(self):
        login = '{"claudeAiOauth": {"accessToken": "fake-token"}}'
        with tempfile.TemporaryDirectory() as d:
            creds = Path(d) / ".credentials.json"
            boom = lambda *a, **k: (_ for _ in ()).throw(AssertionError("keychain read off macOS"))
            self.assertIsNone(us._claude_login("linux", run=boom, creds_file=creds))
            creds.write_text(login + "\n")
            self.assertEqual(us._claude_login("linux", run=boom, creds_file=creds), login)
            # macOS: the Keychain wins; when it has nothing, the file is used
            kc = lambda *a, **k: SimpleNamespace(returncode=0, stdout="keychain-login\n")
            self.assertEqual(us._claude_login("darwin", run=kc, creds_file=creds), "keychain-login")
            none = lambda *a, **k: SimpleNamespace(returncode=44, stdout="")
            self.assertEqual(us._claude_login("darwin", run=none, creds_file=creds), login)

    def test_read_claude_fixture(self):
        data = json.loads((FIX / "claude-usage.json").read_text())
        seen = {}
        u = us.read_claude(self.NOW, token_lookup=self._tok((self.NOW + 3600) * 1000),
                           opener=self._opener(data, seen))
        self.assertEqual(u.status, "ok")
        self.assertEqual([w.name for w in u.windows], ["weekly"])
        self.assertAlmostEqual(u.windows[0].used_fraction, 0.30)
        self.assertEqual(u.windows[0].window_seconds, 10080 * 60)
        self.assertEqual(u.windows[0].resets_at, us._parse_iso("2026-12-11T11:00:00.355958+00:00"))
        self.assertEqual(seen["req"].get_header("Anthropic-beta"), "oauth-2025-04-20")
        self.assertEqual(seen["timeout"], 5)
        self.assertNotIn("fake-token", u.detail)

    def test_read_claude_both_windows(self):
        data = {"five_hour": {"utilization": 12.5, "resets_at": "2026-12-06T15:00:00+00:00"},
                "seven_day": {"utilization": 40, "resets_at": "2026-12-11T11:00:00Z"},
                "seven_day_opus": {"utilization": 99, "resets_at": "2026-12-11T11:00:00Z"}}
        u = us.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
        self.assertEqual([w.name for w in u.windows], ["5h", "weekly"])
        self.assertAlmostEqual(u.windows[0].used_fraction, 0.125)
        self.assertEqual(u.windows[0].window_seconds, 300 * 60)

    def test_claude_expired_login(self):
        called = []
        u = us.read_claude(self.NOW, token_lookup=self._tok((self.NOW - 10) * 1000),
                           opener=lambda *a, **k: called.append(1))
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "login expired")
        self.assertEqual(called, [])

    def test_claude_error_detail_has_no_token(self):
        def boom(req, timeout=None):
            raise OSError("fake-token-123")
        u = us.read_claude(self.NOW, token_lookup=self._tok(), opener=boom)
        self.assertEqual(u.status, "unknown")
        self.assertNotIn("fake-token", u.detail)


class UnsupportedTest(unittest.TestCase):
    def test_antigravity_unsupported(self):
        u = us.read_antigravity(1.0)
        self.assertEqual(u.status, "unknown")
        self.assertTrue(u.detail.startswith("not supported:"))

    def test_cursor_unsupported(self):
        u = us.read_cursor(1.0)
        self.assertEqual(u.status, "unknown")
        self.assertTrue(u.detail.startswith("not supported:"))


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


class CacheTest(unittest.TestCase):
    def test_cache_ttl(self):
        calls = []

        def reader(now):
            calls.append(now)
            return {"codex": ok("codex")(now)}
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "data" / "usage.json"
            us.cached_usage(p, 1000.0, reader=reader)
            self.assertEqual(len(calls), 1)
            r = us.cached_usage(p, 1100.0, reader=reader)
            self.assertEqual(len(calls), 1)
            self.assertEqual(r["codex"].status, "ok")
            us.cached_usage(p, 1100.0, refresh=True, reader=reader)
            self.assertEqual(len(calls), 2)
            us.cached_usage(p, 1100.0 + us.USAGE_TTL_S + 1, reader=reader)
            self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()

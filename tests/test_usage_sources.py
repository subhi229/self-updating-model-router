import json
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
import urllib.error
import urllib.parse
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

    def test_a_quota_bucket_with_nanoseconds_is_read(self):
        summary = {"buckets": [{"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.75,
                                "resetTime": "2026-12-12T10:00:00.123456789Z"}]}
        windows = us._antigravity_windows(summary, 1_796_000_000)
        self.assertEqual([w.used_fraction for w in windows["antigravity-gemini"]], [0.25])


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

    def test_the_request_names_its_client(self):
        # opencode.ai answers 403 "error code: 1010" to Python's default client name
        seen = {}

        def opener(req, timeout=None):
            seen["agent"] = req.get_header("User-agent")
            return FakeResp((FIX / "opencode-usage.json").read_bytes())
        us.read_opencode_go(Path("/x"), 1796500000.0, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(seen["agent"], "model-router")

    def test_a_blocked_request_is_not_called_a_rejected_key(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)
        u = us.read_opencode_go(Path("/x"), 1.0, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "HTTP 403")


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

    def test_read_claude_model_scoped_limits(self):
        data = json.loads((FIX / "claude-usage.json").read_text())
        u = us.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
        self.assertAlmostEqual(u.windows[0].used_fraction, 0.30)  # the plan's own window is unchanged
        self.assertEqual(list(u.scoped), ["fable"])
        [w] = u.scoped["fable"]
        self.assertEqual((w.name, w.window_seconds), ("weekly", 10080 * 60))
        self.assertAlmostEqual(w.used_fraction, 0.476)  # the precise figure, as a share of Fable's own cap
        self.assertEqual(w.resets_at, us._parse_iso("2026-12-11T11:00:00.355958+00:00"))

    def test_read_claude_skips_scoped_limits_it_cannot_place(self):
        reset = "2026-12-11T11:00:00Z"
        data = {"seven_day": {"utilization": 40, "resets_at": reset}, "limits": [
            {"kind": "weekly_scoped", "group": "weekly", "percent": 10, "resets_at": reset},  # no scope key
            {"kind": "weekly_scoped", "group": "monthly", "percent": 10, "resets_at": reset, "scope_key": "x"},
            {"kind": "weekly_scoped", "group": "weekly", "resets_at": reset, "scope_key": "y"},  # no figure
            {"kind": "weekly_scoped", "group": "weekly", "percent": 10, "scope_key": "z"},  # no reset time
            {"kind": "weekly_scoped", "group": "weekly", "percent": 10, "resets_at": "soon", "scope_key": "w"},
            {"kind": "weekly_scoped", "group": "weekly", "percent": 5, "resets_at": reset, "scope_key": "Opus"}]}
        u = us.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
        self.assertEqual(u.status, "ok")  # a bad entry never costs the plan's own reading
        self.assertEqual(list(u.scoped), ["opus"])  # keys are lowercased: they are matched to model ids
        self.assertAlmostEqual(u.scoped["opus"][0].used_fraction, 0.05)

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


AG_POOLS = {"antigravity-gemini", "antigravity-claude-gpt"}
AG_SUMMARY_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"


def never_called(*a, **k):
    raise AssertionError("no network call expected")


class AntigravityTest(unittest.TestCase):
    NOW = us._parse_iso("2026-12-09T19:09:00Z")

    def _read(self, body, token=("fake-tok", "fake-proj", "consumer"), seen=None):
        def opener(req, timeout=None):
            if seen is not None:
                seen.append(req)
            return FakeResp(body if isinstance(body, bytes) else json.dumps(body).encode())
        return us.read_antigravity(self.NOW, token_lookup=lambda now: token, opener=opener)

    def test_fixture_splits_gemini_and_claude_gpt_pools(self):
        seen = []
        r = self._read((FIX / "antigravity-quota-summary.json").read_bytes(), seen=seen)
        self.assertEqual(set(r), AG_POOLS)
        self.assertEqual({u.status for u in r.values()}, {"ok"})
        gem = {w.name: w for w in r["antigravity-gemini"].windows}
        self.assertAlmostEqual(gem["5h"].used_fraction, 0.6, places=6)
        self.assertEqual(gem["5h"].window_seconds, 300 * 60)
        self.assertEqual(gem["5h"].resets_at, us._parse_iso("2026-12-09T22:30:00Z"))
        self.assertAlmostEqual(gem["weekly"].used_fraction, 0.25, places=6)
        self.assertEqual(gem["weekly"].window_seconds, 10080 * 60)
        third = {w.name: w for w in r["antigravity-claude-gpt"].windows}
        self.assertAlmostEqual(third["weekly"].used_fraction, 0.05, places=6)
        self.assertEqual(third["weekly"].resets_at, us._parse_iso("2026-12-12T10:00:00Z"))
        self.assertEqual(third["5h"].resets_at, self.NOW + 300 * 60)  # not started: no reset time sent
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0].full_url, AG_SUMMARY_URL)
        self.assertEqual(seen[0].get_header("Authorization"), "Bearer fake-tok")
        self.assertEqual(json.loads(seen[0].data), {"project": "fake-proj"})

    def test_non_consumer_account_uses_prod_endpoint(self):
        seen = []
        self._read({"groups": []}, token=("t", None, "business"), seen=seen)
        self.assertEqual(seen[0].full_url,
                         "https://cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary")
        self.assertEqual(json.loads(seen[0].data), {})

    def test_top_level_buckets_without_groups(self):
        r = self._read({"buckets": [{"bucketId": "3p-weekly", "window": "weekly", "remainingFraction": 0.25,
                                     "resetTime": "2026-12-13T14:06:07Z"}]})
        self.assertEqual(r["antigravity-claude-gpt"].status, "ok")
        self.assertAlmostEqual(r["antigravity-claude-gpt"].windows[0].used_fraction, 0.75)
        self.assertEqual(r["antigravity-gemini"].status, "unknown")

    def test_disabled_unknown_and_incomplete_buckets_skipped(self):
        r = self._read({"groups": [{"buckets": [
            {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5,
             "resetTime": "2026-12-09T22:00:00Z", "disabled": True},
            {"bucketId": "gemini-daily", "window": "daily", "remainingFraction": 0.5},
            {"bucketId": "gemini-weekly", "window": "weekly"},
            {"bucketId": "image-5h", "window": "5h", "remainingFraction": 0.1}]}]})
        for pool in AG_POOLS:
            self.assertEqual((r[pool].status, r[pool].detail), ("unknown", "no quota data for this pool"))

    def test_no_signin(self):
        r = us.read_antigravity(self.NOW, token_lookup=lambda now: None, opener=never_called)
        for pool in AG_POOLS:
            self.assertEqual((r[pool].status, r[pool].detail), ("unknown", "no Antigravity sign-in"))

    def test_rejected_signin(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        r = us.read_antigravity(self.NOW, token_lookup=lambda now: ("t", None, "consumer"), opener=opener)
        for pool in AG_POOLS:
            self.assertEqual((r[pool].status, r[pool].detail), ("unknown", "Antigravity sign-in rejected"))

    def test_error_detail_has_no_token(self):
        def opener(req, timeout=None):
            raise OSError("fake-tok")
        r = us.read_antigravity(self.NOW, token_lookup=lambda now: ("fake-tok", None, "consumer"), opener=opener)
        for pool in AG_POOLS:
            self.assertEqual(r[pool].status, "unknown")
            self.assertNotIn("fake-tok", r[pool].detail)


class AntigravityTokenTest(unittest.TestCase):
    NOW = us._parse_iso("2026-12-09T19:00:00Z")

    def _profile(self, d, cli_expiry=None, acp=True):
        p = Path(d) / "antigravity-acp"
        p.mkdir()
        if cli_expiry:
            (p / "antigravity-oauth-token").write_text(json.dumps(
                {"token": {"access_token": "cli-tok", "refresh_token": "r", "expiry": cli_expiry},
                 "auth_method": "consumer"}))
        if acp:
            (p / "acp_token.json").write_text(json.dumps(
                {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt", "project_id": "proj"}))
        return p

    def test_unexpired_cli_token_needs_no_network(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._profile(d, cli_expiry="2026-12-09T22:48:30.871333+03:00")  # 19:48Z
            self.assertEqual(us.find_antigravity_token(p, self.NOW, opener=never_called),
                             ("cli-tok", "proj", "consumer"))

    def test_expired_cli_token_refreshes_from_acp_token(self):
        seen = []

        def opener(req, timeout=None):
            seen.append(req)
            return FakeResp(json.dumps({"access_token": "new-tok", "expires_in": 3599}).encode())
        with tempfile.TemporaryDirectory() as d:
            p = self._profile(d, cli_expiry="2026-12-09T18:59:30Z")
            self.assertEqual(us.find_antigravity_token(p, self.NOW, opener=opener),
                             ("new-tok", "proj", "consumer"))
        self.assertEqual(seen[0].full_url, "https://oauth2.googleapis.com/token")
        form = dict(urllib.parse.parse_qsl(seen[0].data.decode()))
        self.assertEqual(form, {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt",
                                "grant_type": "refresh_token"})

    def test_no_signin_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._profile(d, acp=False)
            self.assertIsNone(us.find_antigravity_token(p, self.NOW, opener=never_called))
        self.assertIsNone(us.find_antigravity_token(None, self.NOW, opener=never_called))


class UnsupportedTest(unittest.TestCase):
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
            return {p: ok(p)(now) for p in AG_POOLS}
        r = us.read_all(1.0, readers={"antigravity": ag, "codex": ok("codex")})
        self.assertEqual(set(r), AG_POOLS | {"codex"})
        self.assertEqual({u.status for u in r.values()}, {"ok"})

    def test_failed_antigravity_reader_marks_both_pools_unknown(self):
        def boom(now):
            raise RuntimeError("bad")
        r = us.read_all(1.0, readers={"antigravity": boom})
        self.assertEqual(set(r), AG_POOLS)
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

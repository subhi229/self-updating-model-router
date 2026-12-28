import json
import os
import sqlite3
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from mrouter import login_usage as lu
from mrouter import usage_sources as us

FIX = Path(__file__).parent / "fixtures"


class FakeResp:
    def __init__(self, data):
        self.data = data

    def read(self):
        return self.data

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class OpenCodeTest(unittest.TestCase):
    def test_read_opencode_fixture(self):
        body = (FIX / "opencode-usage.json").read_bytes()
        seen = {}

        def opener(req, timeout=None):
            seen["auth"] = req.get_header("Authorization")
            seen["url"] = req.full_url
            return FakeResp(body)
        now = 1796500000.0
        u = lu.read_opencode_go(Path("/nonexistent"), now, opener=opener, key_lookup=lambda p: "k")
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
        u = lu.read_opencode_go(Path("/nonexistent"), 1.0, key_lookup=lambda p: None)
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "no OpenCode Go API key")

    def test_opencode_rejected_key(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        u = lu.read_opencode_go(Path("/x"), 1.0, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "not supported: OpenCode Go key rejected")

    def test_the_request_names_its_client(self):
        # opencode.ai answers 403 "error code: 1010" to Python's default client name
        seen = {}

        def opener(req, timeout=None):
            seen["agent"] = req.get_header("User-agent")
            return FakeResp((FIX / "opencode-usage.json").read_bytes())
        lu.read_opencode_go(Path("/x"), 1796500000.0, opener=opener, key_lookup=lambda p: "k")
        self.assertEqual(seen["agent"], "model-router")

    def test_a_blocked_request_is_not_called_a_rejected_key(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, None)
        u = lu.read_opencode_go(Path("/x"), 1.0, opener=opener, key_lookup=lambda p: "k")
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
            with mock.patch.object(lu, "OPENCODE_DIR", d), \
                    mock.patch.object(lu, "_key_from_keychain", lambda: None), \
                    mock.patch.dict(os.environ):
                os.environ.pop("OPENCODE_API_KEY", None)
                self.assertIsNone(lu.find_opencode_key(d / "settings.json"))
                (d / "auth.json").write_text(json.dumps({"opencode-go": {"type": "api", "key": "fake-auth-key"}}))
                self.assertEqual(lu.find_opencode_key(d / "settings.json"), "fake-auth-key")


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
            self.assertIsNone(lu._claude_login("linux", run=boom, creds_file=creds))
            creds.write_text(login + "\n")
            self.assertEqual(lu._claude_login("linux", run=boom, creds_file=creds), login)
            # macOS: the Keychain wins; when it has nothing, the file is used
            kc = lambda *a, **k: SimpleNamespace(returncode=0, stdout="keychain-login\n")
            self.assertEqual(lu._claude_login("darwin", run=kc, creds_file=creds), "keychain-login")
            none = lambda *a, **k: SimpleNamespace(returncode=44, stdout="")
            self.assertEqual(lu._claude_login("darwin", run=none, creds_file=creds), login)

    def test_read_claude_fixture(self):
        data = json.loads((FIX / "claude-usage.json").read_text())
        seen = {}
        u = lu.read_claude(self.NOW, token_lookup=self._tok((self.NOW + 3600) * 1000),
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
        u = lu.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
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
        u = lu.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
        self.assertEqual(u.status, "ok")  # a bad entry never costs the plan's own reading
        self.assertEqual(list(u.scoped), ["opus"])  # keys are lowercased: they are matched to model ids
        self.assertAlmostEqual(u.scoped["opus"][0].used_fraction, 0.05)

    def test_read_claude_both_windows(self):
        data = {"five_hour": {"utilization": 12.5, "resets_at": "2026-12-06T15:00:00+00:00"},
                "seven_day": {"utilization": 40, "resets_at": "2026-12-11T11:00:00Z"},
                "seven_day_opus": {"utilization": 99, "resets_at": "2026-12-11T11:00:00Z"}}
        u = lu.read_claude(self.NOW, token_lookup=self._tok(), opener=self._opener(data))
        self.assertEqual([w.name for w in u.windows], ["5h", "weekly"])
        self.assertAlmostEqual(u.windows[0].used_fraction, 0.125)
        self.assertEqual(u.windows[0].window_seconds, 300 * 60)

    def test_claude_expired_login(self):
        called = []
        u = lu.read_claude(self.NOW, token_lookup=self._tok((self.NOW - 10) * 1000),
                           opener=lambda *a, **k: called.append(1))
        self.assertEqual(u.status, "unknown")
        self.assertEqual(u.detail, "login expired")
        self.assertEqual(called, [])

    def test_claude_error_detail_has_no_token(self):
        def boom(req, timeout=None):
            raise OSError("fake-token-123")
        u = lu.read_claude(self.NOW, token_lookup=self._tok(), opener=boom)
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
        return lu.read_antigravity(self.NOW, token_lookup=lambda now: token, opener=opener)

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
        r = lu.read_antigravity(self.NOW, token_lookup=lambda now: None, opener=never_called)
        for pool in AG_POOLS:
            self.assertEqual((r[pool].status, r[pool].detail), ("unknown", "no Antigravity sign-in"))

    def test_a_quota_bucket_with_nanoseconds_is_read(self):
        summary = {"buckets": [{"bucketId": "gemini-weekly", "window": "weekly", "remainingFraction": 0.75,
                                "resetTime": "2026-12-12T10:00:00.123456789Z"}]}
        windows = lu._antigravity_windows(summary, 1_796_000_000)
        self.assertEqual([w.used_fraction for w in windows["antigravity-gemini"]], [0.25])

    def test_rejected_signin(self):
        def opener(req, timeout=None):
            raise urllib.error.HTTPError(req.full_url, 401, "no", {}, None)
        r = lu.read_antigravity(self.NOW, token_lookup=lambda now: ("t", None, "consumer"), opener=opener)
        for pool in AG_POOLS:
            self.assertEqual((r[pool].status, r[pool].detail), ("unknown", "Antigravity sign-in rejected"))

    def test_error_detail_has_no_token(self):
        def opener(req, timeout=None):
            raise OSError("fake-tok")
        r = lu.read_antigravity(self.NOW, token_lookup=lambda now: ("fake-tok", None, "consumer"), opener=opener)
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
            self.assertEqual(lu.find_antigravity_token(p, self.NOW, opener=never_called),
                             ("cli-tok", "proj", "consumer"))

    def test_expired_cli_token_refreshes_from_acp_token(self):
        seen = []

        def opener(req, timeout=None):
            seen.append(req)
            return FakeResp(json.dumps({"access_token": "new-tok", "expires_in": 3599}).encode())
        with tempfile.TemporaryDirectory() as d:
            p = self._profile(d, cli_expiry="2026-12-09T18:59:30Z")
            self.assertEqual(lu.find_antigravity_token(p, self.NOW, opener=opener),
                             ("new-tok", "proj", "consumer"))
        self.assertEqual(seen[0].full_url, "https://oauth2.googleapis.com/token")
        form = dict(urllib.parse.parse_qsl(seen[0].data.decode()))
        self.assertEqual(form, {"client_id": "cid", "client_secret": "cs", "refresh_token": "rt",
                                "grant_type": "refresh_token"})

    def test_no_signin_files(self):
        with tempfile.TemporaryDirectory() as d:
            p = self._profile(d, acp=False)
            self.assertIsNone(lu.find_antigravity_token(p, self.NOW, opener=never_called))
        self.assertIsNone(lu.find_antigravity_token(None, self.NOW, opener=never_called))


if __name__ == "__main__":
    unittest.main()

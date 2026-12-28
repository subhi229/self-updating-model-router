"""The router opens a saved login only for a subscription the user allowed. End to end: the real scripts run with a
throwaway home folder that holds a decoy login for every provider, a stand-in for macOS's `security` that records each
Keychain look-up, and a local proxy that records every host contacted."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MR = Path(__file__).resolve().parent.parent
LOGINS = {"claude": "api.anthropic.com:443", "opencode-go": "opencode.ai:443",
          "antigravity": "daily-cloudcode-pa.googleapis.com:443"}


class LoginsOffTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        base = Path(self.tmp.name)
        self.home, self.root, self.bin = base / "home", base / "root", base / "bin"
        (self.root / "data").mkdir(parents=True)
        self.bin.mkdir()
        self.keychain = base / "keychain.log"
        stub = self.bin / "security"
        stub.write_text('#!/bin/sh\necho "$@" >> "%s"\nexit 44\n' % self.keychain)
        stub.chmod(0o755)
        self.decoy(".claude/.credentials.json", {"claudeAiOauth": {"accessToken": "decoy"}})
        self.decoy(".local/share/opencode/auth.json", {"opencode-go": {"key": "decoy"}})
        self.decoy(".t3/userdata/providers/antigravity/p/antigravity-acp/antigravity-oauth-token",
                   {"token": {"access_token": "decoy", "expiry": "2099-01-01T00:00:00Z"}, "auth_method": "consumer"})
        self.contacted = contacted = []

        class Proxy(BaseHTTPRequestHandler):
            def do_CONNECT(self):
                contacted.append(self.path)
                self.send_error(502)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Proxy)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        proxy = "http://127.0.0.1:%d" % server.server_port
        drop = ("CLAUDE_CONFIG_DIR", "CODEX_HOME", "OPENCODE_API_KEY", "XDG_CONFIG_HOME", "NO_PROXY", "no_proxy")
        self.env = {k: v for k, v in os.environ.items() if k not in drop}
        self.env.update(HOME=str(self.home), PATH="%s%s%s" % (self.bin, os.pathsep, os.environ.get("PATH", "")),
                        HTTPS_PROXY=proxy, https_proxy=proxy)
        self.scores()
        self.save()

    def decoy(self, name, content):
        path = self.home / name
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps(content))

    def scores(self, days_old=0):
        data = json.loads((MR / "tests/fixtures/aa-free-sample.json").read_text())["data"]
        fetched = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - days_old * 86400))
        saved = {"tier": "free", "fetched_at": fetched, "data": data}
        (self.root / "data/aa-latest.json").write_text(json.dumps(saved))

    def save(self, **settings):
        """The test catalog (every provider has an ok route), with `settings` at its top level."""
        catalog = json.loads((MR / "tests/fixtures/routes.json").read_text())
        (self.root / "routes.json").write_text(json.dumps(dict(catalog, **settings)))

    def run_script(self, script, *args):
        r = subprocess.run([sys.executable, str(MR / script), "--root", str(self.root), *args], env=self.env,
                           capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return r.stdout

    def opened(self):
        """Every login the run touched: Keychain look-ups, then hosts a login was sent to."""
        looked_up = self.keychain.read_text().splitlines() if self.keychain.exists() else []
        return looked_up + sorted(set(self.contacted))

    def test_nothing_is_opened_unless_allowed(self):
        out = self.run_script("usage.py", "--refresh")
        self.assertEqual(self.opened(), [])
        for name in ("claude", "opencode-go", "antigravity-gemini", "antigravity-claude-gpt"):
            [line] = [x for x in out.splitlines() if x.startswith(name + " ")]
            self.assertIn("unknown", line)
            self.assertIn("setup_router.py usage", line)  # says where to turn it on

    def test_a_pick_opens_nothing_unless_allowed(self):
        out = self.run_script("pick.py", "--type", "coding", "--difficulty", "hard", "--no-auto-refresh")
        self.assertEqual(self.opened(), [])
        self.assertIn("coding/hard → ", out)  # it still picks

    def test_a_host_file_makes_usage_known_without_a_login(self):
        now = time.time()
        (self.root / "data/host-usage").mkdir()
        (self.root / "data/host-usage/host.json").write_text(json.dumps({"version": 1, "pools": {"claude": {
            "observed_at": now, "confidence": "exact",
            "windows": [{"remaining": 0.6, "window_minutes": 10080, "resets_at": now + 86400}]}}}))
        [line] = [x for x in self.run_script("usage.py", "--refresh").splitlines() if x.startswith("claude ")]
        self.assertRegex(line, r"^claude +ok .* weekly 40% .*\(host reading\)$")
        self.assertEqual(self.opened(), [])

    def test_a_score_refresh_opens_no_login(self):
        """A pick with day-old scores fetches new ones first. That takes the Artificial Analysis key and no other."""
        self.scores(days_old=2)
        self.env["AA_API_KEY"] = "decoy"
        self.run_script("pick.py", "--type", "coding", "--difficulty", "hard")
        self.assertEqual(self.opened(), ["artificialanalysis.ai:443"])

    def test_a_cache_of_an_earlier_version_is_not_used(self):
        """It holds readings made with the logins, and nothing about permission."""
        now = time.time()
        weekly = {"name": "weekly", "used_fraction": 0.5, "window_seconds": 604800, "resets_at": now + 86400}
        (self.root / "data/usage.json").write_text(json.dumps({"read_at": now, "usage": {name: {
            "subscription": name, "status": "ok", "windows": [weekly], "detail": "", "read_at": now}
            for name in ("claude", "codex", "cursor", "opencode-go", "antigravity-gemini", "antigravity-claude-gpt")}}))
        rows = self.run_script("usage.py").splitlines()
        self.assertEqual(self.opened(), [])
        self.assertEqual({x.split()[1] for x in rows}, {"unknown"}, rows)

    def test_each_subscription_is_allowed_on_its_own(self):
        for name, host in LOGINS.items():
            with self.subTest(name):
                self.keychain.unlink() if self.keychain.exists() else None
                self.contacted.clear()
                self.save(usage={"logins": [name]})
                self.run_script("usage.py", "--refresh")
                self.assertEqual(sorted(set(self.contacted)), [host])
                keychain = self.keychain.read_text() if self.keychain.exists() else ""
                self.assertEqual("Claude Code-credentials" in keychain, name == "claude" and sys.platform == "darwin")


if __name__ == "__main__":
    unittest.main()

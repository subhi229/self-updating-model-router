"""Usage readers that open a saved login or key: Claude, OpenCode Go and Antigravity. Everything in the router that
touches a provider's login is in this file, which is loaded only when routes.json allows one (`usage.logins`)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .pace import SubscriptionUsage, Window
from .routes import ANTIGRAVITY_POOLS
from .usage_sources import SOURCE_TIMEOUT_S, _parse_iso, _unknown, window_name

OPENCODE_URL = "https://opencode.ai/zen/go/v1/usage"
DEFAULT_SETTINGS = Path.home() / ".t3" / "userdata" / "settings.json"
OPENCODE_DIR = Path.home() / ".local" / "share" / "opencode"


def _key_from_auth(path: Path) -> Optional[str]:
    try:
        k = json.loads(path.read_text())["opencode-go"]["key"]
        return k.strip() if isinstance(k, str) and k.strip() else None
    except Exception:
        return None


def _key_from_settings(path: Path) -> Optional[str]:
    try:
        env = json.loads(Path(path).read_text())["providerInstances"]["opencode"]["environment"]
        for item in env:
            if item.get("name") == "OPENCODE_API_KEY" and str(item.get("value", "")).strip():
                return str(item["value"]).strip()
    except Exception:
        return None
    return None


def _key_from_keychain() -> Optional[str]:
    try:
        r = subprocess.run(["security", "find-generic-password", "-s", "opencode-go-api-key", "-w"],
                           capture_output=True, text=True, timeout=10)
        return r.stdout.strip() or None if r.returncode == 0 else None
    except Exception:
        return None


def find_opencode_key(settings_path: Path) -> Optional[str]:
    # opencode.db is not read: its `credential` table has no type/key columns to read a key from.
    steps = [
        lambda: _key_from_auth(OPENCODE_DIR / "auth.json"),
        lambda: os.environ.get("OPENCODE_API_KEY", "").strip() or None,
        lambda: _key_from_settings(settings_path),
        _key_from_keychain,
    ]
    for s in steps:
        k = s()
        if k:
            return k
    return None


def read_opencode_go(settings_path: Path, now: float, opener=urllib.request.urlopen,
                     key_lookup: Optional[Callable[[Path], Optional[str]]] = None) -> SubscriptionUsage:
    sub = "opencode-go"
    try:
        key = (key_lookup or find_opencode_key)(settings_path)
        if not key:
            return _unknown(sub, "no OpenCode Go API key", now)
        # opencode.ai refuses Python's default client name with a 403, whatever the key
        req = urllib.request.Request(OPENCODE_URL, headers={"Authorization": "Bearer " + key,
                                                            "User-Agent": "model-router"})
        with opener(req, timeout=SOURCE_TIMEOUT_S) as resp:
            usage = json.loads(resp.read())["usage"]
        wins = []
        for field, name, minutes in (("rolling", "5h", 300), ("weekly", "weekly", 10080),
                                     ("monthly", "monthly", 43200)):
            w = usage.get(field)
            if isinstance(w, dict) and "percent" in w and "resetsAt" in w:
                wins.append(Window(name, float(w["percent"]) / 100, minutes * 60,
                                   _parse_iso(w["resetsAt"])))
        if not wins:
            return _unknown(sub, "no usage windows in response", now)
        return SubscriptionUsage(sub, "ok", wins, "", now)
    except urllib.error.HTTPError as e:
        if e.code == 401:
            return _unknown(sub, "not supported: OpenCode Go key rejected", now)
        return _unknown(sub, "HTTP %d" % e.code, now)
    except Exception as e:
        return _unknown(sub, "read failed: %s" % type(e).__name__, now)


CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"


def _claude_scoped(data: dict) -> Dict[str, List[Window]]:
    """Weekly limits on some models only (`limits` entries with a `scope_key`, such as Fable's), each as a share
    of its own cap, by lowercase scope key."""
    out: Dict[str, List[Window]] = {}
    for lim in data.get("limits") or []:
        if not isinstance(lim, dict):
            continue
        key = str(lim.get("scope_key") or "").strip().lower()
        pct = lim.get("percent_precise")
        pct = pct if isinstance(pct, (int, float)) else lim.get("percent")
        if not key or lim.get("group") != "weekly" or not isinstance(pct, (int, float)):
            continue
        try:
            resets = _parse_iso(lim["resets_at"])
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
        out.setdefault(key, []).append(Window("weekly", float(pct) / 100, 10080 * 60, resets))
    return out


def _claude_credentials_file() -> Path:
    base = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(base) if base else Path.home() / ".claude") / ".credentials.json"


def _claude_login(platform: str = sys.platform, run=subprocess.run,
                  creds_file: Optional[Path] = None) -> Optional[str]:
    """Claude Code's saved login (JSON): the macOS Keychain item, else the credentials file other systems use."""
    if platform == "darwin":
        try:
            r = run(["security", "find-generic-password", "-s", "Claude Code-credentials", "-w"],
                    capture_output=True, text=True, timeout=10)
            if r.returncode == 0 and (r.stdout or "").strip():
                return r.stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            pass
    try:
        return (creds_file or _claude_credentials_file()).read_text().strip() or None
    except OSError:
        return None


def read_claude(now: float, token_lookup: Optional[Callable[[], Optional[str]]] = None,
                opener=urllib.request.urlopen) -> SubscriptionUsage:
    sub = "claude"
    try:
        raw = (token_lookup or _claude_login)()
        if not raw:
            return _unknown(sub, "no Claude login", now)
        oauth = json.loads(raw)["claudeAiOauth"]
        token = oauth["accessToken"]
        exp = oauth.get("expiresAt")
        if isinstance(exp, (int, float)) and exp / 1000.0 <= now:
            return _unknown(sub, "login expired", now)
        req = urllib.request.Request(CLAUDE_URL, headers={
            "Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20"})
        with opener(req, timeout=SOURCE_TIMEOUT_S) as resp:
            data = json.loads(resp.read())
        wins = []
        for field, name, minutes in (("five_hour", "5h", 300), ("seven_day", "weekly", 10080)):
            w = data.get(field)
            if isinstance(w, dict) and "utilization" in w and w.get("resets_at"):
                wins.append(Window(name, float(w["utilization"]) / 100, minutes * 60,
                                   _parse_iso(w["resets_at"])))
        if not wins:
            return _unknown(sub, "no usage windows in response", now)
        return SubscriptionUsage(sub, "ok", wins, "", now, scoped=_claude_scoped(data))
    except urllib.error.HTTPError as e:
        return _unknown(sub, "HTTP %d" % e.code, now)
    except Exception as e:
        return _unknown(sub, "read failed: %s" % type(e).__name__, now)


AG_PROFILES = Path.home() / ".t3" / "userdata" / "providers" / "antigravity"
AG_TOKEN_URL = "https://oauth2.googleapis.com/token"
AG_ENDPOINTS = {"consumer": "https://daily-cloudcode-pa.googleapis.com",
                "other": "https://cloudcode-pa.googleapis.com"}
AG_USER_AGENT = "antigravity/hub/2.24.0 (aidev_client; os_type=darwin; arch=arm64; cl=963137146)"
AG_BUCKET_POOLS = (("gemini-", ANTIGRAVITY_POOLS[0]), ("3p-", ANTIGRAVITY_POOLS[1]))
AG_WINDOW_MINUTES = {"5h": 300, "weekly": 10080}


def antigravity_profile_dir() -> Optional[Path]:
    """T3's newest Antigravity sign-in folder (`<profile>/antigravity-acp`)."""
    dirs = [d for d in AG_PROFILES.glob("*/antigravity-acp") if d.is_dir()]
    return max(dirs, key=lambda d: d.stat().st_mtime) if dirs else None


def _read_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def find_antigravity_token(acp_dir: Optional[Path], now: float, opener=urllib.request.urlopen):
    """(access token, project id, auth method) from T3's Antigravity sign-in, or None.
    Uses the CLI token while it is valid; otherwise refreshes with `acp_token.json`."""
    if acp_dir is None:
        return None
    cli = _read_json(acp_dir / "antigravity-oauth-token") or {}
    acp = _read_json(acp_dir / "acp_token.json") or {}
    project, method = acp.get("project_id") or None, cli.get("auth_method") or "consumer"
    token = cli.get("token") or {}
    try:
        if token.get("access_token") and _parse_iso(token["expiry"]) > now + 60:
            return token["access_token"], project, method
    except (KeyError, TypeError, ValueError):
        pass
    if not all(acp.get(k) for k in ("client_id", "client_secret", "refresh_token")):
        return None
    body = urllib.parse.urlencode({"client_id": acp["client_id"], "client_secret": acp["client_secret"],
                                   "refresh_token": acp["refresh_token"], "grant_type": "refresh_token"})
    with opener(urllib.request.Request(AG_TOKEN_URL, data=body.encode()), timeout=SOURCE_TIMEOUT_S) as resp:
        return json.loads(resp.read())["access_token"], project, method


def _antigravity_windows(summary: dict, now: float) -> Dict[str, List[Window]]:
    buckets = [b for g in summary.get("groups") or [] for b in g.get("buckets") or []]
    buckets += summary.get("buckets") or []
    out: Dict[str, List[Window]] = {p: [] for p in ANTIGRAVITY_POOLS}
    for b in buckets:
        pool = next((p for prefix, p in AG_BUCKET_POOLS if str(b.get("bucketId", "")).startswith(prefix)), None)
        minutes = AG_WINDOW_MINUTES.get(b.get("window"))
        left = b.get("remainingFraction")
        if b.get("disabled") or pool is None or minutes is None or not isinstance(left, (int, float)):
            continue
        # A window that has not started yet comes without a reset time: it would reset a full window from now.
        resets = _parse_iso(b["resetTime"]) if b.get("resetTime") else now + minutes * 60
        out[pool].append(Window(window_name(minutes), 1 - max(0.0, min(1.0, float(left))), minutes * 60, resets))
    return out


def read_antigravity(now: float, token_lookup: Optional[Callable[[float], Optional[tuple]]] = None,
                     opener=urllib.request.urlopen) -> Dict[str, SubscriptionUsage]:
    """Both Antigravity pools from one quota-summary call. Returns {pool: usage}."""
    def all_unknown(detail):
        return {p: _unknown(p, detail, now) for p in ANTIGRAVITY_POOLS}
    try:
        found = (token_lookup or (lambda t: find_antigravity_token(antigravity_profile_dir(), t, opener)))(now)
        if not found:
            return all_unknown("no Antigravity sign-in")
        token, project, method = found
        base = AG_ENDPOINTS["consumer" if method == "consumer" else "other"]
        req = urllib.request.Request(base + "/v1internal:retrieveUserQuotaSummary",
                                     data=json.dumps({"project": project} if project else {}).encode(),
                                     headers={"Authorization": "Bearer " + token, "User-Agent": AG_USER_AGENT,
                                              "Content-Type": "application/json"})
        with opener(req, timeout=SOURCE_TIMEOUT_S) as resp:
            windows = _antigravity_windows(json.loads(resp.read()), now)
        return {p: SubscriptionUsage(p, "ok", w, "", now) if w else _unknown(p, "no quota data for this pool", now)
                for p, w in windows.items()}
    except urllib.error.HTTPError as e:
        return all_unknown("Antigravity sign-in rejected" if e.code in (401, 403) else "HTTP %d" % e.code)
    except Exception as e:
        return all_unknown("read failed: %s" % type(e).__name__)


# One per LOGIN_SUBSCRIPTIONS name. `usage_sources.default_readers` uses only those the user allowed.
READERS = {
    "claude": read_claude,
    "opencode-go": lambda now: read_opencode_go(DEFAULT_SETTINGS, now),
    "antigravity": read_antigravity,
}

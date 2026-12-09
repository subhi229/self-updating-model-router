"""Readers for live subscription usage, a TTL cache, and a fault-isolating fan-out."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .pace import SubscriptionUsage, Window

SUBSCRIPTIONS = ("claude", "codex", "cursor", "opencode-go", "antigravity")
SOURCE_TIMEOUT_S = 5
USAGE_TTL_S = 900
CODEX_DAYS = 14
OPENCODE_URL = "https://opencode.ai/zen/go/v1/usage"
DEFAULT_SESSIONS = Path.home() / ".codex" / "sessions"
DEFAULT_SETTINGS = Path.home() / ".t3" / "userdata" / "settings.json"
OPENCODE_DIR = Path.home() / ".local" / "share" / "opencode"


def window_name(minutes: int) -> str:
    if minutes == 300:
        return "5h"
    if minutes == 10080:
        return "weekly"
    if 40320 <= minutes <= 44640:
        return "monthly"
    return "%dm" % minutes


def _unknown(sub: str, detail: str, now: float) -> SubscriptionUsage:
    return SubscriptionUsage(sub, "unknown", [], detail, now)


def _find_rate_limits(obj):
    if isinstance(obj, dict):
        if "rate_limits" in obj:
            return obj["rate_limits"]
        for v in obj.values():
            r = _find_rate_limits(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find_rate_limits(v)
            if r is not None:
                return r
    return None


def _codex_windows(rl: dict) -> List[Window]:
    out = []
    for key in ("primary", "secondary"):
        p = rl.get(key)
        if not isinstance(p, dict):
            continue
        try:
            minutes = int(p["window_minutes"])
            out.append(Window(window_name(minutes), float(p["used_percent"]) / 100,
                              minutes * 60, float(p["resets_at"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def read_codex(sessions_dir: Path, now: float) -> SubscriptionUsage:
    cutoff = now - CODEX_DAYS * 86400
    files = []
    for f in Path(sessions_dir).rglob("*.jsonl"):
        try:
            m = f.stat().st_mtime
        except OSError:
            continue
        if m >= cutoff:
            files.append((m, f))
    for _, f in sorted(files, key=lambda t: t[0], reverse=True):
        try:
            lines = f.read_text(errors="replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                rl = _find_rate_limits(json.loads(line))
            except ValueError:
                continue
            if not isinstance(rl, dict):
                continue
            wins = _codex_windows(rl)
            if wins:
                return SubscriptionUsage("codex", "ok", wins, "", now)
    return _unknown("codex", "no recent Codex session", now)


def _parse_iso(s: str) -> float:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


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
        req = urllib.request.Request(OPENCODE_URL, headers={"Authorization": "Bearer " + key})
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
        if e.code in (401, 403):
            return _unknown(sub, "not supported: OpenCode Go key rejected", now)
        return _unknown(sub, "HTTP %d" % e.code, now)
    except Exception as e:
        return _unknown(sub, "read failed: %s" % type(e).__name__, now)


CLAUDE_URL = "https://api.anthropic.com/api/oauth/usage"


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
        return SubscriptionUsage(sub, "ok", wins, "", now)
    except urllib.error.HTTPError as e:
        return _unknown(sub, "HTTP %d" % e.code, now)
    except Exception as e:
        return _unknown(sub, "read failed: %s" % type(e).__name__, now)


def read_antigravity(now: float) -> SubscriptionUsage:
    return _unknown("antigravity", "not supported: no quota source", now)


def read_cursor(now: float) -> SubscriptionUsage:
    return _unknown("cursor", "not supported: needs Cursor token", now)


def _default_readers() -> Dict[str, Callable[[float], SubscriptionUsage]]:
    return {
        "claude": read_claude,
        "codex": lambda now: read_codex(DEFAULT_SESSIONS, now),
        "cursor": read_cursor,
        "opencode-go": lambda now: read_opencode_go(DEFAULT_SETTINGS, now),
        "antigravity": read_antigravity,
    }


def read_all(now: float, readers: Optional[Dict[str, Callable[[float], SubscriptionUsage]]] = None,
             only: Optional[Iterable[str]] = None) -> Dict[str, SubscriptionUsage]:
    """Run the readers in parallel. `only` limits them to those subscriptions, so nothing is read or sent
    for a subscription the user doesn't route to."""
    readers = readers if readers is not None else _default_readers()
    if only is not None:
        keep = set(only)
        readers = {k: v for k, v in readers.items() if k in keep}
    out: Dict[str, SubscriptionUsage] = {}
    ex = ThreadPoolExecutor(max_workers=max(1, len(readers)))
    try:
        futures = {name: ex.submit(fn, now) for name, fn in readers.items()}
        deadline = time.monotonic() + SOURCE_TIMEOUT_S
        for name, fut in futures.items():
            try:
                out[name] = fut.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeout:
                out[name] = _unknown(name, "timed out after %ds" % SOURCE_TIMEOUT_S, now)
            except Exception as e:
                out[name] = _unknown(name, "read failed: %s" % type(e).__name__, now)
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return out


def _from_dict(d: dict) -> SubscriptionUsage:
    return SubscriptionUsage(d["subscription"], d["status"],
                             [Window(**w) for w in d["windows"]], d["detail"], d["read_at"])


def cached_usage(cache_path: Path, now: float, max_age_s: int = USAGE_TTL_S,
                 refresh: bool = False, reader=read_all,
                 only: Optional[Iterable[str]] = None) -> Dict[str, SubscriptionUsage]:
    cache_path = Path(cache_path)
    only = None if only is None else set(only)
    if not refresh:
        try:
            data = json.loads(cache_path.read_text())
            fresh = 0 <= now - data["read_at"] <= max_age_s
            if fresh and (only is None or only <= set(data["usage"])):
                usage = {k: _from_dict(v) for k, v in data["usage"].items()}
                return usage if only is None else {k: v for k, v in usage.items() if k in only}
        except Exception:
            pass
    result = reader(now) if only is None else reader(now, only=only)
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(
            {"read_at": now, "usage": {k: asdict(v) for k, v in result.items()}}, indent=1))
    except OSError:
        pass
    return result

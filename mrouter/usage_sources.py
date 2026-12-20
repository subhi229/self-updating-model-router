"""Readers for live subscription usage, a TTL cache, and a fault-isolating fan-out."""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable, Dict, Iterable, List, Optional

from .pace import SubscriptionUsage, Window
from .routes import ANTIGRAVITY_POOLS

SUBSCRIPTIONS = ("claude", "codex", "cursor", "opencode-go", "antigravity")
# Usage is read and balanced per pool; a subscription with several pools lists them here.
POOLS_OF = {"antigravity": ANTIGRAVITY_POOLS}
POOLS = tuple(p for s in SUBSCRIPTIONS for p in POOLS_OF.get(s, (s,)))
SUBSCRIPTION_OF_POOL = {p: s for s in SUBSCRIPTIONS for p in POOLS_OF.get(s, (s,))}
SOURCE_TIMEOUT_S = 5
USAGE_TTL_S = 900
CODEX_DAYS = 14
OPENCODE_URL = "https://opencode.ai/zen/go/v1/usage"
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


def codex_session_dirs(env=os.environ) -> List[Path]:
    """Where Codex keeps session logs: `sessions`, and `archived_sessions`, where a finished session can be moved
    (T3 Code moves a delegate's there), under $CODEX_HOME or ~/.codex."""
    home = Path(env["CODEX_HOME"]) if env.get("CODEX_HOME") else Path.home() / ".codex"
    return [home / "sessions", home / "archived_sessions"]


def _codex_reading(f: Path, changed: float):
    """(when it was taken, windows) for the last usage reading in session file `f`, or None. A line with no
    timestamp counts as taken when the file last changed."""
    try:
        lines = f.read_text(errors="replace").splitlines()
    except OSError:
        return None
    for line in reversed(lines):
        if "rate_limits" not in line:
            continue
        try:
            event = json.loads(line)
        except ValueError:
            continue
        rl = _find_rate_limits(event)
        wins = _codex_windows(rl) if isinstance(rl, dict) else []
        if wins:
            try:
                return _parse_iso(event["timestamp"]), wins
            except (KeyError, TypeError, ValueError, AttributeError):
                return changed, wins
    return None


def read_codex(sessions_dirs, now: float) -> SubscriptionUsage:
    """The newest usage reading in the session logs of the last 14 days, from one folder or several. The newest
    reading, not the newest file: an old session written to again holds an old reading."""
    dirs = [sessions_dirs] if isinstance(sessions_dirs, (str, Path)) else list(sessions_dirs)
    cutoff = now - CODEX_DAYS * 86400
    files = []
    for d in dirs:
        for f in Path(d).rglob("*.jsonl"):
            try:
                m = f.stat().st_mtime
            except OSError:
                continue
            if m >= cutoff:
                files.append((m, f))
    best = None
    for changed, f in sorted(files, key=lambda t: t[0], reverse=True):
        if best is not None and changed + 1 < best[0]:
            # Last written before the best reading was taken, so it can't hold a newer one. The second's grace is
            # for filesystems that keep whole seconds, where a file looks older than its last line.
            break
        reading = _codex_reading(f, changed)
        if reading is not None and (best is None or reading[0] > best[0]):
            best = reading
    if best is None:
        return _unknown("codex", "no recent Codex session", now)
    return SubscriptionUsage("codex", "ok", best[1], "", now)


def _parse_iso(s: str) -> float:
    s = s.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    # Python before 3.11 reads fractions of a second only with 3 or 6 digits; services send from 1 to 9.
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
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


def read_cursor(now: float) -> SubscriptionUsage:
    return _unknown("cursor", "not supported: needs Cursor token", now)


Reader = Callable[[float], "SubscriptionUsage | Dict[str, SubscriptionUsage]"]


def _default_readers() -> Dict[str, Reader]:
    return {
        "claude": read_claude,
        "codex": lambda now: read_codex(codex_session_dirs(), now),
        "cursor": read_cursor,
        "opencode-go": lambda now: read_opencode_go(DEFAULT_SETTINGS, now),
        "antigravity": read_antigravity,
    }


def read_all(now: float, readers: Optional[Dict[str, Reader]] = None,
             only: Optional[Iterable[str]] = None) -> Dict[str, SubscriptionUsage]:
    """Run the readers in parallel; usage comes back keyed by pool (a reader returns one usage, or
    {pool: usage} for a subscription with pools). `only` limits them to those subscriptions, so nothing is
    read or sent for a subscription the user doesn't route to. A name in `only` with no reader (a second
    account's pool) comes back unknown."""
    readers = readers if readers is not None else _default_readers()
    out: Dict[str, SubscriptionUsage] = {}
    if only is not None:
        keep = set(only)
        out.update({p: _unknown(p, "no usage reader", now) for name in keep - set(readers)
                    for p in POOLS_OF.get(name, (name,))})
        readers = {k: v for k, v in readers.items() if k in keep}
    ex = ThreadPoolExecutor(max_workers=max(1, len(readers)))
    try:
        futures = {name: ex.submit(fn, now) for name, fn in readers.items()}
        deadline = time.monotonic() + SOURCE_TIMEOUT_S
        for name, fut in futures.items():
            try:
                got = fut.result(timeout=max(0.0, deadline - time.monotonic()))
                out.update(got if isinstance(got, dict) else {name: got})
            except FutureTimeout:
                out.update({p: _unknown(p, "timed out after %ds" % SOURCE_TIMEOUT_S, now)
                            for p in POOLS_OF.get(name, (name,))})
            except Exception as e:
                out.update({p: _unknown(p, "read failed: %s" % type(e).__name__, now)
                            for p in POOLS_OF.get(name, (name,))})
    finally:
        ex.shutdown(wait=False, cancel_futures=True)
    return out


def _from_dict(d: dict) -> SubscriptionUsage:
    scoped = {k: [Window(**w) for w in ws] for k, ws in (d.get("scoped") or {}).items()}
    return SubscriptionUsage(d["subscription"], d["status"],
                             [Window(**w) for w in d["windows"]], d["detail"], d["read_at"], scoped=scoped)


def with_pool_settings(usage: Dict[str, SubscriptionUsage],
                       settings: Dict[str, Dict[str, float]]) -> Dict[str, SubscriptionUsage]:
    """`usage` with each pool's `near_limit` setting from routes.json applied."""
    return {k: replace(u, near_at=float(settings[k]["near_limit"])) if "near_limit" in settings.get(k, {}) else u
            for k, u in usage.items()}


def max_ages(settings: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    """Each pool's `max_age_s` setting from routes.json: how old its cached reading may be."""
    return {p: float(s["max_age_s"]) for p, s in settings.items() if "max_age_s" in s}


def _save_cache(cache_path: Path, read_at: float, usage: Dict[str, SubscriptionUsage]) -> None:
    def plain(u):
        d = asdict(u)
        del d["near_at"]  # a routes.json setting, applied after reading
        return d
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps({"read_at": read_at, "usage": {k: plain(v) for k, v in usage.items()}},
                                         indent=1))
    except OSError:
        pass


def cached_usage(cache_path: Path, now: float, max_age_s: int = USAGE_TTL_S,
                 refresh: bool = False, reader=read_all, only: Optional[Iterable[str]] = None,
                 max_age_by_pool: Optional[Dict[str, float]] = None) -> Dict[str, SubscriptionUsage]:
    """Usage from the cache while it is under `max_age_s` old; otherwise read. A pool in `max_age_by_pool` whose
    reading is older than its own limit is re-read alone (with the rest of its subscription), so a small pool can
    be checked before every pick without re-reading the others."""
    cache_path = Path(cache_path)
    only = None if only is None else set(only)
    # `only` names subscriptions; the cache is keyed by pool.
    pools = None if only is None else {p for s in only for p in POOLS_OF.get(s, (s,))}

    def wanted(usage):
        return usage if pools is None else {k: v for k, v in usage.items() if k in pools}
    cached = None
    if not refresh:
        try:
            data = json.loads(cache_path.read_text())
            if 0 <= now - data["read_at"] <= max_age_s and (pools is None or pools <= set(data["usage"])):
                cached = data["read_at"], {k: _from_dict(v) for k, v in data["usage"].items()}
        except Exception:
            pass
    if cached is not None:
        read_at, usage = cached
        stale = {SUBSCRIPTION_OF_POOL.get(p, p) for p, age in (max_age_by_pool or {}).items()
                 if p in wanted(usage) and not 0 <= now - usage[p].read_at <= age}
        if not stale:
            return wanted(usage)
        usage.update(reader(now, only=stale))
        _save_cache(cache_path, read_at, usage)  # the rest keeps its age
        return wanted(usage)
    result = reader(now) if only is None else reader(now, only=only)
    _save_cache(cache_path, now, result)
    return result

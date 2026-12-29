"""Live subscription usage: the readers that need no login, the permission check for those that do (login_usage.py),
a TTL cache, and a fault-isolating fan-out."""
from __future__ import annotations

import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
from dataclasses import asdict, replace
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from .files import write_atomic
from .pace import SubscriptionUsage, Window, seen_at
from .routes import ANTIGRAVITY_POOLS, LOGIN_SUBSCRIPTIONS

SUBSCRIPTIONS = ("claude", "codex", "cursor", "opencode-go", "antigravity")
# Usage is read and balanced per pool; a subscription with several pools lists them here.
POOLS_OF = {"antigravity": ANTIGRAVITY_POOLS}
POOLS = tuple(p for s in SUBSCRIPTIONS for p in POOLS_OF.get(s, (s,)))
SOURCE_TIMEOUT_S = 5
USAGE_TTL_S = 900
CODEX_DAYS = 14
LOGIN_OFF = "off: needs your saved login, see setup_router.py usage"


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
    return SubscriptionUsage("codex", "ok", best[1], "", now, observed_at=best[0])


def _parse_iso(s: str) -> float:
    s = s.strip()
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    # Python before 3.11 reads fractions of a second only with 3 or 6 digits; services send from 1 to 9.
    s = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], s, count=1)
    d = datetime.fromisoformat(s)
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


Reader = Callable[[float], "SubscriptionUsage | Dict[str, SubscriptionUsage]"]


def _login_off(sub: str, now: float) -> Dict[str, SubscriptionUsage]:
    return {p: _unknown(p, LOGIN_OFF, now) for p in POOLS_OF.get(sub, (sub,))}


def default_readers(logins: Iterable[str] = (), accounts: Optional[Dict[str, str]] = None) -> Dict[str, Reader]:
    """A reader for each subscription. One that has to open a saved login is used only when `logins` (routes.json's
    `usage.logins`) names its subscription; the code that opens logins isn't loaded before then.
    `accounts` gives the T3 provider instance of each second account's pool, whose limits T3 Code may have saved."""
    from .t3_usage import read_t3
    readers: Dict[str, Reader] = {p: partial(read_t3, instance, p) for p, instance in (accounts or {}).items()}
    readers.update({"codex": lambda now: read_codex(codex_session_dirs(), now),
                    "cursor": partial(read_t3, "cursor", "cursor")})
    readers.update({s: partial(_login_off, s) for s in LOGIN_SUBSCRIPTIONS})
    allowed = [s for s in LOGIN_SUBSCRIPTIONS if s in set(logins)]
    if allowed:
        from . import login_usage
        readers.update({s: login_usage.READERS[s] for s in allowed})
    return readers


def read_all(now: float, readers: Optional[Dict[str, Reader]] = None, only: Optional[Iterable[str]] = None,
             logins: Iterable[str] = (), accounts: Optional[Dict[str, str]] = None) -> Dict[str, SubscriptionUsage]:
    """Run the readers in parallel; usage comes back keyed by pool (a reader returns one usage, or
    {pool: usage} for a subscription with pools). `only` limits them to those subscriptions, so nothing is
    read or sent for a subscription the user doesn't route to. A name in `only` with no reader comes back
    unknown. `logins` and `accounts`: see `default_readers`."""
    readers = readers if readers is not None else default_readers(logins, accounts)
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
    return SubscriptionUsage(d["subscription"], d["status"], [Window(**w) for w in d["windows"]], d["detail"],
                             d["read_at"], scoped=scoped, estimated=bool(d.get("estimated")),
                             observed_at=d.get("observed_at"))


def with_pool_settings(usage: Dict[str, SubscriptionUsage],
                       settings: Dict[str, Dict[str, float]]) -> Dict[str, SubscriptionUsage]:
    """`usage` with each pool's `near_limit` setting from routes.json applied."""
    return {k: replace(u, near_at=float(settings[k]["near_limit"])) if "near_limit" in settings.get(k, {}) else u
            for k, u in usage.items()}


def max_ages(settings: Dict[str, Dict[str, float]]) -> Dict[str, float]:
    """Each pool's `max_age_s` setting from routes.json: how old its cached reading may be."""
    return {p: float(s["max_age_s"]) for p, s in settings.items() if "max_age_s" in s}


def _save_cache(cache_path: Path, usage: Dict[str, SubscriptionUsage], key: List[str]) -> None:
    def plain(u):
        d = asdict(u)
        del d["near_at"]  # a routes.json setting, applied after reading
        return d
    try:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(cache_path, json.dumps({"key": key, "usage": {k: plain(v) for k, v in usage.items()}}, indent=1))
    except OSError:
        pass


def _load_cache(cache_path: Path) -> Tuple[Any, Dict[str, SubscriptionUsage]]:
    """(its key, usage by pool). Empty when there is no cache, or it can't be used."""
    try:
        data = json.loads(cache_path.read_text())
        return data.get("key"), {k: _from_dict(v) for k, v in data["usage"].items()}
    except Exception:
        return None, {}


def _keep_open_windows(new: Dict[str, SubscriptionUsage], last: Dict[str, SubscriptionUsage],
                       now: float) -> Dict[str, SubscriptionUsage]:
    """`new`, where a pool that couldn't be read keeps the windows `last` saw, each until it resets: a failed read
    resets nothing, so a plan seen near its limit still counts as near it. Its status stays unknown."""
    def still_open(windows: List[Window]) -> List[Window]:
        return [w for w in windows if w.resets_at > now]
    out = dict(new)
    for pool, u in new.items():
        if u.status != "ok" and not u.windows and pool in last:
            scoped = {k: ws for k, ws in ((k, still_open(ws)) for k, ws in last[pool].scoped.items()) if ws}
            out[pool] = replace(u, windows=still_open(last[pool].windows), scoped=scoped,
                                observed_at=seen_at(last[pool]))
    return out


def cached_usage(cache_path: Path, now: float, only: Iterable[str], refresh: bool = False, reader=read_all,
                 max_age_s: float = USAGE_TTL_S, max_age_by_pool: Optional[Dict[str, float]] = None,
                 key: Iterable[str] = ()) -> Dict[str, SubscriptionUsage]:
    """Usage of the subscriptions in `only`, by pool. A reading is taken from the cache while it is under `max_age_s`
    old, or under its pool's limit in `max_age_by_pool` when that is shorter; a subscription with an older one is
    read again, alone, so a small pool can be checked before every pick without re-reading the others. `key` is what
    the readings depend on (the logins allowed): one saved under another key, or before there was one, is made
    again. A pool that can't be read keeps the limits it was last seen near (`_keep_open_windows`), also when
    others were read without it in between."""
    cache_path, key, ages = Path(cache_path), list(key), max_age_by_pool or {}
    pools_of = {s: POOLS_OF.get(s, (s,)) for s in only}  # the cache is keyed by pool
    saved_key, usage = _load_cache(cache_path)
    if refresh or saved_key != key:
        # Out of date, whenever each is next asked for.
        usage = {p: replace(u, read_at=0.0, observed_at=seen_at(u)) for p, u in usage.items()}

    def current(pool: str) -> bool:
        return pool in usage and 0 <= now - usage[pool].read_at <= min(max_age_s, ages.get(pool, max_age_s))
    due = {s for s, pools in pools_of.items() if not all(map(current, pools))}
    if due:
        usage.update(_keep_open_windows(reader(now, only=due), usage, now))
        _save_cache(cache_path, usage, key)
    return {p: usage[p] for pools in pools_of.values() for p in pools if p in usage}

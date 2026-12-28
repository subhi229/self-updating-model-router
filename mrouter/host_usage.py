"""Usage that another program supplies. Anything that already knows how much of a plan is left (the host, a status
line, a script of the user's) can save it as a JSON file in data/host-usage/, and the router then needs no login for
that plan. docs/usage-sources.md has the format. A reading that could mislead a pick is refused and says why: one with
no date, dated ahead, out of range, or with times that don't fit its window."""
from __future__ import annotations

import json
import math
import re
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .pace import SubscriptionUsage, Window, age_text, seen_at
from .routes import Routes, routed_pools
from .usage_sources import (LOGIN_OFF, USAGE_TTL_S, _parse_iso, _unknown, cached_usage, max_ages, read_all,
                            window_name, with_pool_settings)

FOLDER = "host-usage"  # in data/: one file per program, named *.json
VERSION = 1
CONFIDENCE = ("exact", "estimated")  # the provider's own figure, or one the host worked out
CLOCK_SLACK_S = 120  # how far ahead of this clock a reading may be dated
RESET_SLACK = 1.1  # a month is up to 31 days, and its window is usually given as 30
LONGEST_WINDOW = 366 * 24 * 60  # minutes


def _number(raw: Dict[str, Any], name: str) -> float:
    x = raw.get(name)
    try:
        if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x):
            return float(x)
    except OverflowError:
        pass
    raise ValueError("%s must be a number" % name)


def _time(raw: Dict[str, Any], name: str) -> float:
    """Epoch seconds from ISO text (UTC when it names no zone) or a number."""
    if raw.get(name) is None:
        raise ValueError("%s is missing" % name)
    if isinstance(raw[name], str):
        try:
            t = _parse_iso(raw[name])
        except (ValueError, OverflowError):
            raise ValueError("%s isn't an ISO time" % name)
    else:
        t = _number(raw, name)
    if t < 0:
        raise ValueError("%s is before 1970" % name)
    return t


def _window(raw: Any, observed: float) -> Tuple[str, Window]:
    """(the model it limits, or "" for the whole plan; the window)."""
    if not isinstance(raw, dict):
        raise ValueError("each window must be an object")
    left, minutes = _number(raw, "remaining"), _number(raw, "window_minutes")
    if not 0 <= left <= 1:
        raise ValueError("remaining must be from 0 to 1")
    if not 1 <= minutes <= LONGEST_WINDOW:
        raise ValueError("window_minutes must be from 1 to %d" % LONGEST_WINDOW)
    seconds = minutes * 60
    if raw.get("resets_at") is None and left == 1:
        resets = observed + seconds  # nothing used yet: the window hasn't started
    else:
        resets = _time(raw, "resets_at")
    if resets < observed:
        raise ValueError("resets_at is before observed_at")
    if resets > observed + seconds * RESET_SLACK:
        raise ValueError("resets_at is further off than the window is long")
    model = raw.get("model", "")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9._-]{0,64}", model):
        raise ValueError("model must be part of a model id")
    return model.lower(), Window(window_name(round(minutes)), 1 - left, int(seconds), resets)


def _reading(pool: str, raw: Any, now: float, max_age: float) -> SubscriptionUsage:
    """The host's reading for `pool`: "ok" while it is fresh, else "unknown" with the reason. A stale one keeps its
    windows, so a plan seen near its limit still counts as near it until that window resets."""
    try:
        if not isinstance(raw, dict):
            raise ValueError("it must be an object")
        observed = _time(raw, "observed_at")
        if observed > now + CLOCK_SLACK_S:
            raise ValueError("observed_at is in the future")
        confidence = raw.get("confidence", "estimated")
        if confidence not in CONFIDENCE:
            raise ValueError("confidence must be %s" % " or ".join(CONFIDENCE))
        if not isinstance(raw.get("windows"), list):
            raise ValueError("windows must be a list")
        plan: List[Window] = []
        scoped: Dict[str, List[Window]] = {}
        for model, w in [_window(x, observed) for x in raw["windows"]]:
            (scoped.setdefault(model, []) if model else plan).append(w)
        if not plan:
            raise ValueError("no window covers the whole plan")
    except ValueError as e:
        return _unknown(pool, "host reading refused: %s" % e, now)
    age = max(0.0, now - observed)
    stale = age > max_age
    detail = "host reading is %s old, over its limit of %s" % (age_text(age), age_text(max_age)) if stale else \
        "host reading"
    return SubscriptionUsage(pool, "unknown" if stale else "ok", plan, detail, observed, scoped=scoped,
                             estimated=confidence == "estimated")


def read_host(folder: Path, now: float,
              max_age_by_pool: Optional[Dict[str, float]] = None) -> Tuple[Dict[str, SubscriptionUsage], List[str]]:
    """The best reading for each pool in `folder`'s files (a usable one, then an exact one, then the newest), and one
    line for each file that can't be used."""
    ages = max_age_by_pool or {}
    best: Dict[str, SubscriptionUsage] = {}
    problems: List[str] = []

    def rank(u: SubscriptionUsage) -> tuple:
        return u.status == "ok", u.status == "ok" and not u.estimated, bool(u.windows), u.read_at

    for path in sorted(p for p in folder.glob("*.json") if not p.name.startswith(".")):
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            problems.append("data/%s/%s can't be used: not valid JSON" % (FOLDER, path.name))
            continue
        if not (isinstance(doc, dict) and doc.get("version") == VERSION and isinstance(doc.get("pools"), dict)):
            problems.append('data/%s/%s can\'t be used: it needs "version": %d and a "pools" object'
                            % (FOLDER, path.name, VERSION))
            continue
        for pool, raw in doc["pools"].items():
            u = _reading(pool, raw, now, ages.get(pool, USAGE_TTL_S))
            if pool not in best or rank(u) > rank(best[pool]):
                best[pool] = u
    return best, problems


def _combine(host: SubscriptionUsage, own: Optional[SubscriptionUsage], now: float) -> SubscriptionUsage:
    """What the host and the router know about one pool, as one reading. A limit only one of them gives is kept
    until it resets. Where both give it, the later figure counts, except an estimate lower than an exact one: within
    a window, usage only grows. It is usable when either is, and exact when one of those is. A refused host reading
    (it has no windows) is named in any case, so its writer can mend it."""
    if own is None:
        return host
    before, after = sorted((host, own), key=seen_at)

    def join(old: List[Window], new: List[Window]) -> List[Window]:
        out = list(new)
        for w in (w for w in old if w.resets_at > now):
            same = [x for x in out if x.name == w.name]
            if not same or (after.estimated and all(w.used_fraction > x.used_fraction for x in same)):
                out = [x for x in out if x.name != w.name] + [w]
        return out
    usable = [u for u in (host, own) if u.status == "ok"]
    if usable:
        base = max(usable, key=lambda u: (not u.estimated, seen_at(u)))
        detail = base.detail if host.windows else host.detail
    else:
        base = host
        detail = host.detail if own.detail == LOGIN_OFF else "%s; %s" % (own.detail, host.detail)
    return replace(base, detail=detail, windows=join(before.windows, after.windows),
                   scoped={k: join(before.scoped.get(k, []), after.scoped.get(k, []))
                           for k in {**before.scoped, **after.scoped}},
                   observed_at=seen_at(after if after.windows else base))


def current_usage(data: Path, routes: Routes, now: float, refresh: bool = False,
                  own: Optional[Callable[[Set[str]], Dict[str, SubscriptionUsage]]] = None
                  ) -> Tuple[Dict[str, SubscriptionUsage], List[str]]:
    """The usage of each pool `routes` sends work to, and a line for each host file that can't be used. The host's
    readings add to the router's own, and never decide which login is opened: `routes.logins` alone does. `own` reads
    subscriptions (default: the router's readers, through the cache in `data`)."""
    routed = routed_pools(routes)
    ages = max_ages(routes.pools)
    host, problems = read_host(data / FOLDER, now, ages)

    def read(names: Set[str]) -> Dict[str, SubscriptionUsage]:
        return cached_usage(data / "usage.json", now, names, refresh=refresh, max_age_by_pool=ages, key=routes.logins,
                            reader=partial(read_all, logins=routes.logins))

    usage = dict((own or read)(set(routed)))
    for pool in (p for pools in routed.values() for p in pools if p in host):
        usage[pool] = _combine(host[pool], usage.get(pool), now)
    return with_pool_settings(usage, routes.pools), problems

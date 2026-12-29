"""Usage that another program supplies. Anything that already knows how much of a plan is left (the host, a status
line, a script of the user's) can save it as a JSON file in data/host-usage/, and the router then needs no login for
that plan. docs/usage-sources.md has the format. A reading that could mislead a pick is refused and says why: one with
no date, dated ahead, out of range, or with times that don't fit its window."""
from __future__ import annotations

import json
import math
import re
from functools import partial
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

from .pace import SubscriptionUsage, Window, age_text, doubt, seen_at
from .routes import Routes, account_instances, routed_pools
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


def read_host(folder: Path, now: float, max_age_by_pool: Optional[Dict[str, float]] = None
              ) -> Tuple[Dict[str, List[SubscriptionUsage]], List[str]]:
    """Each pool's readings, one for every file in `folder` that names it, and one line for each file that can't be
    used."""
    ages = max_age_by_pool or {}
    readings: Dict[str, List[SubscriptionUsage]] = {}
    problems: List[str] = []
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
            readings.setdefault(pool, []).append(_reading(pool, raw, now, ages.get(pool, USAGE_TTL_S)))
    return readings, problems


def _combine(hosts: List[SubscriptionUsage], own: Optional[SubscriptionUsage], now: float) -> SubscriptionUsage:
    """What the host's readings and the router's own say about one pool, as one reading.

    A limit only one of them gives counts until it resets. Where several give it, the latest figure counts, except an
    estimate lower than the latest exact one: within a window, usage only grows. The plan's usage is known when one
    reading makes it known by itself, usable and with a limit still open, and exact when one of those is exact."""
    def taken(u: SubscriptionUsage) -> Tuple[float, bool]:
        """Its place in time. One dated ahead (by a clock that was wrong) could be of any age, so it comes first."""
        return (seen_at(u) if seen_at(u) <= now + CLOCK_SLACK_S else 0.0), not u.estimated

    readings = sorted(hosts + ([own] if own else []), key=taken, reverse=True)  # the latest first
    used: List[SubscriptionUsage] = []  # those whose figures count

    def join(limits: Callable[[SubscriptionUsage], List[Window]]) -> List[Window]:
        given: Dict[str, List[Tuple[SubscriptionUsage, List[Window]]]] = {}  # by name; a plan can have two weekly ones
        for u in readings:
            still_open = [w for w in limits(u) if w.resets_at > now]
            for name in dict.fromkeys(w.name for w in still_open):
                given.setdefault(name, []).append((u, [w for w in still_open if w.name == name]))
        out: List[Window] = []
        for figures in given.values():
            best = figures[0]
            exact = next((f for f in figures if not f[0].estimated), best)
            if max(w.used_fraction for w in exact[1]) > max(w.used_fraction for w in best[1]):
                best = exact
            used.append(best[0])
            out += best[1]
        return sorted(out, key=lambda w: w.window_seconds)

    windows = join(lambda u: u.windows)
    scoped = {k: join(lambda u: u.scoped.get(k, [])) for k in dict.fromkeys(k for u in readings for k in u.scoped)}
    usable = [u for u in readings if u.status == "ok"]
    known = [u for u in usable if any(w.resets_at > now for w in u.windows)]
    if usable and not windows:  # every limit has reset: the latest reading still says that much
        known, windows = usable[:1], usable[0].windows
        used += known
    refused = [u.detail for u in hosts if not u.windows]  # named in any case, so its writer can mend it
    if known:
        estimated = all(u.estimated for u in known)
        guessed = [u for u in used if u.estimated and not estimated]  # beside an exact figure: usage is still known
        named = guessed or [u for u in used if u in hosts]
        note = "host estimate" if guessed else "host reading"
        notes = [note if len(named) == len(used) else "partly " + note] if named else []
        detail = ", ".join(notes + refused)
    else:
        estimated = False
        old = [doubt(u, now) for u in readings if u in hosts and u.windows][:1]
        detail = "; ".join(([doubt(own, now)] if own and own.detail != LOGIN_OFF else []) + old + refused)
    return SubscriptionUsage(readings[0].subscription, "ok" if known else "unknown", windows, detail,
                             min(map(seen_at, used), default=now), scoped={k: ws for k, ws in scoped.items() if ws},
                             estimated=estimated)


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
                            reader=partial(read_all, logins=routes.logins,
                                           accounts=account_instances(routes)))

    usage = dict((own or read)(set(routed)))
    for pool in dict.fromkeys(p for pools in routed.values() for p in pools if p in host):
        usage[pool] = _combine(host[pool], usage.get(pool), now)
    return with_pool_settings(usage, routes.pools), problems

"""Plan limits T3 Code has saved. T3 Code reads each provider's limits for its own window and keeps the last ones in
`~/.t3/caches/INSTANCE.json`, a plain file with no login in it. The router takes from there what it can't read itself:
Cursor's plan, and a second account that has its own T3 provider instance. Only `usageLimits` is used."""
from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .pace import SubscriptionUsage, Window
from .usage_sources import _parse_iso, _unknown, window_name

CACHES = Path.home() / ".t3" / "caches"
CLOCK_SLACK_S = 120  # how far ahead of this clock a reading may be dated
RESET_SLACK = 1.1  # a month is up to 31 days, and its window counts as 30
MINUTES = {"session": 300, "weekly": 10080, "monthly": 43200}  # for a window that gives its kind but no length
NO_FILE = "T3 Code has saved no limits for it"
NO_LIMITS = "T3 Code can't read this account's limits"
TURNED_OFF = "turned off in T3 Code"
# Cursor's two allowances, by part of the ids of the models that use them. `totalPercentUsed` is the whole plan.
CURSOR_ALLOWANCES = {"autoPercentUsed": ("grok", "composer"), "apiPercentUsed": ("gpt", "claude", "gemini", "muse")}
CLAUDE_MODEL_CAP = "seven_day_"  # Claude's weekly cap on one model: seven_day_fable


def _number(x: Any) -> Optional[float]:
    return float(x) if isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) else None


def _window(raw: Any, observed: float) -> Optional[Window]:
    """A saved limit, or None when it can't be right."""
    if not isinstance(raw, dict):
        return None
    used = _number(raw.get("usedPercent"))
    minutes = _number(raw.get("windowDurationMins", MINUTES.get(str(raw.get("kind")))))
    if used is None or not 0 <= used <= 100 or minutes is None or minutes < 1:
        return None
    seconds = minutes * 60
    if raw.get("resetsAt") is None and used == 0:
        resets = observed + seconds  # nothing used yet: the window hasn't started
    else:
        try:
            resets = _parse_iso(raw["resetsAt"])
        except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
            return None
    if resets > observed + seconds * RESET_SLACK:
        return None
    return Window(window_name(round(minutes)), used / 100, int(seconds), resets)


def _models(raw: Dict[str, Any], driver: str) -> Tuple[str, ...]:
    """Parts of the ids of the models a limit is for, or () when it covers the whole plan."""
    if isinstance(raw.get("modelIds"), list) and raw["modelIds"]:
        return tuple(str(m).lower() for m in raw["modelIds"])
    name = str(raw.get("id"))
    if driver == "cursor":
        return CURSOR_ALLOWANCES.get(name, ())
    if driver == "claudeAgent" and name.startswith(CLAUDE_MODEL_CAP):
        return (name[len(CLAUDE_MODEL_CAP):].lower(),)
    return ()


def read_t3(instance: str, pool: str, now: float, folder: Optional[Path] = None) -> SubscriptionUsage:
    """The limits T3 Code last saved for provider `instance`, as the usage of `pool`. They are as old as T3 Code's
    last check (`observed_at`), which it repeats every few minutes while it runs."""
    folder = CACHES if folder is None else folder
    if Path(instance).name != instance:  # a name from routes.json, never a path
        return _unknown(pool, NO_FILE, now)
    try:
        doc = json.loads((folder / (instance + ".json")).read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return _unknown(pool, NO_FILE, now)
    if not isinstance(doc, dict) or doc.get("instanceId") != instance:
        return _unknown(pool, NO_FILE, now)
    if doc.get("enabled") is False:
        return _unknown(pool, TURNED_OFF, now)
    limits = doc.get("usageLimits")
    if not isinstance(limits, dict) or not isinstance(limits.get("windows"), list):
        return _unknown(pool, NO_LIMITS, now)
    try:
        observed = _parse_iso(limits["checkedAt"])
    except (KeyError, TypeError, ValueError, AttributeError, OverflowError):
        return _unknown(pool, "T3 Code's reading has no date", now)
    if observed > now + CLOCK_SLACK_S:
        return _unknown(pool, "T3 Code's reading is dated ahead", now)
    plan: List[Window] = []
    scoped: Dict[str, List[Window]] = {}
    for raw in limits["windows"]:
        w = _window(raw, observed)
        if w is not None:
            models = _models(raw, str(doc.get("driver")))
            for model in models:
                scoped.setdefault(model, []).append(w)
            if not models:
                plan.append(w)
    if not plan:  # nothing for the plan as a whole, so each limit counts for all of it
        plan, scoped = [w for ws in scoped.values() for w in ws], {}
        plan = [w for i, w in enumerate(plan) if w not in plan[:i]]
    if not plan:
        return _unknown(pool, NO_LIMITS, now)
    # A share equal to the plan's says nothing more: Cursor plans with one allowance report it twice.
    scoped = {m: kept for m, kept in ((m, [w for w in ws if w not in plan]) for m, ws in scoped.items()) if kept}
    return SubscriptionUsage(pool, "ok", plan, "", now, scoped=scoped, observed_at=observed)

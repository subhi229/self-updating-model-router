"""Pace: how fast a subscription window is being used relative to elapsed time."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

NEAR_LIMIT = 0.90
MIN_ELAPSED = 0.05
NEUTRAL_PACE = 1.0
AGE_SHOWN_S = 3600  # an older figure is shown with its age


@dataclass
class Window:
    name: str
    used_fraction: float
    window_seconds: int
    resets_at: float


@dataclass
class SubscriptionUsage:
    subscription: str
    status: str  # "ok" | "unknown"
    windows: List[Window]
    detail: str
    read_at: float
    # Limits on some models only (Claude's Fable cap), by a lowercase key their model ids contain. Each window's
    # share is of that limit, not of the plan.
    scoped: Dict[str, List[Window]] = field(default_factory=dict)
    near_at: float = NEAR_LIMIT  # the share of a window that counts as near the limit: lower for small pools
    estimated: bool = False  # a host's own estimate rather than the provider's figure
    observed_at: Optional[float] = None  # when the figure was current, if that was before `read_at`


def effective_used(w: Window, now: float) -> float:
    return 0.0 if w.resets_at <= now else w.used_fraction


def window_pace(w: Window, now: float) -> float:
    elapsed = 1 - (w.resets_at - now) / w.window_seconds
    elapsed = min(1.0, max(0.0, elapsed))
    return effective_used(w, now) / max(elapsed, MIN_ELAPSED)


def subscription_pace(u: SubscriptionUsage, now: float) -> float:
    if u.status != "ok" or not u.windows:
        return NEUTRAL_PACE
    return max(window_pace(w, now) for w in u.windows)


def near_limit(u: SubscriptionUsage, now: float) -> bool:
    return any(effective_used(w, now) >= u.near_at for w in u.windows)


def age_text(seconds: float) -> str:
    if seconds < 60:
        return "%d s" % seconds
    if seconds < 90 * 60:
        return "%d min" % round(seconds / 60)
    return "%d h" % round(seconds / 3600) if seconds < 48 * 3600 else "%d days" % round(seconds / 86400)


def seen_at(u: SubscriptionUsage) -> float:
    """When the figures were current."""
    return u.read_at if u.observed_at is None else u.observed_at


def _age(u: SubscriptionUsage, now: float) -> float:
    return now - seen_at(u)


def doubt(u: Optional[SubscriptionUsage], now: float) -> str:
    """Why `u` doesn't tell how much of the plan is left now, or "" when it does. A figure stands while one of its
    windows is still open: at least that much is used."""
    if u is None:
        return "not read"
    if u.status != "ok":
        return u.detail or "not read"
    if u.estimated:
        return "an estimate"
    if not u.windows:
        return "no figures"
    if all(w.resets_at <= now for w in u.windows):
        return "read %s ago, before its limits reset" % age_text(_age(u, now))
    return ""


def about(u: SubscriptionUsage, now: float) -> str:
    """What to know about a reading besides its figures: where it came from, that it is an estimate, its age."""
    if u.status != "ok":
        return u.detail
    old = "read %s ago" % age_text(_age(u, now)) if _age(u, now) > AGE_SHOWN_S else ""
    return ", ".join(x for x in (u.detail, "estimated" if u.estimated else "", old) if x)

"""Pace: how fast a subscription window is being used relative to elapsed time."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

NEAR_LIMIT = 0.90
MIN_ELAPSED = 0.05
NEUTRAL_PACE = 1.0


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

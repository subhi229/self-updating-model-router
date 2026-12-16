"""Route catalog: models, their provider routes and effort mappings."""
from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from .aa import EFFORTS

LEVELS = EFFORTS  # the router's effort levels are AA's effort names

_SUBSCRIPTIONS = {
    "claudeAgent": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "opencode": "opencode-go",
    "antigravity": "antigravity",
}


@dataclass
class Route:
    provider: str
    model: str
    effort_option: Optional[str]
    effort_values: Dict[str, str]
    max_level: str
    fixed_options: Dict[str, Any]
    status: str
    checked: Optional[str]
    note: str = ""
    # The usage pool this route draws from, when it isn't the provider's own: a second account, reached through
    # its own T3 provider instance. No reader knows such a pool, so its usage counts as unknown.
    pool: str = ""


@dataclass
class ModelEntry:
    key: str
    name: str
    vendor: str
    aa_names: List[str]
    vision: bool
    context_tokens: int
    premium: bool
    scarce: bool
    routes: List[Route] = field(default_factory=list)


@dataclass
class Routes:
    models: List[ModelEntry]
    never_route: List[Dict[str, str]]
    # Per-pool settings: `near_limit` (the share of a window that counts as near the limit, default 0.9) and
    # `max_age_s` (how old a cached usage reading may be, default 15 minutes).
    pools: Dict[str, Dict[str, float]] = field(default_factory=dict)


def load_routes(path: Path) -> Routes:
    data = json.loads(Path(path).read_text())
    models = []
    for m in data["models"]:
        m = dict(m)
        m["routes"] = [Route(**r) for r in m["routes"]]
        models.append(ModelEntry(**m))
    return Routes(models=models, never_route=data["never_route"], pools=data.get("pools", {}))


def save_routes(routes: Routes, path: Path) -> None:
    data = asdict(routes)
    if not data["pools"]:
        del data["pools"]
    for m in data["models"]:
        for r in m["routes"]:
            if not r["pool"]:
                del r["pool"]
    Path(path).write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def subscription_of(route: Route) -> str:
    return route.pool or _SUBSCRIPTIONS[route.provider]


def routed_subscriptions(routes: Routes) -> set:
    """Subscriptions with at least one ok route: the only ones whose usage is read."""
    return {subscription_of(r) for m in routes.models for r in m.routes if r.status == "ok"}


# Antigravity meters Gemini models and third-party (Claude, GPT) models in separate quota pools.
ANTIGRAVITY_POOLS = ("antigravity-gemini", "antigravity-claude-gpt")


def pool_of(route: Route) -> str:
    """The usage pool a route draws from: its own pool, its subscription, or the Antigravity pool for its model
    family."""
    if route.pool:
        return route.pool
    if route.provider == "antigravity":
        return ANTIGRAVITY_POOLS[0] if route.model.startswith("gemini") else ANTIGRAVITY_POOLS[1]
    return subscription_of(route)


def effort_value(route: Route, level: str) -> str:
    """The provider's value for `level`. Catalogs written before the xhigh level have none for it: they use xhigh
    where max's value is xhigh (the route tops out there), otherwise high's value."""
    v = route.effort_values
    if level == "xhigh" and level not in v:
        return "xhigh" if v["max"] == "xhigh" else v["high"]
    return v[level]


def options_for(route: Route, level: str) -> Dict[str, Any]:
    opts = dict(route.fixed_options)
    if route.effort_option:
        opts[route.effort_option] = effort_value(route, level)
    return opts

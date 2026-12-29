"""Route catalog: models, their provider routes and effort mappings."""
from __future__ import annotations

import json
import re
import sys
from dataclasses import MISSING, asdict, dataclass, field, fields
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from .aa import EFFORTS
from .files import write_atomic

LEVELS = EFFORTS  # the router's effort levels are AA's effort names
STATUSES = ("ok", "failed", "blocked", "unchecked")
PIN_OFF = ("ultracode", "fastMode")  # modes the never-route rules keep off
NEVER_VALUES = ("ultra", "ultrathink")  # option values the never-route rules bar

_SUBSCRIPTIONS = {
    "claudeAgent": "claude",
    "codex": "codex",
    "cursor": "cursor",
    "opencode": "opencode-go",
    "antigravity": "antigravity",
}
# Subscriptions whose usage can't be read without opening a saved login or key. The router opens one only when
# routes.json names it (`usage.logins`).
LOGIN_SUBSCRIPTIONS = ("claude", "opencode-go", "antigravity")
# What a ranked pick does with a subscription whose usage is unknown: count it as neutral, or leave it out.
UNKNOWN_USAGE = ("neutral", "skip")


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
    # its own T3 provider instance. Its usage is known when T3 Code can read that account's limits.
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
    # How usage is read: `logins` (the LOGIN_SUBSCRIPTIONS the user allowed, default none) and `unknown` (one of
    # UNKNOWN_USAGE, default neutral).
    usage: Dict[str, Any] = field(default_factory=dict)

    @property
    def logins(self) -> Tuple[str, ...]:
        return tuple(s for s in LOGIN_SUBSCRIPTIONS if s in self.usage.get("logins", ()))

    @property
    def skips_unknown_usage(self) -> bool:
        return self.usage.get("unknown") == "skip"


class RoutesError(ValueError):
    """routes.json can't be used. The message says where and why."""


def _build(cls, raw: Any, where: str):
    """`cls` from the JSON object `raw`, or a RoutesError naming the fields it lacks or doesn't know."""
    if not isinstance(raw, dict):
        raise RoutesError("%s is not an object" % where)
    known = {f.name: f.default is MISSING and f.default_factory is MISSING for f in fields(cls)}
    missing = sorted(k for k, required in known.items() if required and k not in raw)
    unknown = sorted(k for k in raw if k not in known)
    if missing or unknown:
        raise RoutesError("%s: %s" % (where, "; ".join(
            "%s %s" % (label, ", ".join(names)) for label, names in (("missing", missing), ("unknown field", unknown))
            if names)))
    return cls(**raw)


def _check_route(r: Route) -> Optional[str]:
    """What is wrong with route `r`, or None. A route with no effort option may leave its values out: an empty
    option name counts as none, and missing values as empty."""
    if not r.effort_option and r.effort_option in ("", None) and r.effort_values is None:
        r.effort_values = {}
    if r.effort_option == "":
        r.effort_option = None
    if not (isinstance(r.provider, str) and isinstance(r.model, str) and r.provider and r.model):
        return "provider and model must be names"
    if not isinstance(r.pool, str):
        return "pool must be a name"
    if r.provider not in _SUBSCRIPTIONS and not r.pool:
        return 'provider %s is not built in, so the route needs a "pool" (a second account)' % r.provider
    if not (isinstance(r.effort_values, dict) and isinstance(r.fixed_options, dict)):
        return "effort_values and fixed_options must be objects"
    if r.effort_option is not None and not (isinstance(r.effort_option, str) and r.effort_option):
        return "effort_option must be an option name or null"
    absent = [lvl for lvl in LEVELS if lvl != "xhigh" and lvl not in r.effort_values]  # xhigh came later
    if r.effort_option and absent:
        return "effort_values has no %s" % ", ".join(absent)
    if r.max_level not in LEVELS:
        return "max_level %s is not one of %s" % (r.max_level, ", ".join(LEVELS))
    if r.status not in STATUSES:
        return "status %s is not one of %s" % (r.status, ", ".join(STATUSES))
    return None


def _check_model(m: ModelEntry) -> Optional[str]:
    """What is wrong with model `m`, or None. A whole number of tokens written as a decimal (1e6) is read as one."""
    if not (isinstance(m.key, str) and m.key):
        return "key must be a name"
    if not (isinstance(m.aa_names, list) and all(isinstance(n, str) for n in m.aa_names)):
        return "aa_names must be a list of names"
    if isinstance(m.context_tokens, float) and m.context_tokens.is_integer():
        m.context_tokens = int(m.context_tokens)
    if not isinstance(m.context_tokens, int) or isinstance(m.context_tokens, bool):
        return "context_tokens must be a whole number"
    if not all(isinstance(x, str) and x for x in (m.name, m.vendor)):
        return "name and vendor must be names"
    if not all(isinstance(x, bool) for x in (m.vision, m.premium, m.scarce)):
        return "vision, premium and scarce must be true or false"
    return None


def _check_pools(pools: Any) -> Optional[str]:
    if not isinstance(pools, dict):
        return "pools must be an object of pools"
    for name, settings in pools.items():
        if not isinstance(settings, dict):
            return "pools: %s must be an object of settings" % name
        for k in ("near_limit", "max_age_s"):
            if k in settings and (isinstance(settings[k], bool) or not isinstance(settings[k], (int, float))):
                return "pools: %s %s must be a number" % (name, k)
    return None


def _check_usage(usage: Any) -> Optional[str]:
    """What is wrong with the `usage` settings, or None. An unknown name is an error: a misspelt safety setting would
    otherwise pass for one that is on."""
    if not isinstance(usage, dict):
        return "usage must be an object of settings"
    unknown = sorted(set(usage) - {"logins", "unknown"})
    if unknown:
        return "usage: unknown setting %s (settings: logins, unknown)" % ", ".join(unknown)
    logins = usage.get("logins", [])
    if not (isinstance(logins, list) and all(isinstance(s, str) for s in logins)):
        return "usage: logins must be a list of subscriptions"
    other = [s for s in logins if s not in LOGIN_SUBSCRIPTIONS]
    if other:
        return "usage: logins can't include %s (choose from %s)" % (", ".join(other), ", ".join(LOGIN_SUBSCRIPTIONS))
    if usage.get("unknown", UNKNOWN_USAGE[0]) not in UNKNOWN_USAGE:
        return "usage: unknown must be %s" % " or ".join(UNKNOWN_USAGE)
    return None


SETTINGS = {"usage": _check_usage, "pools": _check_pools}  # the user's own, each with what checks it


def _driver(provider: str) -> str:
    """The built-in provider a route runs on: itself, or the one a second account's instance id starts with
    (`cursor_1a2b` runs on cursor), so a second account keeps its provider's rules."""
    if provider in _SUBSCRIPTIONS:
        return provider
    return next((d for d in _SUBSCRIPTIONS if provider.startswith(d)), provider)


def forbidden(driver: str, model_id: str, label: str = "") -> bool:
    """Models the never-route rules exclude: Cursor Auto, Antigravity orchestrators, OpenCode models outside the
    OpenCode Go subscription (`opencode/` and other pay-as-you-go prefixes), free and contributor models."""
    text = (model_id + " " + label).lower()
    return ("free" in re.split(r"[^a-z0-9]+", text) or "contributor" in text or model_id.startswith("opencode/")
            or model_id.startswith("gemini-pro-orchestrator") or (driver == "cursor" and model_id == "default")
            or (driver == "opencode" and not model_id.startswith("opencode-go/")))


def never_route(r: Route) -> str:
    """Why the never-route rules bar route `r`, or "": its model, a barred mode switched on, or a barred value it
    would send. Judged by the options it would send at each effort, so an effort option can't switch a mode on."""
    if forbidden(_driver(r.provider), r.model):
        return "not a subscription model"
    sends = [dict(r.fixed_options, **{r.effort_option: v}) for v in r.effort_values.values()] if r.effort_option else []
    sends = sends or [r.fixed_options]
    on = [k for k in PIN_OFF if any(o.get(k) is True for o in sends)]
    if on:
        return "%s is on" % on[0]
    sent = [v for o in sends for v in o.values() if isinstance(v, str) and v in NEVER_VALUES]
    return "it sends %s" % sent[0] if sent else ""


def load_routes(path: Path) -> Routes:
    """The catalog at `path`. Raises RoutesError when it can't be used. A route the never-route rules bar loads as
    blocked whatever the file says, so nothing pings or picks it."""
    try:
        data = json.loads(Path(path).read_text())
    except ValueError as e:
        raise RoutesError("not valid JSON (%s)" % e)
    if not (isinstance(data, dict) and isinstance(data.get("models"), list)
            and isinstance(data.get("never_route"), list)):
        raise RoutesError('it needs a "models" list and a "never_route" list')
    for name, check in SETTINGS.items():
        problem = check(data.get(name, {}))
        if problem:
            raise RoutesError(problem)
    models, keys = [], set()
    for i, raw in enumerate(data["models"]):
        key = raw.get("key") if isinstance(raw, dict) else None
        where = "model %s" % (key if isinstance(key, str) and key else "#%d" % (i + 1))
        raw_routes = raw.get("routes") if isinstance(raw, dict) else None
        m = _build(ModelEntry, dict(raw, routes=[]) if isinstance(raw, dict) else raw, where)
        if not isinstance(raw_routes, list):
            raise RoutesError("%s: routes must be a list" % where)
        for raw_route in raw_routes:
            ids = [raw_route.get(k) for k in ("provider", "model")] if isinstance(raw_route, dict) else []
            there = "%s, route %s" % (where, " ".join(str(x) for x in ids) if all(ids) else "#%d" % (len(m.routes) + 1))
            r = _build(Route, raw_route, there)
            problem = _check_route(r)
            if problem:
                raise RoutesError("%s: %s" % (there, problem))
            barred = never_route(r)
            if barred:
                r.status, r.note = "blocked", "never routed: " + barred
            m.routes.append(r)
        problem = _check_model(m) or ("its key is used by two models" if m.key in keys else None)
        if problem:
            raise RoutesError("%s: %s" % (where, problem))
        keys.add(m.key)
        models.append(m)
    return Routes(models=models, never_route=data["never_route"], pools=data.get("pools", {}),
                  usage=data.get("usage", {}))


def load_or_exit(path: Path) -> Routes:
    """`load_routes` for the command-line scripts: an unusable catalog ends the run with one line saying why."""
    try:
        return load_routes(path)
    except RoutesError as e:
        print("routes.json is invalid: %s. Fix it by hand, or restore a backup such as data/routes-before-DATE.json."
              % e, file=sys.stderr)
        sys.exit(1)


def save_routes(routes: Routes, path: Path) -> None:
    data = asdict(routes)
    for settings in ("pools", "usage"):
        if not data[settings]:
            del data[settings]
    for m in data["models"]:
        for r in m["routes"]:
            if not r["pool"]:
                del r["pool"]
    write_atomic(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def subscription_of(route: Route) -> str:
    return route.pool or _SUBSCRIPTIONS[route.provider]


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


def routed_pools(routes: Routes) -> Dict[str, Set[str]]:
    """The subscriptions with at least one ok route, the only ones whose usage is read, each with the pools its ok
    routes draw from."""
    out: Dict[str, Set[str]] = {}
    for r in (r for m in routes.models for r in m.routes if r.status == "ok"):
        out.setdefault(subscription_of(r), set()).add(pool_of(r))
    return out


def account_instances(routes: Routes) -> Dict[str, str]:
    """The T3 provider instance behind each pool that routes name (a second account). A pool over several instances
    is left out: no one of them tells what is left of it."""
    found: Dict[str, Set[str]] = {}
    for r in (r for m in routes.models for r in m.routes if r.status == "ok" and r.pool):
        found.setdefault(r.pool, set()).add(r.provider)
    return {pool: next(iter(names)) for pool, names in found.items() if len(names) == 1}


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

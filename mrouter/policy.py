"""Routing policy B: quality band first, then usage pace; route, effort, councils, named picks."""
from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

from .aa import AAModel
from .pace import NEUTRAL_PACE, SubscriptionUsage, near_limit, subscription_pace
from .routes import LEVELS, ModelEntry, Route, Routes, options_for, pool_of, subscription_of
from .scoring import TaskType, elo_range, task_score

DIFFICULTIES = ("quick", "routine", "hard", "critical")
EFFORT_FOR = {"quick": "low", "routine": "medium", "hard": "high", "critical": "max"}
BAND = {"routine": 5.0, "hard": 3.0}
QUICK_FLOOR = 25.0
PACE_TIE = 0.1
COUNCIL_SIZE = 3


@dataclass
class Candidate:
    model: ModelEntry
    aa: Optional[AAModel]
    score: Optional[float]
    score_source: str
    cost: Optional[float]


@dataclass
class Pick:
    model_key: str
    model_name: str
    provider: str
    t3_model: str
    options: Dict[str, Any]
    subscription: str
    pace: float
    usage_status: str
    score: Optional[float]
    reason: str
    # `subscription` holds the usage pool: the subscription, or an Antigravity pool (`pool_of`).


@dataclass
class _Routed:
    """A candidate with its chosen route. `idx` is its catalog position, the last tie-break."""
    cand: Candidate
    idx: int
    route: Route
    sub: str
    pace: float
    status: str
    near: bool


def _usage_of(usage: Dict[str, SubscriptionUsage], sub: str, now: float) -> Tuple[float, str, bool]:
    """(pace, status, near limit) for a subscription; missing usage is neutral and unknown."""
    u = usage.get(sub)
    if u is None:
        return NEUTRAL_PACE, "unknown", False
    return subscription_pace(u, now), u.status, near_limit(u, now)


def match_aa(routes: Routes, aa_models: List[AAModel]) -> Dict[str, AAModel]:
    out: Dict[str, AAModel] = {}
    for m in routes.models:
        rows = [a for a in aa_models if a.base_name in m.aa_names]
        if rows:
            out[m.key] = max(rows, key=lambda a: (a.intelligence is not None, a.intelligence or 0.0))
    return out


# Hosts that can only start subagents on their own provider. "t3" (T3 Code) reaches every provider.
ENV_PROVIDER = {"claude-code": "claudeAgent", "codex": "codex", "cursor": "cursor", "opencode": "opencode",
                "antigravity": "antigravity"}
ENVS = ("t3",) + tuple(ENV_PROVIDER)


def ok_routes(model: ModelEntry, env: str, exclude_subscriptions: Sequence[str] = ()) -> List[Route]:
    only = ENV_PROVIDER.get(env)
    return [r for r in model.routes
            if r.status == "ok"
            and (only is None or r.provider == only)
            and not {subscription_of(r), pool_of(r)} & set(exclude_subscriptions)]


def best_route(model: ModelEntry, level: str, env: str, usage: Dict[str, SubscriptionUsage], now: float,
               exclude_subscriptions: Sequence[str] = ()) -> Optional[Route]:
    ok = ok_routes(model, env, exclude_subscriptions)
    need = LEVELS.index(level)
    routes = [r for r in ok if LEVELS.index(r.max_level) >= need] or ok
    routes = [r for r in routes if not _usage_of(usage, pool_of(r), now)[2]] or routes
    if not routes:
        return None
    # min() keeps the first of equal paces, so ties fall to catalog order.
    return min(routes, key=lambda r: _usage_of(usage, pool_of(r), now)[0])


def eligible(task: TaskType, difficulty: str, routes: Routes, aa_by_key: Dict[str, AAModel], env: str, *,
             vision: bool = False, min_context: int = 0,
             exclude_subscriptions: Sequence[str] = ()) -> List[Candidate]:
    need_vision = task.needs_vision or vision
    elo = elo_range(aa_by_key.values())
    out: List[Candidate] = []
    for m in routes.models:
        aa = aa_by_key.get(m.key)
        if aa is None:
            continue
        score, source = task_score(aa, task, elo)
        if (score is None
                or (m.premium and difficulty != "critical")
                or (m.scarce and difficulty not in ("hard", "critical"))
                or (need_vision and not m.vision)
                or m.context_tokens < min_context
                or not ok_routes(m, env, exclude_subscriptions)):
            continue
        out.append(Candidate(m, aa, score, source, aa.cost_per_task))
    return out


def _route_all(candidates: List[Candidate], level: str, env: str, usage: Dict[str, SubscriptionUsage],
               now: float, exclude_subscriptions: Sequence[str]) -> List[_Routed]:
    out: List[_Routed] = []
    for i, c in enumerate(candidates):
        r = best_route(c.model, level, env, usage, now, exclude_subscriptions)
        if r is None:
            continue
        sub = pool_of(r)
        pace, status, near = _usage_of(usage, sub, now)
        out.append(_Routed(c, i, r, sub, pace, status, near))
    return out


def _to_pick(r: _Routed, level: str, why: str) -> Pick:
    c = r.cand
    unknown = " (unknown)" if r.status != "ok" else ""
    reason = f"score {c.score:.0f} ({c.score_source}); {why}; {r.sub} pace {r.pace:.2f}{unknown}"
    return Pick(c.model.key, c.model.name, r.route.provider, r.route.model, options_for(r.route, level),
                r.sub, r.pace, r.status, c.score, reason)


def _in_pool(difficulty: str, r: _Routed, top: float) -> bool:
    if difficulty == "quick":
        intel = r.cand.aa.intelligence if r.cand.aa else None
        return intel is not None and intel >= QUICK_FLOOR
    if difficulty in BAND:
        return r.cand.score >= top - BAND[difficulty]
    return True


def _order_key(difficulty: str, r: _Routed) -> tuple:
    c = r.cand
    if difficulty == "critical":
        return (-c.score, r.pace, r.idx)
    cost = c.cost if c.cost is not None else float("inf")
    return (round(r.pace / PACE_TIE), cost, -c.score, r.idx)


def _band_text(difficulty: str, score: float, top: float) -> str:
    if difficulty == "quick":
        return "cheapest above floor"
    if score >= top:
        return "top score"
    if difficulty in BAND:
        return f"within {BAND[difficulty]:.0f} of top {top:.0f}"
    return f"next best below top {top:.0f}"


def choose(task: TaskType, difficulty: str, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage],
           now: float, env: str, count: int = 1,
           exclude_subscriptions: Sequence[str] = ()) -> Tuple[List[Pick], List[Pick], List[str]]:
    """Policy B. Returns (picks, alternates, warnings). Candidates are in catalog order, as `eligible` returns them."""
    level = EFFORT_FOR[difficulty]
    routed = _route_all(candidates, level, env, usage, now, exclude_subscriptions)
    if not routed:
        return [], [], []
    top = max(c.score for c in candidates)
    warnings: List[str] = []
    pool = [r for r in routed if not r.near and _in_pool(difficulty, r, top)]
    if not pool:
        # Nothing qualifying is clear of its limit: use the near-limit ones rather than nothing.
        pool = [r for r in routed if _in_pool(difficulty, r, top)]
        if pool:
            warnings.append("all candidates near limit")
    ordered = sorted(pool, key=lambda r: _order_key(difficulty, r))

    chosen: List[_Routed] = []
    remaining = list(ordered)
    used = set()
    for _ in range(count if ordered else 0):
        if not remaining:
            remaining = list(ordered)  # pool exhausted: wrap around
        r = next((x for x in remaining if x.sub not in used), remaining[0])
        remaining = [x for x in remaining if x is not r]
        used.add(r.sub)
        chosen.append(r)

    picked = {r.idx for r in chosen}
    rest = sorted((r for r in ordered if r.idx not in picked), key=lambda r: r.sub in used)
    picks = [_to_pick(r, level, _band_text(difficulty, r.cand.score, top)) for r in chosen]
    alternates = [_to_pick(r, level, _band_text(difficulty, r.cand.score, top)) for r in rest[:2]]
    return picks, alternates, warnings


def council_difficulty(difficulty: str) -> str:
    """The difficulty a council actually runs at: critical stays critical, anything lower runs at hard."""
    return "critical" if difficulty == "critical" else "hard"


def council(task: TaskType, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage], now: float, env: str,
            vendors: Sequence[str] = ("anthropic", "openai", "google"), *,
            exclude_subscriptions: Sequence[str] = (), difficulty: str = "hard") -> Tuple[List[Pick], List[str]]:
    """Top scorer per vendor. Below critical: high effort, premium dropped; pass `eligible(task, "hard", ...)`.
    At critical: max effort, premium allowed; pass `eligible(task, "critical", ...)`. Use the same exclusions."""
    run_at = council_difficulty(difficulty)
    critical = run_at == "critical"
    level = EFFORT_FOR[run_at]
    routed = _route_all([c for c in candidates if critical or not c.model.premium], level, env, usage, now,
                        exclude_subscriptions)
    ranked = sorted(routed, key=lambda r: (-r.cand.score, r.pace, r.idx))
    chosen: List[_Routed] = []
    for v in vendors:
        best = next((r for r in ranked if r.cand.model.vendor == v), None)
        if best is not None:
            chosen.append(best)
    for r in ranked:
        if len(chosen) >= COUNCIL_SIZE:
            break
        if r.cand.model.vendor not in {x.cand.model.vendor for x in chosen}:
            chosen.append(r)
    warnings = [] if len(chosen) >= COUNCIL_SIZE else ["council has fewer than 3 vendors"]
    return [_to_pick(r, level, f"top {r.cand.model.vendor} score") for r in chosen], warnings


def _unavailable_reason(model: ModelEntry, env: str) -> str:
    notes = [f"{r.provider} {r.status}" + (f": {r.note}" if r.note else "")
             for r in model.routes if r.status != "ok"]
    if any(r.status == "ok" for r in model.routes):
        notes.append(f"no ok route usable in {env}")
    return "; ".join(notes) or "no routes"


# `<prefix>:<model>` in a named query pins the route's provider.
PROVIDER_PREFIXES = {"claudeagent": "claudeAgent", "claude": "claudeAgent", "codex": "codex", "chatgpt": "codex",
                     "cursor": "cursor", "opencode": "opencode", "antigravity": "antigravity"}


def _split_provider(query: str) -> Tuple[Optional[str], str]:
    prefix, sep, rest = query.partition(":")
    provider = PROVIDER_PREFIXES.get(prefix.strip().lower()) if sep else None
    return (provider, rest.strip()) if provider else (None, query)


def _resolve_name(routes: Routes, query: str, aa_by_key: Optional[Dict[str, AAModel]] = None,
                  can_run: Optional[Callable[[ModelEntry], bool]] = None) -> ModelEntry:
    """Exact key or name (any case), then exact T3 model id of any route (any case), else the single model whose
    key or name contains the query. Among several partial matches, the AA-backed one with the highest
    intelligence wins (ties: catalog order); with no scores, a single AA-backed match wins."""
    q = query.lower()
    exact = next((m for m in routes.models if q in (m.key.lower(), m.name.lower())), None)
    if exact is None:
        exact = next((m for m in routes.models if any(q == r.model.lower() for r in m.routes)), None)
    if exact is not None:
        return exact
    partial = [m for m in routes.models if q in m.key.lower() or q in m.name.lower()]
    if not partial:
        raise LookupError(f"named model unavailable: {query} (not in routes.json)")
    if len(partial) == 1:
        return partial[0]
    backed = [m for m in partial if m.aa_names]
    if aa_by_key is not None:
        scored = [m for m in backed if m.key in aa_by_key and aa_by_key[m.key].intelligence is not None]
        # Prefer family members this host can run, so an unreachable top scorer doesn't block the family.
        pool = [m for m in scored if can_run(m)] if can_run else []
        pool = pool or scored
        if pool:
            return max(pool, key=lambda m: aa_by_key[m.key].intelligence)  # max keeps the first on ties
    if len(backed) == 1:
        return backed[0]
    raise LookupError(f"named model ambiguous: {query} matches {', '.join(m.name for m in partial)}")


def named_pick(routes: Routes, key: str, difficulty: str, env: str, usage: Dict[str, SubscriptionUsage],
               now: float, aa_by_key: Optional[Dict[str, AAModel]] = None) -> Pick:
    """The user's named model, ignoring premium, scarce and AA data. `key` may start with a provider prefix
    (`antigravity:claude-opus-5-5`) to use only that provider's routes. Raises LookupError when unavailable."""
    provider, query = _split_provider(key)

    def can_run(m: ModelEntry) -> bool:
        rs = [r for r in m.routes if provider is None or r.provider == provider]
        return bool(ok_routes(replace(m, routes=rs), env))

    model = _resolve_name(routes, query, aa_by_key, can_run)
    level = EFFORT_FOR[difficulty]
    usable = model if provider is None else replace(model, routes=[r for r in model.routes
                                                                   if r.provider == provider])
    route = best_route(usable, level, env, usage, now)
    if route is None:
        reason = _unavailable_reason(usable, env) if usable.routes else "no route"
        if provider is not None and not reason.startswith(provider):
            reason = f"{provider}: {reason}"
        raise LookupError(f"named model unavailable: {model.name} ({reason})")
    sub = pool_of(route)
    pace, status, _ = _usage_of(usage, sub, now)
    unknown = " (unknown)" if status != "ok" else ""
    return Pick(model.key, model.name, route.provider, route.model, options_for(route, level), sub, pace,
                status, None, f"named by user; {sub} pace {pace:.2f}{unknown}")

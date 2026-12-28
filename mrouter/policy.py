"""Routing policy B: quality band first, then usage pace; route, effort, councils, named picks."""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, timedelta
from typing import Any, Callable, Collection, Dict, List, Optional, Sequence, Tuple

from .aa import EFFORTS, AAModel, effort_of, exact_name, vendor_of
from .pace import NEUTRAL_PACE, SubscriptionUsage, about, near_limit, subscription_pace
from .routes import LEVELS, ModelEntry, Route, Routes, effort_value, options_for, pool_of, subscription_of
from .scoring import TaskType, elo_range, task_score

DIFFICULTIES = ("quick", "routine", "hard", "critical")
# Each difficulty's own effort: routine and hard bands are measured at it, and named picks and councils run at it.
EFFORT_FOR = {"quick": "low", "routine": "medium", "hard": "high", "critical": "xhigh"}
# The efforts a ranked pick may run a model at: the cheapest one that clears the bar. Low only for quick work, as
# it often costs more in retries than it saves; xhigh only for critical. The top applies to what a route sends, so
# max is never picked by itself, even where a provider maps a lower level to it: it typically costs far more than
# xhigh for a few points at most. A named pick can ask for it.
EFFORT_RANGE = {"quick": ("low", "medium"), "routine": ("medium", "high"), "hard": ("medium", "high"),
                "critical": ("xhigh", "xhigh")}
BAND = {"routine": 5.0, "hard": 3.0}
QUICK_FLOOR = 25.0
PACE_TIE = 0.1
COUNCIL_SIZE = 3
# A faster pick, made only on request (`choose_faster`): at least this many times faster than the normal pick,
FASTER_MIN = 1.5
# at most this many points below it,
FASTER_GIVE_UP = {"quick": 5.0, "routine": 10.0, "hard": 6.0, "critical": 6.0}
# and at one of these efforts. Critical work may drop below xhigh for it. Low stays for quick work only, and max
# is never picked.
FASTER_RANGE = {"quick": ("low", "medium"), "routine": ("medium", "high"), "hard": ("medium", "high"),
                "critical": ("medium", "xhigh")}
# Slack for the two limits above: 301.2 / 200.8 computes to just under 1.5, and 64.4 - 6 to just over 58.4.
FASTER_SLACK = 1e-9


@dataclass(frozen=True)
class Scored:
    """A model's numbers at one effort. `effort` is the AA effort they were measured at, or None for the model's
    best row, which stands in at every effort when AA scored the model at fewer than two."""
    score: float
    source: str
    cost: Optional[float]
    intelligence: Optional[float]
    effort: Optional[str] = None


@dataclass
class Candidate:
    model: ModelEntry
    aa: Optional[AAModel]
    score: Optional[float]
    score_source: str
    cost: Optional[float]
    efforts: Dict[str, Scored] = field(default_factory=dict)  # by AA effort; empty without per-effort scores
    # AA's time per task by the effort it was measured at, as (seconds, estimated). The key is None for a model AA
    # ran one way without naming an effort. Kept apart from the scores: a row with no score for the task still
    # says how long its effort takes. Only `choose_faster` reads it (`_time_at`).
    times: Dict[Optional[str], Tuple[float, bool]] = field(default_factory=dict)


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
    level: str  # the effort level the options set, from LEVELS
    next_level: Optional[str] = None  # the next level up to xhigh that changes the options: the retry step
    near_limit: bool = False  # the route is near a usage limit (only a named pick, or a pick with no other choice)
    speedup: Optional[float] = None  # a faster pick: how many times faster than the normal pick
    speed_estimated: bool = False  # the speedup comes from estimated times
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
    level: str
    scored: Scored
    note: str = ""


def _usage_of(usage: Dict[str, SubscriptionUsage], route: Route, now: float) -> Tuple[float, str, bool, str]:
    """(pace, status, near limit, note) for the pool `route` draws from, counting any limit on its model alone
    (Claude's Fable cap: a scope key its model id contains) until it resets. Missing usage is neutral and unknown.
    The note names that limit, and says when the figures are an estimate or old."""
    u = usage.get(pool_of(route))
    if u is None:
        return NEUTRAL_PACE, "unknown", False, ""
    scoped = [(k, w) for k, ws in u.scoped.items() if k in route.model.lower() for w in ws if w.resets_at > now]
    if scoped:
        u = replace(u, windows=u.windows + [w for _, w in scoped])
    notes = [f"{k} limit {w.used_fraction * 100:.0f}%" for k, w in scoped] + [about(u, now) if u.status == "ok" else ""]
    return subscription_pace(u, now), u.status, near_limit(u, now), ", ".join(n for n in notes if n)


def rows_by_name(aa_models: List[AAModel]) -> Dict[str, List[AAModel]]:
    out: Dict[str, List[AAModel]] = {}
    for a in aa_models:
        out.setdefault(a.base_name, []).append(a)
    return out


def scored_names(m: ModelEntry, by_name: Dict[str, List[AAModel]]) -> set:
    """The AA names a catalogued model is scored under: its newest one AA has scored (any, if none is scored). A
    provider that updates a model in place serves the newest version under the same id; the older names stay in
    `aa_names` so they don't count as new models."""
    rows = {n: by_name[n] for n in m.aa_names if by_name.get(n)}
    scored = {n: r for n, r in rows.items() if any(a.intelligence is not None for a in r)} or rows
    dates = {n: max(a.release_date for a in r) for n, r in scored.items()}
    return {n for n, d in dates.items() if d == max(dates.values())}


def _own_rows(m: ModelEntry, names: set, aa_models: List[AAModel]) -> List[AAModel]:
    """The AA rows for model `m` among those under `names`. One AA name can stand for two models ("Qwen4 Max" and
    "Qwen4" both normalize to "qwen4"): where a name's rows carry several model names and the model's own is one
    of them, only those rows score it. Rows under another of its names ("Tencent Hy4" for "Hy4") are all its own."""
    rows = [a for a in aa_models if a.base_name in names]
    mine, spelt = exact_name(m.name), {}
    for a in rows:
        spelt.setdefault(a.base_name, set()).add(exact_name(a.name))
    shared = {n for n, s in spelt.items() if len(s) > 1 and mine in s}
    return [a for a in rows if a.base_name not in shared or exact_name(a.name) == mine]


def match_aa(routes: Routes, aa_models: List[AAModel]) -> Dict[str, AAModel]:
    by_name = rows_by_name(aa_models)
    out: Dict[str, AAModel] = {}
    for m in routes.models:
        rows = _own_rows(m, scored_names(m, by_name), aa_models)
        if rows:
            out[m.key] = max(rows, key=lambda a: (a.intelligence is not None, a.intelligence or 0.0))
    return out


# How long before a vendor's newest catalogued model a release still counts as new, so a model added ahead of an
# older one from the same vendor doesn't hide it.
NEW_GRACE_DAYS = 30


def creator_vendors(routes: Routes, aa_by_key: Dict[str, AAModel]) -> Dict[str, str]:
    """AA creator names to routes.json vendors, learnt from the catalogued models AA lists, so a creator AA renames
    keeps its vendor."""
    entries = {m.key: m for m in routes.models}
    return {a.creator.lower(): entries[k].vendor.lower() for k, a in aa_by_key.items() if a.creator}


def _days_before(day: str, days: int) -> str:
    try:
        return (date.fromisoformat(day) - timedelta(days=days)).isoformat()
    except (ValueError, OverflowError):
        return day


def new_models(routes: Routes, aa_models: List[AAModel], aa_by_key: Dict[str, AAModel]) -> List[AAModel]:
    """The best row of each AA model from a routes.json vendor that isn't catalogued and was released after that
    vendor's newest catalogued model, or up to NEW_GRACE_DAYS before it, in AA order. A vendor with no catalogued
    model AA lists has no baseline and is skipped."""
    vendors = {m.vendor.lower() for m in routes.models}
    learnt = creator_vendors(routes, aa_by_key)
    known = {n for m in routes.models for n in m.aa_names}

    def vendor(a: AAModel) -> str:
        return learnt.get((a.creator or "").lower()) or vendor_of(a.creator)

    newest: Dict[str, str] = {}
    for a in aa_by_key.values():
        newest[vendor(a)] = max(newest.get(vendor(a), ""), a.release_date)
    since = {v: _days_before(d, NEW_GRACE_DAYS) for v, d in newest.items()}
    best: Dict[str, AAModel] = {}
    for a in aa_models:
        v = vendor(a)
        if v in vendors and v in since and a.release_date > since[v] and a.base_name not in known:
            prev = best.get(a.base_name)
            if prev is None or (a.intelligence or -1.0) > (prev.intelligence or -1.0):
                best[a.base_name] = a
    return list(best.values())


def match_efforts(routes: Routes, aa_models: List[AAModel]) -> Dict[str, Dict[str, AAModel]]:
    """AA rows by the effort they were run at, for models AA ran at two or more efforts. Among rows for the same
    effort the best-scoring one counts. `eligible` keeps those that score for the task. Other models are scored by
    their best row (`match_aa`)."""
    def rank(a: AAModel) -> Tuple[bool, float]:
        return a.intelligence is not None, a.intelligence or 0.0

    by_name = rows_by_name(aa_models)
    out: Dict[str, Dict[str, AAModel]] = {}
    for m in routes.models:
        by: Dict[str, AAModel] = {}
        for a in _own_rows(m, scored_names(m, by_name), aa_models):
            effort = effort_of(a.name)
            if effort and (effort not in by or rank(a) > rank(by[effort])):
                by[effort] = a
        if len(by) >= 2:
            out[m.key] = by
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
    routes = [r for r in routes if not _usage_of(usage, r, now)[2]] or routes
    if not routes:
        return None
    # min() keeps the first of equal paces, so ties fall to catalog order.
    return min(routes, key=lambda r: _usage_of(usage, r, now)[0])


def elo_scale(aa_by_key: Dict[str, AAModel],
              efforts_by_key: Optional[Dict[str, Dict[str, AAModel]]] = None) -> Optional[Tuple[float, float]]:
    """The Elo range scores are scaled by: every matched row, per-effort rows included. Picks and the scorecard
    share it."""
    return elo_range(list(aa_by_key.values()) + [a for rows in (efforts_by_key or {}).values() for a in rows.values()])


def eligible(task: TaskType, difficulty: str, routes: Routes, aa_by_key: Dict[str, AAModel], env: str, *,
             vision: bool = False, min_context: int = 0, exclude_subscriptions: Sequence[str] = (),
             efforts_by_key: Optional[Dict[str, Dict[str, AAModel]]] = None) -> List[Candidate]:
    """Candidates in catalog order. `efforts_by_key` (`match_efforts`) scores models at each effort."""
    need_vision = task.needs_vision or vision
    efforts_by_key = efforts_by_key or {}
    elo = elo_scale(aa_by_key, efforts_by_key)
    out: List[Candidate] = []
    for m in routes.models:
        aa = aa_by_key.get(m.key)
        if aa is None:
            continue
        efforts = {}
        by_effort = efforts_by_key.get(m.key, {})
        for effort, row in by_effort.items():
            s, src = task_score(row, task, elo)
            if s is not None:
                efforts[effort] = Scored(s, src, row.cost_per_task, row.intelligence, effort)
        score, source = task_score(aa, task, elo)
        cost = aa.cost_per_task
        if score is None and efforts:  # the best row has no score for this task, but its effort rows do
            best = max(efforts.values(), key=lambda s: s.score)
            score, source, cost = best.score, best.source, best.cost
        efforts = efforts if len(efforts) >= 2 else {}
        timed_rows = by_effort or {effort_of(aa.name): aa}  # AA ran it at several efforts, or one way
        times = {e: (row.task_seconds, row.time_estimated) for e, row in timed_rows.items() if row.task_seconds}
        if (score is None
                or (m.premium and difficulty != "critical")
                or (m.scarce and difficulty not in ("hard", "critical"))
                or (need_vision and not m.vision)
                or m.context_tokens < min_context
                or not ok_routes(m, env, exclude_subscriptions)):
            continue
        out.append(Candidate(m, aa, score, source, cost, efforts, times))
    return out


def _aa_effort(route: Route, level: str) -> str:
    """The AA effort `route` runs at for `level`: the value it sends, or, when that value is no effort name (a
    thinking budget, say), the lowest level that sends the same value."""
    value = effort_value(route, level)
    return value if value in EFFORTS else next(lvl for lvl in LEVELS if effort_value(route, lvl) == value)


def _score_at(c: Candidate, route: Route, level: str) -> Optional[Scored]:
    """`c`'s numbers when `route` runs it at `level`: AA's row for that effort. When AA skipped that effort, the
    next lower row's score and the next higher row's cost stand in; None when there is no lower row (the model
    is left out at that effort). Without
    per-effort scores or an effort setting: its best row."""
    if not (c.efforts and route.effort_option):
        return Scored(c.score, c.score_source, c.cost, c.aa.intelligence if c.aa else None)
    value = _aa_effort(route, level)
    if value in c.efforts:
        return c.efforts[value]
    i = EFFORTS.index(value)
    lower = [c.efforts[e] for e in EFFORTS[:i] if e in c.efforts]
    higher = [c.efforts[e] for e in EFFORTS[i + 1:] if e in c.efforts]
    if not lower:
        return None
    return replace(lower[-1], cost=higher[0].cost) if higher else lower[-1]


def _time_at(c: Candidate, route: Route, level: str) -> Optional[Tuple[float, bool]]:
    """AA's time per task for `c` when `route` runs it at `level`, as (seconds, estimated): the time AA measured
    at the effort the route sends, and at no other. A neighbouring effort's time can be several times off, and
    a score may stand in across efforts where a time can't: too short a time for an option, or too long a one
    for the normal pick, would report a speed-up that isn't there. So the time is unknown (None) at an effort AA
    skipped, and on a route that sets no effort for a model AA timed at named efforts. A model AA ran one way,
    naming no effort, has that one time whatever the route sends."""
    if None in c.times:
        return c.times[None]
    return c.times.get(_aa_effort(route, level)) if route.effort_option else None


def _range(difficulty: str, faster: bool = False) -> List[str]:
    lo, hi = (FASTER_RANGE if faster else EFFORT_RANGE)[difficulty]
    return list(LEVELS[LEVELS.index(lo):LEVELS.index(hi) + 1])


def _route_levels(route: Route, difficulty: str, faster: bool = False) -> List[str]:
    """The difficulty's levels whose value on `route` stays within its range (thinking budgets count as the
    level they stand for, `_aa_effort`). A provider with no high setting may map high to its xhigh, one with no
    medium setting medium to its low. A route that can't reach the range's
    bottom (one that tops out at high, at critical) keeps its levels: it sends its best. `faster` uses
    `FASTER_RANGE` and makes no such exception: a faster pick leaves out a route that can only send less than
    its range's bottom, so it never drops to low outside quick work."""
    lo, hi = (EFFORTS.index(e) for e in (FASTER_RANGE if faster else EFFORT_RANGE)[difficulty])

    def sent(lvl: str) -> Optional[int]:
        return EFFORTS.index(_aa_effort(route, lvl)) if route.effort_option else None

    ok = [lvl for lvl in _range(difficulty, faster) if sent(lvl) is None or sent(lvl) <= hi]
    within = [lvl for lvl in ok if sent(lvl) is None or sent(lvl) >= lo]
    return within if faster else within or ok


def _levels(c: Candidate, route: Route, difficulty: str, fixed: bool = False, faster: bool = False) -> List[str]:
    """Levels an automatic pick may run `c` at on `route` (`_route_levels`). With per-effort scores, unless `fixed`
    (councils): all of them. Otherwise the difficulty's own level, or the range's other level when the route can't
    send the own one."""
    ok = _route_levels(route, difficulty, faster)
    if c.efforts and route.effort_option and not fixed:
        return ok
    own = EFFORT_FOR[difficulty]
    return [lvl for lvl in [own] + [x for x in reversed(ok) if x != own] if lvl in ok][:1]


def _cost(s: Scored) -> float:
    return s.cost if s.cost is not None else float("inf")


def _band_top(difficulty: str, candidates: List[Candidate], env: str,
              exclude_subscriptions: Sequence[str]) -> Optional[float]:
    """The best score at the difficulty's own effort. A model AA scored per effort is measured by what each route
    sends, never above that effort: a provider that maps medium up to its high doesn't count at routine, one that
    maps high up to its xhigh counts at medium for hard. A model AA scored at one effort counts with that row.
    When AA scored no candidate at the own effort: any level the range allows."""
    own = LEVELS.index(EFFORT_FOR[difficulty])

    def top(levels: Callable[[Candidate, Route], List[str]]) -> Optional[float]:
        return max((s.score for c in candidates for r in ok_routes(c.model, env, exclude_subscriptions)
                    for lvl in levels(c, r) for s in [_score_at(c, r, lvl)] if s is not None), default=None)

    def runs_at_most_own(c: Candidate, r: Route, lvl: str) -> bool:
        return LEVELS.index(_aa_effort(r, lvl) if c.efforts and r.effort_option else lvl) <= own

    first = top(lambda c, r: [x for x in _levels(c, r, difficulty, fixed=True) if runs_at_most_own(c, r, x)])
    return first if first is not None else top(lambda c, r: _route_levels(r, difficulty))


def _passes(difficulty: str, s: Scored, top: Optional[float]) -> bool:
    if difficulty == "quick":
        return s.intelligence is not None and s.intelligence >= QUICK_FLOOR
    if difficulty in BAND:
        return s.score >= top - BAND[difficulty]
    return True


def _route_ranked(candidates: List[Candidate], difficulty: str, top: Optional[float], env: str,
                  usage: Dict[str, SubscriptionUsage], now: float, exclude_subscriptions: Sequence[str],
                  fixed: bool = False) -> List[_Routed]:
    """Each candidate on its best route, at the cheapest effort that passes the difficulty's bar (ties: the lower
    effort), or, when `fixed` (councils), at the difficulty's own effort with no bar. Candidates that pass on no
    route are left out."""
    by_score = difficulty == "critical" or fixed
    out: List[_Routed] = []
    for i, c in enumerate(candidates):
        best = None
        for j, route in enumerate(ok_routes(c.model, env, exclude_subscriptions)):
            tried = [(k, lvl, _score_at(c, route, lvl)) for k, lvl in enumerate(_levels(c, route, difficulty, fixed))]
            passing = [t for t in tried if t[2] is not None and (fixed or _passes(difficulty, t[2], top))]
            if not passing:
                continue
            _, lvl, s = min(passing, key=lambda t: (_cost(t[2]), t[0]))
            sub = pool_of(route)
            pace, status, near, note = _usage_of(usage, route, now)
            # Routes clear of their limit first; ranked by score, the better score; then as in best_route, routes
            # that reach the level and the lowest pace; then the lower cost.
            key = (near, -s.score if by_score else 0.0, LEVELS.index(lvl) > LEVELS.index(route.max_level), pace,
                   _cost(s), j)
            if best is None or key < best[0]:
                best = (key, _Routed(c, i, route, sub, pace, status, near, lvl, s, note))
        if best is not None:
            out.append(best[1])
    return out


def _next_level(route: Route, level: str) -> Optional[str]:
    """The next level up to xhigh that changes what `route` sends, or None."""
    if not route.effort_option or level not in LEVELS[:LEVELS.index("xhigh")]:
        return None
    sent = effort_value(route, level)
    for lvl in LEVELS[LEVELS.index(level) + 1:LEVELS.index("xhigh") + 1]:
        if effort_value(route, lvl) not in (sent, "max"):
            return lvl
    return None


def _pace_text(sub: str, pace: float, status: str, note: str) -> str:
    return f"{sub} pace {pace:.2f}" + (" (unknown)" if status != "ok" else "") + (f" ({note})" if note else "")


def _to_pick(r: _Routed, why: str, speedup: Optional[float] = None, speed_estimated: bool = False) -> Pick:
    c, s = r.cand, r.scored
    sent = _aa_effort(r.route, r.level) if r.route.effort_option else ""
    at = (f", at {s.effort}" if s.effort == sent else f", {s.effort}'s score: no AA row at {sent}") if s.effort else ""
    reason = f"score {s.score:.0f} ({s.source}{at}); {why}; {_pace_text(r.sub, r.pace, r.status, r.note)}"
    return Pick(c.model.key, c.model.name, r.route.provider, r.route.model, options_for(r.route, r.level),
                r.sub, r.pace, r.status, s.score, reason, r.level, _next_level(r.route, r.level), r.near,
                speedup, speed_estimated)


def _order_key(difficulty: str, r: _Routed) -> tuple:
    s = r.scored
    if difficulty == "critical":
        return (-s.score, r.pace, r.idx)
    return (round(r.pace / PACE_TIE), _cost(s), -s.score, r.idx)


def _band_text(difficulty: str, score: float, top: Optional[float]) -> str:
    if difficulty == "quick":
        return "cheapest above floor"
    if score >= top:
        return "top score"
    if difficulty in BAND:
        return f"within {BAND[difficulty]:.0f} of top {top:.0f}"
    return f"next best below top {top:.0f}"


def _spread(ordered: List[_Routed], count: int) -> Tuple[List[_Routed], List[_Routed]]:
    """(`count` of `ordered`, the rest). Each one chosen is the first on a subscription not used yet, or the
    first left; when none is left the list starts over. The rest has unused subscriptions first."""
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
    return chosen, sorted((r for r in ordered if r.idx not in picked), key=lambda r: r.sub in used)


def _ranked(difficulty: str, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage], now: float, env: str,
            count: int, exclude_subscriptions: Sequence[str]
            ) -> Tuple[List[_Routed], List[_Routed], Optional[float], List[str]]:
    """Policy B: (chosen, the rest in order, the top score, warnings)."""
    top = _band_top(difficulty, candidates, env, exclude_subscriptions) if difficulty in BAND else None
    if difficulty in BAND and top is None:
        return [], [], None, []
    routed = _route_ranked(candidates, difficulty, top, env, usage, now, exclude_subscriptions)
    if not routed:
        return [], [], None, []
    if difficulty == "critical":
        top = max(r.scored.score for r in routed)
    warnings: List[str] = []
    pool = [r for r in routed if not r.near]
    if not pool:
        # Nothing qualifying is clear of its limit: use the near-limit ones rather than nothing.
        pool = routed
        warnings.append("all candidates near limit")
    chosen, rest = _spread(sorted(pool, key=lambda r: _order_key(difficulty, r)), count)
    return chosen, rest, top, warnings


def _band_picks(difficulty: str, chosen: List[_Routed], rest: List[_Routed],
                top: Optional[float]) -> Tuple[List[Pick], List[Pick]]:
    return ([_to_pick(r, _band_text(difficulty, r.scored.score, top)) for r in chosen],
            [_to_pick(r, _band_text(difficulty, r.scored.score, top)) for r in rest[:2]])


def choose(task: TaskType, difficulty: str, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage],
           now: float, env: str, count: int = 1,
           exclude_subscriptions: Sequence[str] = ()) -> Tuple[List[Pick], List[Pick], List[str]]:
    """Policy B. Returns (picks, alternates, warnings). Candidates are in catalog order, as `eligible` returns them.
    Each candidate is scored at the effort it would run at (`_route_ranked`)."""
    chosen, rest, top, warnings = _ranked(difficulty, candidates, usage, now, env, count, exclude_subscriptions)
    picks, alternates = _band_picks(difficulty, chosen, rest, top)
    return picks, alternates, warnings


def _named(r: _Routed) -> str:
    """`r`'s model and the effort it runs at, which is what its route sends: "GPT Sol at high". The model alone
    on a route that sets no effort."""
    return r.cand.model.name + (f" at {_aa_effort(r.route, r.level)}" if r.route.effort_option else "")


def _faster_options(base: _Routed, difficulty: str, candidates: List[Candidate],
                    usage: Dict[str, SubscriptionUsage], now: float, env: str,
                    exclude_subscriptions: Sequence[str]) -> List[_Routed]:
    """Each candidate's best way to run at least FASTER_MIN times faster than `base`, at most FASTER_GIVE_UP
    points below it, best first. A way with no time (`_time_at`), or with a time of the other kind (estimated
    against exact), can't be compared and is left out. With estimated times, `base`'s own model at a lower effort
    comes before every other model."""
    base_seconds, base_estimated = _time_at(base.cand, base.route, base.level)
    floor = base.scored.score - FASTER_GIVE_UP[difficulty]
    out = []
    base_effort = LEVELS.index(_aa_effort(base.route, base.level))
    for i, c in enumerate(candidates):
        same_model = c.model.key == base.cand.model.key
        best = None
        for j, route in enumerate(ok_routes(c.model, env, exclude_subscriptions)):
            pace, status, near, note = _usage_of(usage, route, now)
            for k, lvl in enumerate(_levels(c, route, difficulty, faster=True)):
                s, time = _score_at(c, route, lvl), _time_at(c, route, lvl)
                if (s is None or time is None or time[1] != base_estimated
                        or base_seconds / time[0] < FASTER_MIN - FASTER_SLACK or s.score < floor - FASTER_SLACK
                        or (difficulty == "quick" and not _passes(difficulty, s, None))):
                    continue
                # An estimate runs long by a factor that differs from model to model, and far less between two
                # efforts of one model. So with estimated times the base's own model at a lower effort is the
                # surer comparison and goes first. At a higher effort it gets no such place.
                unsure = base_estimated and not (same_model and LEVELS.index(_aa_effort(route, lvl)) < base_effort)
                # Routes clear of their limit first; then the surer comparison; then the better score. Between
                # equal scores: the lower usage pace, the shorter time; then catalog order and the lower effort.
                key = (near, unsure, -s.score, round(pace / PACE_TIE), time[0], i, j, k)
                if best is None or key < best[0]:
                    best = (key, _Routed(c, i, route, pool_of(route), pace, status, near, lvl, s, note))
        if best is not None:
            out.append(best)
    return [r for _, r in sorted(out, key=lambda b: b[0])]


def _speedup(base: _Routed, r: _Routed) -> float:
    return _time_at(base.cand, base.route, base.level)[0] / _time_at(r.cand, r.route, r.level)[0]


def _trade_text(base: _Routed, r: _Routed) -> str:
    points = round(r.scored.score - base.scored.score)
    change = "same score" if not points else "%d point%s %s" % (
        abs(points), "" if abs(points) == 1 else "s", "higher" if points > 0 else "lower")
    than = f"{_speedup(base, r):.1f}x faster than {_named(base)}"
    estimated = _time_at(r.cand, r.route, r.level)[1]
    return (f"about {than} (estimated)" if estimated else than) + ", " + change


def choose_faster(task: TaskType, difficulty: str, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage],
                  now: float, env: str, count: int = 1,
                  exclude_subscriptions: Sequence[str] = ()) -> Tuple[List[Pick], List[Pick], List[str]]:
    """The choice when the user asks for speed: the best-scoring model and effort at least FASTER_MIN times faster
    than the normal pick (`choose`), at most FASTER_GIVE_UP points below it. When the times are estimates, the
    normal pick's own model at a lower effort is taken first if it qualifies, and another model only if it does
    not. Times are AA's for its own tasks, so they rank speeds and promise no finish time. When nothing qualifies
    the normal choice stands, with a warning that says why. Options near a usage limit are used only when no other
    qualifies, each with a warning. Same arguments and return as `choose`."""
    chosen, rest, top, warnings = _ranked(difficulty, candidates, usage, now, env, count, exclude_subscriptions)
    picks, alternates = _band_picks(difficulty, chosen, rest, top)
    if not chosen:
        return picks, alternates, warnings
    base = chosen[0]

    def stays(why: str) -> Tuple[List[Pick], List[Pick], List[str]]:
        return picks, alternates, warnings + ["no faster pick: " + why]

    if _time_at(base.cand, base.route, base.level) is None:
        return stays(f"no timing for {_named(base)}")
    options = _faster_options(base, difficulty, candidates, usage, now, env, exclude_subscriptions)
    if not options:
        return stays(f"nothing at least {FASTER_MIN:g}x faster within {FASTER_GIVE_UP[difficulty]:.0f} points of "
                     f"{_named(base)}")
    faster, others = _spread([r for r in options if not r.near] or options, count)

    def pick(r: _Routed) -> Pick:
        return _to_pick(r, _trade_text(base, r), round(_speedup(base, r), 1),
                        _time_at(r.cand, r.route, r.level)[1])
    near = [f"{r.cand.model.name} is near its usage limit on {r.sub}" for r in faster if r.near]
    return [pick(r) for r in faster], [pick(r) for r in others[:2]], list(dict.fromkeys(near))


def council_difficulty(difficulty: str) -> str:
    """The difficulty a council actually runs at: critical stays critical, anything lower runs at hard."""
    return "critical" if difficulty == "critical" else "hard"


def council(task: TaskType, candidates: List[Candidate], usage: Dict[str, SubscriptionUsage], now: float, env: str,
            vendors: Sequence[str] = ("anthropic", "openai", "google"), *,
            exclude_subscriptions: Sequence[str] = (), difficulty: str = "hard") -> Tuple[List[Pick], List[str]]:
    """Top scorer per vendor, scored at the council's effort (one lower where a route would send more), members
    clear of their usage limit first. Below critical: high effort, premium dropped; pass
    `eligible(task, "hard", ...)`. At critical: xhigh effort, premium allowed; pass `eligible(task, "critical", ...)`.
    Use the same exclusions."""
    run_at = council_difficulty(difficulty)
    critical = run_at == "critical"
    routed = _route_ranked([c for c in candidates if critical or not c.model.premium], run_at, None, env, usage,
                           now, exclude_subscriptions, fixed=True)
    ranked = sorted(routed, key=lambda r: (r.near, -r.scored.score, r.pace, r.idx))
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
    warnings += [f"{r.cand.model.name} is near its usage limit on {r.sub}" for r in chosen if r.near]

    def why(r: _Routed) -> str:
        vendor = r.cand.model.vendor
        top = max(x.scored.score for x in routed if x.cand.model.vendor == vendor)
        return f"top {vendor} score" + ("" if r.scored.score >= top else " clear of its usage limit")
    return [_to_pick(r, why(r)) for r in chosen], warnings


def _unavailable_reason(model: ModelEntry, env: str) -> str:
    notes = [f"{r.provider} {r.status}" + (f": {r.note}" if r.note else "")
             for r in model.routes if r.status != "ok"]
    if any(r.status == "ok" for r in model.routes):
        notes.append(f"no ok route usable in {env}")
    return "; ".join(notes) or "no routes"


# `<prefix>:<model>` in a named query pins the route's provider. Any provider id in routes.json works too (a
# second account's T3 provider instance), in any case.
PROVIDER_PREFIXES = {"claudeagent": "claudeAgent", "claude": "claudeAgent", "codex": "codex", "chatgpt": "codex",
                     "cursor": "cursor", "opencode": "opencode", "antigravity": "antigravity"}


def _split_provider(query: str, providers: Sequence[str] = ()) -> Tuple[Optional[str], str]:
    prefix, sep, rest = query.partition(":")
    key = prefix.strip().lower()
    provider = (PROVIDER_PREFIXES.get(key) or next((p for p in providers if p.lower() == key), None)) if sep else None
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
               now: float, aa_by_key: Optional[Dict[str, AAModel]] = None, effort: Optional[str] = None,
               avoid: Collection[str] = ()) -> Pick:
    """The user's named model, ignoring premium, scarce and AA data, at the difficulty's effort or `effort`.
    `key` may start with a provider prefix (`antigravity:claude-opus-5-5`) to use only that provider's routes.
    Routes that draw on a pool in `avoid` are used only when there is no other. Raises LookupError when
    unavailable."""
    provider, query = _split_provider(key, sorted({r.provider for m in routes.models for r in m.routes}))

    def can_run(m: ModelEntry) -> bool:
        rs = [r for r in m.routes if provider is None or r.provider == provider]
        return bool(ok_routes(replace(m, routes=rs), env))

    model = _resolve_name(routes, query, aa_by_key, can_run)
    level = effort or EFFORT_FOR[difficulty]
    usable = model if provider is None else replace(model, routes=[r for r in model.routes
                                                                   if r.provider == provider])
    others = [r for r in ok_routes(usable, env) if pool_of(r) not in avoid]
    route = best_route(replace(usable, routes=others) if others else usable, level, env, usage, now)
    if route is None:
        reason = _unavailable_reason(usable, env) if usable.routes else "no route"
        if provider is not None and not reason.startswith(provider):
            reason = f"{provider}: {reason}"
        raise LookupError(f"named model unavailable: {model.name} ({reason})")
    sub = pool_of(route)
    pace, status, near, note = _usage_of(usage, route, now)
    return Pick(model.key, model.name, route.provider, route.model, options_for(route, level), sub, pace,
                status, None, f"named by user; {_pace_text(sub, pace, status, note)}", level,
                _next_level(route, level), near)

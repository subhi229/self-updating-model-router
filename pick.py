#!/usr/bin/env python3
"""Pick a model for delegated work. Usage: pick.py --type T --difficulty D [options]
--faster, when the user asks for speed, moves the pick to a faster model and effort and says what it gives up.
Exit codes: 0 ok, 3 named model unavailable or ambiguous, 4 no AA data, 5 no eligible candidates, 6 not set up,
7 instead of 4 or 5 when routes.json sets `usage.unknown` to skip: no pick, and no other model may stand in."""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from mrouter.aa import parse_models, read_saved  # noqa: E402
from mrouter.files import locked  # noqa: E402
from mrouter.host_usage import current_usage  # noqa: E402
from mrouter.mapping import LOOKED_UP, to_look_up  # noqa: E402
from mrouter.pace import about, doubt, subscription_pace  # noqa: E402
from mrouter.policy import (DIFFICULTIES, ENVS, choose, choose_faster, council, council_difficulty,  # noqa: E402
                            eligible, match_aa, match_efforts, named_pick, ok_routes)
from mrouter.routes import LEVELS, load_or_exit, pool_of  # noqa: E402
from mrouter.scoring import TASK_TYPES  # noqa: E402
from mrouter.usage_sources import POOLS, POOLS_OF, SUBSCRIPTIONS, _from_dict  # noqa: E402

STALE_DAYS = 14
AUTO_REFRESH_DAYS = 1  # saved scores this old are fetched again before picking (4 AA requests)
AUTO_REFRESH_RETRY_S = 6 * 3600  # after an attempt, wait this long before trying again
NOT_SET_UP = 'not set up: no routes.json. Say "set up the model router" or see README, Setup.'


def finish(code):
    sys.stdout.flush()
    sys.stderr.flush()
    os._exit(code)  # do not wait on hung usage-reader threads


def fail(code, msg):
    print(msg, file=sys.stderr)
    finish(code)


def load_usage(root, now_arg, routes):
    """(usage by pool, a line for each host file that can't be used)."""
    def saved(_):  # tests: use the cache as-is, never refresh
        try:
            usage = json.loads((root / "data" / "usage.json").read_text())["usage"]
            return {k: _from_dict(v) for k, v in usage.items()}
        except Exception:
            return {}
    if now_arg is None:
        return current_usage(root / "data", routes, time.time())
    return current_usage(root / "data", routes, now_arg, own=saved)


def by_reason(doubts):
    """`{"cursor": "HTTP 500", ...}` as text, with the pools that share a reason together."""
    pools = {}
    for pool, why in doubts.items():
        pools.setdefault(why, []).append(pool)
    return "; ".join("%s (%s)" % (", ".join(names), why) for why, names in pools.items())


def fetched_at(raw):
    """When the saved AA data was fetched, in epoch seconds, or None when it isn't dated. A date with no time
    counts from midnight UTC."""
    text = str(raw.get("fetched_at", ""))
    for form, part in (("%Y-%m-%dT%H:%M:%S", text[:19]), ("%Y-%m-%d", text[:10])):
        try:
            return datetime.strptime(part, form).replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            pass
    return None


def data_age_days(raw, now):
    """Whole days (24 hours each) since the saved AA data was fetched, or None when the date is missing."""
    fetched = fetched_at(raw)
    return None if fetched is None else int((now - fetched) // 86400)


def needs_refresh(raw, now):
    """True when the saved AA data is missing, not dated, or AUTO_REFRESH_DAYS old: 24 hours, so a model released
    today is ranked by tomorrow."""
    age = data_age_days(raw, now) if raw else None
    return age is None or age >= AUTO_REFRESH_DAYS


def saved_age_text(raw, now):
    """How old the saved AA data is, for the note printed after a refresh."""
    if raw is None:
        return "missing"
    age = data_age_days(raw, now)
    if age is None:
        return "not dated"
    return "%d day%s old" % (age, "" if age == 1 else "s")


def auto_refresh(root, now):
    """Run refresh.py once when saved scores are missing or old; at most one attempt per AUTO_REFRESH_RETRY_S.
    Picks started together take turns: the first fetches, and each of the others then finds its scores, or its
    failed attempt, and fetches nothing. Returns True when this pick wrote fresh data."""
    data = root / "data"
    marker = data / ".last-auto-refresh"
    try:
        data.mkdir(parents=True, exist_ok=True)
        with locked(data / ".auto-refresh.lock"):
            if not needs_refresh(read_saved(data / "aa-latest.json"), now):
                return False
            try:
                if now - marker.stat().st_mtime < AUTO_REFRESH_RETRY_S:
                    return False
            except OSError:
                pass
            marker.touch()
            r = subprocess.run([sys.executable, str(ROOT / "refresh.py"), "--root", str(root)],
                               capture_output=True, text=True, timeout=120)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def positive_int(text):
    try:
        n = int(text)
    except ValueError:
        raise argparse.ArgumentTypeError("not an integer: %r" % text)
    if n < 1:
        raise argparse.ArgumentTypeError("must be 1 or more: %d" % n)
    return n


def text_line(p, task, difficulty):
    return "%s/%s → %s via %s (%s) options %s — %s" % (
        task, difficulty, p.model_name, p.provider, p.t3_model, json.dumps(p.options), p.reason)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--type", required=True, choices=list(TASK_TYPES))
    ap.add_argument("--difficulty", required=True, choices=list(DIFFICULTIES))
    ap.add_argument("--count", type=positive_int, default=1)
    ap.add_argument("--council", action="store_true")
    ap.add_argument("--model")
    ap.add_argument("--effort", choices=LEVELS)  # with --model: run at this effort instead of the difficulty's
    # the user asked for speed: the best-scoring model and effort well faster than the normal pick (its own model
    # at a lower effort first when the times are estimates)
    ap.add_argument("--faster", action="store_true")
    ap.add_argument("--env", choices=ENVS, default="t3")
    ap.add_argument("--vision", action="store_true")
    ap.add_argument("--min-context", type=int, default=0)
    # checked against routes.json once it is loaded: a second account's pool is named there
    ap.add_argument("--exclude-subscription", action="append", default=[])
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--now", type=float)  # tests: fixed clock, no usage refresh, no auto-refresh
    ap.add_argument("--no-auto-refresh", action="store_true")
    args = ap.parse_args()
    if args.model is not None and not args.model.strip():
        ap.error("--model needs a model name")
    if args.effort and not args.model:
        ap.error("--effort needs --model: ranked picks choose their own effort")
    if args.faster and args.council:
        ap.error("--faster can't be used with --council")
    if args.faster and args.model:
        ap.error("--faster can't be used with --model: a named model runs as named, and only the user lowers its "
                 "--effort")

    root = args.root
    now = args.now if args.now is not None else time.time()
    if not (root / "routes.json").exists():
        fail(6, NOT_SET_UP)
    routes = load_or_exit(root / "routes.json")  # first: an invalid catalog is what the user has to fix
    warnings = []

    def no_pick(code, msg):
        for w in warnings:  # one may be the cause: a host file that can't be used
            print("warning: " + w, file=sys.stderr)
        if routes.skips_unknown_usage:  # after 4 or 5 the caller may take a model whose usage nobody checked
            fail(7, msg + ". routes.json skips subscriptions whose usage isn't known, so don't use another model "
                          "instead.")
        fail(code, msg)
    aa_path = root / "data" / "aa-latest.json"
    raw = read_saved(aa_path)
    may_refresh = args.now is None and not args.no_auto_refresh and not os.environ.get("MODEL_ROUTER_NO_AUTO_REFRESH")
    if may_refresh and needs_refresh(raw, now):
        if auto_refresh(root, now):
            print("refreshed Artificial Analysis scores (saved ones were %s)" % saved_age_text(raw, now),
                  file=sys.stderr)
        raw = read_saved(aa_path)  # this pick's fetch, or that of a pick started beside it
    if raw is None:
        no_pick(4, "no AA data: run refresh.py first")
    route_pools = sorted({r.pool for m in routes.models for r in m.routes if r.pool})
    known = list(SUBSCRIPTIONS) + [p for ps in POOLS_OF.values() for p in ps] + route_pools
    for name in args.exclude_subscription:
        if name not in known:
            ap.error("argument --exclude-subscription: invalid choice: %r (choose from %s)"
                     % (name, ", ".join(known)))
    usage, problems = load_usage(root, args.now, routes)
    warnings.extend(problems)
    task = TASK_TYPES[args.type]
    excl = () if args.model else tuple(args.exclude_subscription)
    # Only subscriptions this host can route to matter; a Claude-only setup shouldn't hear about Cursor.
    relevant = {pool_of(r) for m in routes.models for r in ok_routes(m, args.env, excl)}
    doubts = {p: doubt(usage.get(p), now) for p in list(POOLS) + route_pools if p in relevant}
    doubts = {p: why for p, why in doubts.items() if why}
    skipped = doubts if routes.skips_unknown_usage else {}
    # A council runs at hard unless asked for critical; labels show the difficulty actually used.
    difficulty = council_difficulty(args.difficulty) if args.council and not args.model else args.difficulty

    fetched = str(raw.get("fetched_at", ""))[:10]
    days = data_age_days(raw, now)
    if days is None:
        warnings.append("AA fetch date unknown")
    elif days > STALE_DAYS:
        warnings.append('AA data is %d days old: run "refresh the router"' % days)
    if raw.get("_synthetic"):
        warnings.append("AA data is synthetic test data: run refresh.py with a real key")

    alternates = []
    models = parse_models(raw)
    aa_by_key = match_aa(routes, models)
    # Only T3 Code can ask its providers what they offer, so only its agents are told there are models to add.
    new = to_look_up(root / "data" / LOOKED_UP, routes, models, date.fromtimestamp(now).isoformat()) \
        if args.env == "t3" else []
    if args.model:
        try:
            picks = [named_pick(routes, args.model, difficulty, args.env, usage, now, aa_by_key=aa_by_key,
                                effort=args.effort, avoid=skipped)]
        except LookupError as e:
            fail(3, str(e))
        if picks[0].near_limit:
            warnings.append("%s is near its usage limit on %s" % (picks[0].model_name, picks[0].subscription))
        # The user's choice stands; say so when it doesn't fit what the task needs.
        named = next(m for m in routes.models if m.key == picks[0].model_key)
        if (task.needs_vision or args.vision) and not named.vision:
            warnings.append("%s can't see images" % named.name)
        if named.context_tokens < args.min_context:
            warnings.append("%s takes %d tokens, fewer than --min-context %d"
                            % (named.name, named.context_tokens, args.min_context))
    else:
        efforts = match_efforts(routes, models)

        def ranked(excl):
            cands = eligible(task, difficulty, routes, aa_by_key, args.env, vision=args.vision,
                             min_context=args.min_context, exclude_subscriptions=excl, efforts_by_key=efforts)
            if args.council:
                picks, w = council(task, cands, usage, now, args.env, exclude_subscriptions=excl,
                                   difficulty=difficulty)
                return picks, [], w
            return (choose_faster if args.faster else choose)(
                task, difficulty, cands, usage, now, args.env, count=args.count, exclude_subscriptions=excl)
        picks, alternates, w = ranked(excl + tuple(skipped))
        warnings.extend(w)
        if not picks:
            why = "no eligible candidates for %s/%s" % (args.type, difficulty)
            if skipped and ranked(excl)[0]:
                why += " among subscriptions whose usage is known; left out: " + by_reason(skipped)
            no_pick(5, why)

    unknown = {p: why for p, why in doubts.items() if p not in usage or usage[p].status != "ok"}
    if skipped and not args.model:
        warnings.append("usage not known, so left out: " + by_reason(skipped))
    elif unknown:
        warnings.append("usage unknown for " + by_reason(unknown))

    if args.json:
        print(json.dumps({
            "task": args.type, "difficulty": difficulty, "env": args.env, "faster": args.faster,
            "picks": [asdict(p) for p in picks], "alternates": [asdict(p) for p in alternates],
            "usage": {k: {"status": u.status, "pace": subscription_pace(u, now), "detail": about(u, now)}
                      for k, u in usage.items()},
            "aa_fetched": fetched, "warnings": warnings, "new_models": new}, indent=1))
    else:
        for p in picks:
            print(text_line(p, args.type, difficulty))
        if alternates:
            print("alternates: " + "; ".join("%s via %s" % (p.model_name, p.provider) for p in alternates))
        for w in warnings:
            print("warning: " + w)
        if new:
            print("new models: " + ", ".join(new))
    finish(0)


if __name__ == "__main__":
    main()

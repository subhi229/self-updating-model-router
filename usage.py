#!/usr/bin/env python3
"""Print live subscription usage and pace. Usage: usage.py [--refresh] [--json] [--root PATH]
Exit codes: 0 ok, 6 not set up (nothing is read)."""
import argparse
import json
import os
import sys
import time
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dataclasses import replace  # noqa: E402

from mrouter.pace import near_limit, subscription_pace  # noqa: E402
from mrouter.routes import load_or_exit, routed_subscriptions  # noqa: E402
from mrouter.usage_sources import POOLS, cached_usage, max_ages, with_pool_settings  # noqa: E402

NOT_SET_UP = 'not set up: no routes.json. Say "set up the model router" or see README, Setup.'


def line(name, u, now):
    if u.status != "ok":
        return "%-22s %-8s %s" % (name, u.status, u.detail)
    parts = []
    for w in u.windows:
        d = datetime.fromtimestamp(w.resets_at, timezone.utc).strftime("%Y-%m-%d")
        parts.append("%s %d%% (resets %s)" % (w.name, round(w.used_fraction * 100), d))
    flag = "  NEAR LIMIT" if near_limit(u, now) else ""
    return "%-22s %-8s pace %.2f  %s%s" % (name, u.status, subscription_pace(u, now), "  ".join(parts), flag)


def table(res, now, extra_pools=()):
    """One line per pool, in the usual order, then a second account's pools; a limit on some models only (Claude's
    Fable cap) gets its own line under its pool."""
    out = []
    for name in list(POOLS) + [p for p in extra_pools if p not in POOLS]:
        if name not in res:
            continue
        u = res[name]
        out.append(line(name, u, now))
        for key, windows in sorted(u.scoped.items()):
            out.append(line("%s (%s)" % (name, key), replace(u, windows=windows, scoped={}), now))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    now = time.time()
    # Only the subscriptions the catalog routes to are read, so before setup there is nothing to read: no login
    # is opened and nothing is sent for a subscription the user never set up.
    catalog = args.root / "routes.json"
    if not catalog.exists():
        print(NOT_SET_UP, file=sys.stderr)
        sys.exit(6)
    routes = load_or_exit(catalog)
    settings = routes.pools
    res = cached_usage(args.root / "data" / "usage.json", now, refresh=args.refresh,
                       only=routed_subscriptions(routes), max_age_by_pool=max_ages(settings))
    res = with_pool_settings(res, settings)
    if args.json:
        print(json.dumps({k: dict(asdict(v), pace=subscription_pace(v, now)) for k, v in res.items()}, indent=1))
    else:
        extra = sorted({r.pool for m in routes.models for r in m.routes if r.pool})
        for text in table(res, now, extra):
            print(text)
    sys.stdout.flush()
    os._exit(0)  # do not wait on hung reader threads


if __name__ == "__main__":
    main()

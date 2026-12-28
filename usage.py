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

from mrouter.host_usage import current_usage  # noqa: E402
from mrouter.pace import about, near_limit, subscription_pace  # noqa: E402
from mrouter.routes import load_or_exit  # noqa: E402
from mrouter.usage_sources import POOLS  # noqa: E402

NOT_SET_UP = 'not set up: no routes.json. Say "set up the model router" or see README, Setup.'


def line(name, u, now):
    figures = "  ".join("%s %d%% (resets %s)" % (
        w.name, round(w.used_fraction * 100), datetime.fromtimestamp(w.resets_at, timezone.utc).strftime("%Y-%m-%d"))
        for w in u.windows)
    near, note = near_limit(u, now), about(u, now)
    if u.status != "ok":  # the last figures seen count only while they are near the limit
        return "%-22s %-8s %s%s" % (name, u.status, note, "  NEAR LIMIT, last seen: " + figures if near else "")
    return "%-22s %-8s pace %.2f  %s%s%s" % (name, u.status, subscription_pace(u, now), figures,
                                             "  (%s)" % note if note else "", "  NEAR LIMIT" if near else "")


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
    # Only the subscriptions the catalog routes to are read, so before setup there is nothing to read. A saved login
    # is opened only for a subscription the user allowed (routes.json, `usage.logins`).
    catalog = args.root / "routes.json"
    if not catalog.exists():
        print(NOT_SET_UP, file=sys.stderr)
        sys.exit(6)
    routes = load_or_exit(catalog)
    res, problems = current_usage(args.root / "data", routes, now, refresh=args.refresh)
    if args.json:
        print(json.dumps({k: dict(asdict(v), pace=subscription_pace(v, now)) for k, v in res.items()}, indent=1))
    else:
        extra = sorted({r.pool for m in routes.models for r in m.routes if r.pool})
        for text in table(res, now, extra):
            print(text)
    for text in problems:
        print("note: " + text, file=sys.stderr if args.json else sys.stdout)
    sys.stdout.flush()
    os._exit(0)  # do not wait on hung reader threads


if __name__ == "__main__":
    main()

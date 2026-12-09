#!/usr/bin/env python3
"""Print live subscription usage and pace. Usage: usage.py [--refresh] [--json]"""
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

from mrouter.pace import near_limit, subscription_pace  # noqa: E402
from mrouter.routes import load_routes, routed_subscriptions  # noqa: E402
from mrouter.usage_sources import SUBSCRIPTIONS, cached_usage  # noqa: E402


def line(name, u, now):
    if u.status != "ok":
        return "%-11s %-8s %s" % (name, u.status, u.detail)
    parts = []
    for w in u.windows:
        d = datetime.fromtimestamp(w.resets_at, timezone.utc).strftime("%Y-%m-%d")
        parts.append("%s %d%% (resets %s)" % (w.name, round(w.used_fraction * 100), d))
    flag = "  NEAR LIMIT" if near_limit(u, now) else ""
    return "%-11s %-8s pace %.2f  %s%s" % (name, u.status, subscription_pace(u, now), "  ".join(parts), flag)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()
    now = time.time()
    # With a catalog, read only the subscriptions it routes to; before setup, read them all.
    catalog = ROOT / "routes.json"
    only = routed_subscriptions(load_routes(catalog)) if catalog.exists() else None
    res = cached_usage(ROOT / "data" / "usage.json", now, refresh=args.refresh, only=only)
    if args.json:
        print(json.dumps({k: dict(asdict(v), pace=subscription_pace(v, now)) for k, v in res.items()}, indent=1))
    else:
        for name in SUBSCRIPTIONS:
            if name in res:
                print(line(name, res[name], now))
    sys.stdout.flush()
    os._exit(0)  # do not wait on hung reader threads


if __name__ == "__main__":
    main()

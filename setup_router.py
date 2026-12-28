#!/usr/bin/env python3
"""First-time setup and route bookkeeping for the model router.

  setup_router.py check                       what is set up and what is missing (exit 0 when ready)
  setup_router.py init [--providers P ...]    create routes.json from routes.example.json
  setup_router.py list [--status S] [--json]  routes with their lowest-effort options, for pinging
  setup_router.py mark PROVIDER MODEL STATUS [--note TEXT]   record a ping result
  setup_router.py usage [--allow S ...] [--deny S ...] [--unknown neutral|skip]
                                              which saved logins the router may open to read usage (none until
                                              allowed), and what a pick does when usage is unknown
  setup_router.py new                         models Artificial Analysis has that routes.json lacks, one per line
  setup_router.py map [FILE ...]              add the routes T3 Code offers for them (FILE: orchestrator_capabilities
                                              results as JSON); never changes existing routes. With no FILE it only
                                              records the Artificial Analysis names catalogued models now go by

Providers: claudeAgent, codex, cursor, opencode, antigravity. Statuses: ok, failed, blocked, unchecked.
"""
from __future__ import annotations

import argparse
import json
import shutil
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from mrouter.aa import display_name, find_api_key, parse_models, read_saved  # noqa: E402
from mrouter.files import locked, write_atomic  # noqa: E402
from mrouter.mapping import LOOKED_UP, looked_up, map_offers, new_now  # noqa: E402
from mrouter.routes import (LOGIN_SUBSCRIPTIONS, SETTINGS, STATUSES, UNKNOWN_USAGE, RoutesError,  # noqa: E402
                            effort_value, load_or_exit, load_routes, never_route, options_for, routed_pools,
                            save_routes)
from mrouter.usage_sources import POOLS  # noqa: E402

PROVIDERS = ("claudeAgent", "codex", "cursor", "opencode", "antigravity")
READY_DAYS = 14
# What reading a subscription's usage opens, and where that login is sent (mrouter/login_usage.py).
LOGIN_USE = {"claude": ("Claude Code's saved login", "api.anthropic.com"),
             "opencode-go": ("your OpenCode Go key", "opencode.ai"),
             "antigravity": ("T3 Code's Antigravity sign-in", "googleapis.com")}


def cmd_init(root: Path, providers, force: bool) -> int:
    dest = root / "routes.json"
    if dest.exists() and not force:
        print("routes.json already exists; pass --force to replace it", file=sys.stderr)
        return 1
    data, kept, lost = json.loads((root / "routes.example.json").read_text()), [], []
    try:
        old = json.loads(dest.read_text()) if dest.exists() else {}
    except (OSError, ValueError):
        old = None
    if not isinstance(old, dict):
        lost.append("couldn't read the old routes.json: any usage and pools settings in it are gone")
        old = {}
    for name, check in SETTINGS.items():  # the user's own, which no new list of models should change
        problem = check(old.get(name, {}))
        if problem:
            lost.append("didn't keep your %s settings (%s): set them again" % (name, problem))
        elif old.get(name):
            data[name] = old[name]
            kept.append(name)
    if providers:
        keep = set(providers)
        for m in data["models"]:
            m["routes"] = [r for r in m["routes"] if r["provider"] in keep]
        data["models"] = [m for m in data["models"] if m["routes"]]
    with _changing(root):
        write_atomic(dest, json.dumps(data, indent=2, ensure_ascii=False) + "\n")
    n = sum(len(m["routes"]) for m in data["models"])
    print("wrote routes.json: %d models, %d routes, all unchecked. Next: ping them and mark the results."
          % (len(data["models"]), n))
    if kept:
        print("kept your %s settings" % " and ".join(kept))
    for text in lost:
        print(text)
    return 0


def _path(root: Path) -> Path:
    path = root / "routes.json"
    if not path.exists():
        print("no routes.json: run setup_router.py init first", file=sys.stderr)
        sys.exit(6)
    return path


def _routes(root: Path):
    path = _path(root)
    return path, load_or_exit(path)


def _changing(root: Path):
    """A lock for a command that reads routes.json, changes it and saves it."""
    return locked(root / "data" / "routes.lock")


def cmd_list(root: Path, status, as_json: bool) -> int:
    _, routes = _routes(root)
    rows = [{"key": m.key, "name": m.name, "provider": r.provider, "model": r.model,
             "ping_options": options_for(r, "low"), "status": r.status}
            for m in routes.models for r in m.routes
            if (status is None or r.status == status) and not never_route(r)]  # never-route models aren't pinged
    if as_json:
        print(json.dumps(rows, indent=1))
    else:
        for x in rows:
            print("%-11s %-40s %-9s options %s" % (x["provider"], x["model"], x["status"],
                                                   json.dumps(x["ping_options"])))
    return 0


def cmd_mark(root: Path, provider: str, model: str, status: str, note: str, day: str) -> int:
    path = _path(root)
    note = note.encode("utf-8", "replace").decode("utf-8")  # an error message may hold bytes that aren't text
    with _changing(root):
        routes = load_or_exit(path)
        hits = [r for m in routes.models for r in m.routes if r.provider == provider and r.model == model]
        if not hits:
            print("no route %s %s in routes.json" % (provider, model), file=sys.stderr)
            return 1
        allowed = [r for r in hits if not never_route(r)]
        if not allowed:
            print("%s %s is never routed: %s; not marked" % (provider, model, never_route(hits[0])), file=sys.stderr)
            return 1
        for r in allowed:
            r.status, r.note = status, note
            r.checked = None if status == "unchecked" else day
        save_routes(routes, path)
    print("%s %s: %s" % (provider, model, status))
    return 0


def cmd_usage(root: Path, allow, deny, unknown) -> int:
    path = _path(root)
    if allow or deny or unknown:
        with _changing(root):
            routes = load_or_exit(path)
            if allow or deny:
                routes.usage["logins"] = [s for s in LOGIN_SUBSCRIPTIONS
                                          if s in allow or (s in routes.logins and s not in deny)]
            if unknown:
                routes.usage["unknown"] = unknown
            save_routes(routes, path)
    routes = load_or_exit(path)
    print("Saved logins the router may open to read how much of a plan is left:")
    for s in LOGIN_SUBSCRIPTIONS:
        print("  %-11s  %-7s  %s, sent to %s" % ((s, "allowed" if s in routes.logins else "off") + LOGIN_USE[s]))
    print("While one is off, the router can't balance that plan with the others, or move work away when it runs low.\n"
          "Change it: setup_router.py usage --allow NAME ... or --deny NAME ...\n"
          "Codex needs no login: its usage is in its logs on this computer.\n"
          "Another program can supply any plan's usage instead: docs/usage-sources.md, Readings from the host.")
    print("When usage is unknown: %s" % (
        "skip (picks leave that subscription out; --unknown neutral counts it as evenly paced)"
        if routes.skips_unknown_usage else
        "neutral (counted as evenly paced, with a warning; --unknown skip leaves that subscription out)"))
    return 0


def _aa_models(root: Path):
    raw = read_saved(root / "data" / "aa-latest.json")
    if raw is None:
        print("no scores yet: run refresh.py first", file=sys.stderr)
        sys.exit(4)
    return parse_models(raw)


def cmd_new(root: Path) -> int:
    _, routes = _routes(root)
    for a in new_now(routes, _aa_models(root)):
        print(display_name(a.name))
    return 0


def cmd_map(root: Path, files, day: str) -> int:
    path, _ = _routes(root)  # an invalid catalog is the first thing to fix: say so before anything about scores
    models = _aa_models(root)
    docs = []
    for f in files:
        try:
            docs.append(json.loads(Path(f).read_text()))
        except (OSError, ValueError) as e:
            print("can't read %s: %s" % (f, e), file=sys.stderr)
            return 1
    with _changing(root):
        routes = load_or_exit(path)
        lines, changed = map_offers(routes, models, docs, day)
        if changed:
            backup = root / "data" / ("routes-before-%s.json" % day)
            if not backup.exists():  # a same-day rerun keeps the day's first backup
                shutil.copyfile(path, backup)
            save_routes(routes, path)
            lines.append("backup: data/%s. New routes are unchecked until a ping marks them." % backup.name)
        # Picks name new models until a look-up is on record, then leave them alone for a week.
        write_atomic(root / "data" / LOOKED_UP, json.dumps(looked_up(routes, models, day), indent=1))
    print("\n".join(lines))
    return 0


def cmd_check(root: Path, as_json: bool) -> int:
    report, todo, notes = {}, [], []
    key, where = find_api_key()
    report["aa_key"] = where or "missing"
    if not key:
        todo.append("get a free Artificial Analysis API key and store it (README, Setup step 1)")
    try:
        catalog = load_routes(root / "routes.json") if (root / "routes.json").exists() else None
    except RoutesError as e:
        catalog = None
        report["routes"] = "invalid"
        todo.append("fix routes.json: %s (or restore a backup such as data/routes-before-DATE.json)" % e)
    if catalog is not None:
        counts, no_xhigh = {}, 0
        for m in catalog.models:
            for r in m.routes:
                counts[r.status] = counts.get(r.status, 0) + 1
                # Catalogs from before the xhigh level: these send high's value at xhigh (effort_value), which
                # falls short unless that value is xhigh itself.
                no_xhigh += (r.status == "ok" and bool(r.effort_option) and "xhigh" not in r.effort_values
                             and effort_value(r, "xhigh") == r.effort_values["high"] != "xhigh")
        report["routes"] = counts
        if not counts.get("ok"):
            todo.append("ping your routes and mark the ones that answer: setup_router.py list / mark")
        if no_xhigh:
            notes.append("%d routes have no xhigh effort value, so they send their high value at xhigh: refresh "
                         "the router to add them (README, Updating)" % no_xhigh)
        report["usage"] = {"logins": list(catalog.logins), "unknown": catalog.usage.get("unknown", UNKNOWN_USAGE[0])}
        needed = [s for s in LOGIN_SUBSCRIPTIONS if s in routed_pools(catalog)]
        if needed and "logins" not in catalog.usage:
            todo.append("decide whether the router may open your saved login to read usage of %s: setup_router.py "
                        "usage shows each one, then --allow NAME or --deny NAME" % ", ".join(needed))
        pools = list(POOLS) + sorted({r.pool for m in catalog.models for r in m.routes if r.pool} - set(POOLS))
        for name in catalog.pools:
            if name not in pools:  # a misspelt pool's settings would do nothing
                notes.append("routes.json pools: no pool named %s (pools: %s)" % (name, ", ".join(pools)))
    elif "routes" not in report:
        report["routes"] = "missing"
        todo.append("create routes.json: setup_router.py init [--providers ...]")
    saved = read_saved(root / "data" / "aa-latest.json")
    if saved is not None:
        fetched = str(saved.get("fetched_at", ""))[:10]
        report["scores_fetched"] = fetched
        try:
            age = (date.today() - date.fromisoformat(fetched)).days
        except ValueError:
            age = None
        if age is None or age > READY_DAYS:
            todo.append("scores are old: run refresh.py (pick.py also does this by itself once they are a day old)")
    else:
        report["scores_fetched"] = "never"
        todo.append("fetch scores: refresh.py")
    report["todo"] = todo
    report["notes"] = notes
    report["ready"] = not todo
    if as_json:
        print(json.dumps(report, indent=1))
    else:
        print("Artificial Analysis key: %s" % report["aa_key"])
        routes = report["routes"]
        print("routes.json: %s" % (routes if isinstance(routes, str)
                                   else ", ".join("%d %s" % (n, s) for s, n in sorted(routes.items()))))
        print("scores fetched: %s" % report["scores_fetched"])
        if "usage" in report:
            print("saved logins opened to read usage: %s" % (", ".join(report["usage"]["logins"]) or "none"))
            if catalog.skips_unknown_usage:
                print("plans whose usage isn't known: left out of picks")
        print("ready" if not todo else "to do:\n" + "\n".join("- " + t for t in todo))
        for n in notes:
            print("note: " + n)
    return 0 if not todo else 1


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=ROOT)
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("check")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("init")
    p.add_argument("--providers", nargs="+", choices=PROVIDERS)
    p.add_argument("--force", action="store_true")
    p = sub.add_parser("list")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("mark")
    p.add_argument("provider")  # a built-in provider, or a second account's T3 instance id from routes.json
    p.add_argument("model")
    p.add_argument("status", choices=STATUSES)
    p.add_argument("--note", default="")
    p.add_argument("--day", default=date.today().isoformat())
    p = usage = sub.add_parser("usage")
    p.add_argument("--allow", nargs="+", choices=LOGIN_SUBSCRIPTIONS, default=[])
    p.add_argument("--deny", nargs="+", choices=LOGIN_SUBSCRIPTIONS, default=[])
    p.add_argument("--unknown", choices=UNKNOWN_USAGE)
    sub.add_parser("new")
    p = sub.add_parser("map")
    p.add_argument("files", nargs="*", type=Path)
    p.add_argument("--day", default=date.today().isoformat())
    a = ap.parse_args()
    if a.cmd == "check":
        return cmd_check(a.root, a.json)
    if a.cmd == "init":
        return cmd_init(a.root, a.providers, a.force)
    if a.cmd == "list":
        return cmd_list(a.root, a.status, a.json)
    if a.cmd == "usage":
        both = sorted(set(a.allow) & set(a.deny))
        if both:
            usage.error("%s can't be both allowed and denied" % ", ".join(both))
        return cmd_usage(a.root, a.allow, a.deny, a.unknown)
    if a.cmd == "new":
        return cmd_new(a.root)
    if a.cmd == "map":
        return cmd_map(a.root, a.files, a.day)
    return cmd_mark(a.root, a.provider, a.model, a.status, a.note, a.day)


if __name__ == "__main__":
    sys.exit(main())

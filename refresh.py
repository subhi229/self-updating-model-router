#!/usr/bin/env python3
"""Refresh Artificial Analysis data, scorecard.md and changelog.md.
Usage: refresh.py [--input FILE] [--tier free|pro] [--day YYYY-MM-DD] [--root PATH]
Exit codes: 0 ok, 2 no API key, 3 AA error or nothing scorable (nothing written), 6 not set up."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import time
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from mrouter.aa import ENDPOINTS, AAError, fetch_all, get_api_key, normalize_name, parse_models  # noqa: E402
from mrouter.policy import match_aa, match_efforts  # noqa: E402
from mrouter.render import diff_picks, picks_table, render_changelog_entry, render_scorecard  # noqa: E402
from mrouter.routes import load_routes  # noqa: E402

NO_KEY = ("No Artificial Analysis API key. Set AA_API_KEY, write it to ~/.config/model-router/aa-api-key, "
          "or (macOS) store it in the Keychain service artificialanalysis-api-key. See README, Setup.")
NOT_SET_UP = "not set up: no routes.json. Run setup_router.py init (see README, Setup)."
CHANGELOG_HEAD = "# Model Router Changelog\n\n"
REFUSED = "refused: AA data has no scorable models for routes.json; nothing written"


CREATOR_VENDOR = {
    "anthropic": "anthropic", "openai": "openai", "google": "google", "xai": "xai",
    "moonshot ai": "moonshot", "moonshot": "moonshot", "z ai": "zhipu", "zhipu ai": "zhipu",
    "zhipu": "zhipu", "alibaba": "alibaba", "qwen": "alibaba", "minimax": "minimax",
    "xiaomi": "xiaomi", "tencent": "tencent", "deepseek": "deepseek", "meituan": "meituan",
    "longcat": "meituan"}


def vendor_of(item):
    c = ((item.get("model_creator") or {}).get("name") or "").lower().strip()
    return CREATOR_VENDOR.get(c) or c.replace(" ", "")


def new_aa_names(routes, raw, aa_by_key):
    """AA models from a routes.json vendor that aren't catalogued and are newer than that vendor's newest
    matched model. A vendor with no matched model has no baseline and is skipped."""
    vendors = {m.vendor.lower() for m in routes.models}
    known = {n for m in routes.models for n in m.aa_names}
    matched_ids = {a.id for a in aa_by_key.values()}
    newest = {}
    for it in raw.get("data", []):
        if it.get("id") in matched_ids:
            v = vendor_of(it)
            newest[v] = max(newest.get(v, ""), it.get("release_date") or "")
    out, seen = [], set()
    for it in raw.get("data", []):
        v = vendor_of(it)
        base = normalize_name(it.get("name", ""))
        if (v in vendors and v in newest and (it.get("release_date") or "") > newest[v]
                and base not in known and base not in seen):
            seen.add(base)
            out.append(it["name"])
    return out


def saved_tier(root):
    """The tier the last refresh asked for, so `--tier pro` sticks; free when there is none."""
    try:
        raw = json.loads((root / "data" / "aa-latest.json").read_text())
    except (OSError, ValueError):
        return "free"
    tier = raw.get("requested_tier") or raw.get("tier")
    return tier if tier in ENDPOINTS else "free"


def add_changelog_entry(text, day, entry):
    """The changelog with `entry` first, or in place of an earlier entry for the same day (a same-day rerun)."""
    body = text[len(CHANGELOG_HEAD):] if text.startswith(CHANGELOG_HEAD) else text
    blocks = [b.rstrip("\n") + "\n" for b in re.split(r"(?m)^(?=## )", body) if b.strip()]
    same = [i for i, b in enumerate(blocks) if b.startswith(f"## {day}\n")]
    if same:
        blocks[same[0]] = entry
        blocks = [b for i, b in enumerate(blocks) if i not in same[1:]]
    else:
        blocks.insert(0, entry)
    return CHANGELOG_HEAD + "\n".join(blocks)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--input", type=Path)
    ap.add_argument("--tier", choices=("free", "pro"))
    ap.add_argument("--day", default=date.today().isoformat())
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    root, day = args.root, args.day
    if not (root / "routes.json").exists():
        print(NOT_SET_UP, file=sys.stderr)
        return 6

    requested = args.tier or saved_tier(root)
    if args.input:
        src = json.loads(args.input.read_text())
        requested = args.tier or src.get("requested_tier") or src.get("tier") or "free"
    else:
        key = get_api_key()
        if not key:
            print(NO_KEY, file=sys.stderr)
            return 2
        try:
            src = fetch_all(key, requested)
        except AAError as e:
            print(f"Artificial Analysis fetch failed: {e} (status {e.status})", file=sys.stderr)
            return 3
    tier = args.tier or src.get("tier") or "free"
    fetched = src.get("fetched_at") or f"{day}T00:00:00Z"
    raw = {"tier": tier, "requested_tier": requested if requested in ENDPOINTS else "free",
           "fetched_at": fetched, "data": src.get("data") or []}
    synthetic = bool(src.get("_synthetic"))
    if synthetic:
        raw["_synthetic"] = True

    routes = load_routes(root / "routes.json")
    models = parse_models(raw)
    aa_by_key = match_aa(routes, models)
    if not any(a.intelligence is not None for a in aa_by_key.values()):
        print(REFUSED, file=sys.stderr)
        return 3

    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / f"aa-{day}.json").write_text(json.dumps(raw, indent=1))
    shutil.copyfile(data / f"aa-{day}.json", data / "aa-latest.json")
    unmatched = [m.name for m in routes.models if m.key not in aa_by_key]
    efforts = match_efforts(routes, models)
    table = picks_table(routes, aa_by_key, time.time(), efforts)

    (root / "scorecard.md").write_text(
        render_scorecard(fetched, tier, routes, aa_by_key, table, unmatched, synthetic=synthetic,
                         efforts_by_key=efforts))
    # Diff against the picks from before the day's first run, so a same-day rerun (after the ping) still
    # shows the AA-driven changes.
    latest = data / "picks-latest.json"
    base = data / f"picks-{day}-base.json"
    if not base.exists():
        if latest.exists():
            shutil.copyfile(latest, base)
        else:
            base.write_text("{}")
    old = json.loads(base.read_text())
    diffs = diff_picks(old, table) if old else []
    (data / f"picks-{day}.json").write_text(json.dumps(table, indent=1, ensure_ascii=False))
    shutil.copyfile(data / f"picks-{day}.json", latest)

    entry = render_changelog_entry(day, diffs, unmatched, new_aa_names(routes, raw, aa_by_key))
    cl = root / "changelog.md"
    cl.write_text(add_changelog_entry(cl.read_text() if cl.exists() else "", day, entry))

    print(f"refreshed {day}: {len(models)} AA models, {len(aa_by_key)} matched, "
          f"unmatched: {', '.join(unmatched) or 'none'}; {len(diffs)} pick changes")
    return 0


if __name__ == "__main__":
    sys.exit(main())

#!/usr/bin/env python3
"""Refresh Artificial Analysis data, scorecard.md and changelog.md. The changelog gets an entry on days when a pick
changes; dated copies in data/ are kept for 30 days.
Usage: refresh.py [--input FILE] [--tier free|pro] [--day YYYY-MM-DD] [--root PATH]
Exit codes: 0 ok, 2 no API key, 3 AA error or nothing scorable (nothing written), 6 not set up."""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from mrouter.aa import (ENDPOINTS, AAError, display_name, fetch_all, get_api_key, parse_models,  # noqa: E402
                        read_saved)
from mrouter.policy import match_aa, match_efforts, new_models  # noqa: E402
from mrouter.render import diff_picks, picks_table, render_changelog_entry, render_scorecard  # noqa: E402
from mrouter.files import write_atomic  # noqa: E402
from mrouter.routes import load_or_exit  # noqa: E402

NO_KEY = ("No Artificial Analysis API key. Set AA_API_KEY, write it to ~/.config/model-router/aa-api-key, "
          "or (macOS) store it in the Keychain service artificialanalysis-api-key. See README, Setup.")
NOT_SET_UP = "not set up: no routes.json. Run setup_router.py init (see README, Setup)."
CHANGELOG_HEAD = "# Model Router Changelog\n\n"
REFUSED = "refused: AA data has no scorable models for routes.json; nothing written"
KEEP_DAYS = 30  # how long a day's copy of the rankings and picks stays in data/
DATED_COPY = re.compile(r"(?:aa-(\d{4}-\d{2}-\d{2})|picks-(\d{4}-\d{2}-\d{2})(?:-base)?)\.json")
DATED_ENTRY = re.compile(r"(?m)^## \d{4}-\d{2}-\d{2}$")


def new_model_label(a):
    """A new model for the changelog: its name without the effort, and its best overall score."""
    name = display_name(a.name)
    return name if a.intelligence is None else f"{name} (overall {a.intelligence:g})"


def saved_tier(root):
    """The tier the last refresh asked for, so `--tier pro` sticks; free when there is none."""
    raw = read_saved(root / "data" / "aa-latest.json") or {}
    tier = raw.get("requested_tier") or raw.get("tier")
    return tier if tier in ENDPOINTS else "free"


def read_picks(path):
    """A saved picks table, or {} when there is none or it can't be read (a write cut short)."""
    try:
        got = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) else {}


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


def has_entry(text, day):
    """True when the changelog `text` already has an entry for `day`."""
    return re.search(r"(?m)^## %s$" % re.escape(day), text) is not None


def remove_old_copies(data, day, keep=()):
    """Delete the dated copies this script wrote (`aa-DAY.json`, `picks-DAY.json`, `picks-DAY-base.json`) from more
    than KEEP_DAYS before `day`. Picks fetch the rankings once a day, at about a megabyte a copy. Everything else
    in `data` stays: a file in `keep` (the latest files, or the one this refresh was given, may be an old copy
    under another name), a link, and a copy that can't be deleted. Nothing is deleted for a `day` after today (a
    mistyped year would empty the folder) or one too early to count back from."""
    try:
        today = date.fromisoformat(day)
        oldest = today - timedelta(days=KEEP_DAYS)
        kept = {Path(p).resolve() for p in keep}
        paths = [] if today > date.today() else list(data.iterdir())
    except (ValueError, OverflowError, OSError):
        return
    for path in paths:
        m = DATED_COPY.fullmatch(path.name)
        try:
            if (m and date.fromisoformat(m.group(1) or m.group(2)) < oldest and not path.is_symlink()
                    and path.resolve() not in kept):
                path.unlink()
        except (ValueError, OSError):
            pass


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
    routes = load_or_exit(root / "routes.json")  # first: an invalid catalog is what the user has to fix

    requested = args.tier or saved_tier(root)
    if args.input:
        src = read_saved(args.input)
        if src is None:
            print(f"can't read {args.input}: it is missing or isn't saved Artificial Analysis data; nothing written",
                  file=sys.stderr)
            return 3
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

    models = parse_models(raw)
    aa_by_key = match_aa(routes, models)
    if not any(a.intelligence is not None for a in aa_by_key.values()):
        print(REFUSED, file=sys.stderr)
        return 3

    data = root / "data"
    data.mkdir(parents=True, exist_ok=True)
    saved = json.dumps(raw, indent=1)
    (data / f"aa-{day}.json").write_text(saved)
    write_atomic(data / "aa-latest.json", saved)  # picks read this one: never half a file
    unmatched = [m.name for m in routes.models if m.key not in aa_by_key]
    efforts = match_efforts(routes, models)
    table = picks_table(routes, aa_by_key, time.time(), efforts)
    new = new_models(routes, models, aa_by_key)

    write_atomic(root / "scorecard.md",
                 render_scorecard(fetched, tier, routes, aa_by_key, table, unmatched, synthetic=synthetic,
                                  efforts_by_key=efforts, new_models=new))
    # Diff against the picks from before the day's first run, so a same-day rerun (after the ping) still
    # shows the AA-driven changes.
    latest = data / "picks-latest.json"
    base = data / f"picks-{day}-base.json"
    if not base.exists():
        base.write_text(json.dumps(read_picks(latest), indent=1, ensure_ascii=False))
    old = read_picks(base)
    diffs = diff_picks(old, table) if old else []
    picks = json.dumps(table, indent=1, ensure_ascii=False)
    (data / f"picks-{day}.json").write_text(picks)
    write_atomic(latest, picks)

    entry = render_changelog_entry(day, diffs, unmatched, [new_model_label(a) for a in new])
    cl = root / "changelog.md"
    log = cl.read_text() if cl.exists() else ""
    # A day that changes no pick adds no entry: with a refresh a day, those would bury the days that do. The first
    # entry is always written, and a same-day rerun replaces the day's entry whatever it now says.
    if diffs or not DATED_ENTRY.search(log) or has_entry(log, day):
        write_atomic(cl, add_changelog_entry(log, day, entry))
    remove_old_copies(data, day, keep=[data / "aa-latest.json", latest] + ([args.input] if args.input else []))

    print(f"refreshed {day}: {len(models)} AA models, {len(aa_by_key)} matched, "
          f"unmatched: {', '.join(unmatched) or 'none'}; {len(diffs)} pick changes")
    return 0


if __name__ == "__main__":
    sys.exit(main())

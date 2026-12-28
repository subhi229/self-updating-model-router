#!/usr/bin/env python3
"""A Claude Code status line that also tells the router how much of the Claude plan is left. No login is opened:
Claude Code runs this command with the session as JSON on stdin, plan limits included (`rate_limits`: on Claude
plans, from a session's first reply), and shows the line it prints. The limits are saved for the router in
data/host-usage/claude-code.json. Setup: docs/usage-sources.md, Readings from the host."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from mrouter.files import write_atomic  # noqa: E402
from mrouter.host_usage import FOLDER, VERSION  # noqa: E402

LIMITS = (("five_hour", "5h", 300), ("seven_day", "weekly", 10080))


def replied_at(session, now):
    """When Claude last replied, which is how current the limits are: the line is also redrawn while a session sits
    idle, with the old limits. The session's transcript last changed about then."""
    try:
        return min(now, os.stat(session["transcript_path"]).st_mtime)
    except (KeyError, TypeError, OSError):
        return now


def save(path, observed_at, windows):
    """Save the reading, unless another session already saved a newer one."""
    try:
        if json.loads(path.read_text())["pools"]["claude"]["observed_at"] > observed_at:
            return
    except (OSError, ValueError, KeyError, TypeError):
        pass
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        write_atomic(path, json.dumps({"version": VERSION, "pools": {"claude": {
            "observed_at": observed_at, "confidence": "exact", "windows": windows}}}, indent=1))
    except OSError:
        pass  # the line still shows


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", type=Path, default=ROOT)
    root = ap.parse_args().root
    session = json.load(sys.stdin)
    text, windows = [str((session.get("model") or {}).get("display_name") or "Claude")], []
    for field, name, minutes in LIMITS:
        limit = (session.get("rate_limits") or {}).get(field)
        if limit:
            text.append("%s %.0f%%" % (name, limit["used_percentage"]))
            windows.append({"remaining": max(0.0, 1 - limit["used_percentage"] / 100), "window_minutes": minutes,
                            "resets_at": limit["resets_at"]})
    if windows:
        save(root / "data" / FOLDER / "claude-code.json", replied_at(session, time.time()), windows)
    print("  ".join(text))


if __name__ == "__main__":
    main()

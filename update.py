#!/usr/bin/env python3
"""Update this skill from the git remote it was cloned from. Fast-forward only: edited files or local
commits are left alone, and git-ignored files (routes.json, data/, scorecard.md, changelog.md) are never touched.
Usage: update.py [--check] [--root PATH]
Exit codes: 0 up to date or updated, 7 update available but not applied, 8 can't check for updates.
A file at $XDG_CONFIG_HOME/model-router/no-auto-update (default ~/.config/...) turns automatic updates off.
Standard library only and imports nothing from mrouter, so a broken release can still update itself."""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
UPSTREAM = "@{upstream}"


class GitError(Exception):
    pass


def git(root, *args, timeout=60):
    """Run git in `root` without ever prompting for a password; stdout, or GitError with git's message."""
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0")
    try:
        r = subprocess.run(["git", "-C", str(root), *args], env=env, stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise GitError(str(e))
    if r.returncode:
        raise GitError((r.stderr.strip() or r.stdout.strip() or "git %s failed" % args[0]).splitlines()[0])
    return r.stdout.strip()


def off_file(env=os.environ) -> Path:
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "model-router" / "no-auto-update"


def edited_files(root):
    """Tracked files with changes; untracked files don't count."""
    return [line[3:] for line in git(root, "status", "--porcelain", "--untracked-files=no").splitlines()]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report an update without applying it")
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    shown = args.root.absolute()
    try:
        top = Path(git(shown, "rev-parse", "--show-toplevel")).resolve()
    except GitError:
        top = None
    if top != shown.resolve():
        print("can't check for updates: %s is not a git clone of the skill; reinstall with git clone "
              "to get updates (README, Install)" % shown)
        return 8
    try:
        upstream = git(shown, "rev-parse", "--abbrev-ref", "--symbolic-full-name", UPSTREAM)
    except GitError:
        print("can't check for updates: the checked-out branch has no upstream branch to update from")
        return 8
    try:
        git(shown, "fetch", "--quiet", timeout=120)
    except GitError as e:
        print("can't check for updates: %s" % e)
        return 8
    behind, ahead = (int(n) for n in git(shown, "rev-list", "--left-right", "--count",
                                         "%s...HEAD" % UPSTREAM).split())
    if not behind:
        print("up to date")
        return 0
    found = "%d new commit%s from %s" % (behind, "" if behind == 1 else "s", upstream)
    commits = git(shown, "log", "--format=- %s", "HEAD..%s" % UPSTREAM)

    def not_applied(why):
        print("update available: %s, not applied (%s)\n%s\nUpdate by hand: git -C %s pull"
              % (found, why, commits, shown))
        return 7

    if args.check:
        return not_applied("--check")
    if off_file().exists():
        return not_applied("automatic updates are off: %s exists" % off_file())
    if ahead:
        return not_applied("this copy has its own commits")
    edited = edited_files(shown)
    if edited:
        return not_applied("files in this copy were edited: %s" % ", ".join(edited))
    try:
        git(shown, "merge", "--ff-only", "--quiet", UPSTREAM)
    except GitError as e:
        return not_applied("git couldn't fast-forward: %s" % e)
    print("updated: %s\n%s" % (found, commits))
    return 0


if __name__ == "__main__":
    sys.exit(main())

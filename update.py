#!/usr/bin/env python3
"""Update this skill from the remote branch it was cloned from, fast-forward only.
It leaves the copy as it is when files were edited, the copy has its own commits, a git operation is
unfinished, or the folder is not a clone of its own, and it never overwrites untracked or git-ignored files
(routes.json, data/, scorecard.md, changelog.md). Git runs without a terminal and never asks for a password.
Usage: update.py [--check] [--root PATH]
Exit codes: 0 up to date or updated, 7 update available but not applied (or stopped partway; the message
says which), 8 can't check for updates.
A file at $XDG_CONFIG_HOME/model-router/no-auto-update (default ~/.config/...) turns automatic updates off.
Standard library only and imports nothing from mrouter, so a broken release can still update itself."""
from __future__ import annotations

import argparse
import os
import shlex
import signal
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# `git rev-parse --local-env-vars`: variables that would point git at another repository.
REPO_VARS = ("GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG GIT_CONFIG_PARAMETERS GIT_CONFIG_COUNT "
             "GIT_OBJECT_DIRECTORY GIT_DIR GIT_WORK_TREE GIT_IMPLICIT_WORK_TREE GIT_GRAFT_FILE GIT_INDEX_FILE "
             "GIT_NO_REPLACE_OBJECTS GIT_REPLACE_REF_BASE GIT_PREFIX GIT_SHALLOW_FILE GIT_COMMON_DIR").split()
ENV = dict({k: v for k, v in os.environ.items() if k not in REPO_VARS},
           GIT_TERMINAL_PROMPT="0", GIT_ASKPASS="", SSH_ASKPASS="")
# Present while a merge, rebase, am, cherry-pick or revert is unfinished, or another git command runs.
BUSY = ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "index.lock")


class GitError(Exception):
    pass


def git(root, *args, timeout=60):
    """git's output in `root`. Its own session has no terminal, so nothing it starts (ssh, a password helper)
    can prompt; on timeout the whole session is killed."""
    try:
        p = subprocess.Popen(["git", "-C", str(root), *args], env=ENV, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
    except OSError as e:
        raise GitError("can't run git: %s" % e)
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (AttributeError, OSError):
            p.kill()
        p.communicate()
        raise GitError("git %s took more than %d seconds" % (args[0], timeout))
    if p.returncode:
        lines = err.decode("utf-8", "replace").strip().splitlines()
        raise GitError(lines[0] if lines else "git %s failed" % args[0])
    text = out.decode("utf-8", "replace")
    return text[:-1] if text.endswith("\n") else text


def off_file(env=os.environ) -> Path:
    base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
    return base / "model-router" / "no-auto-update"


def auto_update_off():
    """True when the opt-out file exists, or when its folder can't be read (fail closed)."""
    try:
        return off_file().exists()
    except (OSError, RuntimeError, KeyError):
        return True


def edited_files(root):
    """Tracked files that differ from HEAD, staged or not; untracked files don't count."""
    return [f for f in git(root, "diff", "--name-only", "-z", "HEAD", "--").split("\0") if f]


def busy(root, branch):
    """The first marker of an unfinished git operation or a held lock, or None."""
    names = BUSY + (branch + ".lock",)
    paths = git(root, "rev-parse", *(a for n in names for a in ("--git-path", n))).splitlines()
    return next((n for n, p in zip(names, paths) if (root / p).exists()), None)


def upstream(root):
    """(branch ref, remote, remote branch ref, remote-tracking ref) of the checked-out branch, or None."""
    try:
        branch = git(root, "symbolic-ref", "--quiet", "HEAD")
        name = branch[len("refs/heads/"):]
        remote = git(root, "config", "--get", "branch.%s.remote" % name)
        merge = git(root, "config", "--get", "branch.%s.merge" % name)
        tracking = git(root, "rev-parse", "--symbolic-full-name", "@{upstream}")
    except GitError:
        return None
    if remote == "." or not tracking.startswith("refs/remotes/"):
        return None
    return branch, remote, merge, tracking


def update(root, check):
    try:
        own = (Path(git(root, "rev-parse", "--show-toplevel")).resolve() == root.resolve()
               and not git(root, "rev-parse", "--show-superproject-working-tree"))
    except GitError:
        own = False
    if not own:
        print("can't check for updates: %s is not a clone of its own (it isn't a git clone, or it sits inside "
              "another repository or is a submodule of one); reinstall with git clone (README, Install)" % root)
        return 8
    up = upstream(root)
    if up is None:
        print("can't check for updates: the checked-out branch has no upstream branch on a remote")
        return 8
    branch, remote, merge, tracking = up
    # Only this branch, into only its remote-tracking ref: no tags, no submodules, no configured refspecs.
    git(root, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "--refmap=", remote,
        "+%s:%s" % (merge, tracking), timeout=120)
    new = git(root, "rev-parse", "--verify", "--quiet", tracking + "^{commit}")
    behind, ahead = (int(n) for n in git(root, "rev-list", "--left-right", "--count", "%s...HEAD" % new).split())
    if not behind:
        print("up to date")
        return 0
    found = "%d new commit%s from %s" % (behind, "" if behind == 1 else "s", tracking[len("refs/remotes/"):])
    commits = git(root, "-c", "i18n.logOutputEncoding=UTF-8", "log", "--no-show-signature", "--format=- %s",
                  "HEAD..%s" % new)
    # The same merge this script runs: unlike `git pull`, it won't overwrite a file git ignores (routes.json).
    by_hand = "git -C %s merge --ff-only --no-squash --no-overwrite-ignore %s" % (
        shlex.quote(str(root)), shlex.quote(tracking[len("refs/remotes/"):]))

    def not_applied(why):
        print("update available: %s, not applied (%s)\n%s\nUpdate by hand: %s" % (found, why, commits, by_hand))
        return 7

    if check:
        return not_applied("--check")
    if auto_update_off():
        return not_applied("automatic updates are off: %s exists or can't be read" % off_file())
    if ahead:
        return not_applied("this copy has commits its upstream doesn't: its own, or the upstream was rewritten")
    edited = edited_files(root)
    if edited:
        return not_applied("files in this copy were edited: %s" % ", ".join(edited))
    marker = busy(root, branch)
    if marker:
        return not_applied("a git operation is unfinished or another git command is running: %s exists" % marker)
    old = git(root, "rev-parse", "HEAD")
    try:
        git(root, "-c", "merge.autoStash=false", "merge", "--ff-only", "--no-squash", "--no-overwrite-ignore",
            "--quiet", new)
        error = None
    except GitError as e:
        error = e
    head, clean = git(root, "rev-parse", "HEAD"), not edited_files(root)
    if head == new and clean and error is None:
        print("updated: %s\n%s" % (found, commits))
        return 0
    if head == old and clean:
        return not_applied("git couldn't fast-forward: %s" % (error or "HEAD didn't move"))
    print("update stopped partway (%s); check this copy with: git -C %s status"
          % (error or "HEAD or files don't match the update", shlex.quote(str(root))))
    return 7


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true", help="report an update without applying it")
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    try:
        return update(args.root.absolute(), args.check)
    except (GitError, ValueError) as e:
        print("can't check for updates: %s" % e)
        return 8


if __name__ == "__main__":
    sys.exit(main())

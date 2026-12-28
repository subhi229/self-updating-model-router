#!/usr/bin/env python3
"""Update this skill from the remote branch it was cloned from, fast-forward only.
An update is new code that then runs with your access, so by default this only reports one: the new commits, a
command that shows their changes, and the `--apply COMMIT` command that applies them up to exactly that commit.
A file at $XDG_CONFIG_HOME/model-router/auto-update (default ~/.config/...) turns automatic updates on: new
commits are then applied without a review.
It leaves the copy as it is when files were edited, the copy has its own commits, a git operation is
unfinished, or the folder is not a clone of its own, and it never overwrites untracked or git-ignored files
(routes.json, data/, scorecard.md, changelog.md). Git runs without a terminal and never asks for a password.
Usage: update.py [--check | --apply COMMIT] [--root PATH]
Exit codes: 0 up to date or updated, 7 update available but not applied (or stopped partway; the message
says which), 8 can't check for updates.
Standard library only and imports nothing from mrouter, so a broken release can still update itself."""
from __future__ import annotations

import argparse
import os
import re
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


def auto_updates_off(env=os.environ):
    """Why new commits aren't applied by themselves, or "" when the user turned automatic updates on. A folder that
    can't be read counts as off, and so does one that still has the opt-out file of earlier versions."""
    off = "automatic updates are off"
    try:
        base = Path(env["XDG_CONFIG_HOME"]) if env.get("XDG_CONFIG_HOME") else Path.home() / ".config"
        opt_out = base / "model-router" / "no-auto-update"
        if not (base / "model-router" / "auto-update").exists():
            return off
        return "%s: %s is still there" % (off, opt_out) if opt_out.exists() else ""
    except (OSError, RuntimeError, KeyError):
        return off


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


def full_commit_id(text):
    """A branch or a short id could name something else by the time it is applied."""
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", text):
        raise argparse.ArgumentTypeError("not a full commit id: %r" % text)
    return text


def commits_to(root, last):
    """The commits from HEAD to `last`, newest first: [(id, subject)]."""
    log = git(root, "-c", "i18n.logOutputEncoding=UTF-8", "log", "--no-show-signature", "--format=%H %s",
              "HEAD..%s" % last)
    return [tuple(line.split(" ", 1)) for line in log.split("\n")]


def update(root, check=False, commit=None):
    """Report the new commits, or apply them: up to `commit`, or all of them when automatic updates are on."""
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
    tip = git(root, "rev-parse", "--verify", "--quiet", tracking + "^{commit}")
    behind, ahead = (int(n) for n in git(root, "rev-list", "--left-right", "--count", "%s...HEAD" % tip).split())
    if not behind:
        print("up to date")
        return 0
    name, here = tracking[len("refs/remotes/"):], shlex.quote(str(root))
    waiting = commits_to(root, tip)

    def described(commits):
        return "%d new commit%s from %s" % (len(commits), "" if len(commits) == 1 else "s", name), \
            "\n".join("- " + subject for _, subject in commits)

    # The same merge this script runs: unlike `git pull`, it won't overwrite a file git ignores (routes.json).
    by_hand = "Update by hand: git -C %s merge --ff-only --no-squash --no-overwrite-ignore %s" % (
        here, shlex.quote(name))
    review = "Review: git -C %s diff HEAD %s\nApply: python3 %s%s --apply %s" % (
        here, tip, shlex.quote(str(ROOT / "update.py")), "" if root == ROOT else " --root " + here, tip)

    def not_applied(why, how=by_hand):
        count, subjects = described(waiting)
        print("update available: %s, not applied (%s)\n%s\n%s" % (count, why, subjects, how))
        return 7

    if ahead:
        return not_applied("this copy has commits its upstream doesn't: its own, or the upstream was rewritten")
    edited = edited_files(root)
    if edited:
        return not_applied("files in this copy were edited: %s" % ", ".join(edited))
    marker = busy(root, branch)
    if marker:
        return not_applied("a git operation is unfinished or another git command is running: %s exists" % marker)
    if commit and commit not in dict(waiting):
        return not_applied("%s is not one of them" % commit, review)
    off = "--check" if check else auto_updates_off()
    if off and not commit:
        return not_applied(off, review)
    target = commit or tip
    applied = commits_to(root, target)
    old = git(root, "rev-parse", "HEAD")
    try:
        git(root, "-c", "merge.autoStash=false", "merge", "--ff-only", "--no-squash", "--no-overwrite-ignore",
            "--quiet", target)
        error = None
    except GitError as e:
        error = e
    head, clean = git(root, "rev-parse", "HEAD"), not edited_files(root)
    if head == target and clean and error is None:
        print("updated: %s\n%s" % described(applied))
        newer = len(waiting) - len(applied)
        if newer:
            print("%d newer commit%s available: run update.py again" % (newer, " is" if newer == 1 else "s are"))
        return 0
    if head == old and clean:
        return not_applied("git couldn't fast-forward: %s" % (error or "HEAD didn't move"))
    print("update stopped partway (%s); check this copy with: git -C %s status"
          % (error or "HEAD or files don't match the update", here))
    return 7


def main():
    ap = argparse.ArgumentParser()
    what = ap.add_mutually_exclusive_group()
    what.add_argument("--check", action="store_true", help="only report, also when automatic updates are on")
    what.add_argument("--apply", metavar="COMMIT", type=full_commit_id,
                      help="apply the new commits up to this one, as a report prints it")
    ap.add_argument("--root", type=Path, default=ROOT)
    args = ap.parse_args()
    try:
        return update(args.root.absolute(), args.check, args.apply)
    except (GitError, ValueError) as e:
        print("can't check for updates: %s" % e)
        return 8


if __name__ == "__main__":
    sys.exit(main())

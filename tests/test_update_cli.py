import os
import shlex
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

MR = Path(__file__).resolve().parent.parent


class UpdateCase(unittest.TestCase):
    """update.py against real git repositories: a bare origin, an author clone that pushes, and an install."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.base = Path(self.tmp.name)
        (self.base / "gitconfig").write_text("")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        self.env.update(HOME=str(self.base / "home"), XDG_CONFIG_HOME=str(self.base / "config"),
                        GIT_CONFIG_GLOBAL=str(self.base / "gitconfig"), GIT_CONFIG_NOSYSTEM="1",
                        GIT_AUTHOR_NAME="Test", GIT_AUTHOR_EMAIL="test@example.com",
                        GIT_COMMITTER_NAME="Test", GIT_COMMITTER_EMAIL="test@example.com")
        self.origin = self.base / "origin.git"
        self.git(self.base, "init", "-q", "--bare", "-b", "main", str(self.origin))
        self.author = self.base / "author"
        self.git(self.base, "clone", "-q", str(self.origin), str(self.author))
        self.push_change("SKILL.md", "Initial version")
        self.skill = self.base / "skill"
        self.git(self.base, "clone", "-q", str(self.origin), str(self.skill))
        self.settings = self.base / "config" / "model-router"
        self.settings.mkdir(parents=True)

    def git(self, cwd, *args):
        r = subprocess.run(["git", *args], cwd=cwd, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip()

    def push_change(self, name, subject):
        (self.author / name).write_text(subject + "\n")
        self.git(self.author, "add", name)
        self.git(self.author, "commit", "-q", "-m", subject)
        self.git(self.author, "push", "-q", "origin", "HEAD:main")
        return self.git(self.author, "rev-parse", "HEAD")

    def head(self, repo):
        return self.git(repo, "rev-parse", "HEAD")

    def run_update(self, root, *args, env=None):
        return subprocess.run([sys.executable, str(MR / "update.py"), "--root", str(root), *args],
                              env=dict(self.env, **(env or {})), capture_output=True, text=True, timeout=120)

    def by_hand(self, root):
        return "git -C %s merge --ff-only --no-squash --no-overwrite-ignore origin/main" % shlex.quote(str(root))


class ReviewedUpdateTest(UpdateCase):
    """Unless the user turned automatic updates on, new code is only reported, and what gets applied is the exact
    commit that was reviewed."""

    def printed(self, r):
        """The commands a report prints: {"Review": ..., "Apply": ...}."""
        return dict(x.split(": ", 1) for x in r.stdout.splitlines() if x.startswith(("Review: ", "Apply: ")))

    def sh(self, command):
        return subprocess.run(command, shell=True, env=self.env, capture_output=True, text=True, timeout=120)

    def test_an_update_is_only_reported(self):
        before = self.head(self.skill)
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn("update available: 1 new commit from origin/main, not applied (automatic updates are off)",
                      r.stdout)
        self.assertIn("- Read the Fable cap", r.stdout)
        self.assertEqual(self.head(self.skill), before)
        self.assertFalse((self.skill / "pick.py").exists())
        self.assertIn(new, self.printed(r)["Review"])

    def test_the_printed_commands_show_the_change_and_apply_just_that(self):
        new = self.push_change("pick.py", "Read the Fable cap")
        commands = self.printed(self.run_update(self.skill))
        self.assertIn("+Read the Fable cap", self.sh(commands["Review"]).stdout)
        self.push_change("usage.py", "Pushed after the review")
        r = self.sh(commands["Apply"])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertTrue(r.stdout.startswith("updated: 1 new commit from origin/main\n- Read the Fable cap"), r.stdout)
        self.assertNotIn("Pushed after the review", r.stdout)
        self.assertIn("1 newer commit is available", r.stdout)
        self.assertEqual(self.head(self.skill), new)
        self.assertFalse((self.skill / "usage.py").exists())
        r = self.sh(commands["Apply"])  # again: it is no longer among the new ones
        self.assertEqual((r.returncode, self.head(self.skill)), (7, new), r.stdout + r.stderr)

    def test_apply_needs_a_full_commit_id(self):
        """A branch name would mean whatever it points to by then, not what was reviewed."""
        before = self.head(self.skill)
        new = self.push_change("pick.py", "Read the Fable cap")
        for commit in ("origin/main", "main", "HEAD", new[:12], "--upload-pack=x", ""):
            r = self.run_update(self.skill, "--apply=" + commit)
            self.assertEqual(r.returncode, 2, commit)
        self.assertEqual(self.run_update(self.skill, "--apply").returncode, 2)
        self.assertEqual(self.head(self.skill), before)

    def test_apply_takes_only_a_new_commit_of_the_branch_it_follows(self):
        before = self.head(self.skill)
        self.git(self.author, "checkout", "-q", "-b", "experiment")
        (self.author / "SKILL.md").write_text("experiment\n")
        self.git(self.author, "commit", "-q", "-a", "-m", "Experiment")
        self.git(self.author, "push", "-q", "origin", "experiment")
        experiment = self.head(self.author)
        self.git(self.skill, "fetch", "-q", "origin", "experiment")
        self.git(self.author, "checkout", "-q", "main")
        planted = self.git(self.skill, "commit-tree", "HEAD^{tree}", "-p", "HEAD", "-m", "Planted")
        self.push_change("pick.py", "Read the Fable cap")
        for commit in (experiment, planted, before, "0" * 40):
            r = self.run_update(self.skill, "--apply", commit)
            self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
            self.assertIn("%s is not one of them" % commit, r.stdout)
            self.assertEqual(self.head(self.skill), before)

    def test_apply_leaves_your_own_changes_alone(self):
        new = self.push_change("pick.py", "Read the Fable cap")
        (self.skill / "pick.py").write_text("mine\n")  # untracked, and in the way
        r = self.run_update(self.skill, "--apply", new)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual((self.skill / "pick.py").read_text(), "mine\n")
        (self.skill / "SKILL.md").write_text("my own edit\n")
        r = self.run_update(self.skill, "--apply", new)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn("edited: SKILL.md", r.stdout)
        self.assertEqual(self.printed(r), {})  # applying it would be refused, so it isn't offered
        self.assertEqual((self.skill / "SKILL.md").read_text(), "my own edit\n")

    def test_the_older_opt_out_file_still_counts(self):
        for name in ("auto-update", "no-auto-update"):
            (self.settings / name).write_text("")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual((r.returncode, self.head(self.skill)), (7, before), r.stdout + r.stderr)
        self.assertIn("automatic updates are off: %s" % (self.settings / "no-auto-update"), r.stdout)  # what to delete


class AutomaticUpdateTest(UpdateCase):
    """The user turned automatic updates on: new commits are applied when update.py runs."""

    def setUp(self):
        super().setUp()
        (self.settings / "auto-update").write_text("")

    def test_up_to_date(self):
        before = self.head(self.skill)
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("up to date"), r.stdout)
        self.assertEqual(self.head(self.skill), before)

    def test_fast_forwards_and_lists_new_commits(self):
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith("updated"), r.stdout)
        self.assertIn("Read the Fable cap", r.stdout)
        self.assertEqual(self.head(self.skill), new)
        self.assertEqual((self.skill / "pick.py").read_text(), "Read the Fable cap\n")

    def test_untracked_files_do_not_block_the_update(self):
        # routes.json, data/ and the scorecard are untracked (git-ignored) in a real install.
        (self.skill / "routes.json").write_text("{}\n")
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), new)
        self.assertEqual((self.skill / "routes.json").read_text(), "{}\n")

    def test_edited_files_are_left_alone(self):
        (self.skill / "SKILL.md").write_text("my own edit\n")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertEqual((self.skill / "SKILL.md").read_text(), "my own edit\n")
        self.assertIn("Read the Fable cap", r.stdout)
        self.assertIn("edited: SKILL.md", r.stdout)
        self.assertIn(self.by_hand(self.skill), r.stdout)

    def test_local_commits_are_left_alone(self):
        (self.skill / "notes.md").write_text("mine\n")
        self.git(self.skill, "add", "notes.md")
        self.git(self.skill, "commit", "-q", "-m", "My notes")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertIn(self.by_hand(self.skill), r.stdout)

    def test_untracked_file_in_the_way_leaves_the_copy_unchanged(self):
        (self.skill / "new.py").write_text("mine\n")
        before = self.head(self.skill)
        self.push_change("new.py", "Add new.py")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertEqual((self.skill / "new.py").read_text(), "mine\n")

    def test_no_plain_pull_is_suggested_when_a_local_file_is_in_the_way(self):
        """`git pull` overwrites a file git ignores, such as the user's catalog; the suggested command never does."""
        (self.skill / ".git" / "info" / "exclude").write_text("routes.json\n")
        (self.skill / "routes.json").write_text("my catalog\n")
        self.push_change("routes.json", "Track the catalog by mistake")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual((self.skill / "routes.json").read_text(), "my catalog\n")
        self.assertNotIn("pull", r.stdout)
        hint = self.by_hand(self.skill)
        self.assertIn("Update by hand: " + hint, r.stdout)
        done = subprocess.run(hint, shell=True, env=self.env, capture_output=True, text=True, timeout=60)
        self.assertNotEqual(done.returncode, 0)  # it refuses too, and names the file
        self.assertIn("routes.json", done.stderr)
        self.assertEqual((self.skill / "routes.json").read_text(), "my catalog\n")

    def test_this_repository_tracks_none_of_the_users_files(self):
        r = subprocess.run(["git", "-C", str(MR), "ls-files", "--", "routes.json", "scorecard.md", "changelog.md",
                            "data"], capture_output=True, text=True, timeout=60)
        if r.returncode:
            self.skipTest("not a git checkout")
        self.assertEqual(r.stdout, "")

    def test_check_only_reports(self):
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill, "--check")
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertIn("Read the Fable cap", r.stdout)

    def test_not_a_git_clone(self):
        plain = self.base / "plain"
        plain.mkdir()
        r = self.run_update(plain)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)

    def test_never_pulls_a_repository_the_skill_is_merely_inside(self):
        # The skill copied into a dotfiles repo: pulling would update the dotfiles, not the skill.
        dotfiles = self.base / "dotfiles"
        self.git(self.base, "clone", "-q", str(self.origin), str(dotfiles))
        inside = dotfiles / "skills" / "model-router"
        inside.mkdir(parents=True)
        before = self.head(dotfiles)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(inside)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertEqual(self.head(dotfiles), before)

    def test_branch_without_upstream(self):
        self.git(self.skill, "checkout", "-q", "-b", "local")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)

    def test_unreachable_remote(self):
        self.git(self.skill, "remote", "set-url", "origin", str(self.base / "missing.git"))
        before = self.head(self.skill)
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)


    def test_never_overwrites_an_ignored_file(self):
        (self.author / ".gitignore").write_text("routes.json\ndata/\n")
        self.git(self.author, "add", ".gitignore")
        self.git(self.author, "commit", "-q", "-m", "Ignore your own files")
        self.git(self.author, "push", "-q", "origin", "HEAD:main")
        self.assertEqual(self.run_update(self.skill).returncode, 0)
        (self.skill / "routes.json").write_text("mine\n")
        before = self.head(self.skill)
        (self.author / "routes.json").write_text("theirs\n")
        self.git(self.author, "add", "-f", "routes.json")
        self.git(self.author, "commit", "-q", "-m", "Track routes.json")
        self.git(self.author, "push", "-q", "origin", "HEAD:main")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertEqual((self.skill / "routes.json").read_text(), "mine\n")

    def test_an_inherited_git_dir_never_redirects_the_update(self):
        other = self.base / "other"
        self.git(self.base, "clone", "-q", str(self.origin), str(other))
        before = self.head(other)
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill, env={"GIT_DIR": str(other / ".git")})
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), new)
        self.assertEqual(self.head(other), before)
        self.assertFalse((other / "pick.py").exists())

    def test_check_never_moves_another_branch(self):
        self.git(self.skill, "config", "--add", "remote.origin.fetch", "+refs/heads/main:refs/heads/work")
        self.git(self.skill, "checkout", "-q", "-b", "work")
        (self.skill / "notes.md").write_text("mine\n")
        self.git(self.skill, "add", "notes.md")
        self.git(self.skill, "commit", "-q", "-m", "My notes")
        work = self.head(self.skill)
        self.git(self.skill, "checkout", "-q", "main")
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill, "--check")
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.git(self.skill, "rev-parse", "work"), work)

    def test_never_asks_for_a_password(self):
        class Deny(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(401)
                self.send_header("WWW-Authenticate", 'Basic realm="private"')
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Deny)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        asked = self.base / "asked"
        askpass = self.base / "askpass.sh"
        askpass.write_text("#!/bin/sh\ntouch %s\necho secret\n" % shlex.quote(str(asked)))
        askpass.chmod(0o755)
        self.git(self.skill, "remote", "set-url", "origin", "http://127.0.0.1:%d/repo.git" % server.server_port)
        r = self.run_update(self.skill, env={"GIT_ASKPASS": str(askpass), "SSH_ASKPASS": str(askpass)})
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertFalse(asked.exists())

    def test_deleted_upstream_branch_installs_nothing(self):
        before = self.head(self.skill)
        self.push_change("pick.py", "Withdrawn change")
        self.assertEqual(self.run_update(self.skill, "--check").returncode, 7)
        self.git(self.origin, "config", "receive.denyDeleteCurrent", "ignore")
        self.git(self.author, "push", "-q", "origin", ":main")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)

    def test_commit_subjects_in_another_encoding(self):
        self.git(self.skill, "config", "i18n.logOutputEncoding", "ISO-8859-1")
        new = self.push_change("pick.py", "Caf\u00e9 fix")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), new)
        self.assertIn("Caf\u00e9 fix", r.stdout)

    def test_unreadable_config_folder_counts_as_automatic_updates_off(self):
        self.settings.chmod(0)
        self.addCleanup(self.settings.chmod, 0o755)
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)

    def test_merge_options_in_git_config_cannot_fake_an_update(self):
        self.git(self.skill, "config", "branch.main.mergeOptions", "--squash")
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), new)

    def test_stale_lock_file_leaves_the_copy_untouched(self):
        lock = self.skill / ".git" / "refs" / "heads" / "main.lock"
        lock.write_text("")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertEqual(self.git(self.skill, "status", "--porcelain"), "")

    def test_never_updates_a_submodule(self):
        parent = self.base / "parent"
        self.git(self.base, "init", "-q", "-b", "main", str(parent))
        self.git(parent, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.origin), "skill")
        self.git(parent, "commit", "-q", "-m", "Add the skill")
        sub = parent / "skill"
        self.git(sub, "checkout", "-q", "main")
        before = self.head(sub)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(sub)
        self.assertEqual(r.returncode, 8, r.stdout + r.stderr)
        self.assertEqual(self.head(sub), before)

    def test_unfinished_git_operation_is_left_alone(self):
        (self.skill / ".git" / "rebase-apply").mkdir()
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)

    def test_paths_with_spaces(self):
        spaced = self.base / "my skill "
        self.git(self.base, "clone", "-q", str(self.origin), str(spaced))
        new = self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(spaced)
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(self.head(spaced), new)
        (spaced / "SKILL.md").write_text("my own edit\n")
        self.push_change("usage.py", "Another change")
        r = self.run_update(spaced)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertIn(self.by_hand(spaced), r.stdout)

if __name__ == "__main__":
    unittest.main()

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

MR = Path(__file__).resolve().parent.parent


class UpdateCliTest(unittest.TestCase):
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

    def run_update(self, root, *args):
        return subprocess.run([sys.executable, str(MR / "update.py"), "--root", str(root), *args],
                              env=self.env, capture_output=True, text=True, timeout=120)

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
        self.assertIn("git -C %s pull" % self.skill, r.stdout)

    def test_local_commits_are_left_alone(self):
        (self.skill / "notes.md").write_text("mine\n")
        self.git(self.skill, "add", "notes.md")
        self.git(self.skill, "commit", "-q", "-m", "My notes")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertIn("git -C %s pull" % self.skill, r.stdout)

    def test_untracked_file_in_the_way_leaves_the_copy_unchanged(self):
        (self.skill / "new.py").write_text("mine\n")
        before = self.head(self.skill)
        self.push_change("new.py", "Add new.py")
        r = self.run_update(self.skill)
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertEqual((self.skill / "new.py").read_text(), "mine\n")

    def test_check_only_reports(self):
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill, "--check")
        self.assertEqual(r.returncode, 7, r.stdout + r.stderr)
        self.assertEqual(self.head(self.skill), before)
        self.assertIn("Read the Fable cap", r.stdout)

    def test_opt_out_file_turns_automatic_updates_off(self):
        off = self.base / "config" / "model-router" / "no-auto-update"
        off.parent.mkdir(parents=True)
        off.write_text("")
        before = self.head(self.skill)
        self.push_change("pick.py", "Read the Fable cap")
        r = self.run_update(self.skill)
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


if __name__ == "__main__":
    unittest.main()

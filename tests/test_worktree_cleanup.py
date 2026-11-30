from pathlib import Path
from shutil import which
import subprocess
from tempfile import TemporaryDirectory
import unittest

from worktree_cleanup import cleanup_worktree
from security_runtime import child_environment


@unittest.skipUnless(which("git"), "git is required")
class WorktreeCleanupTest(unittest.TestCase):
    def setUp(self):
        self.temp = TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.git("init", "-b", "main")
        (self.root / ".gitignore").write_text(".codeagent/\n", encoding="utf-8")
        (self.root / "a.py").write_text("original\n", encoding="utf-8")
        self.git("add", ".")
        self.git("commit", "-m", "initial")
        self.target = self.root / ".codeagent" / "worktrees" / "test-job"
        self.git("worktree", "add", "-b", "codeagent/team/test-job", str(self.target))

    def git(self, *args, cwd=None):
        result = subprocess.run(["git", "-c", "user.name=Runtime Tests", "-c", "user.email=runtime@example.invalid",
                                 "-c", "core.hooksPath=" + str(self.root / ".disabled-hooks"), *args], cwd=cwd or self.root,
                                env=child_environment(),
                                capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        return result.stdout.strip()

    def test_dirty_and_untracked_files_are_retained(self):
        commit = self.git("rev-parse", "HEAD")
        for name in ("a.py", "new.py"):
            with self.subTest(file=name):
                target = self.target / name
                target.write_text("user work\n", encoding="utf-8")
                self.assertEqual(cleanup_worktree(self.root, self.target, commit)["reason"], "uncommitted_changes")
                self.assertTrue(target.exists())
                if name == "a.py":
                    self.git("restore", name, cwd=self.target)

    def test_unmerged_commits_are_retained(self):
        main = self.git("rev-parse", "HEAD")
        (self.target / "a.py").write_text("new\n", encoding="utf-8")
        self.git("add", "a.py", cwd=self.target)
        self.git("commit", "-m", "team change", cwd=self.target)
        self.assertEqual(cleanup_worktree(self.root, self.target, main)["reason"], "unmerged_commits")
        team = self.git("rev-parse", "HEAD", cwd=self.target)
        self.assertEqual(cleanup_worktree(self.root, self.target, team)["reason"], "integration_not_in_main_workspace")

    def test_integrated_clean_worktree_is_removed_but_branch_is_retained(self):
        (self.target / "a.py").write_text("new\n", encoding="utf-8")
        self.git("add", "a.py", cwd=self.target)
        self.git("commit", "-m", "team change", cwd=self.target)
        self.git("merge", "--ff-only", "codeagent/team/test-job")
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(cleanup_worktree(self.root, self.target, commit)["status"], "cleaned")
        self.assertFalse(self.target.exists())
        self.assertEqual(self.git("rev-parse", "codeagent/team/test-job"), commit)
        self.assertEqual(cleanup_worktree(self.root, self.target, commit)["reason"], "already_removed")

    def test_unmanaged_paths_are_never_removed(self):
        commit = self.git("rev-parse", "HEAD")
        self.assertEqual(cleanup_worktree(self.root, self.root, commit)["reason"], "unmanaged_path")
        prefix = self.target.with_name("test")
        self.assertEqual(cleanup_worktree(self.root, prefix, commit)["reason"], "already_removed")
        self.assertTrue(self.target.exists())


if __name__ == "__main__":
    unittest.main()

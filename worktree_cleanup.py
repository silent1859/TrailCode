"""Conservative worktree collection after explicit integration registration."""

from pathlib import Path
import subprocess

from security_runtime import child_environment


def cleanup_worktree(workspace, path, integration_commit):
    root = Path(workspace).resolve()
    target = Path(path)
    expected_parent = root / ".codeagent" / "worktrees"
    if not target.is_absolute() or target.resolve() != target or target.parent != expected_parent:
        return {"status": "retained", "reason": "unmanaged_path"}

    def git(*arguments):
        return subprocess.run(["git", *arguments], cwd=root, env=child_environment(), stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)

    listed = git("worktree", "list", "--porcelain")
    registered = {line[len("worktree "):] for line in listed.stdout.replace("\\", "/").splitlines() if line.startswith("worktree ")}
    if not listed.returncode and not target.exists() and target.as_posix() not in registered:
        return {"status": "cleaned", "reason": "already_removed"}
    if listed.returncode or target.as_posix() not in registered:
        return {"status": "retained", "reason": "not_registered"}
    dirty = git("-C", str(target), "status", "--porcelain", "--untracked-files=all")
    if dirty.returncode or dirty.stdout:
        return {"status": "retained", "reason": "uncommitted_changes"}
    head = git("-C", str(target), "rev-parse", "HEAD")
    if head.returncode or git("merge-base", "--is-ancestor", head.stdout.strip(), integration_commit).returncode:
        return {"status": "retained", "reason": "unmerged_commits"}
    if git("merge-base", "--is-ancestor", integration_commit, "HEAD").returncode:
        return {"status": "retained", "reason": "integration_not_in_main_workspace"}
    result = git("worktree", "remove", str(target))
    return {"status": "cleaned" if result.returncode == 0 else "retained",
            "reason": "removed" if result.returncode == 0 else "git_refused"}

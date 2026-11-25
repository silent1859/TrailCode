"""Find workspace files by their path pattern using ripgrep."""

from pathlib import Path, PureWindowsPath
import subprocess


MAX_FILES = 100
SEARCH_TIMEOUT = 10


def glob_option(pattern):
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("'pattern' must be a non-empty string")
    pattern = pattern.replace("\\", "/")
    path = PureWindowsPath(pattern)
    if path.anchor or ".." in path.parts or pattern.startswith("!"):
        raise ValueError("Use an inclusive glob pattern relative to the workspace")
    return f"--glob={pattern}"


def run_rg(workspace, *args):
    try:
        result = subprocess.run(
            ["rg", "--no-config", "--color=never", "--sort=path", *args],
            cwd=workspace, stdin=subprocess.DEVNULL, capture_output=True,
            encoding="utf-8", errors="replace", timeout=SEARCH_TIMEOUT,
        )
    except FileNotFoundError as exc:
        raise RuntimeError("Search requires ripgrep (rg) on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"Search timed out after {SEARCH_TIMEOUT}s. Narrow the file pattern") from exc
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stderr.strip() or f"ripgrep exited with code {result.returncode}")
    return result.stdout


def glob_files(workspace, *, pattern):
    try:
        output = run_rg(workspace, "--files", "--null", glob_option(pattern), "--", ".")
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc)}
    paths = output.rstrip("\0").split("\0") if output else []
    return {
        "paths": [Path(path).as_posix() for path in paths[:MAX_FILES]],
        "truncated": len(paths) > MAX_FILES,
    }

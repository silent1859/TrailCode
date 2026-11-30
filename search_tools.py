"""Find workspace paths and matching lines using ripgrep."""

from base64 import b64decode
import json
from pathlib import Path, PureWindowsPath
import subprocess
from tempfile import TemporaryFile
from security_runtime import PRIVATE_PARTS, child_environment


MAX_FILES = 100
MAX_MATCHES = 40
MAX_PREVIEW_CHARS = 240
MAX_PATTERN_CHARS = 1_000
SEARCH_TIMEOUT = 10
GREP_EXCLUSIONS = ("--iglob=!*.env", "--iglob=!.env.*", "--iglob=!.venv", *[f"--iglob=!{part}" for part in sorted(PRIVATE_PARTS)])


def glob_option(pattern):
    if not isinstance(pattern, str) or not pattern.strip():
        raise ValueError("'pattern' must be a non-empty string")
    pattern = pattern.replace("\\", "/")
    path = PureWindowsPath(pattern)
    if path.anchor or ".." in path.parts or pattern.startswith("!"):
        raise ValueError("Use an inclusive glob pattern relative to the workspace")
    return f"--glob={pattern}"


def run_rg(workspace, *args, stdout=subprocess.PIPE):
    try:
        result = subprocess.run(
            ["rg", "--no-config", "--color=never", "--sort=path", *args],
            cwd=workspace, stdin=subprocess.DEVNULL, stdout=stdout, stderr=subprocess.PIPE,
            encoding="utf-8", errors="replace", timeout=SEARCH_TIMEOUT,
            env=child_environment(),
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
        output = run_rg(workspace, "--files", "--null", glob_option(pattern), *GREP_EXCLUSIONS, "--", ".")
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc)}
    paths = output.rstrip("\0").split("\0") if output else []
    return {
        "paths": [Path(path).as_posix() for path in paths[:MAX_FILES]],
        "truncated": len(paths) > MAX_FILES,
    }


def rg_bytes(value):
    return value["text"].encode("utf-8") if "text" in value else b64decode(value["bytes"])


def line_preview(data):
    raw = rg_bytes(data["lines"])
    text = raw.decode("utf-8", errors="replace").rstrip("\r\n")
    if len(text) <= MAX_PREVIEW_CHARS:
        return text
    offset = data["submatches"][0]["start"] if data["submatches"] else 0
    match_char = len(raw[:offset].decode("utf-8", errors="replace"))
    start = max(0, min(match_char - MAX_PREVIEW_CHARS // 3, len(text) - MAX_PREVIEW_CHARS))
    end = start + MAX_PREVIEW_CHARS
    return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")


def grep_files(workspace, *, pattern, glob=None, regex=False):
    if (not isinstance(pattern, str) or not 1 <= len(pattern) <= MAX_PATTERN_CHARS
            or any(char in pattern for char in "\0\r\n")):
        return {"error": f"'pattern' must be a single line of 1-{MAX_PATTERN_CHARS} characters"}
    if type(regex) is not bool:
        return {"error": "'regex' must be a boolean"}

    matches = []
    try:
        options = ["--json", "--max-filesize=2M", f"--max-count={MAX_MATCHES + 1}"]
        if not regex:
            options.append("--fixed-strings")
        if glob is not None:
            options.append(glob_option(glob))
        with TemporaryFile(mode="w+t", encoding="utf-8") as output:
            run_rg(workspace, *options, *GREP_EXCLUSIONS, "--", pattern, ".", stdout=output)
            output.seek(0)
            for line in output:
                record = json.loads(line)
                if record["type"] != "match":
                    continue
                if len(matches) == MAX_MATCHES:
                    return {"matches": matches, "truncated": True}
                data = record["data"]
                path = rg_bytes(data["path"]).decode("utf-8", errors="replace")
                matches.append({"path": Path(path).as_posix(), "line": data["line_number"], "text": line_preview(data)})
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc)}
    return {"matches": matches, "truncated": False}

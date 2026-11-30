"""Workspace file boundaries and subprocess environment construction."""

import os
from pathlib import Path


PRIVATE_PARTS = {".codeagent", ".git", ".ssh", ".aws", ".gnupg", ".codex", ".settings"}


def check_data_path(workspace, path):
    root = Path(workspace).resolve()
    target = Path(path).resolve()
    if not target.is_relative_to(root):
        raise ValueError("Path is outside the workspace")
    parts = [part.casefold() for part in target.relative_to(root).parts]
    if any(part in PRIVATE_PARTS or part == ".env" or part.endswith(".env") or part.startswith(".env.") for part in parts):
        raise ValueError("This path contains private runtime or credential data")
    return target


def child_environment():
    allowed = {"PATH", "PATHEXT", "SYSTEMROOT", "WINDIR", "COMSPEC", "TEMP", "TMP", "TMPDIR",
               "LANG", "LC_ALL", "LC_CTYPE", "TZ", "VIRTUAL_ENV", "CONDA_PREFIX", "CONDA_DEFAULT_ENV"}
    return {key: value for key, value in os.environ.items() if key.upper() in allowed}

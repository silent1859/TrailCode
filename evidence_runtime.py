"""Identify the exact source tree used by a validation command."""

from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess

from security_runtime import check_data_path, child_environment
from execution_runtime import CURRENT_RUN


def code_fingerprint(workspace):
    root = Path(workspace).resolve()
    control = CURRENT_RUN.get()
    if control:
        control.check()
    try:
        result = subprocess.run(["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
                                cwd=root, env=child_environment(), capture_output=True,
                                timeout=min(10, control.remaining()) if control else 10)
    except FileNotFoundError:
        result = None
    if result is None or result.returncode:
        paths = []
        for directory, children, files in os.walk(root):
            if control:
                control.check()
            children[:] = [name for name in children if not name.startswith(".") and name not in {"__pycache__", "node_modules"}]
            paths.extend((Path(directory) / name).relative_to(root).as_posix() for name in files)
    else:
        paths = result.stdout.decode("utf-8", errors="strict").rstrip("\0").split("\0") if result.stdout else []
    entries = []
    for relative in sorted(set(paths)):
        if control:
            control.check()
        try:
            path = check_data_path(root, root / relative)
            if path.is_file():
                hashed = sha256()
                with path.open("rb") as file:
                    while data := file.read(65536):
                        if control:
                            control.check()
                        hashed.update(data)
                entries.append((relative, hashed.hexdigest()))
            else:
                entries.append((relative, "missing"))
        except ValueError:
            continue
    return sha256(json.dumps(entries).encode("utf-8")).hexdigest()

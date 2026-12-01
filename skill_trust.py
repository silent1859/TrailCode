"""User-owned content approvals, kept outside the editable project workspace."""

from hashlib import sha256
import json
import os
from pathlib import Path
import tempfile


MAX_FILES = 256
MAX_BYTES = 4 * 1024 * 1024
MAX_ENTRIES = 1024


def snapshot(directory):
    directory = Path(directory)
    if directory.is_symlink() or directory.resolve() != directory.absolute():
        raise ValueError("Skill directories cannot be redirected")
    files, total, entries, pending = {}, 0, 0, [directory]
    while pending:
        with os.scandir(pending.pop()) as scan:
            for entry in scan:
                entries += 1
                if entries > MAX_ENTRIES:
                    raise ValueError("Skill directory contains too many entries")
                path = Path(entry.path)
                if entry.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
                    raise ValueError("Skill files and directories cannot be redirected")
                if entry.is_dir(follow_symlinks=False):
                    pending.append(path)
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                if len(files) >= MAX_FILES:
                    raise ValueError("Skill contains too many files")
                with path.open("rb") as stream:
                    data = stream.read(MAX_BYTES - total + 1)
                total += len(data)
                if total > MAX_BYTES:
                    raise ValueError("Skill content exceeds the 4 MiB trust limit")
                if not path.resolve().is_relative_to(directory):
                    raise ValueError("Skill file escaped its directory")
                files[path.relative_to(directory).as_posix()] = data
    if "SKILL.md" not in files:
        raise ValueError("Skill manifest is missing")
    digest = sha256()
    for name, data in sorted(files.items()):
        encoded = name.encode("utf-8")
        digest.update(len(encoded).to_bytes(8, "big") + encoded)
        digest.update(len(data).to_bytes(8, "big") + data)
    return digest.hexdigest(), files


class SkillTrustStore:
    def __init__(self, path=None):
        self.path = Path(path) if path is not None else Path.home() / ".trailcode" / "trusted_skills.json"

    def key(self, workspace, name, directory):
        return sha256(json.dumps([str(Path(workspace).resolve()), name, str(Path(directory).resolve())],
                                 ensure_ascii=False).encode("utf-8")).hexdigest()

    def _load(self):
        try:
            if self.path.is_symlink():
                return {}
            value = json.loads(self.path.read_text(encoding="utf-8"))
            return {key: item for key, item in value.items() if isinstance(key, str) and isinstance(item, str)}
        except (OSError, ValueError, AttributeError):
            return {}

    def trusted(self, workspace, name, directory, fingerprint):
        return self._load().get(self.key(workspace, name, directory)) == fingerprint

    def approve(self, workspace, name, directory, fingerprint):
        if self.path.is_symlink():
            raise ValueError("Skill trust store cannot be a symbolic link")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.parent.resolve() != self.path.parent.absolute():
            raise ValueError("Skill trust directory cannot be redirected")
        records = self._load()
        records[self.key(workspace, name, directory)] = fingerprint
        temporary = None
        try:
            with tempfile.NamedTemporaryFile("w", dir=self.path.parent, encoding="utf-8", delete=False) as stream:
                temporary = Path(stream.name)
                json.dump(records, stream, ensure_ascii=False, indent=2)
            os.replace(temporary, self.path)
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

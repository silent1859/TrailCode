"""Workspace-scoped Markdown memories and their human-readable index."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
import re
import shutil
from tempfile import NamedTemporaryFile
from uuid import uuid4

import yaml


MEMORY_TYPES = {"user", "feedback", "project", "reference"}
BACKUPS_KEPT = 5
MAX_FILE_BYTES = 16_384
INDEX_NAME = "MEMORY.md"
NAME_PATTERN = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
RESERVED_NAME = re.compile(r"memory|con|prn|aux|nul|com[0-9]|lpt[0-9]")
BACKUP_NAME = re.compile(r"\d{8}T\d{12}Z-[a-f0-9]{8}")
SECRET_PATTERN = re.compile(
    r"sk-[A-Za-z0-9_-]{16,}|(?:gh[pousr]_|github_pat_)[A-Za-z0-9_]{20,}"
    r"|AKIA[A-Z0-9]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?:api[_ -]?key|token|secret|password|passwd)\s*[:=]\s*['\"]?[^\s'\"]{8,}",
    re.IGNORECASE,
)


def contains_secret(text):
    return bool(SECRET_PATTERN.search(text))


@dataclass(frozen=True)
class Memory:
    name: str
    type: str
    description: str
    body: str

    @classmethod
    def parse(cls, item):
        if not isinstance(item, dict) or set(item) != {"name", "type", "description", "body"}:
            raise ValueError("Memory must contain name, type, description and body")
        if any(not isinstance(value, str) for value in item.values()):
            raise ValueError("Memory fields must be strings")
        name, kind = item["name"].strip(), item["type"].strip()
        description, body = item["description"].strip(), item["body"].strip()
        if len(name) > 64 or not NAME_PATTERN.fullmatch(name) or RESERVED_NAME.fullmatch(name):
            raise ValueError("Invalid memory name")
        if kind not in MEMORY_TYPES:
            raise ValueError("Unknown memory type")
        if not description or len(description) > 300 or not description.isprintable():
            raise ValueError("Memory description must be a printable line of at most 300 characters")
        if not body or len(body) > 2_000 or not all(char.isprintable() or char in "\t\r\n" for char in body):
            raise ValueError("Memory body must be text of at most 2000 characters")
        if contains_secret("\n".join((name, description, body))):
            raise ValueError("Memory resembles a credential")
        return cls(name, kind, description, body)

    def document(self):
        header = yaml.safe_dump(
            {"name": self.name, "type": self.type, "description": self.description},
            allow_unicode=True, sort_keys=False,
        )
        return f"---\n{header}---\n\n{self.body}\n".encode("utf-8")


def atomic_write(path, data):
    staged = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as file:
            staged = Path(file.name)
            file.write(data)
        staged.replace(path)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


class MemoryStore:
    def __init__(self, workspace):
        self.workspace = Path(workspace).resolve()

    def directory(self):
        root = (self.workspace / ".codeagent" / "memory").resolve()
        if not root.is_relative_to(self.workspace) or root == self.workspace:
            raise ValueError("Memory directory is outside the workspace")
        return root

    def list(self):
        root = self.directory()
        records = {}
        for path in sorted(root.glob("*.md")):
            if path.name == INDEX_NAME or path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open(encoding="utf-8-sig") as file:
                    text = file.read(MAX_FILE_BYTES + 1)
                if len(text) > MAX_FILE_BYTES or not text.startswith("---\n"):
                    continue
                header, closing, body = text[4:].partition("\n---\n")
                metadata = yaml.safe_load(header) if closing else None
                if not isinstance(metadata, dict):
                    continue
                record = Memory.parse({**metadata, "body": body})
                if record.name == path.stem:
                    records[record.name] = record
            except (OSError, ValueError, yaml.YAMLError):
                continue
        return records

    def save(self, records, *, expected=None, backup=False):
        previous = self.list()
        if expected is not None and previous != expected:
            raise ValueError("Project memories changed since they were read")
        if previous == records:
            return
        for name, item in records.items():
            if not isinstance(item, Memory) or name != item.name or Memory.parse(asdict(item)) != item:
                raise ValueError("Invalid memory record")
        root = self.directory()
        root.mkdir(parents=True, exist_ok=True)
        index = root / INDEX_NAME
        changes = {}
        for name in sorted(previous.keys() | records.keys()):
            path = root / f"{name}.md"
            if path.is_symlink() or (path.exists() and (not path.is_file() or name not in previous)):
                raise ValueError(f"Memory path conflicts with an unmanaged file: {name}")
            if name not in records:
                changes[path] = None
            elif previous.get(name) != records[name]:
                changes[path] = records[name].document()
        if index.is_symlink() or (index.exists() and not index.is_file()):
            raise ValueError("Invalid memory index path")
        changes[index] = "".join(
            f"- [{item.name}]({item.name}.md) — {item.description}\n"
            for item in sorted(records.values(), key=lambda record: record.name)
        ).encode("utf-8")

        snapshot = {path: path.read_bytes() if path.exists() else None for path in changes}
        if backup:
            files = {f"{name}.md": (root / f"{name}.md").read_bytes() for name in previous}
            if snapshot[index] is not None:
                files[INDEX_NAME] = snapshot[index]
            self.backup(root, files)

        applied = []
        try:
            for path, data in changes.items():
                if data is None:
                    path.unlink()
                else:
                    atomic_write(path, data)
                applied.append(path)
        except OSError:
            for path in reversed(applied):
                if snapshot[path] is None:
                    path.unlink(missing_ok=True)
                else:
                    atomic_write(path, snapshot[path])
            raise

    def backup(self, root, files):
        backups = root / ".backup"
        if backups.is_symlink() or backups.resolve().parent != root:
            raise ValueError("Invalid memory backup directory")
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        target = backups / f"{stamp}-{uuid4().hex[:8]}"
        target.mkdir(parents=True)
        for name, data in files.items():
            (target / name).write_bytes(data)
        versions = sorted(
            path for path in backups.iterdir()
            if BACKUP_NAME.fullmatch(path.name) and path.is_dir() and not path.is_symlink()
            and path.resolve().parent == backups
        )
        for old in versions[:-BACKUPS_KEPT]:
            shutil.rmtree(old)

"""Write-ahead file evidence and conflict-aware, restartable turn undo."""

from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from memory_store import atomic_write
from execution_runtime import CURRENT_RUN
from security_runtime import check_data_path


def digest(data):
    return sha256(data).hexdigest() if data is not None else None


class FileCheckpoints:
    def __init__(self, workspace, session_id, turn_id, journal=None):
        self.workspace = Path(workspace).resolve()
        for value in (str(session_id), str(turn_id)):
            if not value or any(char not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for char in value):
                raise ValueError("Invalid checkpoint identifier")
        self.directory = self.workspace / ".codeagent" / "checkpoints" / str(session_id) / str(turn_id)
        self.journal = journal
        self.manifest = {"version": 1, "status": "active", "files": {}}

    def check_directory(self):
        if self.directory.resolve() != self.directory:
            raise ValueError("Checkpoint directory cannot be redirected")

    def save(self):
        self.check_directory()
        self.directory.mkdir(parents=True, exist_ok=True)
        atomic_write(self.directory / "manifest.json", json.dumps(self.manifest, ensure_ascii=False).encode("utf-8"))

    def before(self, target, original, intended, operation=None):
        self.check_directory()
        target = check_data_path(self.workspace, target)
        relative = target.relative_to(self.workspace).as_posix()
        record = self.manifest["files"].get(relative)
        if record is None:
            record = {"before": digest(original), "after": digest(original), "committed": False}
            self.manifest["files"][relative] = record
            if original is not None:
                saved = self.directory / "originals" / relative
                saved.parent.mkdir(parents=True, exist_ok=True)
                if saved.resolve() != saved:
                    raise ValueError("Checkpoint original cannot be redirected")
                atomic_write(saved, original)
        record["intended"] = digest(intended)
        record["committed"] = False
        record["operation"] = str(operation) if operation else None
        self.save()
        evidence = {"path": relative, "before": digest(original), "intended": digest(intended)}
        if self.journal is not None and operation is not None:
            self.journal.file_intent(operation, evidence)
        return relative

    def after(self, relative):
        target = check_data_path(self.workspace, self.workspace / relative)
        actual = digest(target.read_bytes())
        record = self.manifest["files"][relative]
        if actual != record["intended"]:
            raise OSError("File content differs from the approved write")
        record.update(after=actual, committed=True)
        self.save()

    @classmethod
    def latest(cls, workspace, session_id):
        root = Path(workspace).resolve() / ".codeagent" / "checkpoints" / str(session_id)
        if not root.exists():
            return None
        if root.resolve() != root:
            raise ValueError("Checkpoint directory cannot be redirected")
        for path in sorted(root.glob("*/manifest.json"), key=lambda p: p.stat().st_mtime_ns, reverse=True):
            if path.is_symlink() or path.parent.resolve() != path.parent:
                raise ValueError("Checkpoint files cannot be redirected")
            record = json.loads(path.read_text(encoding="utf-8"))
            if record.get("status") != "undone" and record.get("files"):
                instance = cls(workspace, session_id, path.parent.name)
                instance.directory = path.parent
                instance.manifest = record
                return instance
        return None

    def undo(self, confirm):
        self.check_directory()
        plans, conflicts = [], []
        for relative, record in self.manifest["files"].items():
            target = check_data_path(self.workspace, self.workspace / relative)
            actual = digest(target.read_bytes()) if target.exists() else None
            expected = {record["after"], record["before"]}
            if not record["committed"]:
                expected.add(record.get("intended"))
            if record.get("restored") and actual == record["before"]:
                continue
            if actual not in expected:
                conflicts.append(relative)
                continue
            original = None
            if record["before"] is not None:
                source = self.directory / "originals" / relative
                if source.resolve() != source:
                    raise ValueError("Checkpoint original cannot be redirected")
                original = source.read_bytes()
                if digest(original) != record["before"]:
                    raise ValueError("Checkpoint original is damaged")
            plans.append((relative, target, actual, original))
        if conflicts:
            return {"status": "conflict", "files": conflicts}
        if not confirm([item[0] for item in plans]):
            return {"status": "cancelled"}
        self.manifest["status"] = "undoing"
        self.save()
        restored = []
        for relative, target, expected, original in plans:
            actual = digest(target.read_bytes()) if target.exists() else None
            if actual != expected:
                return {"status": "conflict", "files": [relative], "restored": restored}
            if original is None:
                target.unlink(missing_ok=True)
            else:
                atomic_write(target, original)
            self.manifest["files"][relative]["restored"] = True
            self.save()
            restored.append(relative)
        self.manifest["status"] = "undone"
        self.save()
        return {"status": "undone", "files": restored}


def before_write(target, original, intended):
    control = CURRENT_RUN.get()
    if control is None or control.checkpoints is None:
        return None
    control.check()
    return control.checkpoints.before(target, original, intended, control.operation)


def after_write(relative):
    control = CURRENT_RUN.get()
    if relative is not None and control and control.checkpoints:
        control.checkpoints.after(relative)

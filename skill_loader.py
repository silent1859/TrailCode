"""Discover skill metadata and read registered instruction files on demand."""

from codecs import BOM_UTF8
from dataclasses import dataclass
import json
from pathlib import Path
import re

import yaml


MAX_HEADER_BYTES = 16_384
MAX_SKILL_TEXT_BYTES = 65_536
SKILL_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def read_metadata(file):
    opening = file.readline(MAX_HEADER_BYTES + 1)
    if opening.removeprefix(BOM_UTF8).rstrip(b"\r\n") != b"---":
        raise ValueError("SKILL.md must start with YAML frontmatter")

    remaining = MAX_HEADER_BYTES - len(opening)
    header = []
    while remaining > 0:
        line = file.readline(remaining + 1)
        if not line or len(line) > remaining:
            break
        remaining -= len(line)
        if line.rstrip(b"\r\n") == b"---":
            try:
                metadata = yaml.safe_load(b"".join(header).decode("utf-8"))
            except yaml.YAMLError as exc:
                raise ValueError("Invalid YAML frontmatter") from exc
            if not isinstance(metadata, dict):
                raise ValueError("Skill frontmatter must be a mapping")
            name, description = metadata.get("name"), metadata.get("description")
            if not isinstance(name, str) or len(name) > 64 or not SKILL_NAME.fullmatch(name):
                raise ValueError("Provide a lowercase skill name of at most 64 characters")
            if not isinstance(description, str) or not description.strip() or len(description) > 1_024:
                raise ValueError("Provide a non-empty description of at most 1024 characters")
            return name, " ".join(description.split())
        header.append(line)
    raise ValueError("Skill frontmatter is not closed or exceeds the size limit")


def skill_file(directory, relative_path):
    target = (directory / relative_path).resolve()
    if not target.is_relative_to(directory):
        raise ValueError("Skill file is outside its registered directory")
    if not target.is_file():
        raise ValueError("Skill file does not exist")
    return target


def read_text(file):
    data = file.read(MAX_SKILL_TEXT_BYTES + 1)
    if len(data) > MAX_SKILL_TEXT_BYTES:
        raise ValueError("Skill text exceeds 64 KiB. Split it into smaller reference files")
    text = data.decode("utf-8-sig")
    if not text.strip():
        raise ValueError("Skill text is empty")
    return text


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    directory: Path


class SkillLoader:
    def __init__(self):
        self.skills = {}

    def scan(self, root, namespace):
        root = Path(root).resolve()
        if not root.is_dir():
            raise ValueError(f"Skills directory does not exist: {root}")
        entry = root / "SKILL.md"
        manifests = [entry] if entry.is_file() or entry.is_symlink() else sorted(root.glob("*/SKILL.md"))
        for manifest in manifests:
            try:
                directory = manifest.parent.resolve()
                if not directory.is_relative_to(root):
                    raise ValueError("Skill directory is outside the discovery root")
                with skill_file(directory, "SKILL.md").open("rb") as file:
                    name, description = read_metadata(file)
            except (OSError, RuntimeError, ValueError) as exc:
                print(f"[Skills] 跳过 {str(manifest)!r} ({exc})")
                continue

            key = f"{namespace}/{name}"
            skill = Skill(name, description, directory)
            existing = self.skills.get(key)
            if existing is not None and existing.directory != directory:
                raise ValueError(f"Duplicate skill identifier: {key}")
            self.skills[key] = skill

    def catalog(self):
        return [{"name": key, "description": self.skills[key].description} for key in sorted(self.skills)]

    def load(self, name, resource=None):
        if not isinstance(name, str) or not name.strip():
            return {"error": "'name' must be a non-empty registered skill identifier"}
        skill = self.skills.get(name)
        if skill is None:
            return {"error": "Unknown skill", "available": sorted(self.skills)}
        try:
            if resource is None:
                path = "SKILL.md"
                target = skill_file(skill.directory, path)
                with target.open("rb") as file:
                    current_name, _ = read_metadata(file)
                    if current_name != skill.name:
                        raise ValueError("Skill name changed. Restart the agent to refresh its catalog")
                    content = read_text(file)
            else:
                if not isinstance(resource, str):
                    raise ValueError("'resource' must be a relative path under references/")
                path = Path(resource)
                if (path.anchor or len(path.parts) < 2 or path.parts[0] != "references"
                        or any(part == ".." or ":" in part for part in path.parts)):
                    raise ValueError("'resource' must be a relative path under references/")
                references = (skill.directory / "references").resolve()
                if not references.is_relative_to(skill.directory):
                    raise ValueError("References directory is outside the registered skill")
                with skill_file(references, Path(*path.parts[1:])).open("rb") as file:
                    content = read_text(file)
                path = path.as_posix()
        except (OSError, RuntimeError, ValueError) as exc:
            return {"error": str(exc)}
        return {"name": name, "path": path, "content": content}

    def dispatch(self, call, workspace):
        try:
            args = json.loads(call.function.arguments)
        except json.JSONDecodeError:
            return {"error": "Tool arguments must be valid JSON"}
        if not isinstance(args, dict) or "name" not in args or args.keys() - {"name", "resource"}:
            return {"error": "Expected 'name' and optionally 'resource'"}
        if "resource" in args and not isinstance(args["resource"], str):
            return {"error": "'resource' must be a relative path under references/"}
        return self.load(**args)

"""Chapter 2: dispatch commands and file tools from the same agent loop."""

from codecs import BOM_UTF8
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

import s01_agent_loop as s01
from search_tools import MAX_PATTERN_CHARS, glob_files, grep_files
from security_runtime import check_data_path
from schema_validation import validate, error_result
from file_checkpoints import before_write, after_write
from postgres_store import DatabaseError


DEFAULT_LINE_COUNT = 50
MAX_LINE_COUNT = 200
MAX_TEXT_CHARS = 8_000
LINE_ENDING = re.compile(r"\r\n|\r|\n")
TOOLS = [*s01.TOOLS, {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "Read a UTF-8 text file in the workspace by line number. "
            "Use next_start_line to continue when more lines remain."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace"},
                "start_line": {"type": "integer", "minimum": 1, "default": 1},
                "line_count": {
                    "type": "integer", "minimum": 1, "maximum": MAX_LINE_COUNT,
                    "default": DEFAULT_LINE_COUNT,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "write_file",
        "description": "Create a new UTF-8 text file. Its parent directory must exist.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace"},
                "content": {"type": "string", "description": "Complete contents of the new file"},
            },
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "edit_file",
        "description": "Replace one exact text match in an existing UTF-8 file. Read the file first.",
        "parameters": {
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "Path relative to the workspace"},
                "old_text": {"type": "string", "minLength": 1},
                "new_text": {"type": "string"},
            },
            "required": ["path", "old_text", "new_text"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "glob",
        "description": "Find files in the workspace by path pattern, for example **/test_*.py.",
        "parameters": {
            "type": "object",
            "properties": {"pattern": {"type": "string"}},
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
}, {
    "type": "function",
    "function": {
        "name": "grep",
        "description": "Search workspace contents and return matching paths, line numbers, and short previews. "
                       "Files larger than 2 MiB are skipped. Narrow the pattern or glob if results are truncated.",
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "minLength": 1, "maxLength": MAX_PATTERN_CHARS,
                            "description": "Literal text unless regex is enabled"},
                "glob": {"type": "string", "description": "Optional workspace-relative file pattern, e.g. **/*.py"},
                "regex": {"type": "boolean", "default": False},
            },
            "required": ["pattern"],
            "additionalProperties": False,
        },
    },
}]
TOOL_PARAMETERS = {tool["function"]["name"]: tool["function"]["parameters"] for tool in TOOLS}


def workspace_path(workspace, path, *, follow_leaf=True):
    if not isinstance(path, str) or not path.strip():
        raise ValueError("'path' must be a non-empty string")
    root = Path(workspace).resolve()
    relative_path = Path(path)
    if relative_path.anchor:
        raise ValueError("Use a path relative to the workspace")
    if os.name == "nt" and any(":" in part for part in relative_path.parts):
        raise ValueError("Use a regular file path")
    candidate = root / relative_path
    target = candidate.resolve()
    if not target.is_relative_to(root):
        raise ValueError("Path is outside the workspace")
    return target if follow_leaf else candidate


def read_file(workspace, *, path, start_line=1, line_count=DEFAULT_LINE_COUNT):
    if type(start_line) is not int or start_line < 1:
        return {"error": "'start_line' must be a positive integer"}
    if type(line_count) is not int or not 1 <= line_count <= MAX_LINE_COUNT:
        return {"error": f"'line_count' must be an integer between 1 and {MAX_LINE_COUNT}"}

    lines = []
    next_start_line = None
    remaining_chars = MAX_TEXT_CHARS
    try:
        target = workspace_path(workspace, path)
        check_data_path(workspace, target)
        if not target.is_file():
            return {"error": "Path does not point to a file"}

        with target.open(encoding="utf-8-sig") as file:
            for number, line in enumerate(file, start=1):
                if number < start_line:
                    continue
                text = line.removesuffix("\n")
                if len(lines) == line_count or (lines and len(text) > remaining_chars):
                    next_start_line = number
                    break
                entry = {"line": number, "text": text[:remaining_chars]}
                if len(text) > remaining_chars:
                    entry["truncated"] = True
                lines.append(entry)
                remaining_chars -= len(entry["text"])
    except UnicodeDecodeError:
        return {"error": "File is not valid UTF-8 text"}
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc)}

    return {"path": path, "lines": lines, "next_start_line": next_start_line}


def write_file(workspace, *, path, content):
    if not isinstance(content, str):
        return {"error": "'content' must be a string"}
    committed = False
    try:
        target = workspace_path(workspace, path, follow_leaf=False)
        check_data_path(workspace, target)
        data = content.encode("utf-8")
        checkpoint = before_write(target, None, data) if not target.exists() else None
        created = False
        try:
            # Exclusive creation rejects an existing file, even between two calls.
            with target.open("xb") as file:
                created = True
                file.write(data)
            committed = True
        except FileExistsError:
            return {"error": "Path already exists. Use edit_file to modify an existing file"}
        except BaseException:
            if created:
                target.unlink(missing_ok=True)
            raise
        after_write(checkpoint)
    except FileNotFoundError:
        return {"error": "Parent directory does not exist"}
    except DatabaseError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc), "status": "unknown" if committed else "failed"}
    return {"path": path, "bytes_written": len(data)}


def edit_preview(text, match, replacement):
    prefix = text[:match.start()]
    last_break = None
    start_line = 1
    for last_break in LINE_ENDING.finditer(prefix):
        start_line += 1
    following_break = LINE_ENDING.search(text, match.end())
    left = text[last_break.end() if last_break else 0:match.start()]
    right = text[match.end():following_break.start() if following_break else len(text)]
    before = LINE_ENDING.split(left + match.group() + right, maxsplit=5)
    after = LINE_ENDING.split(left + replacement + right, maxsplit=5)
    diff = "\n".join(sign + line[:100] for sign, lines in (("-", before), ("+", after)) for line in lines[:5])
    truncated = any(len(lines) > 5 or any(len(line) > 100 for line in lines) for lines in (before, after))
    return {"start_line": start_line, "diff": diff, "diff_truncated": truncated}


def edit_file(workspace, *, path, old_text, new_text, include_details=False):
    if not isinstance(old_text, str) or not old_text:
        return {"error": "'old_text' must be a non-empty string"}
    if not isinstance(new_text, str):
        return {"error": "'new_text' must be a string"}
    committed = False
    try:
        target = workspace_path(workspace, path)
        check_data_path(workspace, target)
        if not target.is_file():
            return {"error": "Path does not point to a file"}
        original = target.read_bytes()
        text = original.decode("utf-8-sig")

        # read_file gives the model line contents without the original line separators.
        separator = r"(?:\r\n|\r(?!\n)|(?<!\r)\n)"
        pattern = re.compile(separator.join(re.escape(part) for part in LINE_ENDING.split(old_text)))
        match = pattern.search(text)
        if match is None:
            return {"error": "'old_text' was not found. Read the file again"}
        if pattern.search(text, match.start() + 1) is not None:
            return {"error": "'old_text' matched more than once. Add surrounding text"}

        newline = LINE_ENDING.search(match.group()) or LINE_ENDING.search(text)
        replacement = LINE_ENDING.sub(newline.group() if newline else "\n", new_text)
        edited = text[:match.start()] + replacement + text[match.end():]
        data = edited.encode("utf-8")
        if original.startswith(BOM_UTF8):
            data = BOM_UTF8 + data
        if data == original:
            return {"path": path, "changed": False}

        details = edit_preview(text, match, replacement) if include_details else {}
        checkpoint = before_write(target, original, data)
        with TemporaryDirectory(dir=target.parent) as directory:
            staged = Path(directory) / "edited"
            staged.write_bytes(data)
            if os.name != "nt":
                shutil.copymode(target, staged)
            if target.read_bytes() != original:
                return {"error": "File changed while editing. Read the file again"}
            staged.replace(target)
            committed = True
        after_write(checkpoint)
    except UnicodeDecodeError:
        return {"error": "File is not valid UTF-8 text"}
    except DatabaseError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        return {"error": str(exc), "status": "unknown" if committed else "failed"}
    return {"path": path, "changed": True, **details}


def parse_tool_arguments(call, parameters=None):
    if parameters is None:
        parameters = TOOL_PARAMETERS[call.function.name]
    required = set(parameters["required"])
    allowed = parameters["properties"].keys()
    try:
        args = json.loads(call.function.arguments)
    except json.JSONDecodeError as exc:
        raise ValueError("Tool arguments must be valid JSON") from exc
    if not isinstance(args, dict) or not required <= args.keys() or args.keys() - allowed:
        raise ValueError(f"Expected arguments: {', '.join(allowed)}")
    validate(args, parameters)
    return args


def workspace_tool(handler, **options):
    def execute(call, workspace):
        try:
            args = parse_tool_arguments(call)
        except ValueError as exc:
            return error_result(exc)
        print(f"  {call.function.name}")
        return handler(workspace, **args, **options)

    return execute


TOOL_HANDLERS = {
    "run_command": s01.execute_tool,
    "read_file": workspace_tool(read_file),
    "write_file": workspace_tool(write_file),
    "edit_file": workspace_tool(edit_file),
    "glob": workspace_tool(glob_files),
    "grep": workspace_tool(grep_files),
}
EDIT_WITH_DETAILS = workspace_tool(edit_file, include_details=True)


def execute_tool(call, workspace, *, edit_details=False):
    if edit_details and call.function.name == "edit_file":
        return EDIT_WITH_DETAILS(call, workspace)
    handler = TOOL_HANDLERS.get(call.function.name)
    if handler is None:
        return {"error": f"Unknown tool: {call.function.name}"}
    return handler(call, workspace)


if __name__ == "__main__":
    s01.main(
        chapter="s02 Tool Use",
        tools=TOOLS,
        tool_executor=execute_tool,
        tool_instruction=(
            "按路径找文件用 glob，按内容定位用 grep。阅读工作区文本用 read_file，可指定起始行和行数。"
            "创建文件用 write_file，修改已有文件时先读取，再用 edit_file 精确替换。"
        ),
    )

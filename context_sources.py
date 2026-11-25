"""Line-addressable views of archived tool results."""

import re


LINE_ENDING = re.compile(r"\r\n|\r|\n")
ERROR_LINE = re.compile(r"\b(?:error|exception|traceback|failed|failure|assertion\w*)\b|错误|异常|失败", re.I)
SOURCE_SECTIONS = ("stdout", "stderr", "lines", "diff", "content")
MAX_SOURCE_LINES = 200


def numbered(text):
    lines = LINE_ENDING.split(text) if text else []
    if lines and not lines[-1]:
        lines.pop()
    return list(enumerate(lines, 1))


def tool_sections(result, tool_name):
    if tool_name == "run_command" or result.get("event") == "background_completed":
        return {name: numbered(result[name]) for name in ("stderr", "stdout")
                if isinstance(result.get(name), str) and result[name]}
    if tool_name == "read_file" and isinstance(result.get("lines"), list):
        return {"lines": [(item["line"], item["text"]) for item in result["lines"]]}
    if tool_name == "edit_file" and isinstance(result.get("diff"), str):
        return {"diff": numbered(result["diff"])}
    return {}


def excerpts(sections, budget):
    selections = []
    for name, lines in sections.items():
        if not lines:
            continue
        if name in {"stderr", "stdout"}:
            tail = lines[-3:]
            key = next((row for row in reversed(lines[:-3]) if ERROR_LINE.search(row[1])), None)
            if key is not None:
                selections.append((name, [key]))
            selections.append((name, tail))
        else:
            selections.append((name, lines[:4]))
    if not selections:
        return []
    excerpt_budget = max(1, budget // len(selections))
    output = []
    for name, rows in selections:
        per_line = max(1, excerpt_budget // len(rows))
        output.append({"section": name, "start_line": rows[0][0], "end_line": rows[-1][0],
                       "text": "\n".join(text[:per_line] for _, text in rows)})
    return output


def line_page(lines, start_line, end_line, line_offset, limit):
    selected = []
    remaining = limit
    next_line = next_offset = None
    for number, text in lines:
        if number < start_line:
            continue
        if number > end_line:
            if next_line is None:
                next_line, next_offset = number, 0
            break
        offset = line_offset if number == start_line else 0
        if offset > len(text):
            return {"error": "line_offset exceeds the length of the first line"}
        if offset == len(text) and offset:
            continue
        separator = 1 if selected else 0
        if remaining <= separator:
            next_line, next_offset = number, offset
            break
        remaining -= separator
        chunk = text[offset:offset + remaining]
        selected.append((number, chunk))
        remaining -= len(chunk)
        if offset + len(chunk) < len(text):
            next_line, next_offset = number, offset + len(chunk)
            break
    return {"content": "\n".join(text for _, text in selected),
            "start_line": selected[0][0] if selected else None,
            "end_line": selected[-1][0] if selected else None,
            "next_start_line": next_line, "next_line_offset": next_offset}

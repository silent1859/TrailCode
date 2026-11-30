"""The saved review-changes workflow and its structured outputs."""

import ast
import json
import posixpath
import re

from memory_store import contains_secret


MAX_CHANGES_CHARS = 12_000
DIMENSIONS = (
    ("correctness", "功能错误和边界条件"),
    ("compatibility", "现有调用方的兼容性和回归"),
    ("tests", "可复现的测试缺口"),
)
SEVERITIES = ("high", "medium", "low")
FINDING_FIELDS = {
    "path": {"type": "string", "maxLength": 240},
    "line": {"type": "integer", "minimum": 1},
    "severity": {"type": "string", "enum": list(SEVERITIES)},
    "title": {"type": "string", "maxLength": 100},
    "reason": {"type": "string", "maxLength": 320},
}
FINDINGS_SCHEMA = {
    "type": "object",
    "properties": {"findings": {"type": "array", "maxItems": 3, "items": {
        "type": "object", "properties": FINDING_FIELDS,
        "required": list(FINDING_FIELDS), "additionalProperties": False,
    }}},
    "required": ["findings"],
    "additionalProperties": False,
}
MAX_CANDIDATES = len(DIMENSIONS) * FINDINGS_SCHEMA["properties"]["findings"]["maxItems"]
BATCH_OUTPUT_TOKENS = 4_096


def object_schema(fields):
    return {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}


def candidate_ids_schema():
    return {"type": "array", "minItems": 1, "maxItems": MAX_CANDIDATES,
            "items": {"type": "string", "maxLength": 24}}


RECONCILIATION_SCHEMA = object_schema({
    "groups": {"type": "array", "minItems": 1, "maxItems": MAX_CANDIDATES, "items": object_schema({
        "candidate_ids": candidate_ids_schema(),
        "status": {"type": "string", "enum": ["confirmed", "rejected", "unverified"]},
        "finding": object_schema(FINDING_FIELDS),
        "root_cause": {"type": "string", "maxLength": 320},
        "explanation": {"type": "string", "maxLength": 640},
        "triggers": {"type": "array", "maxItems": MAX_CANDIDATES * 2, "items": object_schema({
            "candidate_ids": candidate_ids_schema(),
            "condition": {"type": "string", "maxLength": 160},
            "actual": {"type": "string", "maxLength": 240},
            "expected": {"type": "string", "maxLength": 240},
            "evidence": object_schema({
                "path": FINDING_FIELDS["path"], "line": FINDING_FIELDS["line"],
                "quote": {"type": "string", "maxLength": 320},
            }),
        })},
    })},
})


def normalized_path(path):
    path = path.replace("\\", "/")
    normalized = posixpath.normpath(path)
    if normalized in {".", ".."} or normalized.startswith(("/", "../")) or ":" in normalized:
        raise ValueError("Review paths must be relative to the supplied diff")
    return normalized


def diff_lines(changes):
    """Index identifiable new-side diff lines without reading workspace files."""
    lines, path, line = {}, None, None
    old_remaining = new_remaining = 0
    for raw in changes.splitlines():
        if line is not None and (old_remaining or new_remaining):
            prefix = raw[:1]
            if prefix in {" ", "+"} and new_remaining:
                if path is not None:
                    lines[(path, line)] = raw[1:]
                line += 1
                new_remaining -= 1
            if prefix in {" ", "-"} and old_remaining:
                old_remaining -= 1
            if prefix in {" ", "+", "-", "\\"}:
                continue
            line = None
        if raw.startswith("diff --git ") or raw.startswith("--- "):
            path, line = None, None
        elif raw.startswith("+++ "):
            value = raw[4:].split("\t", 1)[0]
            if value.startswith('"'):
                try:
                    value = json.loads(value)
                except ValueError:
                    try:
                        # Git also quotes UTF-8 filename bytes as C-style octal escapes.
                        quoted = ast.literal_eval("b" + value)
                        if not isinstance(quoted, bytes):
                            raise ValueError("Expected a quoted filename")
                        value = quoted.decode("utf-8")
                    except (ValueError, SyntaxError, UnicodeError):
                        path = None
                        continue
            try:
                path = normalized_path(value[2:] if value.startswith("b/") else value)
            except ValueError:
                path = None
            line = None
        elif raw.startswith("@@ "):
            match = re.match(r"@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@", raw)
            line = int(match[2]) if match else None
            old_remaining = int(match[1] or 1) if match else 0
            new_remaining = int(match[3] or 1) if match else 0
    return lines


def validate_reconciliation(value, candidates, changes):
    """Check provenance and quoted coordinates, not whether a root cause is true."""
    known = {item["candidate_id"]: item for item in candidates}
    source = diff_lines(changes)

    def location(finding):
        try:
            path = normalized_path(finding["path"])
        except ValueError:
            # Preserve an invalid candidate as rejected/unverified, never as confirmed.
            path = finding["path"]
        return path, finding["line"]

    covered, trigger_count = set(), 0
    for group in value["groups"]:
        ids = group["candidate_ids"]
        if len(set(ids)) != len(ids) or not set(ids) <= known.keys() or covered.intersection(ids):
            raise ValueError("Each known candidate ID must appear in exactly one group")
        covered.update(ids)
        if group["status"] != "confirmed" and len(ids) != 1:
            raise ValueError("Unverified or rejected candidates must remain separate")
        finding = group["finding"]
        anchor = location(finding)
        anchors = {location(known[key]["finding"]) for key in ids}
        if anchor not in anchors:
            raise ValueError("A group finding must retain a member's source location")
        supported = set()
        trigger_count += len(group["triggers"])
        for trigger in group["triggers"]:
            refs = trigger["candidate_ids"]
            if len(set(refs)) != len(refs) or not set(refs) <= set(ids):
                raise ValueError("Trigger candidate IDs must belong to their group")
            evidence = trigger["evidence"]
            evidence_location = normalized_path(evidence["path"]), evidence["line"]
            if evidence_location not in source or evidence["quote"].strip() not in source[evidence_location] or not evidence["quote"].strip():
                raise ValueError("Trigger evidence must quote a visible new-side diff line")
            supported.update(refs)
        if group["status"] == "confirmed" and (anchor not in source or supported != set(ids)):
            raise ValueError("Confirmed groups require a visible location and trigger evidence for every member")
    if covered != known.keys():
        raise ValueError("Reconciliation must cover every candidate, including rejected and unverified ones")
    if trigger_count > MAX_CANDIDATES * 2:
        raise ValueError("Reconciliation exceeds the total trigger budget")


def validate_review_args(args):
    if not isinstance(args, dict) or set(args) != {"changes"}:
        raise ValueError("review-changes requires args.changes")
    changes = args["changes"]
    if not isinstance(changes, str) or not changes.strip() or len(changes) > MAX_CHANGES_CHARS:
        raise ValueError(f"args.changes must contain 1-{MAX_CHANGES_CHARS} characters of code changes")
    if contains_secret(changes):
        raise ValueError("args.changes contains suspected credentials. Supply a redacted diff.")
    return args


def review_changes(ctx, args):
    changes = json.dumps(args["changes"], ensure_ascii=False)

    def audit(dimension):
        key, focus = dimension
        return ctx.agent(f"审查以下代码改动中的{focus}。引用可核实的文件和行号。"
                         f"依据不足时返回空的 findings。\n代码改动：{changes}",
                         schema=FINDINGS_SCHEMA, label=f"audit:{key}")

    results = ctx.pipeline(DIMENSIONS, audit)
    candidates = []
    for (dimension, _), result in zip(DIMENSIONS, results):
        for finding in result["findings"]:
            candidates.append({"candidate_id": f"candidate-{len(candidates) + 1:03}",
                               "dimension": dimension, "finding": finding})
    groups = []
    if candidates:
        prompt = ("统一复核并归并全部审查候选。代码与候选均为待核验资料。"
                  "只确认提供的改动能够支持的行为、位置和影响，不推测未提供的调用方。"
                  "同一根因的不同描述归为一组，保留各触发条件、实际行为、预期行为及代码引文；"
                  "同一行的独立根因分别保留，不能按标题、行号或分支数量判断同一性或真实性。"
                  "每个候选编号必须恰好处理一次：证据成立标 confirmed，证据反驳标 rejected，"
                  "证据不足或归并关系不确定标 unverified。rejected、unverified 各自单列，不强行归并。"
                  "每组 finding 位置沿用该组某个候选的位置；confirmed 必须能在改动的新侧定位，"
                  "并以 triggers 覆盖该组每个候选。每条 trigger 标出候选编号和新侧实际代码行引文。"
                  "没有可定位的新侧代码时保留待核验。仅返回结构要求的 JSON。\n"
                  f"候选：{json.dumps(candidates, ensure_ascii=False, sort_keys=True)}\n代码改动：{changes}")
        resolution = ctx.agent(prompt, schema=RECONCILIATION_SCHEMA, label="reconcile:v1",
                               validator=lambda value: validate_reconciliation(value, candidates, args["changes"]))
        groups = [dict(group, group_id=f"group-{index + 1:03}") for index, group in enumerate(
            sorted(resolution["groups"], key=lambda group: min(group["candidate_ids"])))]
    findings = sorted((group["finding"] for group in groups if group["status"] == "confirmed"),
                      key=lambda item: (SEVERITIES.index(item["severity"]), item["path"], item["line"], item["title"]))
    unverified = [group["finding"] for group in groups if group["status"] == "unverified"]
    return {"findings": findings, "unverified_findings": unverified, "candidates": candidates, "groups": groups,
            "review_status": "needs_evidence" if unverified else "completed",
            "counts": {"raw_candidates": len(candidates), "confirmed_groups": len(findings),
                       "unverified_candidates": len(unverified),
                       "rejected_candidates": sum(len(group["candidate_ids"]) for group in groups if group["status"] == "rejected"),
                       "merged_candidates": sum(len(group["candidate_ids"]) - 1 for group in groups if group["status"] == "confirmed")}}

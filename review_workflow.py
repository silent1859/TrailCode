"""The saved review-changes workflow and its structured outputs."""

import json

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
VERDICT_SCHEMA = {
    "type": "object", "properties": {"confirmed": {"type": "boolean"}},
    "required": ["confirmed"], "additionalProperties": False,
}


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

    def verify(dimension, audit_result):
        key, _ = dimension
        confirmed = []
        for index, finding in enumerate(audit_result["findings"]):
            candidate = json.dumps(finding, ensure_ascii=False, sort_keys=True)
            verdict = ctx.agent(f"独立核对这个发现。仅当提供的改动足以支持描述的行为、位置和影响时，"
                                f"将 confirmed 设为 true。\n发现：{candidate}\n代码改动：{changes}",
                                schema=VERDICT_SCHEMA, label=f"verify:{key}:{index}")
            if verdict["confirmed"]:
                confirmed.append(finding)
        return confirmed

    results = ctx.pipeline(DIMENSIONS, audit, verify)
    findings = sorted((item for group in results for item in group),
                      key=lambda item: (SEVERITIES.index(item["severity"]), item["path"], item["line"], item["title"]))
    unique = {}
    for item in findings:
        unique.setdefault((item["path"], item["line"], item["title"].casefold()), item)
    return {"findings": list(unique.values())}

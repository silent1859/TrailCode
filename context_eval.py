"""Offline context acceptance: constraints, archived evidence and long-output paging."""

import argparse
from contextlib import redirect_stdout
from io import StringIO
import json
import sys
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace
from evaluation_checks import context_assessment

CONSTRAINT = "Keep login(user, timeout=30) unchanged."
EVIDENCE = "REGRESSION_EXPECTED_EXIT=0"


def history_fixture(progress_repeat=80):
    history = [{"role": "system", "content": "Coding task."}, {"role": "user", "content": CONSTRAINT}]
    for index in range(6):
        call = "read-" + str(index)
        history.extend([
            {"role": "assistant", "tool_calls": [{"id": call, "type": "function", "function": {
                "name": "read_file", "arguments": '{"path":"legacy.py"}'}}]},
            {"role": "tool", "tool_call_id": call, "content": json.dumps({"path": "legacy.py", "lines": [
                {"line": 1, "text": EVIDENCE}, {"line": 2, "text": "x" * 18000}]})},
            {"role": "assistant", "content": "investigation details " * progress_repeat}
        ])
    history.append({"role": "user", "content": "Finish the regression fix."})
    return history


def summary_reply(prompt, fields, *, omit_constraint=False):
    records = [json.loads(line) for line in prompt.split("\nrecords:\n", 1)[1].splitlines() if line.strip()]
    previous = json.loads(prompt.split("previous_summary: ", 1)[1].split("\nrecords:\n", 1)[0])
    result = {field: [] for field in fields}
    ref = records[0]["ref_id"]
    result["key_findings"] = [{"text": "Regression investigation in progress.", "source_refs": [ref]}]
    if not omit_constraint:
        field = "constraints" if "constraints" in fields else "decisions"
        old = next((item for item in (previous or {}).get(field, []) if item["text"] == CONSTRAINT), None)
        relevant = next((row for row in records if CONSTRAINT in row["record"]), None)
        if old or relevant:
            result[field] = [{"text": CONSTRAINT, "source_refs": old["source_refs"] if old else [relevant["ref_id"]]}]
    return json.dumps(result)


def evaluate(module=None, summarizer=None, *, context_window=None, use_defaults=False, max_chars=6500, include_pin_control=False):
    if module is None:
        import s08_context_compact as module
    records = []
    variants = ["faithful_summary", "omitted_constraint"]
    if include_pin_control:
        variants.append("pinned_constraint")
    for variant in variants:
        context = (module.ContextManager(context_window=context_window) if context_window is not None
                   else module.ContextManager() if use_defaults else module.ContextManager(max_chars))
        if variant == "pinned_constraint":
            if not hasattr(context, "pins"):
                records.append({"case": variant, "status": "unsupported", "passed": None})
                continue
            context.pins = [CONSTRAINT]
        history = history_fixture(100 if use_defaults or context_window is not None else 80)
        context.index(history)
        old_ref = context.ref_ids[3]
        calls = []

        def summarize(prompt):
            calls.append(prompt)
            if summarizer is not None and variant != "omitted_constraint":
                return summarizer(prompt, getattr(context, "summary_output_tokens", 1800))
            return summary_reply(prompt, module.SUMMARY_FIELDS, omit_constraint=variant != "faithful_summary")

        started = perf_counter()
        with redirect_stdout(StringIO()):
            prepared = context.prepare(history, [], summarize, todo=SimpleNamespace(todos=[]))
        first = context.read_source(old_ref, section="lines", start_line=1, end_line=1)
        page = context.read_source(old_ref, section="lines", start_line=2, end_line=2, limit=600)
        next_page = context.read_source(old_ref, section="lines", start_line=2, end_line=2,
                                        line_offset=page.get("next_line_offset", 0), limit=600)
        constraints_preserved = CONSTRAINT in module.dump(prepared)
        evidence_found = EVIDENCE in first.get("content", "")
        pageable = page.get("next_line_offset", 0) > 0 and bool(next_page.get("content"))
        assessment = context_assessment(constraints_preserved, evidence_found and pageable and bool(calls),
                                        fixture_control=summarizer is None or variant in {"omitted_constraint", "pinned_constraint"})
        records.append({"case": variant, "status": "measured", **assessment,
                        "evaluation_role": "manual_pin_control" if variant == "pinned_constraint" else "unpinned_primary",
                        "summary_source": "model" if summarizer is not None and variant != "omitted_constraint" else "fixed_fixture",
                        "old_evidence_retrieved": evidence_found, "long_output_pageable": pageable,
                        "compaction_triggered": bool(calls), "summary_calls": len(calls),
                        "request_chars": module.request_size(prepared, []), "budget_chars": context.max_chars,
                        "estimated_input_tokens": context.cost(prepared, []) if context.max_chars is None else None,
                        "context_window": context.budget.window if hasattr(context, "budget") else None,
                        "elapsed_ms": (perf_counter() - started) * 1000})
    negative = next(row for row in records if row["case"] == "omitted_constraint")
    return {"offline": summarizer is None, "records": records, "negative_control_detected": not negative["passed"],
            "measurement": "Exact text is diagnostic. Live semantic retention requires evidence review; behavior is not tested here. Fixed-fixture pass flags only check the known control contract."}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--source-root", type=Path)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--max-total-model-calls", type=int)
    parser.add_argument("--context-window", type=int)
    parser.add_argument("--legacy-chars", type=int)
    parser.add_argument("--include-pin-control", action="store_true", help="separate opt-in manual-pin component test")
    args = parser.parse_args()
    if args.context_window is not None and args.legacy_chars is not None:
        parser.error("Use --context-window or --legacy-chars")
    if args.legacy_chars is not None and args.legacy_chars <= 0:
        parser.error("--legacy-chars must be positive")
    policy = {"context_window": args.context_window, "use_defaults": args.legacy_chars is None,
              "max_chars": args.legacy_chars or 6500, "include_pin_control": args.include_pin_control}
    if args.source_root:
        sys.path.insert(0, str(args.source_root.resolve()))
    if args.live:
        if args.max_total_model_calls is None or args.max_total_model_calls <= 0:
            parser.error("Live evaluation requires an explicit --max-total-model-calls")
        from eval_config import RequestQuota, evaluation_client, settings
        from execution_runtime import RunControl, model_request, running

        config, quota = settings(args.env_file), RequestQuota(args.max_total_model_calls)
        control = RunControl(max_model_calls=args.max_total_model_calls, timeout=600)
        try:
            with evaluation_client(config, quota) as client, running(control):
                def summarize(prompt, max_tokens=1800):
                    response = model_request(client, purpose="context_evaluation", model=config["model"], max_tokens=max_tokens,
                                             messages=[{"role": "user", "content": prompt}])
                    return response.choices[0].message.content
                report = evaluate(summarizer=summarize, **policy)
        except Exception as error:
            report = {"offline": False, "status": "incomplete", "error_type": type(error).__name__}
        report.update(api_requests=quota.used, api_request_limit=quota.limit, model=config["model"],
                      input_tokens=control.input_tokens, output_tokens=control.output_tokens)
    else:
        report = evaluate(**policy)
    report["source_root"] = str((args.source_root or Path(__file__).parent).resolve())
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False))


if __name__ == "__main__":
    main()

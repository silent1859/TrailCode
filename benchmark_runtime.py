"""Compare single-loop and fixed-workflow review against a private answer key."""

import argparse
from contextlib import nullcontext, redirect_stdout
from functools import partial
from hashlib import sha256
from io import StringIO
import json
import os
import posixpath
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from execution_runtime import BudgetExceeded, RunControl, running
from review_workflow import FINDINGS_SCHEMA
from trailcode import ReplayClient
from workflow_runtime import model_step, run_workflow, validate_output


def evaluate(findings, expected):
    def location(item):
        return posixpath.normpath(item["path"].replace("\\", "/")), item["line"]
    actual = {location(item) for item in findings}
    truth = {location(item) for item in expected}
    matched = actual & truth
    return {"true_positive": len(matched), "false_positive": len(actual - truth), "missed": len(truth - actual),
            "precision": len(matched) / len(actual) if actual else 1.0,
            "recall": len(matched) / len(truth) if truth else 1.0,
            "position_match": actual == truth, "metric_scope": "exact_location_only",
            "reported_findings": len(findings), "distinct_reported_positions": len(actual),
            "same_position_extra_reports": len(findings) - len(actual),
            "semantic_duplicate_count": None, "semantic_assessment": "requires_review",
            "success": None}


def campaign(suite, output, *, offline=False, repetitions=1, max_calls=30, timeout=300, max_total_calls=None, env_file=None):
    from eval_config import RequestQuota, evaluation_client, settings

    configuration = None if offline else settings(env_file)
    quota = None if offline else RequestQuota(max_total_calls)
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise ValueError("Output directory must be empty")
    output.mkdir(parents=True, exist_ok=True)
    records = []
    model = configuration["model"] if configuration else os.environ.get("DEEPSEEK_MODEL", "deepseek-flash")
    for case in suite["cases"]:
        for mode in ("single", "workflow"):
            for repetition in range(repetitions):
                index = len(records)
                location = output / f"run-{index:04}"
                location.mkdir()
                control = RunControl(max_model_calls=max_calls, timeout=timeout)
                api_start = quota.used if quota else 0

                def event(entry):
                    from memory_store import contains_secret

                    text = json.dumps(entry, ensure_ascii=False)
                    if contains_secret(text):
                        text = json.dumps({"kind": entry["kind"], "redacted": True})
                    with (location / "events.jsonl").open("a", encoding="utf-8") as file:
                        file.write(text + "\n")

                control.sink = event
                if offline:
                    scope = nullcontext(ReplayClient(case[f"replay_{mode}"]))
                else:
                    scope = evaluation_client(configuration, quota)
                started = monotonic()
                result = {"case": case["id"], "mode": mode, "repetition": repetition, "offline": offline}
                try:
                    with scope as client, running(control), TemporaryDirectory() as workspace, redirect_stdout(StringIO()):
                        if mode == "single":
                            review = model_step(client, model, "审查实际缺陷，返回 findings。代码改动：" + case["diff"], FINDINGS_SCHEMA)
                            if not validate_output(review, FINDINGS_SCHEMA):
                                raise ValueError("Invalid review output")
                        else:
                            response = run_workflow(workspace, partial(model_step, client, model), model,
                                                    name="review-changes", args={"changes": case["diff"]})
                            if response["status"] != "completed":
                                raise ValueError("Workflow review failed")
                            review = response["result"]
                        result.update(evaluate(review["findings"], case["expected"]), valid_measurement=True)
                        result["findings"] = review["findings"]
                        result["review_details"] = review
                except Exception as exc:
                    infrastructure = isinstance(exc, (BudgetExceeded, ConnectionError, TimeoutError)) or hasattr(exc, "status_code") or type(exc).__name__ in {"APIConnectionError", "APITimeoutError"}
                    result.update(success=None, error_type=type(exc).__name__, valid_measurement=False,
                                  error_class="infrastructure" if infrastructure else "protocol_or_harness",
                                  semantic_assessment="unscored_error")
                result.update(elapsed_ms=(monotonic() - started) * 1000, model_calls=control.model_calls,
                              actual_api_requests=quota.used - api_start if quota else 0,
                              input_tokens=control.input_tokens, output_tokens=control.output_tokens,
                              diff_sha256=sha256(case["diff"].encode()).hexdigest(), model=model,
                              workflow_sha256=sha256(Path(__file__).with_name("review_workflow.py").read_bytes()).hexdigest())
                (location / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
                records.append(result)
    summary = {}
    for mode in ("single", "workflow"):
        runs = [record for record in records if record["mode"] == mode]
        valid = [record for record in runs if record["valid_measurement"]]
        summary[mode] = {"runs": len(runs), "valid_runs": len(valid),
                         "infrastructure_errors": sum(record.get("error_class") == "infrastructure" for record in runs),
                         "protocol_or_harness_errors": sum(record.get("error_class") == "protocol_or_harness" for record in runs),
                         "position_match_rate": sum(record["position_match"] for record in valid) / len(valid) if valid else None,
                         "success_rate": None, "semantic_assessment": "requires_review",
                         "mean_elapsed_ms": sum(record["elapsed_ms"] for record in runs) / len(runs),
                         "total_model_calls": sum(record["model_calls"] for record in runs),
                         "total_tokens": sum(record["input_tokens"] + record["output_tokens"] for record in runs)}
    summary["offline"] = offline
    summary["comparison_type"] = "single_agent_vs_workflow; not before_vs_after"
    if quota:
        summary["api_budget"] = {"limit": quota.limit, "used": quota.used}
        summary["provider"] = {"base_url": configuration["base_url"], "model": model}
    (output / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description="TrailCode review comparison")
    parser.add_argument("--suite", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--offline", action="store_true")
    parser.add_argument("--repetitions", type=int, default=1)
    parser.add_argument("--max-model-calls", type=int, default=30)
    parser.add_argument("--timeout", type=float, default=300)
    parser.add_argument("--max-total-model-calls", type=int)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args(argv)
    if min(args.repetitions, args.max_model_calls, args.timeout) <= 0:
        parser.error("Budgets and repetitions must be positive")
    if not args.offline and (args.max_total_model_calls is None or args.max_total_model_calls <= 0):
        parser.error("Live evaluation requires an explicit --max-total-model-calls")
    suite = json.loads(args.suite.read_text(encoding="utf-8"))
    print(json.dumps(campaign(suite, args.output, offline=args.offline, repetitions=args.repetitions,
                              max_calls=args.max_model_calls, timeout=args.timeout,
                              max_total_calls=args.max_total_model_calls, env_file=args.env_file), ensure_ascii=False))

"""Compare frozen and current workflow mechanics using explicit replay fixtures."""

import argparse
from contextlib import redirect_stdout
from copy import deepcopy
from hashlib import sha256
import importlib.util
from io import StringIO
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_workflow
import workflow_runtime


def load(name, source):
    spec = importlib.util.spec_from_file_location(name, source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def compare(baseline, fixture):
    before_review = load("frozen_review_workflow", baseline / "review_workflow.py")
    before_runtime = load("frozen_workflow_runtime", baseline / "workflow_runtime.py")
    before_runtime.WORKFLOWS = {"review-changes": ("Frozen workflow", before_review.validate_review_args, before_review.review_changes)}

    def runner(prompt, schema):
        if "groups" in schema["properties"]:
            return deepcopy(fixture["batch_verdict"])
        if "confirmed" in schema["properties"]:
            candidate = json.loads(prompt.split("\n发现：", 1)[1].split("\n代码改动：", 1)[0])
            index = fixture["legacy_findings"].index(candidate)
            return deepcopy(fixture["legacy_verdicts"][index])
        index = next(index for index, (_, focus) in enumerate(review_workflow.DIMENSIONS) if focus in prompt)
        return deepcopy(fixture["audit_outputs"][index])

    with TemporaryDirectory() as original_workspace, TemporaryDirectory() as new_workspace, redirect_stdout(StringIO()):
        before = before_runtime.run_workflow(original_workspace, runner, "offline-recorded", name="review-changes", args=fixture["args"])
        after = workflow_runtime.run_workflow(new_workspace, runner, "offline-recorded", name="review-changes", args=fixture["args"])
        upgrade = workflow_runtime.run_workflow(original_workspace, runner, "offline-recorded", name="review-changes", resume_from_run_id=before["run_id"])
    if any(value["status"] != "completed" for value in (before, after, upgrade)):
        raise ValueError("Replay did not complete; do not publish comparison metrics")
    if before["result"]["findings"] != fixture["legacy_findings"] or upgrade["result"] != after["result"]:
        raise ValueError("Replay diverges from the supplied historical or resumed result")
    return {"additional_api_requests": 0, "comparison_scope": "two workflow modules; shared current supporting runtime",
            "batch_verdict_source": "explicit_fixture_not_a_new_model_response",
            "semantic_quality_change_measured": False, "token_or_latency_savings_measured": False,
            "before": before, "after": after, "legacy_journal_resume": upgrade,
            "metrics": {"replayed_model_steps": [before["model_calls"], after["model_calls"]],
                        "final_report_count_under_supplied_verdict": [len(before["result"]["findings"]), len(after["result"]["findings"])],
                        "preserved_raw_candidates": len(after["result"]["candidates"]),
                        "preserved_trigger_rows": sum(len(group["triggers"]) for group in after["result"]["groups"]),
                        "legacy_resume_new_steps": upgrade["model_calls"], "legacy_resume_cached_audits": upgrade["cached_steps"]},
            "before_sha256": {name: sha256((baseline / name).read_bytes()).hexdigest() for name in ("review_workflow.py", "workflow_runtime.py")},
            "after_sha256": {name: sha256(Path(module.__file__).read_bytes()).hexdigest() for name, module in
                             (("review_workflow.py", review_workflow), ("workflow_runtime.py", workflow_runtime))}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline-root", type=Path, required=True)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new comparison output")
    result = compare(args.baseline_root, json.loads(args.fixture.read_text(encoding="utf-8")))
    result["fixture_sha256"] = sha256(args.fixture.read_bytes()).hexdigest()
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(result["metrics"]))


if __name__ == "__main__":
    main()

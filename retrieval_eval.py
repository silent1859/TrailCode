"""Measure candidate truncation, selection and actual memory injection separately."""

import argparse
from contextlib import nullcontext, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from execution_runtime import BudgetExceeded, RunControl, model_request, running
from evaluation_checks import decode_selection, observe_recall
from memory_store import Memory
from s08_context_compact import dump
from s09_memory import ProjectMemory, candidate_order, catalog, lexical_select


def evaluate(suite=None, *, live=False, max_total_calls=None, env_file=None):
    from eval_config import RequestQuota, evaluation_client, settings

    suite = suite or json.loads((Path(__file__).with_name("evals") / "recall.json").read_text(encoding="utf-8"))
    records = []
    if live:
        configuration, quota = settings(env_file), RequestQuota(max_total_calls)
        scope = evaluation_client(configuration, quota)
    else:
        scope = nullcontext(None)
    with scope as client:
        for case in suite["cases"]:
            entries = [Memory(f"memory-{index:03}", "project", f"ordinary item {index}", "stable project fact") for index in range(case["count"])]
            for item in case.get("entries", []):
                index = item["index"]
                entries[index] = Memory(f"memory-{index:03}", "project", item["description"], item["body"])
            truth = set(case["relevant"])
            for strategy in ("alphabetical", "keyword_order"):
                if live and quota.used >= quota.limit:
                    records.append({"case": case["id"], "strategy": strategy, "status": "not_run_budget_exhausted"})
                    continue
                order = (lambda items, query: sorted(items, key=lambda item: item.name)) if strategy == "alphabetical" else candidate_order
                selected, source = [], "keyword_baseline"
                control = RunControl(max_model_calls=2, timeout=60)

                def ask(prompt, max_tokens):
                    nonlocal selected, source
                    if live:
                        from openai import APIError
                        try:
                            response = model_request(client, model=configuration["model"],
                                                     messages=[{"role": "user", "content": prompt}], max_tokens=max_tokens,
                                                     extra_body={"thinking": {"type": "disabled"}})
                        except APIError:
                            source = "keyword_fallback_after_api_error"
                            raise
                        try:
                            selected = decode_selection(response.choices[0].message.content, len(observed["entries"]))
                            source = "live_model"
                        except (ValueError, TypeError):
                            source = "keyword_fallback_after_invalid_model_output"
                        return response.choices[0].message.content
                    selected = lexical_select("user: " + case["query"], observed["entries"])
                    return json.dumps(selected)

                memory = ProjectMemory(Path.cwd(), store=SimpleNamespace(list=lambda: {item.name: item for item in entries}),
                                       candidate_selector=lambda items, query: order(items, query)[:64])
                try:
                    with running(control), redirect_stdout(StringIO()), patch("s09_memory.candidate_order", order), observe_recall() as observed:
                        injected = memory.recall([{"role": "user", "content": case["query"]}], ask)
                except BudgetExceeded:
                    records.append({"case": case["id"], "strategy": strategy, "status": "incomplete_budget_exhausted"})
                    continue
                except Exception as error:
                    records.append({"case": case["id"], "strategy": strategy, "status": "unscored_error",
                                    "error_type": type(error).__name__, "model_measurement_valid": False})
                    continue
                candidates = observed["entries"]
                if observed["fallback_used"]:
                    selected = observed["fallback_indices"]
                available = {item.name for item in candidates}
                picked = {candidates[index].name for index in selected[:5] if type(index) is int and 0 <= index < len(candidates)}
                actual = {item["name"] for item in injected}
                ratio = lambda names: len(names & truth) / len(truth) if truth else None
                records.append({"case": case["id"], "strategy": strategy, "selection_source": source,
                                "candidate_count": len(candidates), "candidate_recall": ratio(available),
                                "selection_recall_at_5": ratio(picked), "injected_recall_at_5": ratio(actual),
                                "model_selection_recall_at_5": ratio(picked) if source == "live_model" else None,
                                "model_measurement_valid": source == "live_model" if live else None,
                                "candidate_observation": "actual_shown_catalog",
                                "injected_names": sorted(actual), "irrelevant_injected": len(actual - truth),
                                "injected_chars": len(dump(injected)), "diagnostics": memory.diagnostics,
                                "model_calls": control.model_calls, "input_tokens": control.input_tokens, "output_tokens": control.output_tokens})
    report = {"offline": not live, "cases": records,
              "measurement": "Offline runs measure candidate ordering, keyword selection and injection boundaries; model quality requires --live."}
    if live:
        report["api_budget"] = {"limit": quota.limit, "used": quota.used}
        report["provider"] = {"base_url": configuration["base_url"], "model": configuration["model"]}
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--suite", type=Path, default=Path(__file__).with_name("evals") / "recall.json")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--max-total-model-calls", type=int)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.live and (args.max_total_model_calls is None or args.max_total_model_calls <= 0):
        parser.error("Live evaluation requires an explicit --max-total-model-calls")
    result = evaluate(json.loads(args.suite.read_text(encoding="utf-8")), live=args.live,
                      max_total_calls=args.max_total_model_calls, env_file=args.env_file)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, indent=2), encoding="utf-8")
    print(json.dumps(result))


if __name__ == "__main__":
    main()

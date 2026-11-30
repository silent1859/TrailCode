"""Read-only analysis/replay of the saved API campaign; makes no network calls."""
import argparse
from contextlib import redirect_stdout
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from execution_runtime import RunControl, running
from multiturn_api_eval import ARMS, usage_totals
from s08_context_compact import ContextManager
import s02_tool_use as files


def analyze(output):
    data = json.loads((output/"campaign.json").read_text(encoding="utf-8"))
    result = {"network_calls_by_this_analyzer": 0, "per_turn": [], "paired_first_nine": {}, "replay": []}
    for scenario, count in (("short",4),("long",12)):
        cumulative = {arm: 0 for arm in ARMS}
        for n in range(1,count+1):
            line = {"scenario": scenario, "turn": n}
            hashes = set()
            for arm in ARMS:
                prefix = f"multiturn/{scenario}/{arm}/turn-{n:02}"
                requests = [r for r in data["requests"] if r["case"].startswith(prefix + "/")]
                case = next(c for c in data["cases"] if c["case"] == prefix)
                totals = usage_totals(requests)
                cumulative[arm] += totals["total_tokens"]
                if case.get("fixture_sha256"):
                    hashes.add(case["fixture_sha256"])
                line[arm] = {**totals, "cumulative_total_tokens": cumulative[arm], "status": case["status"],
                             "answer_received": "answer" in case, "elapsed_ms": case["duration_ms"],
                             "summary_requests": sum(r["case"].endswith("/summary") for r in requests)}
            line["same_fixed_inputs_in_observed_arms"] = len(hashes) == 1
            result["per_turn"].append(line)
    for arm in ARMS:
        requests = [r for r in data["requests"] if r["case"].startswith(f"multiturn/long/{arm}/")
                    and int(r["case"].split("/")[3][-2:]) <= 9]
        cases = [c for c in data["cases"] if c["case"].startswith(f"multiturn/long/{arm}/")
                 and int(c["case"].split("/")[3][-2:]) <= 9]
        result["paired_first_nine"][arm] = {**usage_totals(requests), "elapsed_ms": sum(c["duration_ms"] for c in cases)}
    summaries = [r for r in data["requests"] if r["case"].endswith("/summary")]
    result["summaries"] = {**usage_totals(summaries), "attempts":len(summaries),
                           "length_finished": sum(r["response"]["choices"][0]["finish_reason"] == "length" for r in summaries),
                           "elapsed_ms": sum(r["duration_ms"] for r in summaries)}
    history = json.loads((output/"long-current-history.json").read_text(encoding="utf-8"))
    context = ContextManager()
    schema = [t for t in files.TOOLS if t["function"]["name"] == "read_file"]
    users = [i for i,m in enumerate(history) if m["role"] == "user"]
    for n,start in enumerate(users,1):
        responses = iter([r["response"]["choices"][0]["message"]["content"] for r in summaries
                          if r["case"] == f"multiturn/long/current/turn-{n:02}/summary"])
        calls = []
        def summarize(prompt):
            calls.append(prompt)
            return next(responses)
        control = RunControl()
        row = {"turn":n, "scope":"offline replay using actual saved truncated replies; errors were not captured verbatim in original case rows"}
        try:
            with running(control), redirect_stdout(StringIO()):
                prepared = context.prepare(history[:start+3], schema, summarize, todo=SimpleNamespace(todos=[]))
            row.update(status="prepared", estimated_input_tokens=context.cost(prepared,schema))
        except Exception as error:
            row.update(status="paused", error_type=type(error).__name__, reason=str(error))
        row.update(summary_calls=len(calls), events=control.events, summary_through_seq=context.summary_through_seq)
        result["replay"].append(row)
    result["source_files_unchanged_since_campaign"] = all(
        sha256(Path(name).read_bytes()).hexdigest() == digest for name,digest in data["runtime_sha256"].items())
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    path = args.output/"paired-and-replay.json"
    if path.exists():
        parser.error("Use preserved analysis rather than overwrite")
    result = analyze(args.output)
    path.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding="utf-8")
    print(json.dumps({"summaries":result["summaries"],"paired_first_nine":result["paired_first_nine"],
                      "replay_errors":[r for r in result["replay"] if r["status"]=="paused"],
                      "source_files_unchanged_since_campaign":result["source_files_unchanged_since_campaign"]},ensure_ascii=False))

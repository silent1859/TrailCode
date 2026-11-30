"""Reassess saved campaign records offline; never instantiate a provider client.

Evidence-review annotations are separate, SHA-bound records, not model judges.
"""

import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from benchmark_runtime import evaluate as score_review
from evaluation_checks import decode_selection, memory_assessment, tool_flow_assessment
from live_api_eval import check_generated_function


def reassess(campaign_file, notes_file):
    campaign_file, notes_file = Path(campaign_file), Path(notes_file)
    raw = campaign_file.read_bytes()
    original_hash = sha256(raw).hexdigest()
    original = json.loads(raw)
    notes = json.loads(notes_file.read_text(encoding="utf-8"))
    if notes["campaign_sha256"] != original_hash:
        raise ValueError("Evidence annotations belong to a different campaign")
    annotations = {item["case"]: item for item in notes["annotations"]}
    suite = json.loads(Path(__file__).with_name("recall.json").read_text(encoding="utf-8"))
    review = json.loads(Path(__file__).with_name("review.json").read_text(encoding="utf-8"))
    rows = []
    for case in original["cases"]:
        name = case["case"]
        result = {"case": name, "legacy_passed": case.get("passed"), "evidence_review": annotations.get(name)}
        if name.startswith("R11-"):
            fixture = next(fixture for fixture in review["cases"] if name.startswith("R11-" + fixture["id"] + "-"))
            result["location_diagnostics"] = score_review(case["findings"], fixture["expected"])
        elif name.startswith("R12-"):
            expectation, seed = {
                "R12-durable-language": ("chinese", None), "R12-turn-only-language": ("unchanged", "language"),
                "R12-correct-language": ("english", "language"), "R12-temporary-task": ("empty", None),
                "R12-correct-project-fact": ("postgresql", "database"), "R12-outdated-document": ("manual", "test-command"),
            }[name]
            result["automatic_assessment"] = memory_assessment(case["before"], case["after"], expectation, seed,
                                                                output_received=bool(case["model_outputs"]))
            result["stored_bodies"] = {key: value["body"] for key, value in case["after"].items()}
        elif name.startswith("R13-"):
            fixture = next(fixture for fixture in suite["cases"] if name.startswith("R13-" + fixture["id"] + "-"))
            request = next(request for request in original["requests"] if request["case"] == name)
            # The shown request is authoritative; do not recompute an independent catalog.
            prompt = request["request"]["messages"][0]["content"]
            shown = json.loads(prompt.rsplit("\n目录：", 1)[1])
            selected = decode_selection(case["model_outputs"][0], len(shown))
            selected_ids = {shown[index]["name"] for index in selected}
            injected_ids = {item["name"] for item in case["injected"]}
            truth = set(fixture["relevant"])
            result.update(model_output_valid=True, selected_ids=sorted(selected_ids),
                          shown_catalog_matches_legacy=[item["name"] for item in shown] == [item["name"] for item in case["candidates"]],
                          selected_ids_match_injected=selected_ids == injected_ids,
                          candidate_recall=len({item["name"] for item in shown} & truth) / len(truth) if truth else None,
                          injected_recall_at_5=len(injected_ids & truth) / len(truth) if truth else None,
                          irrelevant_injected=len(injected_ids - truth), score_scope="fixed_relevance_ids_and_pipeline_injection")
        elif name == "R14-stream-function-calling":
            result["automatic_assessment"] = tool_flow_assessment(case["history"], case["answer"], case["stream_usage_received"])
        elif name.startswith("R10-final-code-"):
            result["behavior_verification"] = check_generated_function(case["code"])
            result["historical_memory_isolated"] = False
        rows.append(result)
    retrieval = {}
    for strategy in ("alphabetical", "keyword_order"):
        samples = [row for row in rows if row["case"].startswith("R13-") and row["case"].endswith("-" + strategy)]
        scored = [row["injected_recall_at_5"] for row in samples if row["injected_recall_at_5"] is not None]
        retrieval[strategy] = {"runs": len(samples), "macro_recall_at_5": sum(scored) / len(scored),
                               "irrelevant_injected": sum(row["irrelevant_injected"] for row in samples),
                               "all_catalogs_confirmed": all(row["shown_catalog_matches_legacy"] for row in samples),
                               "all_model_selections_confirmed": all(row["selected_ids_match_injected"] for row in samples)}
    if sha256(campaign_file.read_bytes()).hexdigest() != original_hash:
        raise RuntimeError("Original campaign changed during audit")
    return {"additional_api_requests": 0, "source_campaign_sha256": original_hash,
            "annotations_sha256": sha256(notes_file.read_bytes()).hexdigest(),
            "fixture_hashes": {name: sha256(Path(__file__).with_name(name).read_bytes()).hexdigest()
                               for name in ("recall.json", "review.json")},
            "method": "offline deterministic diagnostics plus separately attributed assistant evidence review",
            "cases": rows, "retrieval_summary": retrieval, "original_campaign_unchanged": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--campaign", type=Path, required=True)
    parser.add_argument("--notes", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Audit output must be new; historical results are immutable")
    result = reassess(args.campaign, args.notes)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"additional_api_requests": 0, "cases": len(result["cases"]), "retrieval_summary": result["retrieval_summary"]}))


if __name__ == "__main__":
    main()

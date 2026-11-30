"""Candidate-stage comparisons; no chat model, oracle selection or fabricated BGE vectors."""

import argparse
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from embedding_service import service_from_environment
from memory_retrieval import HybridRetriever, VectorCache, snippet
from memory_store import Memory
from s08_context_compact import dump
from s09_memory import candidate_order, catalog


def evaluate(suite, *, provider=None, progress=None):
    records = []
    with TemporaryDirectory() as directory:
        cache = VectorCache(Path(directory) / "vectors.sqlite3")
        for case in suite["cases"]:
            entries = [Memory(f"memory-{index:03}", "project", f"ordinary item {index}", "stable project fact") for index in range(case["count"])]
            for row in case.get("entries", []):
                entries[row["index"]] = Memory(f"memory-{row['index']:03}", "project", row["description"], row["body"])
            truth = set(case["relevant"])
            for strategy in ("alphabetical", "keyword_order", "bm25", "dense", "hybrid"):
                if strategy in {"dense", "hybrid"} and provider is None:
                    records.append({"case": case["id"], "strategy": strategy, "status": "not_run_embedding_not_configured"})
                    continue
                start = monotonic()
                if strategy in {"alphabetical", "keyword_order"}:
                    candidates = (sorted(entries, key=lambda item: item.name) if strategy == "alphabetical"
                                  else candidate_order(entries, "user: " + case["query"]))[:64]
                    diagnostics, snippets = {}, None
                else:
                    candidates, diagnostics = HybridRetriever(mode=strategy, provider=provider, cache=cache).search(entries, case["query"])
                    snippets = {item.name: snippet(item, case["query"]) for item in candidates}
                before_budget = {item.name for item in candidates}
                while candidates and len(dump(catalog(candidates, snippets=snippets))) > 5000:
                    candidates.pop()
                shown = {item.name for item in candidates}
                ratio = lambda names: len(names & truth) / len(truth) if truth else None
                valid = diagnostics.get("dense_error") is None if strategy in {"dense", "hybrid"} else None
                records.append({"case": case["id"], "strategy": strategy, "status": "measured",
                                "measurement_scope": "candidate_stage_only", "valid_dense_measurement": valid,
                                "pre_budget_candidate_recall": ratio(before_budget), "shown_candidate_recall": ratio(shown),
                                "bm25_candidate_recall": ratio(set(diagnostics.get("bm25_ids", []))) if "bm25_ids" in diagnostics else None,
                                "dense_candidate_recall": ratio(set(diagnostics["dense_ids"])) if valid else None,
                                "union_candidate_recall": ratio(set(diagnostics["dense_ids"]) | set(diagnostics["bm25_ids"])) if valid else None,
                                "shown_count": len(shown), "catalog_chars": len(dump(catalog(candidates, snippets=snippets))),
                                "irrelevant_candidates": len(shown - truth), "final_recall_at_5": None,
                                "elapsed_ms": (monotonic() - start) * 1000, "diagnostics": diagnostics,
                                "shown_ids": [item.name for item in candidates]})
                ordered = [item.name for item in candidates]
                records[-1].update(candidate_recall_at_1=ratio(set(ordered[:1])), candidate_recall_at_5=ratio(set(ordered[:5])),
                                   candidate_mrr=next((1 / rank for rank, name in enumerate(ordered, 1) if name in truth), 0.0) if truth else None)
                if progress:
                    progress({key: records[-1][key] for key in ("case", "strategy", "shown_candidate_recall", "elapsed_ms")})
    return {"additional_chat_api_requests": 0, "embedding_api_requests": getattr(provider, "requests", 0),
            "embedding_input_tokens": getattr(provider, "input_tokens", 0), "cases": records,
            "local_encode_calls": getattr(provider, "encode_calls", 0), "embedding_backend": getattr(provider, "backend", None),
            "model_identity": getattr(provider, "identity", None), "device": getattr(provider, "device", None),
            "model_load_ms": getattr(provider, "load_ms", None), "inference_ms": getattr(provider, "inference_ms", None),
            "measurement": "Candidate coverage and cost only. No final model selection or injection-quality score.",
            "fixture_sha256": sha256(json.dumps(suite, sort_keys=True).encode()).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", type=Path, default=Path(__file__).with_name("evals") / "hybrid_recall.json")
    parser.add_argument("--output", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--embedding-live", action="store_true")
    mode.add_argument("--local-model", type=Path)
    parser.add_argument("--device", choices=("auto", "cpu", "cuda"), default="auto")
    parser.add_argument("--max-embedding-requests", type=int)
    parser.add_argument("--env-file", type=Path)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output; historical measurements must be preserved")
    provider = None
    if args.local_model:
        from local_bge import LocalBGE
        provider = LocalBGE(args.local_model, device=args.device)
    if args.embedding_live:
        if args.max_embedding_requests is None or args.max_embedding_requests <= 0:
            parser.error("Live embedding requires an explicit positive request budget")
        provider = service_from_environment(args.env_file)
        if provider is None:
            parser.error("BGE service has not been configured")
        if getattr(provider, "backend", None) != "http":
            parser.error("--embedding-live requires an HTTP provider; use --local-model for local inference")
        provider.max_requests = args.max_embedding_requests
    result = evaluate(json.loads(args.suite.read_text(encoding="utf-8")), provider=provider,
                      progress=lambda row: print(json.dumps(row), flush=True))
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"cases": len(result["cases"]), "embedding_api_requests": result["embedding_api_requests"]}))


if __name__ == "__main__":
    main()

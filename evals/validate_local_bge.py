"""Real local BGE verification plus candidate comparison; no chat service requests."""

import argparse
from contextlib import redirect_stdout
from dataclasses import asdict
from hashlib import sha256
import importlib.metadata
from io import StringIO
import json
import math
from pathlib import Path
import platform
import sys
from tempfile import TemporaryDirectory
from time import monotonic

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hybrid_retrieval_eval import evaluate
from local_bge import LocalBGE
from memory_retrieval import HybridRetriever, VectorCache
from memory_store import Memory, MemoryStore
from s09_memory import ProjectMemory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--device", choices=("cpu", "cuda", "auto"), default="cpu")
    args = parser.parse_args()
    if args.output.exists():
        parser.error("Use a new output directory")
    args.output.mkdir(parents=True)
    encoder = LocalBGE(args.model, device=args.device)
    texts = ["登录失败时如何排查？", "How can I investigate a sign-in failure?", "烤面包时应该放多少糖？", "数据库连接池超时需要检查什么？"]
    start = monotonic()
    vectors = encoder.encode(texts)
    cosine = lambda left, right: sum(a * b for a, b in zip(vectors[left], vectors[right]))
    smoke = {"texts": texts, "dimensions": [len(vector) for vector in vectors],
             "norms": [math.hypot(*vector) for vector in vectors],
             "bilingual_cosine": cosine(0, 1), "unrelated_cosine": cosine(0, 2),
             "semantic_example_passed": cosine(0, 1) > cosine(0, 2),
             "vectors_valid": all(len(vector) == 1024 and abs(math.hypot(*vector) - 1) < 1e-5 for vector in vectors),
             "elapsed_ms_including_load": (monotonic() - start) * 1000}
    (args.output / "smoke.json").write_text(json.dumps(smoke, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"smoke": smoke}), flush=True)
    suite = json.loads((Path(__file__).with_name("hybrid_recall.json")).read_text(encoding="utf-8"))
    candidates = evaluate(suite, provider=encoder, progress=lambda row: print(json.dumps(row), flush=True))
    (args.output / "candidate-comparison.json").write_text(json.dumps(candidates, ensure_ascii=False, indent=2), encoding="utf-8")
    with TemporaryDirectory() as directory, redirect_stdout(StringIO()):
        root = Path(directory)
        store = MemoryStore(root)
        records = {
            "auth-tests": Memory("auth-tests", "project", "authentication regression command", "Run python -m unittest tests.test_auth after authentication changes."),
            "formatting": Memory("formatting", "project", "Python formatting", "Use four spaces for indentation."),
            "database": Memory("database", "project", "Database connection pool", "The project uses PostgreSQL connection pooling."),
        }
        store.save(records)
        memory = ProjectMemory(root, store=store, retriever=HybridRetriever(provider=encoder, cache=VectorCache(root / "vectors.sqlite3")))
        shown = []
        def select_first(prompt, maximum):
            shown.extend(json.loads(prompt.rsplit("\n目录：", 1)[1]))
            return "[0]"
        messages = [{"role": "user", "content": "sign-in failure"}]
        injected = memory.recall(messages, select_first)
        calls = encoder.encode_calls
        repeated = memory.recall(messages, select_first)
        integration = {"selection_source": "fixed_index_zero_not_a_chat_model", "shown": shown,
                       "injected": injected, "repeat_same": repeated == injected,
                       "repeat_additional_local_encodes": encoder.encode_calls - calls,
                       "diagnostics": memory.diagnostics,
                       "expected_record_injected": [item["name"] for item in injected] == ["auth-tests"]}
    (args.output / "integration.json").write_text(json.dumps(integration, ensure_ascii=False, indent=2), encoding="utf-8")
    summary = {}
    for strategy in ("alphabetical", "keyword_order", "bm25", "dense", "hybrid"):
        rows = [row for row in candidates["cases"] if row["strategy"] == strategy]
        relevant = [row for row in rows if row.get("shown_candidate_recall") is not None]
        summary[strategy] = {"relevant_cases": len(relevant),
                             "mean_candidate_recall": sum(row["shown_candidate_recall"] for row in relevant) / len(relevant),
                             "mean_candidate_recall_at_1": sum(row["candidate_recall_at_1"] for row in relevant) / len(relevant),
                             "mean_candidate_recall_at_5": sum(row["candidate_recall_at_5"] for row in relevant) / len(relevant),
                             "candidate_mrr": sum(row["candidate_mrr"] for row in relevant) / len(relevant),
                             "dense_failures": sum(bool(row.get("diagnostics", {}).get("dense_error")) for row in rows)}
    modules = ("local_bge.py", "memory_retrieval.py", "s09_memory.py", "hybrid_retrieval_eval.py", "embedding_service.py")
    report = {"model": str(args.model.resolve()), "model_identity": encoder.identity, "device": encoder.device,
              "python": platform.python_version(), "packages": {name: importlib.metadata.version(name) for name in
                  ("torch", "sentence-transformers", "transformers", "huggingface-hub", "numpy")},
              "summary": summary, "smoke_passed": smoke["vectors_valid"], "semantic_example_passed": smoke["semantic_example_passed"],
              "fixed_selection_integration_passed": integration["expected_record_injected"],
              "model_load_ms": encoder.load_ms, "local_encode_calls": encoder.encode_calls, "input_tokens": encoder.input_tokens,
              "local_inference_ms": encoder.inference_ms, "remote_embedding_requests": encoder.requests, "chat_api_requests": 0,
              "module_sha256": {name: sha256((Path(__file__).resolve().parents[1] / name).read_bytes()).hexdigest() for name in modules},
              "limitations": "Seven small candidate fixtures, one bilingual example, fixed model selection. Not final LLM Recall@5 or large-scale quality."
              }
    (args.output / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

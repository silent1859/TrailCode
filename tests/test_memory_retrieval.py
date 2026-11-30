from contextlib import closing, contextmanager
from copy import deepcopy
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import StringIO
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from embedding_service import EmbeddingError, EmbeddingService, normalized_vectors, service_from_environment
from memory_retrieval import HybridRetriever, VectorCache, bm25, configured_retriever, fingerprint, rrf, tokenize
from memory_store import Memory
from postgres_store import PostgresMemories
from s09_memory import ProjectMemory


def memory(name, description="ordinary record", body="stable project fact"):
    return Memory(name, "project", description, body)


class FixtureEncoder:
    """Explicit test vectors exercise mechanics, not BGE semantic quality."""
    identity, cache_enabled, input_tokens = "fixture-encoder-v1", True, 0
    def __init__(self):
        self.requests, self.inputs = 0, []
    def encode(self, texts):
        self.requests += 1
        self.inputs.extend(texts)
        return [[1., 0.] if "authentication" in text or text == "sign-in failure" else [0., 1.] for text in texts]


@contextmanager
def fake_service(answer=None, *, status=200):
    requests = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass
        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append({"path": self.path, "body": request, "authorization": self.headers.get("Authorization")})
            value = answer if answer is not None else {"model": request["model"], "data": [
                {"index": index, "embedding": [3., 4.] if index == 0 else [4., 3.]} for index in reversed(range(len(request["input"])))], "usage": {"prompt_tokens": 7}}
            body = json.dumps(value).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/v1", requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(2)


class HybridRetrievalTest(unittest.TestCase):
    def test_bm25_reads_body_beyond_the_old_64_record_cutoff(self):
        entries = [memory(f"memory-{index:03}") for index in range(80)]
        entries[-1] = memory("memory-079", body="Authentication regression command: run check_auth.")
        result, details = HybridRetriever(mode="bm25").search(entries, "authentication")
        self.assertEqual([item.name for item in result], ["memory-079"])
        self.assertEqual(details["eligible_count"], 80)

    def test_tokenization_preserves_code_and_chinese_terms(self):
        tokens = tokenize("loginTimeout auth_route 登录测试")
        for term in ("logintimeout", "login", "timeout", "auth_route", "auth", "route", "登录", "测试"):
            self.assertIn(term, tokens)
        self.assertNotIn("user", tokenize("user: please inspect"))

    def test_rrf_uses_rank_positions_not_incomparable_raw_scores(self):
        self.assertEqual(rrf([["a", "b", "b"], ["b", "c"]], constant=60), ["b", "a", "c"])

    def test_fixture_dense_branch_can_supply_an_item_without_lexical_overlap(self):
        entries = [memory(f"memory-{index:03}") for index in range(80)]
        entries[-1] = memory("memory-079", "authentication regression command")
        provider = FixtureEncoder()
        result, diagnostics = HybridRetriever(provider=provider).search(entries, "sign-in failure")
        self.assertEqual(result[0].name, "memory-079")
        self.assertEqual(diagnostics["bm25_ids"], [])
        self.assertEqual(diagnostics["effective_mode"], "hybrid")
        self.assertEqual(provider.requests, 4)

    def test_pending_and_stale_rows_never_reach_encoder(self):
        entries = [memory("live", "authentication"), memory("pending", "authentication"), memory("stale", "authentication")]
        details = {"pending": (2, "pending", []), "stale": (3, "stale", [])}
        encoder = FixtureEncoder()
        result, diagnostics = HybridRetriever(provider=encoder).search(entries, "sign-in failure", details)
        self.assertEqual([item.name for item in result], ["live"])
        self.assertFalse(any("pending\n" in text or "stale\n" in text for text in encoder.inputs))

    def test_cache_tracks_revision_body_model_and_removes_deleted_rows(self):
        with TemporaryDirectory() as directory:
            cache = VectorCache(Path(directory) / "vectors.sqlite3")
            encoder = FixtureEncoder()
            engine = HybridRetriever(provider=encoder, cache=cache)
            entries = [memory("one", "authentication"), memory("two")]
            details = {"one": (1, "supported", [])}
            engine.search(entries, "sign-in failure", details)
            first = encoder.requests
            _, reused = engine.search(entries, "sign-in failure", details)
            self.assertEqual(encoder.requests - first, 1)
            self.assertEqual(reused["cache_hits"], 2)
            details["one"] = (2, "supported", [])
            entries[0] = memory("one", "changed fact", "new content")
            _, changed = engine.search(entries[:1], "sign-in failure", details)
            self.assertEqual(changed["cache_hits"], 0)
            with closing(sqlite3.connect(cache.path)) as db:
                self.assertEqual(db.execute("SELECT name FROM vectors").fetchall(), [("one",)])
                self.assertEqual(db.execute("SELECT revision FROM vectors").fetchone()[0], "2")
            encoder.identity = "fixture-encoder-v2"
            _, switched = engine.search(entries[:1], "sign-in failure", details)
            self.assertEqual(switched["cache_hits"], 0)
            engine.search([], "sign-in failure")
            with closing(sqlite3.connect(cache.path)) as db:
                self.assertEqual(db.execute("SELECT count(*) FROM vectors").fetchone()[0], 0)

    def test_missing_or_failed_dense_service_is_explicitly_degraded(self):
        for provider in (None, SimpleNamespace(identity="broken", requests=0, input_tokens=0,
                                               encode=Mock(side_effect=EmbeddingError("fixture_unavailable")))):
            result, diagnostics = HybridRetriever(provider=provider).search([memory("one", "login")], "login")
            self.assertEqual([item.name for item in result], ["one"])
            self.assertEqual(diagnostics["effective_mode"], "bm25_degraded")
            self.assertTrue(diagnostics["dense_error"])
            self.assertEqual(diagnostics["dense_ids"], [])

    def test_request_ceiling_does_not_silently_run_dense_on_a_subset(self):
        encoder = FixtureEncoder()
        result, diagnostic = HybridRetriever(provider=encoder, max_requests=1).search([memory("one", "login")], "login")
        self.assertEqual(encoder.requests, 0)
        self.assertEqual(diagnostic["dense_error"], "embedding_search_request_limit")

    def test_stale_cache_dimension_is_removed_so_next_search_can_recover(self):
        with TemporaryDirectory() as directory:
            cache = VectorCache(Path(directory) / "vectors.sqlite3")
            entry = memory("one", "authentication")
            cache.save({"one": fingerprint(entry)}, "fixture-encoder-v1", {"one": [1., 0., 0.]})
            engine = HybridRetriever(provider=FixtureEncoder(), cache=cache)
            _, first = engine.search([entry], "sign-in failure")
            _, recovered = engine.search([entry], "sign-in failure")
            self.assertEqual(first["dense_error"], "embedding_cached_dimension_mismatch")
            self.assertIsNone(recovered["dense_error"])

    def test_memory_revision_changes_during_model_selection_are_not_injected(self):
        records = {"one": memory("one", "login command", "old fact")}
        store = SimpleNamespace(list=lambda: records.copy())
        with TemporaryDirectory() as directory:
            recall = ProjectMemory(directory, store=store, retriever=HybridRetriever(mode="bm25"))
            def select(*args):
                records["one"] = memory("one", "login command", "new fact")
                return "[0]"
            self.assertEqual(recall.recall([{"role": "user", "content": "login"}], select), [])
            self.assertEqual(recall.diagnostics[-1]["reason"], "revision_or_eligibility_changed")

    def test_same_turn_cached_recall_is_invalidated_after_deletion(self):
        records = {"one": memory("one", "login command")}
        with TemporaryDirectory() as directory:
            recall = ProjectMemory(directory, store=SimpleNamespace(list=lambda: records.copy()), retriever=HybridRetriever(mode="bm25"))
            messages = [{"role": "user", "content": "login"}]
            select = Mock(return_value="[0]")
            self.assertEqual(len(recall.recall(messages, select)), 1)
            records.clear()
            self.assertEqual(recall.recall(messages, select), [])
            select.assert_called_once()

    def test_invalid_model_output_falls_back_to_body_search_and_is_marked(self):
        with TemporaryDirectory() as directory:
            recall = ProjectMemory(directory, store=SimpleNamespace(list=lambda: {"one": memory("one", body="authentication command")}),
                                   retriever=HybridRetriever(mode="bm25"))
            result = recall.recall([{"role":"user", "content":"authentication"}], lambda *args: "invalid response")
            self.assertEqual([item["name"] for item in result], ["one"])
            self.assertIn({"stage":"selection", "source":"bm25_fallback"}, recall.diagnostics)

    def test_postgres_snapshot_is_workspace_scoped_without_pretruncation(self):
        db = Mock()
        db.execute.return_value.fetchall.return_value = [("one", "project", "login", "fact", 5, "supported", [])]
        store = PostgresMemories(db, "workspace-a", "actor-a")
        entries, details = store.retrieval_snapshot()
        sql, params = db.execute.call_args.args
        self.assertNotIn("LIMIT", sql)
        self.assertIn("review_state NOT IN", sql)
        self.assertEqual(params, ("workspace-a",))
        self.assertEqual(details["one"][0], 5)

    def test_cache_scope_differs_between_actors(self):
        with TemporaryDirectory() as directory, patch("memory_retrieval.service_from_environment", return_value=FixtureEncoder()):
            first = configured_retriever(directory, SimpleNamespace(workspace_id="same", actor_id="a"))
            second = configured_retriever(directory, SimpleNamespace(workspace_id="same", actor_id="b"))
            self.assertNotEqual(first.cache.path, second.cache.path)

    def test_bad_vector_payloads_are_rejected(self):
        for vectors in ([[True, 0]], [[float("nan"), 1]], [[0, 0]], [[1, 0], [1, 0]], [[1, 2, 3]], [[10**400, 1]]):
            with self.subTest(vectors=vectors), self.assertRaises(EmbeddingError):
                normalized_vectors(vectors, 1, 2)

    def test_local_http_contract_reorders_indices_and_counts_embedding_usage(self):
        with fake_service() as (url, requests):
            service = EmbeddingService(url, "BAAI/bge-m3", api_key="fixture-embedding-key", revision="fixture-v1", max_requests=1)
            self.assertEqual(service.encode(["one", "two"]), [[0.6, 0.8], [0.8, 0.6]])
            self.assertEqual(requests[0]["path"], "/v1/embeddings")
            self.assertEqual(requests[0]["authorization"], "Bearer fixture-embedding-key")
            self.assertEqual(service.input_tokens, 7)
            with self.assertRaisesRegex(EmbeddingError, "budget_exhausted"):
                service.encode(["one"])
            self.assertEqual(len(requests), 1)

    def test_remote_failure_does_not_echo_response_body_or_credentials(self):
        with fake_service({"error": "fixture-private-service-key"}, status=401) as (url, requests):
            with self.assertRaises(EmbeddingError) as error:
                EmbeddingService(url, "BAAI/bge-m3", api_key="fixture-private-service-key").encode(["one"])
            self.assertEqual(str(error.exception), "embedding_http_401")

    def test_service_config_never_reuses_deepseek_key_and_unpinned_alias_disables_cache(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ", {}, clear=True):
            path = Path(directory) / ".env"
            path.write_text("DEEPSEEK_API_KEY=fixture-chat-key\n", encoding="utf-8")
            self.assertIsNone(service_from_environment(path))
            path.write_text("DEEPSEEK_API_KEY=fixture-chat-key\nCODEAGENT_BGE_BASE_URL=http://localhost:8000/v1\n", encoding="utf-8")
            service = service_from_environment(path)
            self.assertEqual(service.api_key, "")
            self.assertFalse(service.cache_enabled)


if __name__ == "__main__":
    unittest.main()

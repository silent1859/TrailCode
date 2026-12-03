"""BM25 and dense retrieval over authoritative, workspace-scoped memory snapshots."""

from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from hashlib import sha256
import json
import math
from pathlib import Path
import re
import sqlite3
from time import monotonic

from embedding_service import EmbeddingError, normalized_vectors, service_from_environment
from execution_runtime import CURRENT_RUN
from memory_store import contains_secret
from redis_runtime import configured_backend


STOP_WORDS = frozenset("a an the and or to of in on is for please user assistant".split())


def tokenize(text):
    tokens = []
    for word in re.findall(r"[A-Za-z_][A-Za-z_0-9]*|[0-9]+|[\u3400-\u9fff]+", text):
        if word[0].isascii():
            pieces = [word.casefold(), *re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", word).casefold().split("_")]
            tokens.extend(piece for piece in dict.fromkeys(pieces) if piece and piece not in STOP_WORDS)
        else:
            tokens.extend(word)
            tokens.extend(word[index:index + 2] for index in range(len(word) - 1))
    return tokens


def document(item):
    return "\n".join((item.name, item.description, item.body))


def fingerprint(item, detail=None):
    return sha256(json.dumps([asdict(item), detail], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def bm25(entries, query, *, k1=1.5, b=0.75):
    documents = [Counter(tokenize(document(item))) for item in entries]
    terms = set(tokenize(query))
    frequency = Counter(term for counts in documents for term in counts)
    lengths = [sum(counts.values()) for counts in documents]
    average = sum(lengths) / len(lengths) if lengths else 0
    scores = []
    for index, counts in enumerate(documents):
        score = 0.0
        for term in terms & counts.keys():
            weight = math.log1p((len(entries) - frequency[term] + 0.5) / (frequency[term] + 0.5))
            score += weight * counts[term] * (k1 + 1) / (counts[term] + k1 * (1 - b + b * lengths[index] / average))
        if score > 0:
            scores.append((entries[index].name, score))
    return sorted(scores, key=lambda row: (-row[1], row[0]))


def rrf(rankings, *, constant=60, limit=20):
    scores = Counter()
    for ranking in rankings:
        for rank, name in enumerate(dict.fromkeys(ranking), 1):
            scores[name] += 1 / (constant + rank)
    return [name for name, _ in sorted(scores.items(), key=lambda row: (-row[1], row[0]))[:limit]]


class VectorCache:
    """A replaceable cache, never a source of eligible memories or record bodies."""
    def __init__(self, path, *, root=None):
        self.path = Path(path)
        self.root = Path(root).resolve() if root is not None else self.path.parent.resolve()

    @contextmanager
    def connect(self):
        if not self.path.resolve().is_relative_to(self.root) or self.path.is_symlink() or self.path.parent.is_symlink():
            raise EmbeddingError("invalid_vector_cache_path")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(self.path, timeout=2)
        try:
            db.execute("CREATE TABLE IF NOT EXISTS vectors (name TEXT PRIMARY KEY, revision TEXT NOT NULL, fingerprint TEXT NOT NULL, model TEXT NOT NULL, vector TEXT NOT NULL)")
            if "revision" not in {row[1] for row in db.execute("PRAGMA table_info(vectors)")}:
                db.execute("ALTER TABLE vectors ADD COLUMN revision TEXT NOT NULL DEFAULT ''")
            with db:
                yield db
        finally:
            db.close()

    def load(self, identities, model):
        with self.connect() as db:
            rows = db.execute("SELECT name, fingerprint, model, vector FROM vectors").fetchall()
            valid = {}
            for name, digest, identity, raw in rows:
                if identities.get(name) != digest or identity != model:
                    db.execute("DELETE FROM vectors WHERE name = ?", (name,))
                    continue
                try:
                    valid[name] = normalized_vectors([json.loads(raw)], 1)[0]
                except (EmbeddingError, ValueError, TypeError):
                    db.execute("DELETE FROM vectors WHERE name = ?", (name,))
            return valid

    def save(self, identities, model, vectors, revisions=None):
        with self.connect() as db:
            db.executemany("INSERT OR REPLACE INTO vectors (name, revision, fingerprint, model, vector) VALUES (?, ?, ?, ?, ?)",
                           [(name, str((revisions or {}).get(name, "")), identities[name], model,
                             json.dumps(vector, allow_nan=False)) for name, vector in vectors.items()])

    def clear(self):
        with self.connect() as db:
            db.execute("DELETE FROM vectors")


class RedisVectorCache:
    """Content-addressed shared vectors, with the existing SQLite cache as fallback."""
    def __init__(self, backend, fallback):
        self.backend, self.fallback = backend, fallback
        self.path = fallback.path
        self.last_keys = []

    def load(self, identities, model):
        valid = {}
        self.last_keys = [[model, name, digest] for name, digest in identities.items()]
        keys = [self.backend.key("memory-vector", key) for key in self.last_keys]
        values = []
        for offset in range(0, len(keys), 128):
            batch = keys[offset:offset + 128]
            values.extend(self.backend.call(lambda: self.backend.client.mget(batch), [None] * len(batch)))
        for name, raw in zip(identities, values):
            try:
                if raw is not None and len(raw) <= 262144:
                    valid[name] = normalized_vectors([json.loads(raw)], 1)[0]
            except (EmbeddingError, ValueError, TypeError, UnicodeError):
                continue
        if len(valid) < len(identities) and self.fallback.path.exists():
            local = self.fallback.load(identities, model)
            recovered = {name: vector for name, vector in local.items() if name not in valid}
            valid.update(recovered)
            if recovered and monotonic() >= self.backend.retry_after:
                self.save(identities, model, recovered)
        return valid

    def save(self, identities, model, vectors, revisions=None):
        def save():
            with self.backend.client.pipeline(transaction=False) as pipe:
                for name, vector in vectors.items():
                    pipe.set(self.backend.key("memory-vector", [model, name, identities[name]]),
                             json.dumps(vector, allow_nan=False), ex=86400)
                pipe.execute()
            return True
        if vectors and not self.backend.call(save, False):
            self.fallback.save(identities, model, vectors, revisions)

    def load_query(self, model, query):
        raw = self.backend.get_json("query-vector", [model, query])
        if raw is None:
            return None
        try:
            return normalized_vectors([raw], 1)[0]
        except (EmbeddingError, ValueError, TypeError):
            self.backend.delete("query-vector", [model, query])
            return None

    def save_query(self, model, query, vector):
        self.backend.set_json("query-vector", [model, query], vector, ttl=3600)

    def clear(self):
        for key in self.last_keys:
            self.backend.delete("memory-vector", key)
        if self.fallback.path.exists():
            self.fallback.clear()


class HybridRetriever:
    def __init__(self, *, provider=None, cache=None, mode="hybrid", top_k=20, output_k=20, rrf_constant=60, max_requests=8,
                 unavailable_reason="embedding_not_configured"):
        if mode not in {"hybrid", "bm25", "dense"} or any(type(value) is not int or value <= 0 for value in (top_k, output_k, rrf_constant, max_requests)):
            raise ValueError("Invalid retrieval configuration")
        self.provider, self.cache, self.mode = provider, cache, mode
        self.top_k, self.output_k, self.rrf_constant, self.max_requests = top_k, output_k, rrf_constant, max_requests
        self.unavailable_reason = unavailable_reason

    def search(self, entries, query, details=None):
        started = monotonic()
        details = details or {}
        entries = sorted((item for item in entries if not contains_secret(document(item))
                          and (item.name not in details or details[item.name][1] not in {"pending", "stale"})), key=lambda item: item.name)
        by_name = {item.name: item for item in entries}
        sparse = [name for name, score in bm25(entries, query)][:self.top_k] if self.mode != "dense" else []
        dense, error, cache_hits, query_cache_hit = [], None, 0, False
        redis_failures = self.cache.backend.failures if isinstance(self.cache, RedisVectorCache) else 0
        if not entries and self.cache is not None and (isinstance(self.cache, RedisVectorCache) or self.cache.path.exists()):
            try:
                self.cache.clear()
            except (EmbeddingError, OSError, sqlite3.Error):
                error = "vector_cache_unavailable"
        requests_before = getattr(self.provider, "requests", 0)
        tokens_before = getattr(self.provider, "input_tokens", 0)
        calls_before = getattr(self.provider, "encode_calls", 0)
        if self.mode != "bm25" and entries and query.strip():
            try:
                if self.provider is None:
                    raise EmbeddingError(self.unavailable_reason)
                identities = {item.name: fingerprint(item, details.get(item.name)) for item in entries}
                cache = self.cache if getattr(self.provider, "cache_enabled", True) else None
                vectors = cache.load(identities, self.provider.identity) if cache else {}
                cache_hits = len(vectors)
                missing = [item for item in entries if item.name not in vectors]
                if getattr(self.provider, "backend", None) != "local_sentence_transformers" and math.ceil(len(missing) / 32) + 1 > self.max_requests:
                    raise EmbeddingError("embedding_search_request_limit")
                new_vectors = {}
                for offset in range(0, len(missing), 32):
                    control = CURRENT_RUN.get()
                    if control:
                        control.check()
                    batch = missing[offset:offset + 32]
                    encoded = normalized_vectors(self.provider.encode([document(item) for item in batch]), len(batch))
                    new_vectors.update({item.name: vector for item, vector in zip(batch, encoded)})
                vectors.update(new_vectors)
                query_vector = cache.load_query(self.provider.identity, query) if hasattr(cache, "load_query") else None
                query_cache_hit = query_vector is not None
                if query_vector is None:
                    query_vector = normalized_vectors(self.provider.encode([query]), 1)[0]
                    if hasattr(cache, "save_query"):
                        cache.save_query(self.provider.identity, query, query_vector)
                dimension = len(query_vector)
                if any(len(vector) != dimension for vector in vectors.values()):
                    if cache:
                        cache.clear()
                        if hasattr(cache, "save_query"):
                            cache.backend.delete("query-vector", [self.provider.identity, query])
                    raise EmbeddingError("embedding_cached_dimension_mismatch")
                if cache:
                    cache.save(identities, self.provider.identity, new_vectors,
                               {item.name: details[item.name][0] if item.name in details else fingerprint(item) for item in entries})
                ranked = sorted(((name, sum(a * b for a, b in zip(query_vector, vector))) for name, vector in vectors.items()),
                                key=lambda row: (-row[1], row[0]))
                dense = [name for name, score in ranked[:self.top_k]]
            except (EmbeddingError, OSError, sqlite3.Error) as exc:
                error = str(exc) if isinstance(exc, EmbeddingError) else "vector_cache_unavailable"
        if self.mode == "bm25":
            names, effective = sparse[:self.output_k], "bm25"
        elif error:
            # Failure never masquerades as a successful dense measurement.
            names, effective = sparse[:self.output_k], "bm25_degraded" if self.mode == "hybrid" else "dense_unavailable"
        elif self.mode == "dense":
            names, effective = dense[:self.output_k], "dense"
        else:
            names, effective = rrf([sparse, dense], constant=self.rrf_constant, limit=self.output_k), "hybrid"
        diagnostics = {"requested_mode": self.mode, "effective_mode": effective, "eligible_count": len(entries),
                       "bm25_ids": sparse, "dense_ids": dense, "fused_ids": names, "dense_error": error,
                       "cache_hits": cache_hits, "query_cache_hit": query_cache_hit,
                       "cache_backend": "redis" if isinstance(self.cache, RedisVectorCache) else "sqlite" if self.cache else "none",
                       "redis_failures": self.cache.backend.failures - redis_failures if isinstance(self.cache, RedisVectorCache) else 0,
                       "model_identity": getattr(self.provider, "identity", None),
                       "embedding_model": getattr(self.provider, "model", None), "embedding_revision": getattr(self.provider, "revision", None),
                       "embedding_requests": getattr(self.provider, "requests", 0) - requests_before,
                       "embedding_backend": getattr(self.provider, "backend", None),
                       "embedding_encode_calls": getattr(self.provider, "encode_calls", 0) - calls_before,
                       "embedding_input_tokens": getattr(self.provider, "input_tokens", 0) - tokens_before,
                       "elapsed_ms": (monotonic() - started) * 1000}
        return [by_name[name] for name in names], diagnostics


def configured_retriever(workspace, store):
    reason = "embedding_not_configured"
    try:
        provider = service_from_environment()
    except EmbeddingError as error:
        provider, reason = None, str(error)
    scope = json.dumps([str(Path(workspace).resolve()), str(getattr(store, "workspace_id", "local")),
                        str(getattr(store, "actor_id", "local"))])
    root = Path(workspace).resolve()
    directory = (root / ".codeagent" / "memory-vectors").resolve()
    if not directory.is_relative_to(root):
        raise ValueError("Vector cache is outside the workspace")
    cache = VectorCache(directory / (sha256(scope.encode()).hexdigest() + ".sqlite3"), root=root) if provider else None
    backend = configured_backend(["memory", scope]) if cache else None
    if backend:
        cache = RedisVectorCache(backend, cache)
    return HybridRetriever(provider=provider, cache=cache, unavailable_reason=reason)


def snippet(item, query, limit=160):
    text = item.body.replace("\n", " ").replace("\r", " ")
    hits = [text.casefold().find(term) for term in tokenize(query) if len(term) > 1 and term in text.casefold()]
    start = max(0, min(hits) - 40) if hits else 0
    return text[start:start + limit]

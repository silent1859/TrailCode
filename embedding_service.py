"""Bounded OpenAI-compatible embedding service; configuration never reuses chat keys."""

from hashlib import sha256
import json
import math
import os
from pathlib import Path
import re
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from execution_runtime import CURRENT_RUN


class EmbeddingError(RuntimeError):
    pass


def normalized_vectors(vectors, count, dimension=None):
    if not isinstance(vectors, list) or len(vectors) != count:
        raise EmbeddingError("embedding_count_mismatch")
    result = []
    for vector in vectors:
        if not isinstance(vector, list) or not 1 <= len(vector) <= 4096:
            raise EmbeddingError("invalid_embedding_dimension")
        dimension = len(vector) if dimension is None else dimension
        try:
            valid = len(vector) == dimension and all(type(value) in (int, float) and math.isfinite(value) for value in vector)
        except OverflowError:
            valid = False
        if not valid:
            raise EmbeddingError("invalid_embedding_values")
        norm = math.hypot(*vector)
        if not math.isfinite(norm) or norm <= 0:
            raise EmbeddingError("zero_or_invalid_embedding")
        result.append([value / norm for value in vector])
    return result


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class EmbeddingService:
    backend = "http"
    def __init__(self, base_url, model, *, api_key="", revision="", timeout=10, dimension=None, max_requests=None):
        parsed = urlsplit(base_url)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password
                or parsed.query or parsed.fragment):
            raise EmbeddingError("invalid_embedding_base_url")
        if not isinstance(model, str) or not model.strip() or len(model) > 160:
            raise EmbeddingError("invalid_embedding_model")
        if not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise EmbeddingError("invalid_embedding_timeout")
        if dimension is not None and (type(dimension) is not int or not 1 <= dimension <= 4096):
            raise EmbeddingError("invalid_embedding_dimension")
        if max_requests is not None and (type(max_requests) is not int or max_requests <= 0):
            raise EmbeddingError("invalid_embedding_request_budget")
        self.url = base_url.rstrip("/")
        if not self.url.endswith("/embeddings"):
            self.url += "/embeddings"
        self.model, self.api_key, self.timeout, self.dimension = model, api_key, timeout, dimension
        self.max_requests = max_requests
        self.revision = revision
        self.identity = json.dumps({"endpoint_sha256": sha256(self.url.encode()).hexdigest(),
                                    "model": model, "revision": revision, "dimension": dimension}, sort_keys=True)
        # A mutable model alias without a revision is recomputed, never persisted as a reusable vector.
        self.cache_enabled = bool(revision)
        self.requests = self.input_tokens = 0

    def encode(self, texts):
        if not texts or len(texts) > 32 or any(not isinstance(text, str) or not text.strip() or len(text) > 10_000 for text in texts):
            raise EmbeddingError("invalid_embedding_input_batch")
        control = CURRENT_RUN.get()
        if control:
            control.check()
        timeout = min(self.timeout, control.remaining()) if control else self.timeout
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        request = Request(self.url, data=json.dumps({"model": self.model, "input": texts,
                          "encoding_format": "float"}, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
        if self.max_requests is not None and self.requests >= self.max_requests:
            raise EmbeddingError("embedding_request_budget_exhausted")
        self.requests += 1
        if control:
            control.event("memory.embedding.started", inputs=len(texts))
        try:
            with build_opener(NoRedirect()).open(request, timeout=timeout) as response:
                raw = response.read(4_194_305)
            if len(raw) > 4_194_304:
                raise EmbeddingError("embedding_response_too_large")
            value = json.loads(raw)
            if not isinstance(value, dict) or not isinstance(value.get("data"), list):
                raise EmbeddingError("invalid_embedding_response")
            if value.get("model", self.model) != self.model:
                raise EmbeddingError("embedding_model_mismatch")
            data = value["data"]
            indices = [item.get("index") if isinstance(item, dict) else None for item in data]
            if any(type(index) is not int for index in indices) or sorted(indices) != list(range(len(texts))):
                raise EmbeddingError("invalid_embedding_indices")
            vectors = normalized_vectors([item.get("embedding") for item in sorted(data, key=lambda item: item["index"])],
                                         len(texts), self.dimension)
            self.dimension = len(vectors[0])
            usage = value.get("usage") or {}
            tokens = usage.get("prompt_tokens", 0) if isinstance(usage, dict) else 0
            if type(tokens) is int and tokens >= 0:
                self.input_tokens += tokens
            if control:
                control.check()
            return vectors
        except HTTPError as error:
            error.close()
            raise EmbeddingError(f"embedding_http_{error.code}") from None
        except (URLError, OSError, ValueError, TypeError):
            # Do not expose response bodies, request headers or credentials in diagnostics.
            raise EmbeddingError("embedding_transport_or_protocol_error") from None
        finally:
            if control:
                control.event("memory.embedding.finished", inputs=len(texts))


def service_from_environment(env_file=None):
    values = {}
    path = Path(env_file) if env_file else Path(__file__).with_name(".env")
    if path.is_file():
        for number, line in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
            line = line.strip().removeprefix("export ")
            if not line or line.startswith("#"):
                continue
            key, separator, value = line.partition("=")
            if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key.strip()):
                raise EmbeddingError(f"invalid_env_syntax_at_line_{number}")
            value = value.strip()
            if value[:1] in {"'", '"'}:
                if len(value) < 2 or value[-1] != value[0]:
                    raise EmbeddingError(f"invalid_env_quoting_at_line_{number}")
                value = value[1:-1]
            else:
                value = value.split(" #", 1)[0].rstrip()
            values[key.strip()] = value
    values.update(os.environ)
    local = values.get("CODEAGENT_BGE_LOCAL_PATH", "").strip()
    if local:
        from local_bge import LocalBGE
        try:
            return LocalBGE(local, device=values.get("CODEAGENT_BGE_DEVICE", "auto"),
                            batch_size=int(values.get("CODEAGENT_BGE_BATCH_SIZE", "4")),
                            max_length=int(values.get("CODEAGENT_BGE_MAX_LENGTH", "8192")))
        except (ValueError, OverflowError):
            raise EmbeddingError("invalid_local_bge_configuration") from None
    base = values.get("CODEAGENT_BGE_BASE_URL", "").strip()
    if not base:
        return None
    try:
        dimension = int(values["CODEAGENT_BGE_DIMENSION"]) if values.get("CODEAGENT_BGE_DIMENSION") else None
        return EmbeddingService(base, values.get("CODEAGENT_BGE_MODEL", "BAAI/bge-m3"),
                                api_key=values.get("CODEAGENT_BGE_API_KEY", ""),
                                revision=values.get("CODEAGENT_BGE_REVISION", ""),
                                timeout=float(values.get("CODEAGENT_BGE_TIMEOUT", "10")), dimension=dimension)
    except (ValueError, OverflowError):
        raise EmbeddingError("invalid_embedding_configuration") from None

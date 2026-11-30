"""Local, checksum-pinned BGE-M3 dense encoder. Loading never contacts the Hub."""

from hashlib import sha256
import json
import os
from pathlib import Path
import re
from time import monotonic

from embedding_service import EmbeddingError, normalized_vectors
from execution_runtime import BudgetExceeded, CURRENT_RUN


class LocalBGE:
    backend = "local_sentence_transformers"
    model = "BAAI/bge-m3"
    cache_enabled = True
    requests = 0  # Local inference is not an API request.
    dimension = 1024

    def __init__(self, directory, *, device="auto", batch_size=4, max_length=8192, model_factory=None):
        self.directory = Path(directory).resolve()
        if device not in {"auto", "cpu", "cuda"} or type(batch_size) is not int or not 1 <= batch_size <= 32:
            raise EmbeddingError("invalid_local_bge_configuration")
        if type(max_length) is not int or not 8 <= max_length <= 8192:
            raise EmbeddingError("invalid_local_bge_token_limit")
        try:
            self.manifest = json.loads((self.directory / "download-manifest.json").read_text(encoding="utf-8"))
            if (not self.manifest.get("completed") or self.manifest.get("repo") != self.model
                    or not isinstance(self.manifest.get("files"), list)):
                raise ValueError("Incomplete model")
            if not isinstance(self.manifest.get("revision"), str) or not re.fullmatch(r"[a-f0-9]{40}", self.manifest["revision"]):
                raise ValueError("Missing snapshot identity")
            if not all(isinstance(row, dict) and isinstance(row.get("name"), str) and type(row.get("bytes")) is int
                       and row["bytes"] >= 0 and isinstance(row.get("sha256"), str)
                       and re.fullmatch(r"[a-f0-9]{64}", row["sha256"]) for row in self.manifest["files"]):
                raise ValueError("Invalid snapshot file manifest")
            weights = next(row for row in self.manifest["files"] if row["name"] == "pytorch_model.bin")
            if len({row["name"] for row in self.manifest["files"]}) != len(self.manifest["files"]):
                raise ValueError("Missing snapshot identity")
        except (OSError, ValueError, KeyError, StopIteration, TypeError):
            raise EmbeddingError("local_bge_manifest_missing_or_invalid") from None
        self.revision = self.manifest["revision"]
        self.device, self.batch_size, self.max_length = device, batch_size, max_length
        self.identity = json.dumps({"backend": self.backend, "repo": self.model, "revision": self.revision,
                                    "weights_sha256": weights["sha256"], "precision": "float32", "max_length": max_length}, sort_keys=True)
        self.encode_calls = self.input_tokens = self.load_ms = self.inference_ms = 0
        self._model, self._factory = None, model_factory

    def _load(self):
        if self._model is not None:
            return self._model
        start = monotonic()
        for row in self.manifest["files"]:
            target = self.directory / row["name"]
            if not target.resolve().is_relative_to(self.directory) or not target.is_file():
                raise EmbeddingError("local_bge_snapshot_file_missing")
            if target.stat().st_size != row["bytes"]:
                raise EmbeddingError("local_bge_snapshot_size_mismatch")
            checksum = sha256()
            with target.open("rb") as file:
                for chunk in iter(lambda: file.read(4 * 1024 * 1024), b""):
                    checksum.update(chunk)
            if checksum.hexdigest() != row["sha256"]:
                raise EmbeddingError("local_bge_snapshot_checksum_mismatch")
        try:
            if self._factory is None:
                os.environ.setdefault("HF_HOME", str(Path(__file__).resolve().parent / ".codeagent" / "hf-cache"))
                import torch
                from packaging.version import Version
                from sentence_transformers import SentenceTransformer
                if Version(torch.__version__.split("+")[0]) < Version("2.6"):
                    raise EmbeddingError("local_bge_requires_torch_2_6_or_newer")
                factory = SentenceTransformer
                device = "cuda" if self.device == "auto" and torch.cuda.is_available() else "cpu" if self.device == "auto" else self.device
            else:
                factory, device = self._factory, "cpu" if self.device == "auto" else self.device
            self._model = factory(str(self.directory), device=device, local_files_only=True, trust_remote_code=False, token=False)
            self.device = device
            self._model.max_seq_length = self.max_length
            if self._model.get_sentence_embedding_dimension() != self.dimension:
                self._model = None
                raise EmbeddingError("local_bge_dimension_mismatch")
        except EmbeddingError:
            raise
        except Exception as error:
            self._model = None
            raise EmbeddingError("local_bge_load_" + type(error).__name__) from None
        self.load_ms = (monotonic() - start) * 1000
        return self._model

    def encode(self, texts):
        if not isinstance(texts, list) or not 1 <= len(texts) <= 32 or any(not isinstance(text, str) or not text.strip() for text in texts):
            raise EmbeddingError("invalid_local_bge_inputs")
        control = CURRENT_RUN.get()
        if control:
            control.check()
        model = self._load()
        self.encode_calls += 1
        started = monotonic()
        vectors = []
        try:
            lengths = [len(ids) for ids in model.tokenizer(texts, truncation=False, padding=False)["input_ids"]]
            if max(lengths) > self.max_length:
                raise EmbeddingError("local_bge_input_exceeds_token_limit")
            self.input_tokens += sum(lengths)
            for offset in range(0, len(texts), self.batch_size):
                if control:
                    control.check()
                value = model.encode(texts[offset:offset + self.batch_size], batch_size=self.batch_size,
                                     normalize_embeddings=True, convert_to_numpy=True, show_progress_bar=False)
                vectors.extend(value.tolist() if hasattr(value, "tolist") else value)
                if control:
                    control.check()
            return normalized_vectors(vectors, len(texts), self.dimension)
        except (EmbeddingError, BudgetExceeded):
            raise
        except Exception as error:
            raise EmbeddingError("local_bge_inference_" + type(error).__name__) from None
        finally:
            self.inference_ms += (monotonic() - started) * 1000

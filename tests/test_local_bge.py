from hashlib import sha256
from contextlib import redirect_stderr
from io import StringIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from embedding_service import EmbeddingError, service_from_environment
from execution_runtime import RunControl, RunStopped, running
from local_bge import LocalBGE
from memory_retrieval import HybridRetriever
from memory_store import Memory


def snapshot(root):
    raw = b"explicit small test fixture, not model weights"
    (root / "pytorch_model.bin").write_bytes(raw)
    value = {"repo":"BAAI/bge-m3", "completed":True, "revision":"a"*40,
             "files":[{"name":"pytorch_model.bin", "bytes":len(raw), "sha256":sha256(raw).hexdigest()}]}
    (root / "download-manifest.json").write_text(json.dumps(value), encoding="utf-8")


def model():
    value = Mock()
    value.get_sentence_embedding_dimension.return_value = 1024
    value.tokenizer.side_effect = lambda texts, **kwargs: {"input_ids":[list(range(len(text))) for text in texts]}
    value.encode.side_effect = lambda texts, **kwargs: [[3.,4.] + [0.]*1022 for text in texts]
    return value


class LocalBGETest(unittest.TestCase):
    def test_local_batches_normalization_and_no_api_accounting(self):
        with TemporaryDirectory() as directory:
            root = Path(directory); snapshot(root)
            encoder_model = model()
            factory = Mock(return_value=encoder_model)
            encoder = LocalBGE(root, batch_size=2, model_factory=factory)
            vectors = encoder.encode(["one","two","three","four","five"])
            self.assertEqual(len(vectors), 5)
            self.assertEqual(vectors[0][:2], [0.6,0.8])
            self.assertEqual(encoder_model.encode.call_count, 3)
            self.assertEqual(encoder.requests, 0)
            self.assertEqual(encoder.encode_calls, 1)
            self.assertEqual(encoder.input_tokens, 19)
            self.assertTrue(factory.call_args.kwargs["local_files_only"])
            self.assertFalse(factory.call_args.kwargs["trust_remote_code"])
            self.assertFalse(factory.call_args.kwargs["token"])

    def test_corrupt_weights_fail_before_model_loader_runs(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); snapshot(root)
            factory=Mock()
            encoder=LocalBGE(root, model_factory=factory)
            raw=(root/"pytorch_model.bin").read_bytes()
            (root/"pytorch_model.bin").write_bytes(b"x"*len(raw))
            with self.assertRaisesRegex(EmbeddingError,"checksum_mismatch"):
                encoder.encode(["one"])
            factory.assert_not_called()

    def test_incomplete_download_is_not_loadable(self):
        with TemporaryDirectory() as directory, self.assertRaisesRegex(EmbeddingError,"manifest_missing_or_invalid"):
            LocalBGE(directory)

    def test_no_silent_input_truncation(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); snapshot(root)
            encoder_model=model()
            encoder=LocalBGE(root,max_length=8,model_factory=Mock(return_value=encoder_model))
            with self.assertRaisesRegex(EmbeddingError,"exceeds_token_limit"):
                encoder.encode(["x"*9])
            encoder_model.encode.assert_not_called()

    def test_cancel_between_batches_never_returns_partial_vectors(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); snapshot(root)
            encoder_model=model()
            control=RunControl()
            def stop(texts,**kwargs):
                control.cancel.set()
                return [[1.]+[0.]*1023 for text in texts]
            encoder_model.encode.side_effect=stop
            encoder=LocalBGE(root,batch_size=1,model_factory=Mock(return_value=encoder_model))
            with running(control), self.assertRaises(RunStopped):
                encoder.encode(["one","two"])
            self.assertEqual(encoder_model.encode.call_count,1)

    def test_configuration_loads_local_manifest_without_contacting_service(self):
        with TemporaryDirectory() as directory, patch.dict("os.environ",{},clear=True):
            root=Path(directory); snapshot(root)
            env=root/"config.env"
            env.write_text("CODEAGENT_BGE_LOCAL_PATH="+str(root)+"\nCODEAGENT_BGE_DEVICE=cpu\n",encoding="utf-8")
            encoder=service_from_environment(env)
            self.assertIsInstance(encoder,LocalBGE)
            self.assertIsNone(encoder._model)

    def test_local_work_is_not_limited_as_remote_api_requests(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); snapshot(root)
            encoder=LocalBGE(root,model_factory=Mock(return_value=model()))
            records=[Memory(f"memory-{index:03}","project","record","fact") for index in range(80)]
            result,diagnostics=HybridRetriever(provider=encoder,max_requests=1).search(records,"query")
            self.assertEqual(diagnostics["effective_mode"],"hybrid")
            self.assertEqual(diagnostics["embedding_requests"],0)
            self.assertEqual(diagnostics["embedding_encode_calls"],4)
            self.assertEqual(len(result),20)

    def test_manifest_cannot_read_files_outside_snapshot(self):
        with TemporaryDirectory() as directory:
            root=Path(directory); snapshot(root)
            path=root/"download-manifest.json"
            value=json.loads(path.read_text(encoding="utf-8"))
            value["files"].append({"name":"../unrelated","bytes":0,"sha256":"0"*64})
            path.write_text(json.dumps(value),encoding="utf-8")
            encoder=LocalBGE(root,model_factory=Mock(return_value=model()))
            with self.assertRaisesRegex(EmbeddingError,"snapshot_file_missing"):
                encoder.encode(["one"])

    def test_remote_evaluation_cannot_silently_use_a_configured_local_model(self):
        from hybrid_retrieval_eval import main
        with TemporaryDirectory() as directory:
            provider=SimpleNamespace(backend="local_sentence_transformers",encode=Mock())
            with patch("sys.argv",["evaluation","--embedding-live","--max-embedding-requests","1","--output",str(Path(directory)/"result.json")]), \
                    patch("hybrid_retrieval_eval.service_from_environment",return_value=provider), \
                    redirect_stderr(StringIO()), self.assertRaises(SystemExit) as stopped:
                main()
            self.assertEqual(stopped.exception.code,2)
            provider.encode.assert_not_called()

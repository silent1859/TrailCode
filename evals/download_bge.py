"""Download a pinned public BGE-M3 snapshot and verify Hub checksums. No API keys."""

import argparse
from datetime import datetime, timezone
from hashlib import sha1, sha256
import json
from pathlib import Path
from time import monotonic, sleep
from urllib.request import Request, urlopen


REVISION = "5617a9f61b028005a4858fdac845db406aefb181"
FILES = ("config.json", "config_sentence_transformers.json", "modules.json", "1_Pooling/config.json",
         "sentence_bert_config.json", "sentencepiece.bpe.model", "special_tokens_map.json", "tokenizer.json",
         "tokenizer_config.json", "pytorch_model.bin")


def digest(path, algorithm):
    value = algorithm()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(4 * 1024 * 1024), b""):
            value.update(chunk)
    return value.hexdigest()


def download(output, endpoint="https://huggingface.co"):
    output = output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    with urlopen(f"{endpoint}/api/models/BAAI/bge-m3/revision/{REVISION}?blobs=true", timeout=30) as response:
        metadata = json.load(response)
    if metadata["sha"] != REVISION:
        raise ValueError("Hub revision mismatch")
    available = {row["rfilename"]: row for row in metadata["siblings"]}
    report = {"repo": "BAAI/bge-m3", "revision": REVISION, "endpoint": endpoint, "files": [],
              "completed": False, "started_at": datetime.now(timezone.utc).isoformat()}
    (output / "hub-metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")
    for name in FILES:
        row = available[name]
        target = output / name
        if not target.resolve().is_relative_to(output) or target.is_symlink():
            raise ValueError("Invalid snapshot destination")
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = target.with_name(target.name + ".part")
        if partial.is_symlink():
            raise ValueError("Partial download cannot be redirected")
        expected = row["size"]
        expected_sha = (row.get("lfs") or {}).get("sha256")
        if not target.is_file() or target.stat().st_size != expected or (expected_sha and digest(target, sha256) != expected_sha):
            for attempt in range(3):
                try:
                    offset = partial.stat().st_size if partial.exists() else 0
                    if offset > expected:
                        raise ValueError("Partial file exceeds the expected size")
                    if offset < expected:
                        request = Request(f"{endpoint}/BAAI/bge-m3/resolve/{REVISION}/{name}?download=true",
                                          headers={"Range": f"bytes={offset}-", "Cache-Control": "no-cache"})
                        started = last = monotonic()
                        with urlopen(request, timeout=45) as response:
                            resumed = response.status == 206
                            if resumed and not response.headers.get("Content-Range", "").startswith(f"bytes {offset}-"):
                                raise ValueError("Unexpected range response")
                            if not resumed:
                                offset = 0
                            with partial.open("ab" if resumed else "wb") as file:
                                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                                    file.write(chunk)
                                    offset += len(chunk)
                                    if offset > expected:
                                        raise ValueError("Download exceeds the expected size")
                                    if monotonic() - last >= 10:
                                        print(json.dumps({"file": name, "bytes": offset, "expected": expected,
                                                          "elapsed_seconds": round(monotonic() - started, 1)}), flush=True)
                                        last = monotonic()
                    if partial.stat().st_size != expected:
                        raise ValueError("Incomplete file")
                    if expected_sha and digest(partial, sha256) != expected_sha:
                        raise ValueError("Weight checksum mismatch")
                    partial.replace(target)
                    break
                except (OSError, ValueError) as error:
                    print(json.dumps({"file": name, "attempt": attempt + 1, "error": type(error).__name__, "detail": str(error)}), flush=True)
                    if attempt == 2:
                        raise
                    sleep(2)
        actual = digest(target, sha256)
        if expected_sha and actual != expected_sha:
            raise ValueError("Checksum mismatch")
        if not expected_sha and row.get("blobId"):
            raw = target.read_bytes()
            if sha1(f"blob {len(raw)}\0".encode() + raw).hexdigest() != row["blobId"]:
                raise ValueError("Git blob checksum mismatch")
        report["files"].append({"name": name, "bytes": expected, "sha256": actual,
                                "hub_sha256": expected_sha, "hub_blob_id": row.get("blobId")})
        print(json.dumps(report["files"][-1]), flush=True)
    report.update(completed=True, total_bytes=sum(item["bytes"] for item in report["files"]),
                  completed_at=datetime.now(timezone.utc).isoformat())
    (output / "download-manifest.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--endpoint", default="https://huggingface.co")
    args = parser.parse_args()
    result = download(args.output, args.endpoint.rstrip("/"))
    print(json.dumps({"completed": result["completed"], "total_bytes": result["total_bytes"]}), flush=True)

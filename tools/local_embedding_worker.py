"""Authenticated loopback embedding provider, launched by the existing supervisor."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import secrets
import threading
import time


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(",", ":"), allow_nan=False).encode()).hexdigest()


class LoadedEmbedding:
    def __init__(self, model_dir: Path, manifest_sha256: str, threads: int):
        manifest_path = model_dir / "verified-manifest.json"
        if hashlib.sha256(manifest_path.read_bytes()).hexdigest() != manifest_sha256:
            raise ValueError("model manifest hash differs from configured identity")
        manifest = json.loads(manifest_path.read_text("utf-8"))
        if (manifest.get("model_id") != "BAAI/bge-m3" or manifest.get("pooling") != "cls"
                or manifest.get("dimensions") != 1024 or manifest.get("normalization") != "l2"):
            raise ValueError("unsupported pinned dense embedding pipeline")
        for relative, expected in manifest["files"].items():
            path = (model_dir / relative).resolve(strict=True)
            if not path.is_relative_to(model_dir.resolve()):
                raise ValueError("model file escaped its directory")
            with path.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            if actual != expected["sha256"] or path.stat().st_size != expected["bytes"]:
                raise ValueError("model file hash or size differs")
        import torch
        from transformers import AutoModel, AutoTokenizer
        self.torch = torch
        if threads > 0:
            torch.set_num_threads(threads)
        self.tokenizer = AutoTokenizer.from_pretrained(model_dir, local_files_only=True, trust_remote_code=False)
        self.model = AutoModel.from_pretrained(model_dir, local_files_only=True,
            trust_remote_code=False, weights_only=True).to("cpu").eval()
        self.max_tokens = int(manifest["max_tokens"])
        self.identity = {"provider_id": "local-transformers", "model_id": manifest["model_id"],
            "model_version": "dense-cls-v1:" + manifest_sha256, "normalization": "l2", "dimensions": 1024}
        self.identity["fingerprint"] = digest([self.identity[key] for key in (
            "provider_id", "model_id", "model_version", "normalization", "dimensions")])
        self.lock = threading.Lock()
        began = time.monotonic()
        self.embed(["模型已加载", "Embedding provider is loaded"])
        self.probe_seconds = time.monotonic() - began
        self.probed_at = datetime.now(timezone.utc).isoformat()

    def embed(self, texts):
        if (type(texts) is not list or not 1 <= len(texts) <= 32
                or any(type(text) is not str or not text for text in texts)):
            raise ValueError("embedding input must contain 1..32 nonempty texts")
        if not self.lock.acquire(blocking=False):
            raise BlockingIOError("embedding provider is busy; no inference queue is retained")
        try:
            with self.torch.inference_mode():
                encoded = self.tokenizer(texts, padding=True, truncation=False, return_tensors="pt")
                if encoded["input_ids"].shape[1] > self.max_tokens:
                    raise ValueError("embedding text exceeds model token window; rechunk the source")
                hidden = self.model(**encoded).last_hidden_state[:, 0]
                vectors = self.torch.nn.functional.normalize(hidden.float(), p=2, dim=1).cpu().tolist()
        finally:
            self.lock.release()
        if (len(vectors) != len(texts) or any(len(v) != 1024
                or any(not math.isfinite(x) for x in v) for v in vectors)):
            raise ValueError("embedding output is invalid")
        return vectors

    def health(self):
        return {"state": "ready", "semantic": True, **self.identity,
            "device": "cpu", "max_tokens": self.max_tokens,
            "probe_seconds": self.probe_seconds, "probed_at": self.probed_at}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model-dir", type=Path, required=True)
    parser.add_argument("--manifest-sha256", required=True)
    parser.add_argument("--auth-file", type=Path, required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--threads", type=int, default=0)
    args = parser.parse_args()
    token = args.auth_file.read_text("utf-8").strip()
    if len(token) < 32:
        raise ValueError("provider authentication must be configured")
    model = LoadedEmbedding(args.model_dir.resolve(), args.manifest_sha256, args.threads)
    class Handler(BaseHTTPRequestHandler):
        def setup(self):
            super().setup()
            self.connection.settimeout(10)
        def log_message(self, *args): pass
        def send_json(self, status, value):
            content = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
            self.send_response(status); self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content))); self.end_headers(); self.wfile.write(content)
        def authorized(self):
            return secrets.compare_digest(self.headers.get("Authorization", ""), "Bearer " + token)
        def do_GET(self):
            if not self.authorized(): return self.send_json(401, {"error": "unauthorized"})
            if self.path != "/health": return self.send_json(404, {"error": "unknown_path"})
            self.send_json(200, model.health())
        def do_POST(self):
            if not self.authorized(): return self.send_json(401, {"error": "unauthorized"})
            if self.path != "/embeddings": return self.send_json(404, {"error": "unknown_path"})
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 1 <= size <= 2_000_000: raise ValueError("request size is outside bounds")
                body = json.loads(self.rfile.read(size))
                if type(body) is not dict or set(body) != {"request_hash", "fingerprint", "texts"}:
                    raise ValueError("request fields differ")
                if body["fingerprint"] != model.identity["fingerprint"]:
                    raise ValueError("requested embedding identity differs")
                if body["request_hash"] != digest([body["fingerprint"], body["texts"]]):
                    raise ValueError("request hash differs")
                vectors = model.embed(body["texts"])
                self.send_json(200, {"request_hash": body["request_hash"], **model.identity,
                    "vectors": vectors, "receipt_id": "embedding-" + digest([body["request_hash"], vectors])})
            except BlockingIOError:
                self.send_json(503, {"error": "embedding_busy"})
            except (ValueError, TypeError, KeyError) as exc:
                self.send_json(422, {"error": "invalid_embedding_request", "reason": str(exc)})
    print(json.dumps({"event": "embedding.ready", **model.health()}), flush=True)
    ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()

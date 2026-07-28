from __future__ import annotations

import hashlib
import importlib.metadata
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

from .config import relative_to_root


MODEL_REGISTRY_SCHEMA = 1
_SIGNATURE_FILENAMES = {
    "config.json",
    "modules.json",
    "sentence_bert_config.json",
    "tokenizer.json",
    "tokenizer_config.json",
    "special_tokens_map.json",
    "model.safetensors.index.json",
    "pytorch_model.bin.index.json",
}


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return default


def model_tree_fingerprint(path: Path) -> str | None:
    """Fast model identity check without re-hashing multi-gigabyte weight files."""
    if not path.is_dir():
        return None
    digest = hashlib.sha256()
    found = False
    for child in sorted(path.rglob("*")):
        if not child.is_file():
            continue
        relative = child.relative_to(path).as_posix()
        stat = child.stat()
        digest.update(f"{relative}\0{stat.st_size}\0".encode("utf-8"))
        if child.name in _SIGNATURE_FILENAMES:
            digest.update(hashlib.sha256(child.read_bytes()).digest())
        found = True
    return digest.hexdigest() if found else None


def _model_status(root: Path, config: dict[str, Any], kind: str) -> dict[str, Any]:
    rag = config["rag"]
    path_key = f"{kind}_model"
    id_key = f"{kind}_model_id"
    path = (root / rag[path_key]).resolve()
    fingerprint = model_tree_fingerprint(path)
    if fingerprint is None:
        return {
            "available": False,
            "model_id": rag[id_key],
            "path": relative_to_root(path, root),
            "reason": "local model is not installed or is empty",
            "fingerprint": None,
        }
    if not (path / "config.json").is_file():
        return {
            "available": False,
            "model_id": rag[id_key],
            "path": relative_to_root(path, root),
            "reason": "model config.json is missing",
            "fingerprint": fingerprint,
        }
    return {
        "available": True,
        "model_id": rag[id_key],
        "path": relative_to_root(path, root),
        "reason": None,
        "fingerprint": fingerprint,
    }


def rag_runtime_status(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Inspect the shared runtime without loading model weights."""
    rag = config["rag"]
    runtime_python = (root / rag["runtime_python"]).resolve()
    registry_path = (root / rag["model_registry"]).resolve()
    registry = _read_json(registry_path, {})
    dependencies: dict[str, Any]
    missing = [name for name in ("sentence_transformers", "torch", "numpy") if importlib.util.find_spec(name) is None]
    try:
        if missing:
            raise ImportError(f"missing Python packages: {', '.join(missing)}")
        dependencies = {
            "available": True,
            "reason": None,
            "python": sys.executable,
            "versions": {
                name: importlib.metadata.version(name)
                for name in ("sentence-transformers", "transformers", "torch", "numpy")
            },
        }
    except ImportError as exc:
        dependencies = {"available": False, "reason": str(exc), "python": sys.executable, "versions": {}}
    embedding = _model_status(root, config, "embedding")
    reranker = _model_status(root, config, "reranker")
    for kind, state in (("embedding", embedding), ("reranker", reranker)):
        registered = registry.get("models", {}).get(kind, {}) if isinstance(registry, dict) else {}
        expected = registered.get("fingerprint") if isinstance(registered, dict) else None
        if expected and expected != state["fingerprint"]:
            state["available"] = False
            state["reason"] = "model files differ from the registered shared-model fingerprint"
        state["registered"] = bool(expected)
    return {
        "runtime_python": relative_to_root(runtime_python, root),
        "launcher_python": relative_to_root(Path(sys.executable), root) if Path(sys.executable).resolve().is_relative_to(root.resolve()) else sys.executable,
        "runtime_python_exists": runtime_python.is_file(),
        "dependencies": dependencies,
        "registry": relative_to_root(registry_path, root),
        "registry_schema": registry.get("schema_version") if isinstance(registry, dict) else None,
        "embedding": embedding,
        "reranker": reranker,
    }


def embedding_status(root: Path, config: dict[str, Any]) -> tuple[Path, str | None, str | None]:
    state = rag_runtime_status(root, config)
    embedding = state["embedding"]
    path = (root / config["rag"]["embedding_model"]).resolve()
    if not embedding["available"]:
        return path, embedding["reason"], embedding["fingerprint"]
    if not state["dependencies"]["available"]:
        return path, f"RAG dependencies are unavailable: {state['dependencies']['reason']}", embedding["fingerprint"]
    return path, None, embedding["fingerprint"]


def _verify_embedding(path: Path) -> int:
    from sentence_transformers import SentenceTransformer

    embedder = SentenceTransformer(str(path), local_files_only=True)
    vector = embedder.encode(["本地知识库检索健康检查。"], normalize_embeddings=True, show_progress_bar=False)
    if len(vector) != 1 or not len(vector[0]):
        raise RuntimeError("embedding model produced an empty vector")
    return int(len(vector[0]))


def _verify_reranker(path: Path) -> float:
    from sentence_transformers import CrossEncoder

    reranker = CrossEncoder(str(path), local_files_only=True)
    score = reranker.predict([("本地知识库检索", "用于健康检查的本地文本。")])
    if len(score) != 1:
        raise RuntimeError("reranker model produced no score")
    return float(score[0])


def verify_rag_models(root: Path, config: dict[str, Any]) -> dict[str, Any]:
    """Load both models and run minimal local inference. This never downloads models."""
    state = rag_runtime_status(root, config)
    if not state["dependencies"]["available"]:
        return {"status": "unavailable", "runtime": state, "reason": state["dependencies"]["reason"]}
    if not state["embedding"]["available"]:
        return {"status": "unavailable", "runtime": state, "reason": state["embedding"]["reason"]}
    if not state["reranker"]["available"]:
        return {"status": "unavailable", "runtime": state, "reason": state["reranker"]["reason"]}
    try:
        embedding_path = root / config["rag"]["embedding_model"]
        reranker_path = root / config["rag"]["reranker_model"]
        # These 2B-parameter models cannot coexist reliably in this CPU runtime.
        # Keep their health probes in separate function frames so the first model
        # is released before the second model is constructed.
        embedding_dimensions = _verify_embedding(embedding_path)
        reranker_score = _verify_reranker(reranker_path)
        return {
            "status": "ok",
            "runtime": state,
            "embedding_dimensions": embedding_dimensions,
            "reranker_score": reranker_score,
        }
    except Exception as exc:
        return {"status": "unavailable", "runtime": state, "reason": f"model health check failed: {exc}"}

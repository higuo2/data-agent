# 向量嵌入索引与混合召回适配器：负责 OpenAI 兼容 /embeddings 请求、本地磁盘缓存、相对分融合与失败时原子回退词法。
from __future__ import annotations
import hashlib
import json
import math
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return (dot / (na * nb)) if (na > 0.0 and nb > 0.0) else 0.0


def _embedding_settings(settings: dict[str, Any]) -> dict[str, Any]:
    raw = settings.get("embedding")
    if not isinstance(raw, dict):
        return {"enabled": False, "weight": 0.0, "min_cosine": 0.35}
    weight = float(raw.get("weight", 0.55))
    min_cos = float(raw.get("min_cosine", 0.35))
    metric_min_cos = float(raw.get("metric_evidence_min_cosine", 0.78))
    timeout = float(raw.get("timeout_seconds", 15))
    batch_size = int(raw.get("batch_size", 32))
    max_chars = int(raw.get("max_chars", 1500))
    if not 0.0 <= weight <= 2.0:
        raise ValueError("retrieval.embedding.weight must be between 0.0 and 2.0")
    if not -1.0 <= min_cos <= 1.0:
        raise ValueError("retrieval.embedding.min_cosine must be between -1.0 and 1.0")
    if not -1.0 <= metric_min_cos <= 1.0:
        raise ValueError("retrieval.embedding.metric_evidence_min_cosine must be between -1.0 and 1.0")
    if not 1.0 <= timeout <= 120.0:
        raise ValueError("retrieval.embedding.timeout_seconds must be between 1 and 120")
    if not 1 <= batch_size <= 256:
        raise ValueError("retrieval.embedding.batch_size must be between 1 and 256")
    if not 100 <= max_chars <= 8000:
        raise ValueError("retrieval.embedding.max_chars must be between 100 and 8000")
    enabled = bool(raw.get("enabled", False))
    env_flag = os.environ.get(str(raw.get("enabled_env") or ""), "").strip().casefold()
    if env_flag in {"1", "true", "yes", "on"}:
        enabled = True
    elif env_flag in {"0", "false", "no", "off"}:
        enabled = False

    def _env_first(*keys: str) -> str:
        for key in keys:
            env_name = str(raw.get(key) or "").strip()
            if env_name:
                val = os.environ.get(env_name, "").strip()
                if val:
                    return val
        return ""

    return {
        "enabled": enabled,
        "base_url": (_env_first("base_url_env", "fallback_base_url_env") or str(raw.get("base_url") or "").strip()).rstrip("/"),
        "model": (_env_first("model_env") or str(raw.get("model") or "").strip()),
        "api_key": (_env_first("api_key_env", "fallback_api_key_env") or str(raw.get("api_key") or "").strip()),
        "embeddings_path": str(raw.get("embeddings_path") or "/embeddings"),
        "timeout_seconds": timeout,
        "cache_path": str(raw.get("cache_path") or ""),
        "weight": weight,
        "min_cosine": min_cos,
        "metric_evidence_min_cosine": metric_min_cos,
        "batch_size": batch_size,
        "max_chars": max_chars,
    }


def _embedding_missing_reason(ecfg: dict[str, Any]) -> str | None:
    if not ecfg.get("enabled"):
        return None
    if not ecfg.get("base_url"):
        return "embedding_base_url_missing"
    if not ecfg.get("model"):
        return "embedding_model_missing"
    if not ecfg.get("api_key"):
        return "embedding_api_key_missing"
    return None


def _http_embedder(ecfg: dict[str, Any]) -> Callable[[list[str]], list[list[float]]] | None:
    if _embedding_missing_reason(ecfg) is not None or not ecfg.get("enabled"):
        return None
    url = ecfg["base_url"] + ecfg["embeddings_path"]
    headers = {"Authorization": f"Bearer {ecfg['api_key']}", "Content-Type": "application/json"}

    def _call(texts: list[str]) -> list[list[float]]:
        body = json.dumps({"model": ecfg["model"], "input": texts}).encode("utf-8")
        last_exc: Exception | None = None
        for attempt in range(3):
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            try:
                with urllib.request.urlopen(req, timeout=ecfg["timeout_seconds"]) as resp:
                    payload = json.loads(resp.read().decode("utf-8"))
                items = sorted(payload.get("data") or [], key=lambda x: int(x.get("index", 0)))
                return [[float(v) for v in (item.get("embedding") or [])] for item in items]
            except urllib.error.HTTPError as exc:
                last_exc = exc
                if exc.code in {429, 500, 502, 503, 504} and attempt < 2:
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                    try:
                        delay = float(retry_after) if retry_after else (1.5 * (2 ** attempt))
                    except ValueError:
                        delay = 1.5 * (2 ** attempt)
                    time.sleep(min(delay, 10.0))
                    continue
                raise
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_exc = exc
                if attempt < 2:
                    time.sleep(1.0 * (2 ** attempt))
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    return _call


def _format_emb_error(exc: Exception) -> str:
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    return type(exc).__name__


class _EmbeddingIndex:
    """轻量内存+本地磁盘缓存向量索引：加速语义召回，失败时整路原子回退纯词法并留下显式原因。"""

    def __init__(
        self,
        embedder: Callable[[list[str]], list[list[float]]] | None,
        *,
        model_key: str = "",
        cache_path: str = "",
        batch_size: int = 32,
        max_chars: int = 1500,
        requested: bool = False,
        disabled_reason: str | None = None,
    ):
        self._embedder = embedder
        self._model_key = model_key or "custom"
        self._cache_path = Path(cache_path) if cache_path else None
        self._batch_size = max(1, int(batch_size))
        self._max_chars = max(100, int(max_chars))
        self._requested = bool(requested or embedder is not None)
        self._vectors: dict[str, list[float]] = {}
        self._doc_vectors: dict[str, list[float]] = {}
        self._loaded = False
        self.last_error: str | None = disabled_reason
        if embedder is not None:
            self.last_mode = "hybrid"
            self.fallback_reason: str | None = None
        elif self._requested:
            self.last_mode = "lexical_fallback"
            self.fallback_reason = disabled_reason or "embedding_unavailable"
        else:
            self.last_mode = "lexical_disabled"
            self.fallback_reason = None

    def active(self) -> bool:
        return self._embedder is not None

    def status(self) -> dict[str, Any]:
        return {
            "mode": self.last_mode,
            "hybrid_requested": self._requested,
            "hybrid_active": self._embedder is not None and self.last_mode == "hybrid",
            "fallback_reason": self.fallback_reason,
            "model": self._model_key if self._requested else "",
        }

    def _clip(self, text: str) -> str:
        raw = (text or "").strip()
        return raw[:self._max_chars].strip() if len(raw) > self._max_chars else raw

    def _key(self, text: str) -> str:
        clipped = self._clip(text)
        return hashlib.sha256(f"{self._model_key}\0{clipped}".encode("utf-8")).hexdigest()[:24]

    def _load_cache(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        if self._cache_path and self._cache_path.is_file():
            try:
                raw = json.loads(self._cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._vectors = {str(k): [float(x) for x in v] for k, v in raw.items() if isinstance(v, list)}
            except (OSError, ValueError, TypeError):
                self._vectors = {}

    def _save_cache(self) -> None:
        if not self._cache_path:
            return
        try:
            self._cache_path.parent.mkdir(parents=True, exist_ok=True)
            self._cache_path.write_text(json.dumps(self._vectors), encoding="utf-8")
        except OSError:
            pass

    def ensure_documents(self, docs: dict[str, str]) -> None:
        if not self._embedder or not docs:
            return
        self._load_cache()
        missing_pairs: dict[str, str] = {}
        for doc_id, text in docs.items():
            if doc_id in self._doc_vectors:
                continue
            clipped = self._clip(text)
            ckey = self._key(clipped)
            if ckey in self._vectors:
                self._doc_vectors[doc_id] = self._vectors[ckey]
            elif ckey not in missing_pairs:
                missing_pairs[ckey] = clipped
        if missing_pairs:
            keys_list = list(missing_pairs.keys())
            texts_list = [missing_pairs[k] for k in keys_list]
            updated = False
            for start in range(0, len(texts_list), self._batch_size):
                b_keys = keys_list[start:start + self._batch_size]
                b_texts = texts_list[start:start + self._batch_size]
                try:
                    vecs = self._embedder(b_texts)
                    for ckey, vec in zip(b_keys, vecs):
                        if vec:
                            self._vectors[ckey] = vec
                            updated = True
                except (OSError, urllib.error.URLError, ValueError, KeyError, TypeError) as exc:
                    self.last_error = _format_emb_error(exc)
                    self.last_mode = "lexical_fallback"
                    self.fallback_reason = self.last_error
                    break
            if updated:
                self._save_cache()
        for doc_id, text in docs.items():
            if doc_id not in self._doc_vectors:
                vec = self._vectors.get(self._key(text))
                if vec:
                    self._doc_vectors[doc_id] = vec

    def scores(self, query: str, docs: dict[str, str], min_cosine: float) -> dict[str, float]:
        if not self._embedder or not query or not docs:
            return {}
        self.ensure_documents(docs)
        qclip = self._clip(query)
        qkey = self._key(qclip)
        qvec = self._vectors.get(qkey)
        if qvec is None:
            try:
                got = self._embedder([qclip])
                if not got or not got[0]:
                    self.last_error = "empty_embedding_response"
                    self.last_mode = "lexical_fallback"
                    self.fallback_reason = self.last_error
                    return {}
                qvec = got[0]
                self._vectors[qkey] = qvec
                self._save_cache()
            except (OSError, urllib.error.URLError, ValueError, KeyError, TypeError) as exc:
                self.last_error = _format_emb_error(exc)
                self.last_mode = "lexical_fallback"
                self.fallback_reason = self.last_error
                return {}
        raw_cos: dict[str, float] = {}
        for doc_id in docs:
            dvec = self._doc_vectors.get(doc_id)
            if not dvec:
                # 原子覆盖守卫：若因限流/网络异常导致候选池仅有部分文档拿到向量，宁可整体回退纯词法，
                # 绝不用残缺向量污染排序（防止已缓存干扰系统拿到加分而未缓存真实系统吃亏）。
                self.last_mode = "lexical_fallback"
                self.fallback_reason = self.last_error or "partial_document_coverage"
                return {}
            raw_cos[doc_id] = _cosine(qvec, dvec)
        if not raw_cos:
            return {}
        self.last_mode = "hybrid"
        self.fallback_reason = None
        hi = max(raw_cos.values())
        if hi < min_cosine:
            return {}
        # 连续相对分融合（Relative Score Fusion）：消除稠密向量的各向异性抬底与 min_cosine 悬崖跳变。
        # 当候选池区分度足够大时映射到 [0, 1]；当所有候选均低相关（span 极小）时由 0.10 最小分母压制噪声。
        lo = max(min_cosine, min(raw_cos.values()))
        denom = max(hi - lo, 0.10)
        out: dict[str, float] = {}
        for doc_id, cos in raw_cos.items():
            if cos >= min_cosine:
                rel = max(0.0, (cos - lo) / denom)
                if rel > 0.0:
                    out[doc_id] = min(1.0, rel)
        return out

    def max_similarity(self, query: str, texts: list[str]) -> float:
        """返回 query 与一组短标签之间的最大余弦相似度（复用向量缓存），未启用或失败返回 0.0。"""
        if not self._embedder or not query or not texts:
            return 0.0
        self._load_cache()
        qclip = self._clip(query)
        qkey = self._key(qclip)
        unique_texts = list(dict.fromkeys(self._clip(t) for t in texts if self._clip(t)))
        if not unique_texts:
            return 0.0
        missing: dict[str, str] = {}
        if qkey not in self._vectors:
            missing[qkey] = qclip
        for text in unique_texts:
            tkey = self._key(text)
            if tkey not in self._vectors and tkey not in missing:
                missing[tkey] = text
        if missing:
            keys_list = list(missing.keys())
            texts_list = [missing[k] for k in keys_list]
            updated = False
            for start in range(0, len(texts_list), self._batch_size):
                b_keys = keys_list[start:start + self._batch_size]
                b_texts = texts_list[start:start + self._batch_size]
                try:
                    vecs = self._embedder(b_texts)
                    for ckey, vec in zip(b_keys, vecs):
                        if vec:
                            self._vectors[ckey] = vec
                            updated = True
                except (OSError, urllib.error.URLError, ValueError, KeyError, TypeError):
                    return 0.0
            if updated:
                self._save_cache()
        qvec = self._vectors.get(qkey)
        if not qvec:
            return 0.0
        best = 0.0
        for text in unique_texts:
            tvec = self._vectors.get(self._key(text))
            if tvec:
                cos = _cosine(qvec, tvec)
                if cos > best:
                    best = cos
        return best

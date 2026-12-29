from __future__ import annotations
import copy
import json
from pathlib import Path
import pytest
from enterprise_data_agent.catalog import Catalog
from enterprise_data_agent.retrieve.embedding import _EmbeddingIndex
from enterprise_data_agent.retrieve.retrieval import SemanticRetriever

ROOT = Path(__file__).resolve().parents[1]
FIXTURE = ROOT / "testdata" / "fixture"


@pytest.fixture(scope="module")
def config() -> dict:
    return json.loads((ROOT / "config/default.json").read_text(encoding="utf-8"))


def test_embedding_default_disabled_and_bounds_validated(config):
    assert config["retrieval"]["embedding"]["enabled"] is False
    cat = Catalog.load(FIXTURE / "catalog.json", umodel_pack=ROOT / "models")

    bad_batch = copy.deepcopy(config["retrieval"])
    bad_batch["embedding"]["batch_size"] = 0
    with pytest.raises(ValueError, match="batch_size"):
        SemanticRetriever(cat, bad_batch)

    bad_chars = copy.deepcopy(config["retrieval"])
    bad_chars["embedding"]["max_chars"] = 50
    with pytest.raises(ValueError, match="max_chars"):
        SemanticRetriever(cat, bad_chars)


def test_embedding_index_batches_clips_and_guards_partial_failure():
    seen_batches: list[int] = []
    seen_max_len = 0

    def fake_embedder(texts: list[str]) -> list[list[float]]:
        nonlocal seen_max_len
        seen_batches.append(len(texts))
        seen_max_len = max(seen_max_len, max(len(t) for t in texts))
        return [[1.0, 0.0] if "target" in t else [0.5, 0.8660254] for t in texts]

    idx = _EmbeddingIndex(fake_embedder, batch_size=16, max_chars=200)
    docs = {f"d{i}": (f"target {i} " if i == 0 else f"noise {i} ") + ("x" * 500) for i in range(40)}
    scores = idx.scores("target query", docs, min_cosine=0.35)
    # 40 docs chunked into 16 + 16 + 8, plus 1 query call; all texts clipped to 200 chars
    assert max(seen_batches) <= 16
    assert seen_batches[:3] == [16, 16, 8]
    assert seen_max_len <= 200
    assert scores["d0"] == pytest.approx(1.0)
    assert "d1" not in scores or scores["d1"] < scores["d0"]

    # 原子覆盖守卫：若第 2 批嵌入失败（如限流 429），必须整体返回 {} 退回纯词法，严禁残缺向量污染排序
    call_count = 0

    def flaky_embedder(texts: list[str]) -> list[list[float]]:
        nonlocal call_count
        call_count += 1
        if call_count == 2:
            raise OSError("simulated 429 on second batch")
        return [[1.0, 0.0] for _ in texts]

    flaky = _EmbeddingIndex(flaky_embedder, batch_size=16, max_chars=200)
    assert flaky.scores("target query", docs, min_cosine=0.35) == {}


def test_relative_score_fusion_eliminates_anisotropic_floor_and_damps_flat_noise():
    # 模拟稠密向量（如 bge-m3）各向异性分布：胜者 cos=0.56，背景 cos=0.40..0.46
    vec_map = {
        "q": [1.0, 0.0],
        "winner": [0.56, (1 - 0.56 ** 2) ** 0.5],
        "bg1": [0.46, (1 - 0.46 ** 2) ** 0.5],
        "bg2": [0.40, (1 - 0.40 ** 2) ** 0.5],
    }

    def dense_embedder(texts: list[str]) -> list[list[float]]:
        return [vec_map[t] for t in texts]

    idx = _EmbeddingIndex(dense_embedder)
    scores = idx.scores("q", {"w": "winner", "b1": "bg1", "b2": "bg2"}, min_cosine=0.35)
    assert scores["w"] == pytest.approx(1.0)
    assert scores["b1"] == pytest.approx((0.46 - 0.40) / (0.56 - 0.40), abs=1e-4)
    assert "b2" not in scores  # 位于背景底部的候选不应获得额外加分

    # 平坦低相关噪声（span=0.02 < 0.10）：受最小分母 0.10 压制，不虚高到 1.0
    flat_map = {
        "q": [1.0, 0.0],
        "a": [0.38, (1 - 0.38 ** 2) ** 0.5],
        "b": [0.36, (1 - 0.36 ** 2) ** 0.5],
    }
    flat_idx = _EmbeddingIndex(lambda ts: [flat_map[t] for t in ts])
    flat_scores = flat_idx.scores("q", {"a": "a", "b": "b"}, min_cosine=0.35)
    assert flat_scores["a"] == pytest.approx(0.2, abs=1e-3)


def test_ascii_alias_hit_no_ngram_false_collision_and_supports_plural(config):
    cat = Catalog.load(ROOT / "warehouse" / "catalog_coexist.json", umodel_pack=ROOT / "models")
    ret = SemanticRetriever(cat, config["retrieval"])
    q = "How many male customers who are living in North Bohemia have average salary greater than 8000?"
    qf = q.casefold()
    qg = set()
    # created_at 不得再通过 2-gram 误撞 greater；customer_tier 不得误撞 customers
    assert ret._alias_hit(qf, qg, (2, 3), ["created_at"]) is None
    assert ret._alias_hit(qf, qg, (2, 3), ["customer_tier"]) is None
    # 单复数正常对齐：customer <-> customers，account <-> accounts
    assert ret._alias_hit(qf, qg, (2, 3), ["customer"]) == "customer"
    assert ret._alias_hit("how many accounts are active?", qg, (2, 3), ["account"]) == "account"


def test_embedding_supports_independent_base_url_and_api_key_with_fallback(monkeypatch):
    """Chat 网关与 Embedding 网关可独立配置（如 Chat 走 CityU、Embedding 走 SiliconFlow），未设专用变量时自动回退 OPENAI_*。"""
    from enterprise_data_agent.retrieve.embedding import _embedding_settings

    cfg = json.loads((ROOT / "config" / "default.json").read_text(encoding="utf-8"))
    monkeypatch.setenv("DATA_AGENT_EMBEDDING_ENABLED", "true")
    monkeypatch.setenv("OPENAI_BASE_URL", "https://chat.example.edu/v1")
    monkeypatch.setenv("OPENAI_API_KEY", "chat-key")
    monkeypatch.setenv("OPENAI_EMBEDDING_MODEL", "BAAI/bge-m3")
    monkeypatch.delenv("OPENAI_EMBEDDING_BASE_URL", raising=False)
    monkeypatch.delenv("OPENAI_EMBEDDING_API_KEY", raising=False)

    # 1) 未设专用 Embedding 环境变量 -> 自动回退到 OPENAI_BASE_URL / OPENAI_API_KEY
    fb = _embedding_settings(cfg["retrieval"])
    assert fb["enabled"] is True
    assert fb["base_url"] == "https://chat.example.edu/v1"
    assert fb["api_key"] == "chat-key"
    assert fb["model"] == "BAAI/bge-m3"

    # 2) 设置了 OPENAI_EMBEDDING_BASE_URL / OPENAI_EMBEDDING_API_KEY -> 优先走独立网关与密钥
    monkeypatch.setenv("OPENAI_EMBEDDING_BASE_URL", "https://api.siliconflow.cn/v1/")
    monkeypatch.setenv("OPENAI_EMBEDDING_API_KEY", "emb-key")
    sep = _embedding_settings(cfg["retrieval"])
    assert sep["base_url"] == "https://api.siliconflow.cn/v1"
    assert sep["api_key"] == "emb-key"
    assert sep["model"] == "BAAI/bge-m3"

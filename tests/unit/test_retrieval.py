from servora.knowledge.retrieval import rrf, bm25
from test_knowledge_lifecycle import setup, ingest


def test_rrf_fixed_ranking():
    assert rrf([["b", "a"], ["a", "c"]])[0] == "a"
    assert rrf([["b"], ["a"]]) == ["a", "b"]


def test_hybrid_preserves_exact_product_match(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op, content="AX-10 filter code ZX991 compatible water purifier.")
    k.publish(op, "manual", "1")
    for mode in ("dense", "hybrid", "rerank"):
        result = k.search(s, "ZX991", locale="en", mode=mode)
        assert result["items"][0]["ref"]["source_id"] == "manual"
        assert result["configuration"]["mode"] == mode
    assert bm25("ZX991", {"a": "ZX991 filter", "b": "different filter"})[0] == "a"


def test_cached_semantic_embedding_fails_closed_without_model(tmp_path):
    import pytest
    from servora.knowledge.retrieval import CachedMiniLMEmbedding

    with pytest.raises(FileNotFoundError):
        CachedMiniLMEmbedding(tmp_path / "missing")

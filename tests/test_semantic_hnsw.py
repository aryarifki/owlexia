"""Test embedding ONNX + query pgvector HNSW (tanpa memanggil LLM)."""
from __future__ import annotations

from fastapi.testclient import TestClient
from api import app

client = TestClient(app)


def test_semantic_search_endpoint_hnsw():
    resp = client.get("/api/semantic-search", params={"q": "pembunuhan berencana", "limit": 3})
    assert resp.status_code == 200
    data = resp.json()
    assert data["retrieval_method"] == "pgvector_hnsw_cosine"
    assert "MiniLM" in data["embedding_model"]
    # Setelah push Tahap 4 minimal ada artikel ber-embedding; bila belum, endpoint tetap valid.
    for a in data["articles"]:
        assert len(a["content"]) > 0
        assert 0.0 <= a["similarity"] <= 1.0001

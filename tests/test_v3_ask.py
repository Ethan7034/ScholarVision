"""
v3.0 S5 tests -- cross-paper KB retrieval and /api/ask.

Zero API quota: the answering model call is stubbed at the single seam
(chat_completion), and the embedding arm is exercised with synthetic vectors.
test.pdf powers one real chunking pass (pymupdf4llm), everything else is
synthetic seeds.
"""

import os
import tempfile

os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(tempfile.mkdtemp(), "ask.db").replace(os.sep, "/"),
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-only-for-pytest")
os.environ.setdefault("INTERN_API_KEY", "dummy")

import asyncio
import struct

import numpy as np
import pytest
from fastapi.testclient import TestClient

from app.core.config import settings
from app.core.limiter import breaker
from app.main import app
from app.models.database import KbChunk, KbPaper, SessionLocal
from app.services import embeddings, kb

SEEDS = [
    {
        "title": "Parallel Attention Decoding",
        "text": (
            "We propose a decoding strategy that parallelizes attention over "
            "multiple candidate spans, reducing latency by 4x on long context. "
            "The scheduler batches queries across layers and reuses the KV cache "
            "aggressively to keep memory bounded during speculative execution."
        ),
        "section": "Method",
        "page": 3,
    },
    {
        "title": "ChartBench Evaluation",
        "text": (
            "Chart understanding models frequently misread axis ticks and "
            "hallucinate exact values. We build a benchmark of 500 scientific "
            "figures with human-verified ground truth and report extraction "
            "accuracy per chart type."
        ),
        "section": "Benchmark",
        "page": 5,
    },
]


@pytest.fixture()
def client():
    with TestClient(app, follow_redirects=False) as c:
        yield c


def _login(client, name):
    client.post("/auth/register", json={"username": name, "password": "***"})
    return client.post(
        "/auth/login", json={"username": name, "password": "***"}
    ).headers.get("set-cookie", "").split(";")[0]


def _seed_corpus():
    """Wipe and insert SEEDS; FTS triggers index them automatically."""
    from sqlalchemy import text as sql_text

    db = SessionLocal()
    try:
        db.query(KbChunk).delete()
        db.query(KbPaper).delete()
        db.commit()
        for i, s in enumerate(SEEDS):
            p = KbPaper(
                sha256=f"seed{i:064d}", title=s["title"],
                source_url="", page_count=10, status="ready",
            )
            db.add(p)
            db.flush()
            db.add(
                KbChunk(
                    paper_id=p.id, idx=0, text=s["text"], section=s["section"],
                    page=s["page"], text_hash=f"h{i}", emb=None, emb_model="",
                )
            )
        db.commit()
    finally:
        db.close()


# ---------------------------------------------------------------- gateway
def test_ask_requires_login(client):
    r = client.post("/api/ask", json={"question": "does parallel attention help?"})
    assert r.status_code == 401
    assert r.json()["login_required"] is True


# ---------------------------------------------------------------- empty corpus
def test_ask_empty_corpus_refuses_without_model_call(client, monkeypatch):
    _seed_corpus()
    db = SessionLocal()
    try:
        db.query(KbChunk).delete()
        db.query(KbPaper).delete()
        db.commit()
    finally:
        db.close()

    def _boom(*a, **k):  # must never fire on refusal paths
        raise AssertionError("model must not be called for empty corpus")

    monkeypatch.setattr("app.routers.ask.chat_completion", _boom)
    cookie = _login(client, "ask_empty")
    r = client.post(
        "/api/ask", json={"question": "anything at all"}, headers={"cookie": cookie}
    )
    assert r.status_code == 409


# ---------------------------------------------------------------- happy path
def test_ask_answers_with_citations_and_sources(client, monkeypatch):
    _seed_corpus()
    calls = {}

    async def fake_chat(prompt, timeout=None, temperature=0.2):
        calls["prompt"] = prompt
        calls["timeout"] = timeout
        return "Parallel decoding cuts latency by 4x [1].", None

    monkeypatch.setattr("app.routers.ask.chat_completion", fake_chat)
    cookie = _login(client, "ask_ok")
    r = client.post(
        "/api/ask",
        json={"question": "how does parallel attention reduce latency"},
        headers={"cookie": cookie},
    )
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["status"] == "success"
    assert "[1]" in data["answer"]
    # retrieval must actually run through FTS BM25, not return nothing
    assert len(data["chunks"]) >= 1
    assert any("Parallel Attention" in c["title"] for c in data["chunks"])
    # the model saw the excerpts and the question
    assert "Question: how does parallel attention" in calls["prompt"]
    assert "[1] (Parallel Attention Decoding | Method | p.3)" in calls["prompt"]
    assert calls["timeout"] == settings.ASK_VLM_TIMEOUT
    # no embedding provider configured -> honest degradation flag
    assert data["degraded"] and "fts_only" in data["degraded"]


def test_ask_model_timeout_maps_504(client, monkeypatch):
    _seed_corpus()

    async def slow_chat(prompt, timeout=None, temperature=0.2):
        return None, "timeout"

    monkeypatch.setattr("app.routers.ask.chat_completion", slow_chat)
    cookie = _login(client, "ask_timeout")
    r = client.post(
        "/api/ask", json={"question": "what about KV cache reuse"}, headers={"cookie": cookie}
    )
    assert r.status_code == 504


def test_ask_model_error_maps_502(client, monkeypatch):
    _seed_corpus()

    async def broken_chat(prompt, timeout=None, temperature=0.2):
        return None, "模型服务返回 429"

    monkeypatch.setattr("app.routers.ask.chat_completion", broken_chat)
    cookie = _login(client, "ask_err")
    r = client.post(
        "/api/ask", json={"question": "what about KV cache reuse"}, headers={"cookie": cookie}
    )
    # 429 wording from llm_client trips the circuit: 503 (not 502), and the
    # breaker stays open for everyone -- asserted so no later test inherits
    # an accidental open circuit from this one.
    assert r.status_code == 503
    assert asyncio.run(breaker.available()) is False
    asyncio.run(breaker.probe_ok())  # restore shared state for other tests


# ---------------------------------------------------------------- retriever units
def test_rrf_fusion_prefers_consensus_documents():
    fused = kb._rrf([[1, 2, 3], [2, 3, 4]], k_const=60, top=3)
    assert fused == [2, 3, 1]  # docs both arms rank score highest


def test_bm25_arm_survives_hostile_query_syntax():
    _seed_corpus()
    from sqlalchemy import text as sql_text

    db = SessionLocal()
    try:
        # quotes/asterisks are FTS5 syntax chars; sanitizer must neutralize them
        ids = kb._bm25_arm(db, 'attention "KV*" && speculative', k=5)
        assert ids  # still matches something after sanitization
    finally:
        db.close()


def test_cosine_arm_ranks_by_similarity_and_flags_dim_drift():
    _seed_corpus()

    def blob(vec):
        return struct.pack(f"<{len(vec)}f", *vec)

    db = SessionLocal()
    try:
        rows = db.query(KbChunk).all()
        # chunk 0 ≈ +x, chunk 1 ≈ +y
        db.query(KbChunk).filter(KbChunk.id == rows[0].id).update(
            {"emb": blob([1.0, 0.0]), "emb_model": settings.EMBED_MODEL}
        )
        db.query(KbChunk).filter(KbChunk.id == rows[1].id).update(
            {"emb": blob([0.0, 1.0]), "emb_model": settings.EMBED_MODEL}
        )
        db.commit()

        ids, err = kb._cosine_arm(db, blob([0.9, 0.1]), k=2)
        assert err is None and ids[0] == rows[0].id

        # 3-d query against 2-d index -> explicit refusal, never silent garbage
        ids2, err2 = kb._cosine_arm(db, blob([1.0, 0.0, 0.0]), k=2)
        assert ids2 == [] and "drift" in err2
    finally:
        db.close()


def test_search_degrades_when_embedding_config_drifts(client, monkeypatch):
    _seed_corpus()
    from app.models.database import KbMeta

    db = SessionLocal()
    try:
        db.merge(KbMeta(key="embed_config", value="some-other-model|7"))
        db.commit()
    finally:
        db.close()

    found = __import__("asyncio").run(kb.search("attention latency"))
    assert found["ok"] and found["chunks"]  # BM25 still answers
    assert "drift" in found["degraded"]


# ---------------------------------------------------------------- chunking (real PDF)
def test_chunk_pdf_produces_section_page_metadata():
    pdf = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "test.pdf"))
    if not os.path.exists(pdf):
        pytest.skip("test.pdf not present")
    chunks, title, pages = kb.chunk_pdf(pdf)
    assert pages >= 5
    assert chunks, "pymupdf4llm should yield chunks from the sample paper"
    assert all(c["page"] and len(c["text"]) >= 80 for c in chunks)
    # most paper sections should be captured as headings
    assert any(c["section"] for c in chunks)

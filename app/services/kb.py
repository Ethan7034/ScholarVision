"""
Knowledge-base ingestion and hybrid retrieval (v3.0).

Pipeline
  ingest_pdf(path): sha256-identity the PDF -> page-aware markdown via
  pymupdf4llm -> section-aware chunks (~KB_CHUNK_TOKENS) -> embeddings with a
  (text_hash, model) reuse cache -> kb_paper/kb_chunk rows. FTS5 indexing is
  automatic through database triggers.

Retrieval
  search(query): BM25 over FTS5 (top KB_TOPK_PER_ARM) + cosine over stored
  float32 BLOBs (numpy brute force, fine at a few thousand chunks) fused with
  Reciprocal Rank Fusion -> top KB_RRF_TOP chunks. When embeddings are
  unavailable the retriever degrades to fts_only and says so via the
  degraded flag -- keyword search still answers, just with lower recall.

Consistency guards
  - kb_meta pins the embedding model+dim that built the index. A provider or
    dimension change refuses both queries and ingestion until reindexed,
    instead of silently mixing incompatible vector spaces.
  - Re-ingesting a paper replaces its chunks wholesale (sha256 identity), so
    a failed partial ingest can be retried safely. Idempotent by design.

All writes are intended for the worker process; API-side usage is read-only
(search) -- matching the single-writer SQLite discipline from v3.0 planning.
"""

import hashlib
import os
import re

import numpy as np

from app.core.config import settings
from app.core.logging import logger
from app.models.database import KbChunk, KbEmbedCache, KbMeta, KbPaper, SessionLocal
from app.services import embeddings


def _sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _text_hash(text: str) -> str:
    return hashlib.sha256(_norm(text).encode("utf-8")).hexdigest()


def _embed_config() -> str:
    return f"{settings.EMBED_MODEL}|{settings.EMBED_DIM}"


# ----------------------------------------------------------------------
# Chunking
# ----------------------------------------------------------------------
_HEADING = re.compile(r"^(#{1,6})\s+(.*)")


def chunk_pdf(path: str) -> tuple[list[dict], str, int]:
    """Split a PDF into section-aware chunks.

    Returns (chunks, title, page_count). Each chunk: text/section/page.
    ~KB_CHUNK_TOKENS budget, approximated at 3.5 chars/token; paragraphs are
    atomic units, and a chunk carries its current heading path.
    """
    import pymupdf4llm

    pages_md = pymupdf4llm.to_markdown(path, show_progress=False, page_chunks=True)
    char_budget = int(settings.KB_CHUNK_TOKENS * 3.5)

    title = ""
    chunks: list[dict] = []
    for pno, page in enumerate(pages_md, start=1):
        md = page.get("text", "") if isinstance(page, dict) else str(page)
        heading_path = ""
        buf: list[str] = []
        buf_len = 0
        for line in md.splitlines():
            stripped = line.strip()
            m = _HEADING.match(stripped)
            if m:
                level = len(m.group(1))
                if level <= 2 and not title:
                    title = m.group(2).strip()
                heading_path = m.group(2).strip()
                continue
            if len(stripped) < 2:  # blank / rule / caption artifact
                continue
            piece_len = len(stripped)
            if buf and buf_len + piece_len > char_budget:
                chunks.append({"text": " ".join(buf), "section": heading_path, "page": pno})
                buf, buf_len = [], 0
            buf.append(stripped)
            buf_len += piece_len
        if buf:
            chunks.append({"text": " ".join(buf), "section": heading_path, "page": pno})

    # drop near-empty fragments (headers-only pages etc.)
    chunks = [c for c in chunks if len(_norm(c["text"])) >= 80]
    return chunks, title, len(pages_md)


# ----------------------------------------------------------------------
# Embedding consistency guard
# ----------------------------------------------------------------------
def _meta_get(db, key: str) -> str | None:
    row = db.get(KbMeta, key)
    return row.value if row else None


def _meta_set(db, key: str, value: str) -> None:
    row = db.get(KbMeta, key)
    if row is None:
        db.add(KbMeta(key=key, value=value))
    else:
        row.value = value


def check_embed_config(db) -> str | None:
    """None when the persisted index matches the configured provider.

    Otherwise a human-readable refusal -- callers must not proceed with a
    foreign vector space.
    """
    stored = _meta_get(db, "embed_config")
    current = _embed_config()
    if stored and stored != current:
        return (
            f"embedding config drift: index built with '{stored}', "
            f"current config is '{current}'. Re-run scripts/reindex.py after "
            "switching providers."
        )
    return None


# ----------------------------------------------------------------------
# Ingestion
# ----------------------------------------------------------------------
async def ingest_pdf(path: str, source_url: str = "") -> dict:
    """Ingest one PDF into the knowledge base. Idempotent by sha256."""
    if not os.path.exists(path):
        return {"status": "error", "error": f"file not found: {path}"}

    db = SessionLocal()
    try:
        drift = check_embed_config(db)
        if drift and db.query(KbPaper).filter(
            KbPaper.sha256 == _sha256(path)
        ).first():
            # Existing corpus + changed provider: refuse rather than mix spaces.
            return {"status": "refused", "error": drift}

        sha = _sha256(path)
        chunks, title, page_count = await _to_thread(chunk_pdf, path)
        if not chunks:
            return {"status": "error", "error": "no text chunks extracted"}

        # Replace strategy: delete-then-insert keeps retries clean.
        old = db.query(KbPaper).filter(KbPaper.sha256 == sha).first()
        if old:
            db.query(KbChunk).filter(KbChunk.paper_id == old.id).delete()
            db.delete(old)
            db.flush()

        paper = KbPaper(
            sha256=sha, title=title or os.path.basename(path),
            source_url=source_url, page_count=page_count, status="pending",
        )
        db.add(paper)
        db.flush()

        texts = [c["text"] for c in chunks]
        hashes = [_text_hash(t) for t in texts]

        vectors: list[bytes | None] = [None] * len(texts)
        degraded_reason = None
        if embeddings.configured():
            todo_idx = [i for i, h in enumerate(hashes) if not _cache_hit(db, h)]
            for i, h in enumerate(hashes):
                vectors[i] = _cache_hit(db, h)
            if todo_idx:
                vecs, error = await embeddings.embed_batched([texts[i] for i in todo_idx])
                if error:
                    degraded_reason = error
                    logger.warning(f"KB ingest embedding degraded to FTS-only: {error}")
                else:
                    for pos, i in enumerate(todo_idx):
                        vectors[i] = vecs[pos]
                        _cache_put(db, hashes[i], vecs[pos])
        else:
            degraded_reason = "embedding not configured"

        for i, c in enumerate(chunks):
            db.add(
                KbChunk(
                    paper_id=paper.id, idx=i, text=c["text"], section=c["section"],
                    page=c["page"], text_hash=hashes[i],
                    emb=vectors[i], emb_model=settings.EMBED_MODEL if vectors[i] else "",
                )
            )
        paper.status = "ready"
        _meta_set(db, "embed_config", _embed_config())
        db.commit()
        logger.info(
            f"KB ingested: {paper.title[:60]} chunks={len(chunks)} "
            f"embedded={sum(1 for v in vectors if v)}/{len(chunks)}"
        )
        return {
            "status": "ready", "sha256": sha, "title": paper.title,
            "chunks": len(chunks),
            "embedded": sum(1 for v in vectors if v),
            "degraded": degraded_reason,
        }
    except Exception as exc:
        db.rollback()
        logger.error(f"KB ingest failed for {path}: {type(exc).__name__} - {exc}")
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
    finally:
        db.close()


def _cache_hit(db, text_hash: str) -> bytes | None:
    row = (
        db.query(KbEmbedCache)
        .filter(
            KbEmbedCache.text_hash == text_hash,
            KbEmbedCache.model == settings.EMBED_MODEL,
        )
        .first()
    )
    return row.vec if row else None


def _cache_put(db, text_hash: str, vec: bytes) -> None:
    if _cache_hit(db, text_hash):
        return
    db.add(
        KbEmbedCache(
            text_hash=text_hash, model=settings.EMBED_MODEL,
            dim=settings.EMBED_DIM, vec=vec,
        )
    )


async def _to_thread(fn, *args):
    import asyncio

    return await asyncio.to_thread(fn, *args)


# ----------------------------------------------------------------------
# Hybrid retrieval
# ----------------------------------------------------------------------
def _bm25_arm(db, query: str, k: int) -> list[int]:
    safe = re.sub(r'["*]', " ", query).strip()
    if not safe:
        return []
    # OR-join terms: multi-word natural queries should match loosely inside FTS
    terms = [t for t in safe.split() if t][:12]
    match = " OR ".join(f'"{t}"' for t in terms)
    from sqlalchemy import text as sql_text

    rows = db.execute(
        sql_text(
            "select rowid, bm25(kb_chunk_fts) as score from kb_chunk_fts "
            "where kb_chunk_fts match :m order by score limit :k"
        ),
        {"m": match, "k": k},
    ).fetchall()
    return [int(r[0]) for r in rows]


def _cosine_arm(db, qvec: bytes, k: int) -> tuple[list[int], str | None]:
    from sqlalchemy import text as sql_text

    rows = db.execute(
        sql_text("select id, emb from kb_chunk where emb is not null")
    ).fetchall()
    if not rows:
        return [], "no embedded chunks"
    ids = [r[0] for r in rows]
    matrix = np.stack([np.frombuffer(r[1], dtype="<f4") for r in rows])
    q = np.frombuffer(qvec, dtype="<f4")
    if matrix.shape[1] != q.shape[0]:
        return [], (
            f"query dim {q.shape[0]} != index dim {matrix.shape[1]} "
            "(embedding config drift; reindex required)"
        )
    # cosine via normalized dot; zero-norm rows score 0 by construction
    norms = np.linalg.norm(matrix, axis=1)
    qn = np.linalg.norm(q)
    if qn == 0:
        return [], "empty query embedding"
    sims = (matrix @ q) / (norms * qn + 1e-9)
    top = np.argsort(-sims)[:k]
    return [ids[i] for i in top if sims[i] > 0.0], None


def _rrf(arms: list[list[int]], k_const: int, top: int) -> list[int]:
    scores: dict[int, float] = {}
    for arm in arms:
        for rank, doc_id in enumerate(arm, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k_const + rank)
    ranked = sorted(scores.items(), key=lambda kv: -kv[1])
    return [doc_id for doc_id, _ in ranked[:top]]


async def search(query: str, top: int | None = None) -> dict:
    """Hybrid KB search: {ok, chunks:[...], degraded}."""
    top = top or settings.KB_RRF_TOP
    db = SessionLocal()
    try:
        if db.query(KbPaper.id).count() == 0:
            return {"ok": True, "chunks": [], "degraded": "empty corpus"}

        drift = check_embed_config(db)
        arms: list[list[int]] = [_bm25_arm(db, query, settings.KB_TOPK_PER_ARM)]
        degraded = None

        if drift:
            degraded = "fts_only (embedding config drift)"
        elif embeddings.configured():
            qvecs, error = await embeddings.embed_texts([query])
            if error:
                degraded = f"fts_only (embedding error: {error})"
            else:
                vec_arm, cos_error = _cosine_arm(db, qvecs[0], settings.KB_TOPK_PER_ARM)
                if cos_error:
                    degraded = f"fts_only ({cos_error})"
                elif vec_arm:
                    arms.append(vec_arm)
        else:
            degraded = "fts_only (embedding not configured)"

        fused = _rrf([a for a in arms if a], settings.KB_RRF_K, top)
        out = []
        for doc_id in fused:
            chunk = db.get(KbChunk, doc_id)
            if chunk is None:
                continue
            paper = db.get(KbPaper, chunk.paper_id)
            out.append(
                {
                    "chunk_id": chunk.id,
                    "paper_id": chunk.paper_id,
                    "title": paper.title if paper else "",
                    "section": chunk.section,
                    "page": chunk.page,
                    "text": chunk.text[:1200],
                }
            )
        return {"ok": True, "chunks": out, "degraded": degraded}
    finally:
        db.close()

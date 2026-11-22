"""
Rebuild / extend the knowledge base from a list of PDFs (offline CLI).

    python scripts/reindex.py eval/corpus/*.pdf            # ingest new files
    python scripts/reindex.py --all-missing                # archive dir sweep
    python scripts/reindex.py --rebuild                    # wipe + re-ingest all

Ingestion runs in this process (offline batch time), not through the queue --
the queue path exists for analyze-time auto-ingest from the API side. Each
PDF is archived into kb_archive/<sha256>.pdf first so the corpus survives
even if the original path disappears; kb_paper rows key off the same sha256,
which makes re-running the script idempotent.

Works without an embedding endpoint: chunks land unembedded and the retriever
serves fts_only, exactly the degradation path the KB is designed to survive.
"""

import argparse
import asyncio
import glob
import os
import shutil
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE))

from app.core.config import settings  # noqa: E402
from app.models.database import KbPaper, SessionLocal  # noqa: E402
from app.services import kb  # noqa: E402


def _archive(pdf_path: str) -> str:
    """Copy into kb_archive/<sha256>.pdf; return the archived path."""
    from app.services.kb import _sha256

    os.makedirs(settings.KB_ARCHIVE_DIR, exist_ok=True)
    sha = _sha256(pdf_path)
    dest = os.path.join(settings.KB_ARCHIVE_DIR, f"{sha}.pdf")
    if not os.path.exists(dest):
        shutil.copy2(pdf_path, dest)
    return dest


def _already_ingested(sha: str) -> bool:
    from app.services.kb import _sha256

    db = SessionLocal()
    try:
        row = db.query(KbPaper).filter(KbPaper.sha256 == sha).first()
        return bool(row and row.status == "ready")
    finally:
        db.close()


async def reindex(paths: list[str], rebuild: bool) -> int:
    if rebuild:
        from sqlalchemy import text

        db = SessionLocal()
        try:
            # FTS triggers fire on delete, keeping the index in step.
            db.execute(text("delete from kb_chunk"))
            db.query(KbPaper).delete()
            db.commit()
        finally:
            db.close()
        print("rebuild: cleared kb_paper/kb_chunk (embed cache kept)")

    total_chunks = 0
    failures = 0
    for p in paths:
        sha = _sha256_of(p)
        if not rebuild and _already_ingested(sha):
            print(f"skip (ready): {os.path.basename(p)}")
            continue
        archived = _archive(p)
        result = await kb.ingest_pdf(archived, source_url=f"file://{p}")
        if result["status"] == "ready":
            total_chunks += result["chunks"]
            print(
                f"ok: {result['title'][:52]:<52} chunks={result['chunks']:<4} "
                f"embedded={result['embedded']}/{result['chunks']}"
                + (f" degraded=({result['degraded']})" if result.get("degraded") else "")
            )
        else:
            failures += 1
            print(f"FAIL: {p} -> {result.get('error', result['status'])}")

    print(f"\nsummary: chunks_total={total_chunks} failures={failures}")
    _print_counts()
    return failures


def _sha256_of(p: str) -> str:
    from app.services.kb import _sha256

    return _sha256(p)


def _print_counts() -> None:
    db = SessionLocal()
    try:
        from sqlalchemy import func, select

        papers = db.query(func.count(KbPaper.id)).scalar()
        chunks = db.scalar(select(func.count()).select_from(KbPaper).where(True))
        from app.models.database import KbChunk

        chunks = db.query(func.count(KbChunk.id)).scalar()
        embedded = db.query(func.count(KbChunk.id)).filter(KbChunk.emb.isnot(None)).scalar()
        print(f"db now: papers={papers} chunks={chunks} embedded={embedded}")
    finally:
        db.close()


def main() -> None:
    ap = argparse.ArgumentParser(description="ScholarVision knowledge-base indexer")
    ap.add_argument("pdfs", nargs="*", help="PDF files or globs to ingest")
    ap.add_argument("--all-missing", action="store_true",
                    help="ingest every kb_archive/*.pdf not yet marked ready")
    ap.add_argument("--rebuild", action="store_true", help="wipe KB tables first")
    args = ap.parse_args()

    if not args.pdfs and args.all_missing:
        args.pdfs = glob.glob(os.path.join(settings.KB_ARCHIVE_DIR, "*.pdf"))
    paths = []
    for pattern in args.pdfs:
        matched = glob.glob(pattern)
        paths.extend(matched or [pattern])
    if not paths:
        sys.exit("nothing to index (pass PDF paths or --all-missing)")

    failures = asyncio.run(reindex(paths, args.rebuild))
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()

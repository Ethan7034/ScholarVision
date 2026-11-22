"""
Build the local arXiv evaluation corpus.

Reuses the production scraper (app.pipelines.scraper) so the corpus comes from
the same data path the product uses -- search by keyword, newest first,
download each paper's PDF into eval/corpus/. Polite defaults: a handful of
papers, a 3-second inter-request pause, and a browser User-Agent.

Usage:
    python -m eval.fetch_corpus --keywords "vision transformer" "chart understanding" --n 6
"""

import argparse
import re
import sys
import time
from pathlib import Path

import requests

from app.pipelines.scraper import fetch_arxiv_papers

BASE = Path(__file__).resolve().parent
CORPUS_DIR = BASE / "corpus"

_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) ScholarVision-eval/1.0"
}


def _safe_name(pdf_url: str, fallback: str) -> str:
    """arxiv pdf url -> 2403.12345v1.pdf style filename."""
    m = re.search(r"(\d{4}\.\d{4,5})(v\d+)?$", pdf_url)
    if m:
        return f"{m.group(1)}{m.group(2) or ''}.pdf"
    return re.sub(r"[^A-Za-z0-9._-]", "_", fallback)[:60] + ".pdf"


def fetch(keywords: list[str], n: int, pause: float) -> list[Path]:
    saved: list[Path] = []
    seen_hashes: set[str] = set()
    CORPUS_DIR.mkdir(parents=True, exist_ok=True)

    for kw in keywords:
        papers = fetch_arxiv_papers(kw, max_results=n)
        for paper in papers:
            if len(saved) >= n * len(keywords):
                break
            dest = CORPUS_DIR / _safe_name(paper["pdf_url"], paper["title"])
            if dest.exists() and dest.stat().st_size > 10_000:
                print(f"skip (exists): {dest.name}")
                saved.append(dest)
                continue
            try:
                r = requests.get(paper["pdf_url"], headers=_HEADERS, timeout=60)
                r.raise_for_status()
            except Exception as exc:
                print(f"  ! download failed, skipping: {paper['pdf_url']} ({exc})")
                continue
            if not r.content.startswith(b"%PDF"):
                print(f"  ! not a pdf body, skipping: {paper['pdf_url']}")
                continue
            digest = hash(r.content)
            if digest in seen_hashes:
                continue
            seen_hashes.add(digest)
            dest.write_bytes(r.content)
            print(f"saved: {dest.name}  <- {paper['title'][:60]}")
            saved.append(dest)
            time.sleep(pause)
    return saved


def main() -> None:
    ap = argparse.ArgumentParser(description="Download arXiv PDFs into eval/corpus")
    ap.add_argument(
        "--keywords",
        nargs="+",
        default=["vision transformer", "chart understanding"],
    )
    ap.add_argument("--n", type=int, default=6, help="papers to save overall")
    ap.add_argument("--pause", type=float, default=3.0, help="seconds between downloads")
    args = ap.parse_args()

    saved = fetch(args.keywords, args.n, args.pause)
    print(f"\ncorpus ready: {len(saved)} PDFs under {CORPUS_DIR}")
    if not saved:
        sys.exit(1)


if __name__ == "__main__":
    main()

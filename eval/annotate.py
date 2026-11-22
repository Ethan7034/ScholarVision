"""
Build the annotation template for the chart benchmark.

Why this file is more complicated than "extract the images"
  The pilot (annotations_pilot_v0.csv) surfaced embedded raster images and got
  22/25 schematics. Root cause, two layers deep:
    1. Method papers put architecture diagrams on pages 1-3, and the largest
       embedded image on a page is usually exactly that.
    2. The quantitative result charts in these PDFs are *vector* graphics
       (matplotlib PDF output), not embedded images at all -- a raster
       extractor physically cannot see them.
  v3.1 renders vector plot regions instead. But "lots of vector primitives"
  is not sufficient either: a photo figure annotated with arrows and label
  boxes clusters just as convincingly as an axis (verified on the first v3.1
  probe -- it returned a robot photo composite). Hence the evidence gate in
  _chart_evidence below, which encodes what genuinely distinguishes a
  matplotlib figure from an annotated photo:

    - axis spines / gridlines: >= 2 long thin straight strokes in the region
    - tick labels: >= 3 standalone numeric words inside the region
      (photo captions annotate with words, not bare numbers)
    - raster coverage: a chart's bbox contains little placed bitmap image;
      a photo composite is mostly bitmap underneath its vector doodles
    - volume: real charts carry dozens of small text runs (ticks, legends)

Ground-truth fields pre-filled for the annotator:
    page_candidates: numeric tokens from the figure's page text layer
      (hallucination-support set used by metrics.py)
    prefill_caption: the page's "Figure N ..." caption line
Human fills (5 min/chart): chart_type, key_values, conclusion. The
`labeled_by` column records provenance: rows start as `model_draft` and are
flipped to `human_verified` by the annotator -- the annotation protocol is
then auditable for the report.

Re-running is safe: charts are content-addressed, and rows already annotated
keep their human-filled columns.
"""

import argparse
import csv
import hashlib
import io
import re
import sys
from pathlib import Path

import pymupdf
from PIL import Image

from eval.metrics import extract_numbers

BASE = Path(__file__).resolve().parent
CORPUS_DIR = BASE / "corpus"
CHARTS_DIR = BASE / "charts"
ANNOTATIONS = BASE / "annotations.csv"

FIELDS = [
    "id", "image", "page", "chart_type", "key_values", "conclusion",
    "prefill_caption", "page_candidates", "source", "labeled_by",
]

# embedded-raster eligibility (filler path)
MIN_PX = 250
MAX_PX = 4000
MIN_BYTES = 15_000
MAX_ASPECT = 4.0

# vector-plot discovery
_CLUSTER_TOL = 12.0        # pt: primitives this close belong to one plot
_MIN_ITEMS = 10            # a plot needs axes+ticks+data, not a rule line
_MIN_W, _MIN_H = 140, 90   # pt: below this it is decoration, not a figure
_MAX_PAGE_FRAC = 0.55      # a single figure rarely fills most of a page
_RENDER_ZOOM = 2.5         # ~180 DPI from 72-DPT PDF points

# evidence gate (see module docstring)
_MIN_LONG_STROKES = 2
_MIN_WORDS = 8
_MIN_NUMERIC_WORDS = 3
_MAX_RASTER_COVER = 0.45

_NUM_WORD = re.compile(r"^[-+]?\d+(?:[.,]\d+)?%?$")
_RESULT_WORDS = re.compile(
    r"\b(results?|comparison|accuracy|outperform|baseline|ablation|benchmark|"
    r"performance|evaluation|figure|table)\b", re.I,
)
_EMPIRICAL_WORDS = re.compile(
    r"\b(benchmark|evaluation|dataset|leaderboard|baseline|ground.?truth|"
    r"human annotat|we evaluate|we compare|empirical|ablation|accuracy)\b", re.I,
)


# ---------------------------------------------------------------- raster filter
def _eligible(img_bytes: bytes) -> bool:
    try:
        with Image.open(io.BytesIO(img_bytes)) as im:
            w, h = im.size
    except Exception:
        return False
    if not (MIN_PX <= w <= MAX_PX and MIN_PX <= h <= MAX_PX):
        return False
    if max(w, h) / max(1, min(w, h)) > MAX_ASPECT:
        return False
    return len(img_bytes) >= MIN_BYTES


def _sane_render(w: int, h: int) -> bool:
    if not (MIN_PX <= w <= MAX_PX and MIN_PX <= h <= MAX_PX):
        return False
    return max(w, h) / max(1, min(w, h)) <= MAX_ASPECT


# ---------------------------------------------------------------- vector plots
def _plot_clusters(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Union-find over drawing rects; returns plausible plot bounding boxes."""
    page_area = abs(page.rect)
    rects: list[pymupdf.Rect] = []
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None or r.is_empty or not r.is_valid:
            continue
        area = abs(r)
        if area < 9 or area > 0.92 * page_area:  # full-page frames / dust
            continue
        rects.append(pymupdf.Rect(r))

    n = len(rects)
    if n < _MIN_ITEMS:
        return []

    parent = list(range(n))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(i: int, j: int) -> None:
        ri, rj = find(i), find(j)
        if ri != rj:
            parent[rj] = ri

    padded = [r + (-_CLUSTER_TOL, -_CLUSTER_TOL, _CLUSTER_TOL, _CLUSTER_TOL) for r in rects]
    for i in range(n):
        for j in range(i + 1, n):
            if padded[i].intersects(rects[j]):
                union(i, j)

    groups: dict[int, list[pymupdf.Rect]] = {}
    for i, r in enumerate(rects):
        groups.setdefault(find(i), []).append(r)

    out: list[pymupdf.Rect] = []
    for members in groups.values():
        if len(members) < _MIN_ITEMS:
            continue
        bbox = members[0]
        for r in members[1:]:
            bbox |= r
        bbox &= page.rect
        if bbox.width < _MIN_W or bbox.height < _MIN_H:
            continue
        if abs(bbox) > _MAX_PAGE_FRAC * page_area:
            continue
        out.append(bbox)
    return out


def _chart_evidence(page: pymupdf.Page, bbox: pymupdf.Rect) -> bool:
    """Reject clusters that are annotated photos / decoration, not plots."""
    # 1. placed-bitmap coverage: chart regions are mostly vector, not photo
    try:
        infos = page.get_image_info()
    except Exception:
        infos = []
    cover = 0.0
    area = abs(bbox) or 1.0
    for info in infos:
        try:
            ib = pymupdf.Rect(info["bbox"]) & bbox
            if not ib.is_empty:
                cover += abs(ib)
        except Exception:
            continue
    if cover / area > _MAX_RASTER_COVER:
        return False

    # 2. long thin strokes: spines / gridlines (arrows are short or diagonal)
    longs = 0
    long_h = 0.5 * bbox.width
    long_v = 0.5 * bbox.height
    thin_h = max(2.0, 0.08 * bbox.height)
    thin_v = max(2.0, 0.08 * bbox.width)
    for d in page.get_drawings():
        r = d.get("rect")
        if r is None or r.is_empty:
            continue
        # stroke must belong mostly to this cluster
        if abs((pymupdf.Rect(r) & bbox)) < 0.8 * abs(r):
            continue
        if r.width >= long_h and r.height <= thin_h:
            longs += 1
        elif r.height >= long_v and r.width <= thin_v:
            longs += 1
        if longs >= _MIN_LONG_STROKES:
            break
    if longs < _MIN_LONG_STROKES:
        return False

    # 3. text volume + numeric tick labels
    words = page.get_text("words")  # x0,y0,x1,y1,word,...
    inside = [
        w for w in words
        if pymupdf.Rect(w[:4]).intersects(bbox)
        and abs(pymupdf.Rect(w[:4])) < 0.25 * area
    ]
    if len(inside) < _MIN_WORDS:
        return False
    numeric = sum(1 for w in inside if _NUM_WORD.match(w[4].strip()))
    return numeric >= _MIN_NUMERIC_WORDS


def _render_region(page: pymupdf.Page, clip: pymupdf.Rect) -> bytes | None:
    try:
        pix = page.get_pixmap(
            matrix=pymupdf.Matrix(_RENDER_ZOOM, _RENDER_ZOOM),
            clip=clip,
            alpha=False,
        )
    except Exception:
        return None
    if not _sane_render(pix.width, pix.height):
        return None
    return pix.tobytes("png")


def _thumb(png: bytes):
    try:
        with Image.open(io.BytesIO(png)) as im:
            return im.convert("L").resize((12, 12))
    except Exception:
        return None


def _is_near_dup(png: bytes, picked: list) -> bool:
    """Same-page near-duplicate suppression (vector frame vs its raster core)."""
    th = _thumb(png)
    if th is None:
        return False
    ta = th.tobytes()
    for other in picked:
        diff = sum(abs(a - b) for a, b in zip(ta, other)) / len(ta)
        if diff < 24:
            return True
    picked.append(ta)
    return False


def _page_keywords(page: pymupdf.Page) -> str:
    """Headings/caption words that say 'results live here'."""
    return " ".join(page.get_text().splitlines()[:6])[:600]


# ---------------------------------------------------------------- text helpers
def _page_candidates(doc: pymupdf.Document, pno: int) -> str:
    """Numeric tokens on the figure's page, pipe-joined (metrics format)."""
    try:
        text = doc[pno - 1].get_text()
    except Exception:
        return ""
    seen, out = set(), []
    for n in extract_numbers(text):
        key = round(n, 6)
        if key not in seen and abs(n) > 10:  # mirrors metrics.hallucination_rate
            seen.add(key)
            out.append(f"{n:g}")
    return "|".join(out[:40])


def _page_captions(pdf_path: str) -> dict[int, str]:
    """page -> caption text via pymupdf4llm, one conversion per document."""
    caps: dict[int, str] = {}
    try:
        import pymupdf4llm

        pages = pymupdf4llm.to_markdown(
            pdf_path, show_progress=False, page_chunks=True, use_caption=True
        )
        for pno, page in enumerate(pages, start=1):
            md = page.get("text", "") if isinstance(page, dict) else str(page)
            for line in md.splitlines():
                s = line.strip()
                if s.lower().startswith(("figure", "fig.")) and 10 < len(s) < 200:
                    caps[pno] = s[:180]
                    break
    except Exception:
        pass
    return caps


def empirical_score(pdf_path: Path) -> int:
    """Empirical-marker density on page 1 -- proxy for 'has result charts'."""
    try:
        doc = pymupdf.open(pdf_path)
        try:
            head = doc[0].get_text()[:2500]
        finally:
            doc.close()
    except Exception:
        return 0
    return len(_EMPIRICAL_WORDS.findall(head))


# ---------------------------------------------------------------- harvest
def _save(png: bytes, stem: str) -> None:
    dest = CHARTS_DIR / f"{stem}.png"
    if not dest.exists():
        dest.write_bytes(png)


def harvest(pdf_path: Path, per_pdf: int) -> list[dict]:
    """Chart records for one PDF: evidence-gated vector plots, rasters fill."""
    CHARTS_DIR.mkdir(parents=True, exist_ok=True)
    tag = pdf_path.stem
    rows: list[dict] = []
    picked_by_page: dict[int, list] = {}

    doc = pymupdf.open(pdf_path)
    captions = _page_captions(str(pdf_path))
    try:
        total = doc.page_count
        start = int(total * 0.30)  # skip title/abstract/intro/method head
        pages = list(range(start, total))
        if total <= 6:
            pages = list(range(1, total))

        # ---- pass 1: vector plot regions with evidence gate ----
        cands: list[tuple[float, int, pymupdf.Rect]] = []
        for idx in pages:
            page = doc[idx]
            cap = captions.get(idx + 1, "")
            boost = 1.0 if _RESULT_WORDS.search(f"{cap} {_page_keywords(page)}") else 0.0
            for bbox in _plot_clusters(page):
                if not _chart_evidence(page, bbox):
                    continue
                score = boost + idx / max(1, total) * 0.5
                cands.append((score, idx + 1, bbox))

        seen_render: set[str] = set()
        for score, pno, bbox in sorted(cands, key=lambda t: -t[0]):
            if len(rows) >= per_pdf:
                break
            png = _render_region(doc[pno - 1], bbox)
            if png is None:
                continue
            digest = hashlib.sha1(png).hexdigest()[:8]
            if digest in seen_render:
                continue
            if _is_near_dup(png, picked_by_page.setdefault(pno, [])):
                continue
            seen_render.add(digest)
            stem = f"{tag}_p{pno}_{digest}"
            _save(png, stem)
            rows.append(
                {
                    "id": stem,
                    "image": f"eval/charts/{stem}.png",
                    "page": pno,
                    "chart_type": "", "key_values": "", "conclusion": "",
                    "prefill_caption": captions.get(pno, ""),
                    "page_candidates": _page_candidates(doc, pno),
                    "source": "vector",
                    "labeled_by": "",  # model_draft -> human_verified
                }
            )

        # ---- pass 2: embedded rasters fill whatever is left ----
        if len(rows) < per_pdf:
            first_page: dict[int, tuple[int, bytes]] = {}
            for pno in range(doc.page_count):
                if pno < start and total > 6:
                    continue
                for img in doc[pno].get_images(full=True):
                    xref = img[0]
                    if xref in first_page or pno + 1 in picked_by_page:
                        continue  # page already produced a vector pick
                    try:
                        raw = doc.extract_image(xref)["image"]
                    except Exception:
                        continue
                    if _eligible(raw):
                        first_page[xref] = (pno + 1, raw)

            by_page: dict[int, tuple[int, bytes]] = {}
            for xref, (pno, raw) in sorted(
                first_page.items(), key=lambda kv: -len(kv[1][1])
            ):
                by_page.setdefault(pno, (xref, raw))

            for pno, (_, raw) in sorted(by_page.items()):
                if len(rows) >= per_pdf:
                    break
                digest = hashlib.sha1(raw).hexdigest()[:8]
                stem = f"{tag}_p{pno}_{digest}"
                if not (CHARTS_DIR / f"{stem}.png").exists():
                    with Image.open(io.BytesIO(raw)) as im:
                        im.convert("RGB").save(
                            CHARTS_DIR / f"{stem}.png", format="PNG", optimize=True
                        )
                rows.append(
                    {
                        "id": stem,
                        "image": f"eval/charts/{stem}.png",
                        "page": pno,
                        "chart_type": "", "key_values": "", "conclusion": "",
                        "prefill_caption": captions.get(pno, ""),
                        "page_candidates": _page_candidates(doc, pno),
                        "source": "raster",
                        "labeled_by": "",
                    }
                )
    finally:
        doc.close()
    return rows


def write_csv(rows: list[dict], out: Path) -> int:
    """Merge with an existing annotations.csv (preserve human edits)."""
    existing: dict[str, dict] = {}
    if out.exists():
        with open(out, newline="", encoding="utf-8-sig") as f:
            for r in csv.DictReader(f):
                if r.get("id"):
                    existing[r["id"]] = r

    # Accumulate, never overwrite: previously stored rows (especially
    # human_verified labels) survive every future re-run. Building the dict
    # from existing-first and layering new rows on top fixes a data-loss bug:
    # the old merged-only-new-rows dict silently dropped annotated rows on
    # corpus re-runs -- a benchmark must not forget its ground truth.
    merged: dict[str, dict] = dict(existing)
    for r in rows:
        old = existing.get(r["id"])
        if old is None:
            merged[r["id"]] = r
            continue
        # same card re-harvested: refresh machine fields, guard human ones
        for col in ("chart_type", "key_values", "conclusion", "labeled_by"):
            if old.get(col):
                r[col] = old[col]
        merged[r["id"]] = r

    with open(out, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=FIELDS)
        writer.writeheader()
        writer.writerows(merged.values())

    return sum(1 for r in merged.values() if not r.get("chart_type"))


def main() -> None:
    ap = argparse.ArgumentParser(description="Generate eval annotation template")
    ap.add_argument("--pdf", type=Path, help="single PDF; default: ranked corpus")
    ap.add_argument("--per-pdf", type=int, default=4, help="max figures per paper")
    ap.add_argument("--total", type=int, default=30,
                    help="stop after this many figures overall (annotation budget)")
    ap.add_argument("--min-score", type=int, default=1,
                    help="drop papers with fewer empirical markers than this")
    ap.add_argument("--out", type=Path, default=ANNOTATIONS)
    args = ap.parse_args()

    if args.pdf:
        pdfs = [args.pdf]
    else:
        ranked = sorted(
            ((empirical_score(p), p) for p in CORPUS_DIR.glob("*.pdf")),
            key=lambda t: -t[0],
        )
        pdfs = [p for score, p in ranked if score >= args.min_score]
        print("paper ranking (empirical markers on p.1):")
        for score, p in ranked:
            mark = " keep" if score >= args.min_score else " drop"
            print(f"  {score:2d}{mark}  {p.name}")
    if not pdfs:
        sys.exit("no PDFs passed --min-score; rerun fetch_corpus with empirical keywords")

    all_rows: list[dict] = []
    for pdf in pdfs:
        if len(all_rows) >= args.total:
            break
        try:
            rows = harvest(pdf, args.per_pdf)
        except Exception as exc:
            print(f"  ! {pdf.name}: {type(exc).__name__}: {exc}")
            continue
        vec = sum(1 for r in rows if r["source"] == "vector")
        print(f"{pdf.name}: {len(rows)} figures (vector {vec})")
        all_rows.extend(rows)
    all_rows = all_rows[: args.total]

    if not all_rows:
        sys.exit("no eligible figures found in any paper")

    todo = write_csv(all_rows, args.out)
    vec = sum(1 for r in all_rows if r["source"] == "vector")
    print(
        f"\ntemplate ready: {args.out}\n"
        f"  charts: {len(all_rows)}  vector-sourced: {vec}  raster-sourced: {len(all_rows) - vec}\n"
        f"  still to annotate: {todo}\n"
        f"  fill chart_type / key_values / conclusion per row, then:\n"
        f"  python -m eval.run_eval --dry-run   (then --prompts A,B for live)"
    )


if __name__ == "__main__":
    main()

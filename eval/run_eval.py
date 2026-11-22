"""
Evaluation batch runner (A/B prompts over an annotated chart set).

Usage:
    python -m eval.run_eval --dry-run                 # mock responses, zero quota
    python -m eval.run_eval --prompts A,B             # real calls (spends quota)

Design constraints:
  - Calls llm_client.analyze_chart_async directly. It deliberately bypasses
    task_manager, so nothing here can write analysis cache rows, job records,
    or PaperHistory -- benchmark runs never pollute the product.
  - --dry-run patches the model call with canned responses to validate the
    whole pipeline (parsing, metrics, reporting) without API spend.
  - Real runs are serial by default; chart count is small by design (<=30),
    and the Intern-S2 quota is the scarcest resource in this project.
  - Every real call's raw response is kept under eval/results/raw_{run_id}/
    so a run is auditable after the fact -- important when this table ends
    up in a research report.
"""

import argparse
import asyncio
import csv
import json
import time
from pathlib import Path

from eval.metrics import (
    extract_numbers,
    hallucination_rate,
    mean,
    normalize_chart_type,
    value_hit_rate,
)
from eval.prompts import PROMPTS

BASE = Path(__file__).resolve().parent
DEFAULT_ANNOTATIONS = BASE / "annotations.csv"
RESULTS_DIR = BASE / "results"

# Canned dry-run outputs: one free-form answer, one schema-valid JSON answer.
MOCK_A_TEXT = (
    "1. Chart Type: line chart. 2. Key trends: accuracy rises from 72.4 to "
    "93.8 across epochs. 3. Conclusion: the method converges faster than the baseline."
)
MOCK_B_JSON = (
    '```json\n{"chart_type": "line", "key_values": [{"label": "start", "value": 72.4},'
    ' {"label": "end", "value": 93.8}], "trend": "accuracy rises",'
    ' "conclusion": "faster convergence"}\n```'
)


def load_annotations(path: Path) -> list[dict]:
    """Read the annotation CSV; blank rows and missing images are skipped.

    utf-8-sig, not utf-8: the CSV is hand-edited in Excel, which writes a BOM
    that otherwise turns the first column name into "\ufeffid" and silently
    drops every row.

    Ground-truth protocol: once the CSV carries the labeled_by provenance
    column, only rows the annotator flipped to `human_verified` count.
    model_draft rows exist to be reviewed; scoring against an unreviewed
    draft measures agreement between two models, not chart understanding.
    CSVs predating the protocol (no labeled_by anywhere) are all-human by
    definition and load whole.
    """
    with open(path, newline="", encoding="utf-8-sig") as f:
        raw = list(csv.DictReader(f))
    labeled = [r for r in raw if r.get("id") and r.get("chart_type")]
    if any((r.get("labeled_by") or "").strip() for r in raw):
        kept = [r for r in labeled if r.get("labeled_by", "").strip() == "human_verified"]
        skipped = len(labeled) - len(kept)
        if skipped:
            print(
                f"note: {skipped} labeled-but-unverified row(s) excluded -- "
                "flip labeled_by to human_verified to include them"
            )
        return kept
    return labeled


def _split_values(field: str) -> list[float]:
    return extract_numbers(field or "")


def _from_prompt_a(raw: str) -> dict:
    """Metric view over a free-form answer: everything is one number soup."""
    return {
        "chart_type": normalize_chart_type(raw),
        "values": extract_numbers(raw),
    }


def _from_prompt_b(raw: str, obj: dict | None) -> dict:
    if obj is None:
        return {"chart_type": None, "values": []}
    kv = obj.get("key_values") or []
    values = []
    if isinstance(kv, list):
        for item in kv:
            if isinstance(item, dict):
                values.extend(extract_numbers(item.get("value")))
            else:
                values.extend(extract_numbers(item))
    values.extend(extract_numbers(obj.get("trend")))
    values.extend(extract_numbers(obj.get("conclusion")))
    return {"chart_type": normalize_chart_type(obj.get("chart_type")), "values": values}


async def _mock_call(image_path: str, prompt: str) -> dict:
    await asyncio.sleep(0)
    ok = prompt is PROMPTS["B"]
    return {"ok": True, "content": MOCK_B_JSON if ok else MOCK_A_TEXT, "error": None}


async def run(annotations_path: Path, prompt_keys: list[str], dry: bool) -> Path:
    from app.pipelines.response_guard import STATUS_FAILED, extract_json
    from app.pipelines.llm_client import analyze_chart_async

    rows = load_annotations(annotations_path)
    if not rows:
        raise SystemExit(
            f"No annotated rows in {annotations_path}. Fill chart_type/key_values "
            "columns first (annotate.py generates the template)."
        )

    model = _mock_call if dry else analyze_chart_async
    run_id = time.strftime("%Y%m%d-%H%M%S")
    raw_dir = RESULTS_DIR / f"raw_{run_id}"
    if not dry:
        raw_dir.mkdir(parents=True, exist_ok=True)

    per_prompt: dict[str, list[dict]] = {}
    for key in prompt_keys:
        prompt = PROMPTS[key]
        results = []
        for row in rows:
            res = await model(row["image"], prompt)
            raw = res.get("content") or ""
            if not dry:
                (raw_dir / f"{key}_{row['id']}.txt").write_text(raw, encoding="utf-8")

            truth_type = normalize_chart_type(row["chart_type"])
            truth_values = _split_values(row.get("key_values"))
            support = truth_values + _split_values(row.get("page_candidates"))

            parse_status = "n/a"
            if key == "B":
                obj, parse_status = extract_json(raw)
                view = _from_prompt_b(raw, obj if parse_status != STATUS_FAILED else None)
            else:
                view = _from_prompt_a(raw)

            results.append(
                {
                    "id": row["id"],
                    "type_correct": int(view["chart_type"] == truth_type)
                    if truth_type and view["chart_type"]
                    else 0,
                    "hit": value_hit_rate(truth_values, view["values"]),
                    "halluc": hallucination_rate(view["values"], support),
                    "parse_status": parse_status,
                }
            )
        per_prompt[key] = results

    table = render_table(per_prompt, dry)
    out = RESULTS_DIR / f"{run_id}.md"
    RESULTS_DIR.mkdir(parents=True, exist_ok=True)
    header = (
        f"# Eval run {run_id}\n\n"
        f"- annotations: {annotations_path.name}\n"
        f"- mode: {'DRY-RUN (mocked responses, no quota spent)' if dry else 'LIVE'}\n"
        f"- charts: {len(rows)}\n\n"
    )
    out.write_text(header + table, encoding="utf-8")
    print(table)
    print(f"\nsaved: {out}")
    return out


def render_table(per_prompt: dict[str, list[dict]], dry: bool) -> str:
    lines = [
        "| prompt | n | type acc | key-value hit | hallucination | parse fail |",
        "|---|---|---|---|---|---|",
    ]
    for key, results in per_prompt.items():
        n = len(results)
        tacc = sum(r["type_correct"] for r in results) / n if n else None
        hit = mean([r["hit"] for r in results])
        hal = mean([r["halluc"] for r in results])
        failed = sum(1 for r in results if r["parse_status"] == "failed")
        fmt = lambda v: "-" if v is None else f"{v:.1%}"
        lines.append(
            f"| {key} | {n} | {fmt(tacc)} | {fmt(hit)} | {fmt(hal)} | {failed}/{n} |"
        )
    lines.append("")
    lines.append(
        "> DRY-RUN numbers come from canned responses and measure pipeline "
        "correctness only." if dry else
        "> LIVE numbers reflect real model calls against Intern-S2."
    )
    return "\n".join(lines)


def main() -> None:
    ap = argparse.ArgumentParser(description="ScholarVision chart-analysis benchmark")
    ap.add_argument("--annotations", type=Path, default=DEFAULT_ANNOTATIONS)
    ap.add_argument("--prompts", default="A,B", help="comma list, e.g. A or A,B")
    ap.add_argument("--dry-run", action="store_true", help="mock model calls, zero quota")
    args = ap.parse_args()

    keys = [k.strip().upper() for k in args.prompts.split(",") if k.strip()]
    unknown = [k for k in keys if k not in PROMPTS]
    if unknown:
        raise SystemExit(f"unknown prompts: {unknown}")

    asyncio.run(run(args.annotations, keys, args.dry_run))


if __name__ == "__main__":
    main()

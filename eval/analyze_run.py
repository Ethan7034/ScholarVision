"""
Error analysis over a completed eval run -- turns raw_* archives + the
metrics code into a per-card audit table and confusion breakdowns.

Recomputes from the same eval.metrics functions the report used, so analysis
numbers can never drift from the headline table. Reads only; writes one
analysis markdown next to the run's report.

Usage:
    python -m eval.analyze_run                 # latest run
    python -m eval.analyze_run --run raw_YYYYmmdd-HHMMSS
"""

import argparse
import csv
import re
from collections import Counter, defaultdict
from pathlib import Path

from eval.metrics import (
    extract_numbers,
    hallucination_rate,
    normalize_chart_type,
    value_hit_rate,
)
from eval.prompts import PROMPTS  # noqa: F401  (import guard: prompts intact)
from app.pipelines.response_guard import STATUS_FAILED, extract_json

BASE = Path(__file__).resolve().parent
RESULTS = BASE / "results"
ANNOTATIONS = BASE / "annotations.csv"

RAW_NAME = re.compile(r"^([AB])_(.+)\.txt$")


def _support_set(row: dict) -> list[float]:
    gt = extract_numbers(row.get("key_values") or "")
    page = [float(x) for x in (row.get("page_candidates") or "").split("|") if x]
    return gt + page


def _view_a(raw: str) -> dict:
    return {"chart_type": normalize_chart_type(raw), "values": extract_numbers(raw)}


def _view_b(raw: str) -> dict:
    obj, status = extract_json(raw)
    if obj is None:
        return {"chart_type": None, "values": [], "parse": STATUS_FAILED}
    kv = obj.get("key_values") or []
    values: list[float] = []
    if isinstance(kv, list):
        for item in kv:
            values.extend(
                extract_numbers(item.get("value") if isinstance(item, dict) else item)
            )
    values.extend(extract_numbers(obj.get("trend")))
    values.extend(extract_numbers(obj.get("conclusion")))
    return {"chart_type": normalize_chart_type(obj.get("chart_type")), "values": values, "parse": status}


def analyze(raw_dir: Path, out_md: Path) -> None:
    truth = {
        r["id"]: r
        for r in csv.DictReader(open(ANNOTATIONS, encoding="utf-8-sig"))
        if (r.get("labeled_by") or "").strip() == "human_verified"
    }

    per: dict[str, dict[str, dict]] = {"A": defaultdict(dict), "B": defaultdict(dict)}
    for f in sorted(raw_dir.glob("*.txt")):
        m = RAW_NAME.match(f.name)
        if not m:
            continue
        key, card_id = m.group(1), m.group(2)
        if card_id not in truth:
            continue
        raw = f.read_text(encoding="utf-8", errors="replace")
        per[key][card_id] = _view_a(raw) if key == "A" else _view_b(raw)

    lines = [f"# Error analysis -- {raw_dir.name}", ""]

    # ---- per-card audit table ----
    lines += [
        "## Per-card audit",
        "",
        "| card | true | A-pred | A-hit | A-hal | B-pred | B-hit | B-hal | B-parse |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    fmt = lambda v: "-" if v is None else f"{v:.0%}"
    confusions: Counter = Counter()
    confusions_b: Counter = Counter()
    by_type: dict[str, dict[str, list]] = defaultdict(lambda: {"a_hit": [], "b_hit": [], "a_hal": [], "b_hal": [], "a_t": [], "b_t": []})

    for cid, row in sorted(truth.items()):
        ttype = normalize_chart_type(row["chart_type"]) or row["chart_type"]
        support = _support_set(row)
        expected = extract_numbers(row.get("key_values") or "")
        a, b = per["A"].get(cid), per["B"].get(cid)
        cells = []
        if a:
            ah = value_hit_rate(expected, a["values"])
            ahl = hallucination_rate(a["values"], support)
            at_ok = 1 if (a["chart_type"] == ttype) else (0 if a["chart_type"] else None)
            by_type[ttype]["a_hit"].append(ah)
            by_type[ttype]["a_hal"].append(ahl)
            by_type[ttype]["a_t"].append(at_ok)
            if a["chart_type"] and a["chart_type"] != ttype:
                confusions[(ttype, a["chart_type"])] += 1
            cells = [fmt(ah), fmt(ahl), a["chart_type"] or "-"]
        else:
            cells = ["-", "-", "-"]
        if b:
            bh = value_hit_rate(expected, b["values"])
            bhl = hallucination_rate(b["values"], support)
            bt_ok = 1 if (b["chart_type"] == ttype) else (0 if b["chart_type"] else None)
            by_type[ttype]["b_hit"].append(bh)
            by_type[ttype]["b_hal"].append(bhl)
            by_type[ttype]["b_t"].append(bt_ok)
            if b["chart_type"] and b["chart_type"] != ttype:
                confusions_b[(ttype, b["chart_type"])] += 1
            cells += [fmt(bh), fmt(bhl), b["chart_type"] or "-", b.get("parse", "n/a")]
        else:
            cells += ["-", "-", "-", "-"]
        lines.append(f"| {cid[-15:]} | {ttype} | {cells[2]} | {cells[0]} | {cells[1]} | {cells[5]} | {cells[3]} | {cells[4]} | {cells[6]} |")

    # ---- per-type breakdown ----
    def mean(xs):
        vals = [x for x in xs if x is not None]
        return sum(vals) / len(vals) if vals else None

    lines += ["", "## By chart type", "", "| type | n | A type-acc | B type-acc | A hit | B hit | A hal | B hal |", "|---|---|---|---|---|---|---|---|"]
    for t, d in sorted(by_type.items()):
        def acc(key):
            vals = [x for x in d[key] if x is not None]
            return f"{sum(vals)/len(vals):.0%}" if vals else "-"
        lines.append(
            f"| {t} | {len(d['a_t'])} | {acc('a_t')} | {acc('b_t')} | "
            f"{'-' if mean(d['a_hit']) is None else format(mean(d['a_hit']), '.0%')} | "
            f"{'-' if mean(d['b_hit']) is None else format(mean(d['b_hit']), '.0%')} | "
            f"{'-' if mean(d['a_hal']) is None else format(mean(d['a_hal']), '.0%')} | "
            f"{'-' if mean(d['b_hal']) is None else format(mean(d['b_hal']), '.0%')} |"
        )

    # ---- confusion pairs ----
    def conf_lines(name, conf):
        out = ["", f"## Top confusions ({name})", ""]
        if not conf:
            out.append("(none)")
        for (t, p), n in conf.most_common(8):
            out.append(f"- true `{t}` -> answered `{p}` x{n}")
        return out

    lines += conf_lines("A", confusions) + conf_lines("B", confusions_b)

    # ---- protocol notes ----
    na_a = sum(1 for cid in truth if cid in per["A"] and hallucination_rate(per["A"][cid]["values"], _support_set(truth[cid])) is None)
    na_b = sum(1 for cid in truth if cid in per["B"] and hallucination_rate(per["B"][cid]["values"], _support_set(truth[cid])) is None)
    parse_fail = sum(1 for cid in per["B"] if per["B"][cid].get("parse") == STATUS_FAILED)
    lines += [
        "",
        "## Protocol counts",
        "",
        f"- hallucination N/A (no material numbers / no support): A {na_a}, B {na_b} of {len(truth)}",
        f"- JSON parse failures (B): {parse_fail} of {len(per['B'])}",
        f"- cards scored: A {len(per['A'])}, B {len(per['B'])}, verified-truth {len(truth)}",
    ]

    out_md.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print("analysis saved:", out_md)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", default=None, help="raw_* dir name; default latest")
    args = ap.parse_args()
    if args.run:
        raw_dir = RESULTS / args.run
        run_tag = args.run.removeprefix("raw_")
    else:
        dirs = sorted(RESULTS.glob("raw_*"), key=lambda p: p.name)
        if not dirs:
            raise SystemExit("no raw_* archives under eval/results")
        raw_dir = dirs[-1]
        run_tag = raw_dir.name.removeprefix("raw_")
    analyze(raw_dir, RESULTS / f"analysis_{run_tag}.md")


if __name__ == "__main__":
    main()

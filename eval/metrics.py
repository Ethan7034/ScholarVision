"""
Metrics for chart-analysis evaluation.

Three metrics, computed per prompt and aggregated:

  1. chart_type_accuracy -- exact match after normalizing to a fixed label
     set. Cheap and unambiguous.
  2. key_value_hit_rate  -- fraction of human-annotated values the model
     recovered within a 2% relative tolerance.
  3. hallucination_rate  -- fraction of numbers the model asserted that are
     supported by nothing. Support set = annotated ground truth unioned with
     the numeric tokens present in the image's own PDF text layer, captured
     once at annotation time. That text-layer proxy avoids needing an OCR
     stack while staying far stricter than comparing against full-document
     text.

Every model response is also classified clean / repaired / failed by the
response guard, so JSON parse failure is a reported metric rather than a
silently dropped row.
"""

import re

# Fixed label vocabulary shared by annotation and evaluation.
CHART_TYPES = [
    "bar", "line", "scatter", "pie", "heatmap", "schematic", "table", "other",
]

_NUM = re.compile(r"-?\d+(?:[,.]\d+)*(?:[eE][-+]?\d+)?%?")


def normalize_chart_type(label: object) -> str | None:
    """Map free-form model wording onto the fixed label set."""
    if not label:
        return None
    text = str(label).strip().lower()
    if text in CHART_TYPES:
        return text
    # substring pass, ordered so "line" wins over "other"-style fallbacks
    for known in ("bar", "line", "scatter", "pie", "heatmap", "table", "schematic"):
        if known in text:
            return known
    if any(k in text for k in ("diagram", "architecture", "framework", "illustration")):
        return "schematic"
    return None


def extract_numbers(text: object) -> list[float]:
    """Parse every numeric token in a string or nested structure."""
    if text is None:
        return []
    if isinstance(text, bool):
        return []
    if isinstance(text, (int, float)):
        return [float(text)]
    if isinstance(text, dict):
        return [n for v in text.values() for n in extract_numbers(v)]
    if isinstance(text, (list, tuple)):
        return [n for v in text for n in extract_numbers(v)]

    out: list[float] = []
    for token in _NUM.findall(str(text)):
        cleaned = token.replace(",", "").rstrip("%")
        try:
            value = float(cleaned)
        except ValueError:
            continue
        out.append(value / 100.0 if token.endswith("%") else value)
    return out


def _close(a: float, b: float, rel_tol: float) -> bool:
    if a == b:
        return True
    if abs(a - b) <= 1e-9 and abs(b) <= 1e-9:
        return True
    return abs(a - b) <= rel_tol * max(abs(a), abs(b))


def value_hit_rate(expected: list[float], produced: list[float], rel_tol: float = 0.02) -> float | None:
    """Fraction of ground-truth values recovered within rel_tol; None if N/A."""
    if not expected:
        return None
    hits = sum(
        1 for exp in expected if any(_close(exp, got, rel_tol) for got in produced)
    )
    return hits / len(expected)


def hallucination_rate(
    produced: list[float], support: list[float], rel_tol: float = 0.02
) -> float | None:
    """Fraction of asserted numbers absent from the support set; None if N/A.

    Small integers (<=10) are ignored on both sides: they are almost always
    structural tokens (section numbers, counts) rather than chart readings,
    and counting them would punish formatting noise instead of hallucination.

    Protocol revision 2026-11-22 (smoke run): when the support set holds no
    material number there is nothing to measure against, and scoring anyway
    would report 100% hallucination for rows whose support simply was never
    captured (photo/UI cards, or charts whose values live inside the image
    and thus outside the PDF text layer). Unassessable rows now report N/A
    instead of a fabricated worst-case score.
    """
    material = [n for n in produced if abs(n) > 10]
    if not material:
        return None
    supported = [n for n in support if abs(n) > 10]
    if not supported:
        return None
    unsupported = sum(
        1 for n in material if not any(_close(n, s, rel_tol) for s in supported)
    )
    return unsupported / len(material)


def mean(values: list[float | None]) -> float | None:
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None

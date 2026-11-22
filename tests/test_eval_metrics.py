"""Unit tests for eval/metrics -- pure functions, zero model calls.

Covers the two findings from the 2026-11-22 smoke run (3 human-verified
`other` cards, 6 live Intern-S2 calls):
  * Prompt A scores 0% type accuracy because free-form answers describe the
    image ("Synthetic 3D Environment / Robotics Simulation Scene") instead of
    naming a label -> normalize must return None, not guess. The structured
    Prompt B is what maps back to the label vocabulary. That contrast is a
    benchmark result, so the normalizer's refusal behavior is locked here.
  * Hallucination reported 100% purely because the PDF text-layer support set
    was empty (chart values live inside the image, not the text layer). An
    empty support set is now unassessable (None), not a fabricated worst case.
"""

from eval.metrics import (
    hallucination_rate,
    mean,
    normalize_chart_type,
    value_hit_rate,
)


def test_normalize_exact_labels_pass_through():
    for lab in ("bar", "line", "scatter", "pie", "heatmap", "table", "other"):
        assert normalize_chart_type(lab) == lab


def test_normalize_substrings_and_diagram_words():
    assert normalize_chart_type("Bar Chart") == "bar"
    assert normalize_chart_type("a line plot over time") == "line"
    assert normalize_chart_type("system architecture diagram") == "schematic"
    assert normalize_chart_type("stacked bar chart") == "bar"


def test_normalize_refuses_descriptive_prose():
    # the smoke-run finding: a vivid description of a photo names no label
    assert normalize_chart_type("Synthetic 3D Environment") is None
    assert normalize_chart_type("Robotics Simulation Scene") is None
    assert normalize_chart_type("") is None
    assert normalize_chart_type(None) is None


def test_value_hit_rate_tolerance_and_na():
    assert value_hit_rate([], [42.0]) is None            # no ground truth -> N/A
    assert value_hit_rate([42.0], [42.5]) == 1.0         # within 2%
    assert value_hit_rate([42.0], [100.0]) == 0.0
    assert value_hit_rate([42.0, 90.0], [42.0]) == 0.5   # half recovered


def test_hallucination_empty_support_is_unassessable():
    # smoke-run fix: a real number asserted but nothing to measure against
    assert hallucination_rate([98.4, 353.0], []) is None
    # support set that only holds structural integers is still "no material"
    assert hallucination_rate([98.4, 353.0], [1.0, 4.0, 9.0]) is None


def test_hallucination_scores_when_support_has_material_numbers():
    # 98.4 supported, 353.0 not -> half unsupported
    assert hallucination_rate([98.4, 353.0], [98.4, 500.0]) == 0.5
    assert hallucination_rate([98.4, 353.0], [98.4, 353.0]) == 0.0
    assert hallucination_rate([98.4, 353.0], [111.1, 222.2]) == 1.0


def test_hallucination_ignores_structural_small_integers():
    # every asserted value <=10 -> nothing material to judge
    assert hallucination_rate([1.0, 4.0, 9.0], [98.4]) is None


def test_mean_filters_na():
    assert mean([None, None]) is None
    assert mean([0.0, None, 1.0]) == 0.5
    assert mean([]) is None

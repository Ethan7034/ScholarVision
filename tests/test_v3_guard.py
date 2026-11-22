"""
Response-guard unit tests (v3.0).

The guard decides how every Prompt-B answer is graded (clean / repaired /
failed), and parse-failure rate is itself a reported metric -- so its edge
cases are part of the evaluation protocol, not incidental parsing code.
Pure unit tests: no model, no DB, no quota.
"""

import pytest

from app.pipelines.response_guard import (
    STATUS_CLEAN,
    STATUS_FAILED,
    STATUS_REPAIRED,
    extract_json,
)


def test_pure_json_dict_is_clean():
    obj, status = extract_json('{"chart_type": "line", "confidence": 0.9}')
    assert status == STATUS_CLEAN
    assert obj["chart_type"] == "line"


def test_fenced_json_block_is_clean():
    raw = 'Here you go:\n```json\n{"chart_type": "bar", "key_values": [{"label": "Q1", "value": 42.0}]}\n```\nDone.'
    obj, status = extract_json(raw)
    assert status == STATUS_CLEAN
    assert obj["key_values"][0]["value"] == 42.0


def test_fenced_block_without_json_tag_is_clean():
    obj, status = extract_json('```\n{"a": [1, 2, 3]}\n```')
    assert status == STATUS_CLEAN
    assert obj == {"a": [1, 2, 3]}


def test_json_array_root_is_clean():
    obj, status = extract_json('[{"x": 1}, {"x": 2}]')
    assert status == STATUS_CLEAN
    assert len(obj) == 2


def test_trailing_comma_is_repaired():
    obj, status = extract_json('{"chart_type": "pie", "key_values": [1.0, 2.0,],}')
    assert status == STATUS_REPAIRED
    assert obj["chart_type"] == "pie"


def test_truncated_object_is_repaired():
    # model stopped mid-stream: missing the closing ] and }
    raw = '{"chart_type": "bar", "key_values": [{"label": "Q1", "value": 42.0}, {"label": "Q2", "value": 17.5}'
    obj, status = extract_json(raw)
    assert status == STATUS_REPAIRED
    assert obj["chart_type"] == "bar"
    assert len(obj["key_values"]) == 2


def test_unclosed_fence_with_truncated_json_is_repaired():
    raw = (
        '```json\n{"chart_type": "bar", "key_values": '
        '[{"label": "Q1", "value": 42.0}, {"label": "Q2", "value": 17.5}\n```'
    )
    obj, status = extract_json(raw)
    assert status == STATUS_REPAIRED
    assert obj["key_values"][0]["value"] == 42.0


def test_bare_scalar_json_is_failed():
    # a lone number is valid JSON but not a container -> not usable output
    obj, status = extract_json("5")
    assert obj is None and status == STATUS_FAILED


def test_prose_only_is_failed():
    obj, status = extract_json("I cannot find any chart in this image at all.")
    assert obj is None and status == STATUS_FAILED


def test_empty_and_whitespace_are_failed():
    assert extract_json("") == (None, STATUS_FAILED)
    assert extract_json("   \n\t ") == (None, STATUS_FAILED)


def test_garbage_braces_without_structure_is_failed():
    obj, status = extract_json("random words { ][ } more words")
    # whatever the repairer returns, it must not be presented as usable data
    assert status == STATUS_FAILED or obj in (None, {}, [])


def test_unicode_values_survive_roundtrip():
    obj, status = extract_json('{"trend": "准确率从 72.4 上升到 93.8", "unit": "%"}')
    assert status == STATUS_CLEAN
    assert "72.4" in obj["trend"]


@pytest.mark.parametrize("bad", [None, 123, {"already": "a dict"}])
def test_non_string_input_never_raises(bad):
    # callers pass model output verbatim; the guard must degrade, not explode
    obj, status = extract_json(bad)
    assert status in (STATUS_CLEAN, STATUS_REPAIRED, STATUS_FAILED)

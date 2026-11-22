"""
Structured-output guard for LLM responses.

The Intern-S2 API does not support response_format/json_mode, so anywhere we
need machine-readable output we prompt for a fenced JSON block and parse it
defensively: direct parse -> fence stripping -> json_repair salvage.

Callers get an explicit status instead of a silent exception, which lets the
evaluation harness report "parse failure rate" as a first-class metric rather
than quietly dropping rows.
"""

import json
import re

from json_repair import repair_json

_FENCE = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL | re.IGNORECASE)

# status values: "clean" (valid JSON as-is), "repaired" (salvaged by
# json_repair), "failed" (nothing parseable)
STATUS_CLEAN = "clean"
STATUS_REPAIRED = "repaired"
STATUS_FAILED = "failed"


def _try_loads(text: str):
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, (dict, list)) else None
    except (ValueError, TypeError):
        return None


def extract_json(raw: str) -> tuple[object | None, str]:
    """Best-effort JSON extraction from a free-form model response.

    Returns (obj, status). obj is a dict/list or None; status is one of
    clean / repaired / failed.
    """
    if not isinstance(raw, str) or not raw.strip():
        # model output is passed verbatim; anything non-string degrades to
        # failed instead of raising at the call site
        return None, STATUS_FAILED

    # 1. Response is already pure JSON.
    obj = _try_loads(raw)
    if obj is not None:
        return obj, STATUS_CLEAN

    # 2. Strip a ```json ... ``` fence (or any fence block) and retry.
    match = _FENCE.search(raw)
    candidate = match.group(1) if match else raw
    obj = _try_loads(candidate)
    if obj is not None:
        return obj, STATUS_CLEAN

    # 3. Salvage broken JSON (trailing commas, truncation, stray prose).
    try:
        repaired = repair_json(candidate, return_objects=True)
    except Exception:
        return None, STATUS_FAILED
    if isinstance(repaired, (dict, list)) and repaired:
        return repaired, STATUS_REPAIRED
    return None, STATUS_FAILED

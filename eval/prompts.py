"""
A/B evaluation prompts for chart analysis.

PROMPT_A is the production default (imported, not copied, so the benchmark
always evaluates what actually ships). PROMPT_B is the structured variant:
same task, but the answer must be one JSON object, which unlocks exact
metric extraction instead of prose parsing.

The online pipeline is untouched: orchestrate_analysis_async already accepts
a prompt parameter, so run_eval injects these directly.
"""

from app.pipelines.llm_client import DEFAULT_PROMPT

PROMPT_A = DEFAULT_PROMPT

PROMPT_B = """You are an academic AI analyzing a scientific chart.

Respond with EXACTLY one JSON object and nothing else (no prose, no markdown
fence). Schema:
{
  "chart_type": one of ["bar", "line", "scatter", "pie", "heatmap", "schematic", "table", "other"],
  "key_values": [{"label": "<series or axis label>", "value": <number>}],  // at most 5, most salient
  "trend": "<one sentence on the dominant trend>",
  "conclusion": "<one sentence academic takeaway>"
}

Rules:
- Every number in key_values must be readable from the chart itself; never
  invent or extrapolate a value you cannot locate on an axis or label.
- Use the smallest faithful set: 2-4 entries beat 5 guessed ones.
"""

PROMPTS = {"A": PROMPT_A, "B": PROMPT_B}

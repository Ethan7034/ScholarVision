"""Evaluation harness for VLM chart analysis (offline, quota-aware).

Reproducible A/B benchmark: a small set of human-annotated charts from the
arXiv corpus is analyzed under two prompts, and three metrics -- chart-type
accuracy, key-value hit rate, hallucination rate -- are reported as a
markdown table. The harness calls the model directly and never touches the
online cache, history, or job pipeline.
"""

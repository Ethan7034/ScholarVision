[![Python](https://img.shields.io/badge/Python-3.10+-3776AB?style=flat-square&logo=python&logoColor=white)](https://www.python.org/)
[![FastAPI](https://img.shields.io/badge/FastAPI-0.100+-009688?style=flat-square&logo=fastapi&logoColor=white)](https://fastapi.tiangolo.com/)
[![Redis](https://img.shields.io/badge/Cache-Redis_B5312C?style=flat-square&logo=redis&logoColor=white)](https://redis.io/)
[![VLM](https://img.shields.io/badge/VLM-Intern--S2-FF6F00?style=flat-square)]()
[![arXiv](https://img.shields.io/badge/Data_Source-arXiv-B31B1B?style=flat-square&logo=arxiv&logoColor=white)](https://arxiv.org/)

# 🏛️ Scholar Vision v3.0

**An Agentic Multimodal Academic Pipeline.**

Upload an academic PDF → PyMuPDF extracts embedded charts → a Vision-Language Model
analyzes every chart concurrently → structured Markdown insights, served through a
session-guarded FastAPI gateway with Redis-backed caching and a standalone worker.
v3.0 adds the research core: a **cross-paper knowledge base** (BM25 + vector hybrid
retrieval with cited answers) and a **reproducible chart-analysis benchmark**
with human-annotated ground truth and hallucination accounting.

> ## 📐 Architecture honesty note
> Earlier drafts described an aspirational 8-tier microservices stack (LangChain,
> RabbitMQ, PostgreSQL/MongoDB, WAF…). This README documents **what the code actually
> does today**, with a separate "Roadmap" for the rest.

## 🏗️ System Architecture (as implemented)

| Layer | Module | What actually runs |
|---|---|---|
| 1. Presentation | `frontend/index.html`, `frontend/dashboard.html` | Single-page Web UI (Tailwind, inlined script) + protected history page |
| 2. Gateway / Security | `app/core/gateway.py`, `app/core/security.py` | ASGI middleware: unauthenticated page requests → **302** back to `/?auth=required&next=…`; API requests → **401 JSON**. JWT in **httpOnly** cookie, server-side revocation list on logout |
| 3. Business Logic | `app/main.py`, `app/routers/*` | FastAPI + full asyncio path (`httpx.AsyncClient`); no blocking calls on the event loop |
| 4. Orchestration | `app/services/agent.py` | Deterministic plan: parse → fan-out per chart (bounded concurrency) → aggregate Markdown |
| 5. AI Processing | `app/pipelines/llm_client.py` | Intern-S2 VLM for charts, semaphore-limited (`MAX_CONCURRENT_ANALYSIS`) |
| 6. Parsing | `app/pipelines/parser.py` | PyMuPDF in a worker thread; xref dedup; 0-byte image guard; per-job output isolation |
| 7. Data & Cache | `app/core/store.py`, `app/models/database.py` | **Redis**: analysis/search cache + job state + token revocation + **reliable job queue** + **user quotas & circuit breaker** (auto-degrades to in-process memory if Redis is absent); **SQLite (WAL)** via SQLAlchemy |
| 7b. Knowledge Base | `app/services/kb.py`, `kb_schema.py`, `embeddings.py` | Ingest: sha256 identity → pymupdf4llm markdown → section-aware chunks → embeddings (OpenAI-compatible endpoint, e.g. bge-m3) → SQLite rows + **FTS5** index via triggers. Retrieve: BM25 + cosine (numpy over float32 BLOBs) fused by **RRF**; embedding-provider drift refuses instead of mixing vector spaces; no embeddings configured → honest `fts_only` degradation flag |
| 8. Deployment | `Dockerfile`, `docker-compose.yml`, `worker.py`, `start_server.bat`, `connection_guardian.py` | Three compose services (api / redis / worker); local: cloudflared tunnel + watchdog; **worker runs analyses in its own process** |

## 🔬 v3.0 research core: benchmark + knowledge base

### Chart-analysis benchmark (`eval/`, zero-quota by design)

The question this project actually asks: **how reliable is VLM chart analysis?**
Answered with measurable metrics, not vibes:

- `eval/annotate.py` — harvests candidate figures from `eval/corpus/` (size/aspect
  filters, one per page), pre-fills machine ground truth: numeric tokens from each
  figure's own **PDF text layer** (page_candidates) and caption text. A human fills
  only chart_type / key_values / conclusion (~5 min/chart, budget-capped at 25).
- `eval/prompts.py` — A/B variants: free-form vs strict-JSON schema.
- `app/pipelines/response_guard.py` — tolerant JSON recovery (whitespace repair →
  brace-window extraction → key-value salvage); every model answer is graded
  clean / repaired / failed, so parse failure is a **reported metric**, not a
  dropped row.
- `eval/metrics.py` — chart_type accuracy (normalized label set); key-value hit rate
  (2 % relative tolerance); **hallucination rate** = asserted numbers (>10, structural
  integers excluded) absent from the support set (ground truth ∪ page text layer).
- `eval/run_eval.py` — A/B batch runner; `--dry-run` pipes canned responses through
  the entire pipeline (zero quota) and refuses to run against an unannotated
  template, so benchmark numbers can never be accidental. Raw responses archived
  per run for audit.

Status: corpus built (11 arXiv papers), 25 chart cards generated, annotation
template ready — **the metrics table in this README will only be filled after
human annotation + a live A/B run**, not before.

### Cross-paper KB (`POST /api/ask`)

Uploads that pass analysis are archived under `kb_archive/` and reindexed by
`scripts/reindex.py` (worker-safe, incremental by sha256). Ask any question:
top chunks are retrieved, Intern-S2 answers **under 250 words with [n] citations**,
the UI renders collapsible source cards (title · section · page) so every claim is
auditable. Empty corpus → 409 refusal, upstream saturation → 503 via circuit
breaker; a hallucinated no-source answer is the one outcome the design refuses.

### Quota & circuit breaker (`app/core/limiter.py`)

Fixed-window per-user quotas (`/api/ask`: 60/h, `/api/analyze`: 30/h — counted
*after* the cache short-circuit, so cached uploads cost nothing) answer 429 with
Retry-After. One upstream 429/5xx opens a global 60 s breaker: concurrent users
fast-fail 503 instead of hammering a saturated shared quota. The scarcest resource
in this project is the model's quota; the design treats it that way.

## ⚙️ v2.1: the standalone worker (dual-mode execution)

`POST /api/analyze` no longer executes inside the API process when Redis is up:

```
API process                        worker process (python worker.py)
──────────                         ─────────────────────────────────
auth → md5 → cache hit? ──yes──►  instant 202, 0 model calls
        └─ miss ─► LPUSH sv:queue:analyze ──► BRPOPLPUSH → execute
                   (job stays "queued")        (running → progress → completed)
                                               result → Redis cache + paper_history
                                               LREM ack only on normal finish
```

Reliability semantics (BRPOPLPUSH pattern):
- Pop moves the payload into `sv:queue:processing`; it is acked (LREM) only when the
  job finishes normally (including business-level failures, whose reasons are stored
  in the job record). A crash mid-analysis leaves the payload in `processing`.
- On startup the worker runs `reclaim_processing()`, moving stranded payloads back to
  the main queue. Analyses are idempotent — a re-run costs a little API quota, nothing else.
- `WORKER_CONCURRENCY` (default 2) bounds how many PDFs one worker handles at once;
  a semaphore is acquired **before** popping, so popped jobs never sit unpersisted in
  process memory.

Fallback (the reason your box needs no Redis to develop): if Redis is unreachable,
`submit_analysis_task` runs the job in-process (v2.0 behavior) and `worker.py`
exits with a clear message + non-zero code. `GET /api/health` reports which mode
is live: `queue.enabled` / `queue.pending`.

## 🚀 Quickstart

### Option A — local, no Redis required
```bash
pip install -r requirements.txt
cp .env.example .env         # fill INTERN_API_KEY, SECRET_KEY
python -m uvicorn app.main:app --reload --port 8000
```

### Option B — local, with Redis queue + worker
```bash
docker compose up -d redis   # or any reachable redis://
python -m uvicorn app.main:app --port 8000
python worker.py             # separate window; CTRL+C drains gracefully
```

### Option C — full stack via Docker
```bash
docker compose up --build    # api :8000 + redis + worker, shared volumes for uploads/ & images/
```

### Option D — your daily Windows setup
```bash
start_server.bat   # port-scoped cleanup → API window → (if :6379 alive) worker window
                   # → cloudflared tunnel → connection_guardian watchdog
start_worker.bat   # (re)start just the worker after Redis comes up
```

## 🔌 API Surface

| Endpoint | Auth | Purpose |
|---|---|---|
| `POST /auth/register` | public | create account (bcrypt hash) |
| `POST /auth/login` | public | set httpOnly `sv_session` JWT cookie |
| `POST /auth/logout` | session | clear cookie **and** revoke jti |
| `GET /auth/me` | session | whoami (401 → UI pops SYSTEM_AUTH modal) |
| `GET /api/health` | public | liveness + storage backend + queue mode/depth |
| `POST /api/analyze` | session | 202 `{job_id}` — or instant result if md5 cached (quota counted only on miss) |
| `GET /api/tasks/{job_id}` | session | queued / running `{done,total}` / completed / failed |
| `GET /api/history` | session | current user's past analyses |
| `GET /api/search?keyword=` | session | arXiv search, 10-min Redis cache |
| `POST /api/ask {question}` | session | cross-paper RAG answer with `[n]` citations + source cards; 409 empty corpus, 429 quota, 503 breaker/timeout |
| `GET /` | public | main SPA |
| `GET /dashboard` | session | history page — **the 302-redirect demo target** |

Quotas: `/api/ask` 60/h and `/api/analyze` 30/h per user (fixed window, Redis-backed,
in-process fallback). Upstream 429/5xx trips a 60 s global circuit breaker.

## ✅ What's verified (pytest 53/53 + live server)

- Session/gateway (v2.0): 302/401 split, tampered-token rejection, full lifecycle
  incl. post-logout server-side revocation, async job progress, cache short-circuit,
  path-traversal-safe uploads
- Live server run: 2.2 MB / 10-page PDF → **3/3 charts analyzed**, real progress,
  identical re-upload served from cache in **0.02 s**; `/api/health` p95 **5 ms**
  during a full analysis (v1.0 would have frozen every user for up to 420 s)
- Queue dual-mode (v2.1): enqueue path leaves job `queued` with no in-process task;
  consumption completes + acks + cleans temp files; push failure falls back to
  in-process execution without a 500; progress persists via the job record (the only
  channel that survives cross-process); BRPOPLPUSH/LREM/RPOPLPUSH command semantics
  exercised against an in-memory Redis-protocol implementation
- KB/RAG (v3.0): FTS5 trigger-indexed BM25 on a seeded corpus, RRF fusion ordering,
  hostile-query FTS sanitization, cosine arm ranking + explicit dimension-drift
  refusal, /api/ask citation formatting + source metadata, 409 empty-corpus and
  504/503 mappings — all with the model call stubbed (zero quota). End-to-end
  embedding calls (SiliconFlow bge-m3) and live-answer quality are **not yet
  exercised** on this box (no EMBED_API_KEY configured; retrieval degrades to
  fts_only and says so).
- Benchmark pipeline (v3.0): pilot corpus audited and rejected (22/25
  schematics -- recorded honestly in the protocol section); vector-region
  chart discovery re-audited visually over contact sheets; 49-card fully
  human-verified set scored by a **live 98-call A/B run** (headline: schema
  constraint triples type accuracy, 18.4 % → 65.3 %); response guard tested
  on whitespace/brace-truncation/key-salvage cases; metric definitions locked
  by unit tests including both smoke-run findings.
- Not yet exercised: a long run against a **real** Redis server + worker process
  (this box had no reachable Redis; the compose file is the intended environment)

## 🗺️ Roadmap (documented honestly, not implemented)

- ~~Independent worker processes~~ ✅ shipped in v2.0 (reliable Redis list queue;
  arq/Celery remains an option if you outgrow this)
- ~~Rate limiting~~ ✅ per-user fixed-window quotas + upstream circuit breaker
  (`app/core/limiter.py`, exercised live by the 98-call eval batch); WAF-style
  request filtering at the edge remains open
- PostgreSQL migration for multi-instance deployments (worker + API need shared
  filesystem today — see compose volumes)
- LangChain-style autonomous planning — orchestration is still a fixed pipeline
- Semantic Scholar ingestion

## 🧪 Evaluation protocol (FURP-facing summary)

**Research question.** Can a general-purpose VLM (Intern-S2) read scientific
figures accurately enough for literature triage, and does an output schema
affect reliability?

**Design.** Two-stage construction. A first pilot (largest-embedded-image
harvest, 25 cards) was audited and rejected -- 22/25 cards were schematics or
photos, because method-paper rasters are dominated by architecture diagrams
and result charts are vector graphics the raster extractor could not see. The
rebuild scores papers by empirical-marker density, discovers vector plot
regions by clustering drawing primitives with a chart-evidence gate (axis
spines, numeric tick labels, low placed-bitmap coverage), and renders those
regions at ~180 dpi. Final set: 49 cards, every row human-annotated
(`labeled_by=human_verified`; model drafts are never scored --
`run_eval` refuses unverified rows). 27 photo/UI cards stay as negative
distractors, excluded from quantitative aggregates by the protocol itself.
Two prompt conditions: **A** free-form vs **B** strict JSON schema. Ground
truth = chart type + human key values + conclusion; each card also carries
its page's text-layer numeric tokens as hallucination support. Pairwise
comparisons at 2 % tolerance; structural integers (<=10) excluded.

**Metrics.** chart-type accuracy · key-value hit rate · hallucination rate ·
JSON parse-failure rate (clean/repaired/failed grading).

**Controls.** `--dry-run` validates the pipeline with canned responses and
refuses unannotated templates — reported numbers can only come from a live
annotated run. Raw model outputs are archived per run (`eval/results/raw_*`)
for audit and error analysis.

**Results.** Live A/B batch, 2026-11-22: 98 real Intern-S2 calls over all 49
human-verified cards (run `raw_20261122-212807`; zero rate-limit trips;
per-card audit in `eval/results/analysis_20261122-212807.md`).

| prompt | type acc | key-value hit | hallucination | JSON parse failures |
|---|---|---|---|---|
| A free-form | 18.4 % | 73.3 % | 48.7 % | n/a |
| B strict JSON | 65.3 % | 48.6 % | 65.0 % | 1/49 |

**Headline finding (n=49): schema constraint triples chart-type accuracy.**
The error breakdown shows the mechanism: free-form answers never volunteer
"other" for a photo/UI card -- 17/27 distractor cards were force-fit to `bar`
-- while the JSON enum makes declaring "not a chart" an available choice.
Type gains concentrate exactly on `other`/`scatter`/`schematic` cards, and
B's only parse failure lands on an image-derived card.

Directional signal for follow-up work: on the small subset carrying verified
key values, free-form extraction recovered more numbers (73.3 % vs 48.6 %),
concentrated in table/bar cards -- consistent with schema pressure trading
verbosity for format safety. The denominator is small; it is logged as the
next annotation target, not a conclusion. Hallucination accounting reports
N/A (not a worst-case score) whenever a card has no material asserted number
or no support set -- 23/49 rows under A, 25/49 under B.

## 🛠️ Tech Stack
Python 3.10+ · FastAPI · asyncio · httpx · PyMuPDF · Pillow · SQLAlchemy · passlib/bcrypt ·
python-jose · Redis (queue + cache, optional-fallback) · arxiv · Docker · Cloudflare Tunnel

---
*Built by Ethan GU (NOTECH / UNNC CS). Foundation patterns migrated from News-Retriever V2.0.*

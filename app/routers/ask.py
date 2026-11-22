"""
Cross-paper question answering (v3.0).

POST /api/ask {question} -> hybrid KB retrieval (kb.search) -> Intern-S2
generates an answer citing [1]..[n] chunk references -> {answer, chunks,
degraded}. Sources travel back with title/section/page so the UI (and any
reader) can audit where each claim came from.

Design notes
  - Synchronous request/response by design: retrieval is milliseconds and the
    answer needs one model call, so the job-queue machinery would add latency
    and state without buying anything. Guarded by ASK_VLM_TIMEOUT -> 504.
  - Citation discipline lives in the prompt; the response guard tolerates
    messy JSON but the answer itself is returned as free text -- over-
    structuring a prose task degrades quality more than it helps parsing.
  - Empty corpus and degraded retrieval are surfaced honestly in the
    response (degraded flag / 409 refusal), never papered over with a
    model hallucination.
"""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.core.config import settings
from app.core.limiter import ask_gate, breaker
from app.core.logging import logger
from app.core.security import get_current_user
from app.services import kb
from app.pipelines.llm_client import chat_completion

router = APIRouter()

ASK_PROMPT = """You are a research assistant answering from retrieved paper excerpts.

Rules:
- Use ONLY the numbered excerpts below. If they cannot answer the question, say so plainly.
- Cite every factual claim with its excerpt number, e.g. [1], [2][3].
- Keep the answer under 250 words, in the question's language.

Excerpts:
{context}

Question: {question}
"""


class AskRequest(BaseModel):
    question: str = Field(min_length=3, max_length=600)


def _format_context(chunks: list[dict]) -> str:
    parts = []
    for i, c in enumerate(chunks, start=1):
        loc = f"{c['title']}" + (f" | {c['section']}" if c["section"] else "") + (
            f" | p.{c['page']}" if c["page"] else ""
        )
        parts.append(f"[{i}] ({loc})\n{c['text']}")
    return "\n\n".join(parts)


@router.post("/ask")
async def ask(body: AskRequest, current_user=Depends(get_current_user)):
    """Answer a question grounded in the ingested paper corpus."""
    # Quota first (cheap, protects us), breaker second (protects upstream).
    allowed, retry_after = await ask_gate.check(current_user.username)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="问答配额已用完，请稍后再试",
            headers={"Retry-After": str(retry_after)},
        )
    if not await breaker.available():
        raise HTTPException(status_code=503, detail="模型服务限流冷却中，请稍后再试")

    found = await kb.search(body.question)
    if not found.get("ok"):
        raise HTTPException(status_code=503, detail="知识库检索暂不可用")
    if not found["chunks"]:
        raise HTTPException(
            status_code=409,
            detail="语料库为空或没有相关内容 —— 先用 scripts/reindex.py 摄取论文",
        )

    prompt = ASK_PROMPT.format(
        context=_format_context(found["chunks"]), question=body.question
    )

    # Single public seam in llm_client: one call site for timeout semantics
    # and (v3.0 S6) the rate-limiter hook.
    answer, error = await chat_completion(prompt, timeout=settings.ASK_VLM_TIMEOUT)
    if error == "timeout":
        logger.error("/api/ask model timeout")
        raise HTTPException(status_code=504, detail="模型响应超时，请稍后重试")
    if error:
        # Upstream saturation (429/5xx wording from llm_client): open the
        # circuit so concurrent users fast-fail instead of digging the hole.
        if any(m in error for m in ("429", "503", "502", "504")):
            await breaker.trip(f"/api/ask: {error}")
            raise HTTPException(status_code=503, detail="模型服务限流，已启用冷却保护")
        logger.error(f"/api/ask model error: {error}")
        raise HTTPException(status_code=502, detail="模型服务暂不可用")
    await breaker.probe_ok()

    return {
        "status": "success",
        "answer": answer,
        "chunks": found["chunks"],
        "degraded": found.get("degraded"),
    }

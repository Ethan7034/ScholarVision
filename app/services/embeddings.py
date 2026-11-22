"""
Embedding client (v3.0) -- one OpenAI-compatible /v1/embeddings endpoint.

Provider switching is pure configuration: EMBED_BASE_URL / EMBED_MODEL /
EMBED_API_KEY / EMBED_DIM cover SiliconFlow (default, BAAI/bge-m3), Alibaba
Bailian, and any self-hosted OpenAI-compatible server. Deliberately no
provider-class zoo: the API surface is identical everywhere.

Mirrors the llm_client pattern:
  - module-level shared httpx.AsyncClient with lazy creation and an explicit
    shutdown_client() called from the FastAPI/worker lifespan;
  - structured results, never exceptions leaking to callers;
  - timeout split connect/read so a dead endpoint fails fast.

Quota note: Intern-S2 has no embeddings endpoint (verified), so embedding
traffic is a separate upstream and must fail independently of VLM analysis --
an empty EMBED_API_KEY or a down endpoint degrades the knowledge base to
keyword-only search instead of breaking the analyze pipeline.
"""

import httpx

from app.core.config import settings
from app.core.logging import logger

_TIMEOUT = httpx.Timeout(connect=10.0, read=60.0, write=30.0, pool=10.0)

_client: httpx.AsyncClient | None = None


def configured() -> bool:
    """True when an embedding endpoint is usable (key present)."""
    return bool(settings.EMBED_API_KEY and settings.EMBED_BASE_URL and settings.EMBED_MODEL)


async def _get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(timeout=_TIMEOUT)
    return _client


async def shutdown_client() -> None:
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
        _client = None


async def embed_texts(texts: list[str]) -> tuple[list[bytes] | None, str | None]:
    """Embed a batch (<= EMBED_BATCH recommended) of texts.

    Returns (vectors, error). vectors is a list of little-endian float32
    payloads in input order (cast to EMBED_DIM width), or None on failure.
    """
    if not texts:
        return [], None
    if not configured():
        return None, "embedding endpoint not configured (EMBED_API_KEY empty)"

    url = settings.EMBED_BASE_URL.rstrip("/") + "/embeddings"
    payload = {"model": settings.EMBED_MODEL, "input": texts}

    try:
        client = await _get_client()
        resp = await client.post(
            url,
            headers={"Authorization": f"Bearer {settings.EMBED_API_KEY}"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
        if len(data) != len(texts):
            return None, f"embedding count mismatch: asked {len(texts)}, got {len(data)}"

        # OpenAI ordering guarantee is the `index` field; sort defensively.
        data.sort(key=lambda d: d.get("index", 0))
        vectors = []
        for item in data:
            vec = item.get("embedding") or []
            if len(vec) != settings.EMBED_DIM:
                return None, (
                    f"dimension mismatch: endpoint returned {len(vec)}, "
                    f"EMBED_DIM={settings.EMBED_DIM} (provider changed? reindex required)"
                )
            vectors.append(_to_f32(vec))
        return vectors, None
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        retry_after = exc.response.headers.get("Retry-After")
        logger.error(f"embedding HTTP {code} (Retry-After={retry_after})")
        return None, f"embedding endpoint returned {code}"
    except (httpx.TimeoutException, httpx.ConnectError) as exc:
        logger.error(f"embedding network error: {type(exc).__name__}")
        return None, f"embedding endpoint unreachable: {type(exc).__name__}"
    except Exception as exc:
        logger.error(f"embedding unexpected error: {type(exc).__name__} - {exc}")
        return None, str(exc)


def _to_f32(vec: list[float]) -> bytes:
    import numpy as np

    return np.asarray(vec, dtype="<f4").tobytes()


def f32_from_bytes(raw: bytes) -> "Any":  # noqa: F821  (numpy array at runtime)
    import numpy as np

    return np.frombuffer(raw, dtype="<f4")


async def embed_batched(texts: list[str]) -> tuple[list[bytes] | None, str | None]:
    """Chunk texts into EMBED_BATCH-sized requests, serial (quota-friendly)."""
    if not texts:
        return [], None
    out: list[bytes] = []
    size = max(1, settings.EMBED_BATCH)
    for start in range(0, len(texts), size):
        chunk = texts[start : start + size]
        vecs, error = await embed_texts(chunk)
        if error:
            return None, error
        out.extend(vecs or [])
    return out, None

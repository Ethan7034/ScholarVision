"""
User-level quota and upstream circuit breaker (v3.0, S6).

Two distinct failure modes, two mechanisms:

  1. Abuse/self-harm by users: a sliding-window counter per (user, action) in
     Redis. Exceeding ASK_QUOTA_PER_HOUR (or ANALYZE_QUOTA_PER_HOUR) returns
     429 with Retry-After. Redis absent -> in-memory fallback with the same
     API; a single-process dev box cannot enforce cross-worker limits, and we
     say so rather than pretend.

  2. The upstream model rate-limiting us: one 429/5xx from Intern-S2 tells us
     the shared quota is saturated for everyone, so hammering only digs the
     hole deeper. A trip() opens a circuit for UPSTREAM_COOLDOWN seconds;
     every caller fast-fails with 503 while it is open, then the next call
     probes. This is the cheapest possible "adaptive backoff" -- no new
     dependency, no background task.

The gate wraps the seam llm_client.chat_completion already provides, which is
exactly where v2.1 planning said rate limiting should live.
"""

import time

from app.core.config import settings
from app.core.logging import logger
from app.core.store import store


class QuotaGate:
    """Redis-backed fixed-window counter; memory fallback keeps dev honest."""

    def __init__(self, prefix: str, limit: int, window_s: int) -> None:
        self.prefix = prefix
        self.limit = limit
        self.window = window_s

    def _key(self, user: str) -> str:
        minute = int(time.time() // self.window)
        return f"{self.prefix}:{user}:{minute}"

    async def check(self, user: str) -> tuple[bool, int]:
        """(allowed, retry_after_seconds)."""
        try:
            entry = await store.get_json(self._key(user))
            count = int(entry.get("n", 0)) if entry else 0
            if count >= self.limit:
                return False, self.window
            new_entry = {"n": count + 1}
            await store.set_json(self._key(user), new_entry, ttl=self.window * 2)
            return True, 0
        except Exception as exc:  # storage hiccup must not take the product down
            logger.warning(f"quota gate degraded open: {exc}")
            return True, 0


class UpstreamCircuit:
    """Global breaker: after a 429/5xx from the model, fast-fail for a cooldown."""

    def __init__(self, cooldown_s: int) -> None:
        self.cooldown = cooldown_s

    async def available(self) -> bool:
        try:
            return (await store.get_json("sv:breaker:open")) is None
        except Exception:
            return True

    async def trip(self, reason: str) -> None:
        await store.set_json(
            "sv:breaker:open", {"reason": reason, "at": time.time()}, ttl=self.cooldown
        )
        logger.warning(f"⛔ upstream circuit OPEN for {self.cooldown}s: {reason}")

    async def probe_ok(self) -> None:
        await store.delete("sv:breaker:open")


ask_gate = QuotaGate("sv:quota:ask", settings.ASK_QUOTA_PER_HOUR, 3600)
analyze_gate = QuotaGate("sv:quota:analyze", settings.ANALYZE_QUOTA_PER_HOUR, 3600)
breaker = UpstreamCircuit(settings.UPSTREAM_COOLDOWN)

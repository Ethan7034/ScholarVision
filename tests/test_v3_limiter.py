"""
v3.0 S6 tests -- quota gate and upstream circuit breaker.

Memory-backend store (no Redis) exercises the same code path as Redis in a
single process; live-eval integration is covered by run_eval manually.
"""

import os
import tempfile

os.environ.setdefault(
    "DATABASE_URL",
    "sqlite:///" + os.path.join(tempfile.mkdtemp(), "lim.db").replace(os.sep, "/"),
)
os.environ.setdefault("SECRET_KEY", "test-secret-key-only-for-pytest")
os.environ.setdefault("INTERN_API_KEY", "dummy")

import asyncio
import uuid

import pytest
from fastapi.testclient import TestClient

from app.core.limiter import QuotaGate, UpstreamCircuit, breaker
from app.main import app
from app.core.store import store


def _login(client, name):
    client.post("/auth/register", json={"username": name, "password": "***"})
    return client.post(
        "/auth/login", json={"username": name, "password": "***"}
    ).headers.get("set-cookie", "").split(";")[0]


@pytest.fixture()
def client():
    with TestClient(app, follow_redirects=False) as c:
        yield c


def test_quota_gate_blocks_over_limit():
    gate = QuotaGate("sv:test:quota:" + uuid.uuid4().hex[:6], limit=2, window_s=3600)

    async def flow():
        assert (await gate.check("u1"))[0] is True
        assert (await gate.check("u1"))[0] is True
        allowed, retry = await gate.check("u1")
        assert allowed is False and retry == 3600
        # per-user isolation
        assert (await gate.check("u2"))[0] is True

    asyncio.run(flow())


def test_breaker_open_blocks_then_closes_on_probe():
    b = UpstreamCircuit(cooldown_s=60)

    async def flow():
        assert await b.available() is True
        await b.trip("test 429")
        assert await b.available() is False
        await b.probe_ok()
        assert await b.available() is True

    asyncio.run(flow())


def test_ask_returns_429_when_quota_exhausted(client, monkeypatch):
    from app.routers import ask as ask_mod

    # squeeze the live gate to 1 for this test
    monkeypatch.setattr(ask_mod.ask_gate, "limit", 1)
    user = "quota_" + uuid.uuid4().hex[:6]
    cookie = _login(client, user)

    # first call: passes quota, then fails retrieval-shape (409 empty corpus)
    r1 = client.post(
        "/api/ask", json={"question": "quota probe question"}, headers={"cookie": cookie}
    )
    assert r1.status_code in (409, 200)

    r2 = client.post(
        "/api/ask", json={"question": "quota probe again"}, headers={"cookie": cookie}
    )
    assert r2.status_code == 429
    assert r2.headers.get("retry-after")


def test_ask_returns_503_while_breaker_open(client):
    user = "brk_" + uuid.uuid4().hex[:6]
    cookie = _login(client, user)

    async def open_it():
        await breaker.trip("test saturation 429")

    asyncio.run(open_it())
    try:
        r = client.post(
            "/api/ask", json={"question": "will the breaker hold"}, headers={"cookie": cookie}
        )
        assert r.status_code == 503
    finally:
        asyncio.run(breaker.probe_ok())


def test_analyze_429_after_quota_but_cache_hit_never_charges(client, monkeypatch):
    """The ordering guarantee: cached uploads pass even when quota is spent."""
    from app.routers import analyze as an_mod

    user = "aq_" + uuid.uuid4().hex[:6]
    cookie = _login(client, user)
    monkeypatch.setattr(an_mod.analyze_gate, "limit", 1)

    pdf = b"%PDF-1.4 quota ordering test " + uuid.uuid4().hex.encode()

    # burn the single allowance
    r1 = client.post(
        "/api/analyze", files={"file": ("a.pdf", pdf, "application/pdf")},
        headers={"cookie": cookie},
    )
    assert r1.status_code == 202

    # quota spent -> same bytes via cache path still allowed
    from app.core.store import analyze_key
    import hashlib

    async def seed_cache():
        await store.set_json(
            analyze_key(hashlib.md5(pdf).hexdigest()),
            {"status": "success", "extracted_text_length": 1, "analyzed_image": "x",
             "images_total": 1, "images_ok": 1, "vlm_result": "cached", "analyses": []},
            ttl=60,
        )

    asyncio.run(seed_cache())
    r2 = client.post(
        "/api/analyze", files={"file": ("a.pdf", pdf, "application/pdf")},
        headers={"cookie": cookie},
    )
    assert r2.status_code == 202
    assert r2.json()["cached"] is True

    # different bytes, quota still spent -> 429
    other = pdf + b" different"
    r3 = client.post(
        "/api/analyze", files={"file": ("b.pdf", other, "application/pdf")},
        headers={"cookie": cookie},
    )
    assert r3.status_code == 429

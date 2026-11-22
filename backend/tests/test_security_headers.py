"""Security headers on every answer, an unhandled error included."""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient, Headers

from app.core.middleware import SECURITY_HEADERS
from app.main import app


def _assert_security_headers(headers: Headers) -> None:
    for name, value in SECURITY_HEADERS:
        assert headers[name.decode()] == value.decode()


@pytest.mark.asyncio
async def test_a_regular_answer_carries_the_security_headers() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        resp = await client.get("/api/v1/does-not-exist")
    _assert_security_headers(resp.headers)


@pytest.mark.asyncio
async def test_a_crash_is_answered_with_the_security_headers() -> None:
    async def _boom() -> None:
        raise RuntimeError("boom")

    app.add_api_route("/test-crash-headers", _boom)
    try:
        transport = ASGITransport(app=app, raise_app_exceptions=False)
        async with AsyncClient(transport=transport, base_url="http://t") as client:
            resp = await client.get("/test-crash-headers")
    finally:
        app.router.routes.pop()
    assert resp.status_code == 500
    assert "boom" not in resp.text
    _assert_security_headers(resp.headers)

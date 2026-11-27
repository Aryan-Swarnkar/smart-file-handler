"""Phase 11: the unauthenticated surface is an explicit, tested allowlist.

Every route is either:

- in ``PUBLIC_ROUTES`` below (a public surface reviewed on purpose), or
- wired to ``get_current_user`` (directly or through another dependency).

A new endpoint that forgets auth therefore FAILS this suite instead of silently
shipping an open API. The behavioural tests cover the ops guard (ops token),
docs being absent in production, the new cache/CSP headers, the per-account
bucket, the coarse public-link bucket, and the refresh-token length cap.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterable
from contextlib import asynccontextmanager

import pytest
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient

from app.api.deps import get_current_user
from app.core.config import get_settings
from app.main import app as module_app
from app.main import create_app

# The exact public API surface. Keep in sync with docs/SECURITY.md.
PUBLIC_ROUTES: frozenset[str] = frozenset(
    {
        "/",
        "/healthz",
        "/readyz",
        "/metrics",
        "/auth/register",
        "/auth/login",
        "/auth/refresh",
        "/auth/logout",
        "/s/{token}",
        "/s/{token}/folders/{folder_id}",
        "/s/{token}/files/{file_id}",
    }
)


def _api_routes(routes: Iterable[object]) -> Iterable[APIRoute]:
    """Flatten FastAPI's routers (newer versions keep included routers lazy)."""
    for route in routes:
        if isinstance(route, APIRoute):
            yield route
        else:
            original = getattr(route, "original_router", None)
            if original is not None:
                yield from _api_routes(original.routes)


def _depends_on_current_user(route: APIRoute) -> bool:
    stack = list(route.dependant.dependencies)
    while stack:
        dependency = stack.pop()
        if dependency.call is get_current_user:
            return True
        stack.extend(dependency.dependencies)
    return False


def test_every_route_is_public_by_allowlist_or_authenticated() -> None:
    public: set[str] = set()
    offenders: list[str] = []
    for route in _api_routes(module_app.routes):
        authenticated = _depends_on_current_user(route)
        if route.path in PUBLIC_ROUTES:
            public.add(route.path)
            assert not authenticated, f"{route.path} is public but also guarded"
        elif not authenticated:
            offenders.append(f"{sorted(route.methods)} {route.path}")
    assert offenders == [], "unauthenticated route(s) missing from PUBLIC_ROUTES: " + ", ".join(
        offenders
    )
    # No allowlist entry may reference a route that no longer exists: a stale
    # entry would silently bless a future route with the same path.
    assert public == set(PUBLIC_ROUTES), f"stale allowlist entries: {set(PUBLIC_ROUTES) - public}"


# --- behaviour: the public surface stays minimal -----------------------------


async def test_protected_routes_answer_401_without_a_bearer(
    client: AsyncClient,
) -> None:
    for path in (
        "/auth/me",
        "/files",
        "/folders/root",
        "/shared-with-me",
        "/search?q=abc",
        "/trash",
        "/labels",
        "/files/00000000-0000-0000-0000-000000000000",
    ):
        response = await client.get(path)
        assert response.status_code == 401, path
        assert response.json()["error"]["code"] == "unauthorized", path


async def test_root_index_is_minimal(client: AsyncClient) -> None:
    response = await client.get("/")
    assert response.status_code == 200
    assert response.json() == {"service": "smart-file-handler", "status": "ok"}


async def test_global_headers_include_no_store_and_csp(client: AsyncClient) -> None:
    response = await client.get("/healthz")
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-permitted-cross-domain-policies"] == "none"
    policy = response.headers["content-security-policy"]
    assert "default-src 'none'" in policy
    assert "frame-ancestors 'none'" in policy


async def test_dev_docs_keep_working_without_csp(client: AsyncClient) -> None:
    """Swagger loads CDN assets; the CSP relaxation is docs-only and dev-only."""
    docs = await client.get("/docs")
    assert docs.status_code == 200
    assert "content-security-policy" not in docs.headers
    # A normal route still has it.
    assert "content-security-policy" in (await client.get("/healthz")).headers


# --- behaviour: ops token ----------------------------------------------------


@asynccontextmanager
async def _app(monkeypatch: pytest.MonkeyPatch, **env: str) -> AsyncIterator[AsyncClient]:
    """A fresh app under patched settings, with startup/shutdown exercised."""
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    get_settings.cache_clear()
    app = create_app()
    # ASGITransport does not run lifespan; run it so app.state.redis/storage
    # exist exactly like in production.
    async with (
        app.router.lifespan_context(app),
        AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as client,
    ):
        yield client


async def test_metrics_require_the_ops_token_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = "ops-" + "x" * 40
    async with _app(monkeypatch, OPS_TOKEN=token) as client:
        missing = await client.get("/metrics")
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == "Bearer"

        wrong = await client.get("/metrics", headers={"Authorization": "Bearer nope"})
        assert wrong.status_code == 401

        right = await client.get("/metrics", headers={"Authorization": f"Bearer {token}"})
        assert right.status_code == 200
        assert right.text.startswith("# HELP") or "sfh_http_requests_total" in right.text


async def test_readyz_detail_requires_the_ops_token_when_configured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _app(monkeypatch, OPS_TOKEN="ops-" + "y" * 40) as client:
        assert (await client.get("/readyz")).status_code == 401
        # /healthz stays open and constant.
        health = await client.get("/healthz")
        assert health.status_code == 200
        assert health.json() == {"status": "ok"}


async def test_production_hides_docs_and_fails_closed_without_ops_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _app(
        monkeypatch,
        ENV="production",
        SECRET_KEY="s" * 64,
        OPS_TOKEN="ops-" + "z" * 40,
    ) as client:
        for path in ("/docs", "/redoc", "/openapi.json"):
            response = await client.get(path)
            assert response.status_code == 404, path
            assert response.json()["error"]["code"] == "not_found", path

    # Production WITHOUT an ops token refuses to start (config validation):
    # the alternative would be publishing /metrics on the public port.
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "s" * 64)
    monkeypatch.delenv("OPS_TOKEN", raising=False)
    get_settings.cache_clear()
    with pytest.raises(ValueError, match="OPS_TOKEN"):
        get_settings()


# --- behaviour: per-account bucket -------------------------------------------


async def test_per_user_bucket_limits_one_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    email = f"userbucket-{uuid.uuid4().hex[:8]}@example.com"
    async with _app(monkeypatch, USER_RATELIMIT_PER_MINUTE="2") as client:
        registered = await client.post(
            "/auth/register", json={"email": email, "password": "long-enough-pw-1"}
        )
        assert registered.status_code == 201
        login = await client.post(
            "/auth/login", json={"email": email, "password": "long-enough-pw-1"}
        )
        assert login.status_code == 200
        headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

        first = await client.get("/auth/me", headers=headers)
        second = await client.get("/auth/me", headers=headers)
        third = await client.get("/auth/me", headers=headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert third.status_code == 429
        assert third.json()["error"]["code"] == "rate_limited"
        assert third.headers["retry-after"]


# --- behaviour: public-link coarse bucket ------------------------------------


async def test_public_link_ip_bucket_spans_distinct_tokens(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One IP, three different tokens: the fine bucket would allow all three."""
    async with _app(
        monkeypatch,
        PUBLIC_LINK_IP_RATELIMIT_PER_MINUTE="2",
        PUBLIC_LINK_RATELIMIT_PER_MINUTE="100",
    ) as client:
        first = await client.get(f"/s/token-{uuid.uuid4().hex}")
        second = await client.get(f"/s/token-{uuid.uuid4().hex}")
        third = await client.get(f"/s/token-{uuid.uuid4().hex}")
    assert first.status_code == 404
    assert second.status_code == 404
    assert third.status_code == 429
    assert third.json()["error"]["code"] == "rate_limited"


# --- behaviour: token length cap --------------------------------------------


async def test_refresh_token_longer_than_512_is_rejected(
    client: AsyncClient,
) -> None:
    response = await client.post("/auth/refresh", json={"refresh_token": "x" * 600})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


# --- behaviour: upload/auth endpoints stay reachable -------------------------


async def test_public_routes_are_reachable_without_a_bearer(
    client: AsyncClient,
) -> None:
    # Auth endpoints must answer (not 401) without a token: login with an
    # unknown account is 401 by CREDENTIALS, which is the correct 401.
    health = await client.get("/healthz")
    assert health.status_code == 200
    unknown = await client.post(
        "/auth/login",
        json={"email": f"nobody-{uuid.uuid4().hex[:8]}@example.com", "password": "x" * 12},
    )
    assert unknown.status_code == 401
    assert unknown.json()["error"]["code"] == "invalid_credentials"

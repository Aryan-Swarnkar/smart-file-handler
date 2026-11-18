"""Phase 8.5: Redis-down behavior for the sharing surface.

The token-bucket limiter fails OPEN on a Redis error (availability over
strictness — the same choice auth makes). That is only safe if the rest of
the sharing path keeps working, so it is asserted here rather than assumed:
a valid anonymous link still serves content, share-by-email still creates the
grant, and /readyz is the thing that tells the operator Redis is gone.
"""

from __future__ import annotations

from fastapi import FastAPI
from httpx import AsyncClient
from redis.exceptions import ConnectionError as RedisConnectionError
from sqlalchemy.ext.asyncio import AsyncSession

from tests.authz_matrix.conftest import Tree, commit, headers_for, seed_user
from tests.authz_matrix.sharing_helpers import link_token


class DeadRedis:
    """Stand-in whose every limiter/readiness call fails like a dead server."""

    def register_script(self, script: str) -> object:
        async def fail(*args: object, **kwargs: object) -> object:
            raise RedisConnectionError("redis is down")

        return fail

    async def ping(self) -> bool:
        raise RedisConnectionError("redis is down")

    async def aclose(self) -> None:
        return None


async def test_redis_down_link_still_served_and_readyz_degrades(
    app_and_client: tuple[FastAPI, AsyncClient],
    db: AsyncSession,
    tree: Tree,
) -> None:
    app, client = app_and_client
    token, _ = await link_token(
        client, headers_for(tree.owner), folder_id=tree.target.id
    )

    real = app.state.redis
    app.state.redis = DeadRedis()
    try:
        served = await client.get(f"/s/{token}")
        assert served.status_code == 200
        assert served.headers["cache-control"] == "no-store"

        ready = await client.get("/readyz")
        assert ready.status_code == 503
        body = ready.json()
        assert body["status"] == "unavailable"
        assert body["checks"]["redis"] == "down"
        assert body["checks"]["db"] == "up"
    finally:
        app.state.redis = real


async def test_redis_down_share_by_email_still_creates_the_grant(
    app_and_client: tuple[FastAPI, AsyncClient],
    db: AsyncSession,
    tree: Tree,
) -> None:
    app, client = app_and_client
    grantee = await seed_user(db)
    await commit(db)

    real = app.state.redis
    app.state.redis = DeadRedis()
    try:
        resp = await client.post(
            f"/folders/{tree.target.id}/grants",
            headers=headers_for(tree.owner),
            json={"email": grantee.email, "role": "viewer"},
        )
        assert resp.status_code == 201, resp.text
        assert resp.json()["grantee_id"] == str(grantee.id)
        # ... and the grant is real, not just a 201.
        assert (
            await client.get(
                f"/folders/{tree.target.id}", headers=headers_for(grantee)
            )
        ).status_code == 200
    finally:
        app.state.redis = real

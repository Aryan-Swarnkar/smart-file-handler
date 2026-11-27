"""Shared FastAPI dependencies: DI wiring + security guards."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.core.errors import RateLimitedError, UnauthorizedError
from app.core.metrics import RATE_LIMITED
from app.core.ratelimit import TokenBucketLimiter, format_retry_after
from app.db.models import User
from app.db.session import get_session
from app.services.auth import AuthService
from app.services.file_service import FileService
from app.services.folder_service import FolderService
from app.services.label_service import LabelService
from app.services.public_link_service import PublicLinkService
from app.services.search_service import SearchService
from app.services.security import decode_access_token
from app.services.sharing_service import SharingService
from app.services.storage_service import StorageService
from app.services.trash_service import TrashService

# auto_error=False: a missing Authorization header should raise OUR envelope
# (401 unauthorized), not FastAPI's default 403 "Not authenticated".
_bearer = HTTPBearer(auto_error=False, bearerFormat="JWT")


def get_redis(request: Request) -> Redis:
    redis: Redis | None = getattr(request.app.state, "redis", None)
    if redis is None:  # lifespan never ran (test misuse) — fail loudly
        raise RuntimeError("Redis pool not initialized; lifespan did not run.")
    return redis


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    session: Annotated[AsyncSession, Depends(get_session)],
    redis: Annotated[Redis, Depends(get_redis)],
) -> User:
    """Bearer JWT -> User row. The single guard every protected route uses."""
    if credentials is None:
        raise UnauthorizedError("Missing bearer token.")
    user_id = decode_access_token(credentials.credentials)
    # Spend the per-account budget before the DB lookup: a token holder can
    # never turn the row fetch into a free amplification loop.
    await enforce_user_rate_limit(redis, user_id)
    user: User | None = await session.get(User, user_id)
    if user is None:
        # Token is valid but the account is gone (deleted): never pretend it
        # belongs to someone else — 401, not 404, to avoid account probing.
        raise UnauthorizedError("Unknown user.")
    return user


async def enforce_user_rate_limit(redis: Redis, user_id: uuid.UUID) -> None:
    """Global per-account bucket (Phase 11).

    Keyed by the user id with an EMPTY ip on purpose: the bucket follows the
    account, not the network path, so switching IPs does not mint a fresh
    budget and NAT users are not punished for each other's traffic.
    """
    settings = get_settings()
    limiter = TokenBucketLimiter(redis, settings.RATELIMIT_NAMESPACE)
    result = await limiter.hit(
        "user", str(user_id), "", settings.USER_RATELIMIT_PER_MINUTE
    )
    if not result.allowed:
        RATE_LIMITED.labels(surface="user").inc()
        raise RateLimitedError(
            message=(
                "Too many requests. You can try again in "
                f"{format_retry_after(result.retry_after_seconds)}."
            ),
            details={"retry_after_seconds": result.retry_after_seconds},
            headers={"Retry-After": str(result.retry_after_seconds)},
        )


async def enforce_bucket_rate_limit(
    request: Request,
    redis: Redis,
    *,
    bucket: str,
    key: str,
    per_minute: int,
    action: str,
) -> None:
    """Token-bucket gate for one request, keyed by sha256(key)+IP.

    Generic form used by Phase 8 (share-by-email keys on the email; anonymous
    links key on the token). Knobs are read at CALL time by the caller so
    tests can raise a bucket's capacity via env; production sees one value per
    request.
    """
    settings = get_settings()
    limiter = TokenBucketLimiter(redis, settings.RATELIMIT_NAMESPACE)
    ip = request.client.host if request.client else "unknown"
    result = await limiter.hit(bucket, key, ip, per_minute)
    if not result.allowed:
        RATE_LIMITED.labels(surface=bucket).inc()
        # Machines read the Retry-After header; humans read the body.
        raise RateLimitedError(
            message=(
                f"Too many {action} attempts. "
                f"You can try again in {format_retry_after(result.retry_after_seconds)}."
            ),
            details={"retry_after_seconds": result.retry_after_seconds},
            headers={"Retry-After": str(result.retry_after_seconds)},
        )


async def enforce_auth_rate_limit(
    request: Request,
    redis: Redis,
    bucket: str,
    email: str,
    *,
    action: str,
) -> None:
    """Token-bucket gate for one auth request (spec PHASE 3).

    TWO buckets are spent per request (Phase 11):

    1. a coarse per-IP bucket shared by register/login/refresh
       (`AUTH_IP_RATELIMIT_PER_MINUTE`, 120/min) — without it one IP can spray
       distinct emails, because each new email mints a fresh
       (bucket, sha256(email), IP) bucket;
    2. the fine bucket keyed by IP + sha256(email) at the endpoint's knob.

    Called INSIDE the register/login/refresh handlers (P3-5): the bucket key
    includes the body's email, which a parameter-less dependency factory
    cannot see. /refresh passes the token-owner's email resolved from the
    presented token (empty string -> shared ip-only sentinel bucket for
    garbage tokens).

    Behind a proxy `ip` is the proxy's IP unless X-Forwarded-For is trusted;
    the deployment phase terminates TLS at the host's reverse proxy and the
    compose network is the trust boundary.
    """
    settings = get_settings()
    await enforce_bucket_rate_limit(
        request,
        redis,
        bucket="auth_ip",
        key="",
        per_minute=settings.AUTH_IP_RATELIMIT_PER_MINUTE,
        action=action,
    )
    if bucket == "register":
        per_minute = settings.REGISTER_RATELIMIT_PER_MINUTE
    elif bucket == "login":
        per_minute = settings.LOGIN_RATELIMIT_PER_MINUTE
    elif bucket == "refresh":
        per_minute = settings.REFRESH_RATELIMIT_PER_MINUTE
    else:  # pragma: no cover — call sites are typed to the three above
        raise ValueError(f"Unknown rate-limit bucket: {bucket!r}")
    await enforce_bucket_rate_limit(
        request,
        redis,
        bucket=bucket,
        key=email,
        per_minute=per_minute,
        action=action,
    )


def auth_service(session: Annotated[AsyncSession, Depends(get_session)]) -> AuthService:
    return AuthService(session)


def get_storage(request: Request) -> StorageService:
    storage: StorageService | None = getattr(request.app.state, "storage", None)
    if storage is None:  # lifespan never ran — fail loudly, not mysteriously
        raise RuntimeError("Storage not initialized; lifespan did not run.")
    return storage


def files_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    storage: Annotated[StorageService, Depends(get_storage)],
) -> FileService:
    # Stateless API: no queue connection — the outbox + relay is the only
    # bridge to Celery (Phase 6); the API enqueues nothing.
    return FileService(session, storage)


def folders_service(session: Annotated[AsyncSession, Depends(get_session)]) -> FolderService:
    return FolderService(session)


def sharing_service(session: Annotated[AsyncSession, Depends(get_session)]) -> SharingService:
    return SharingService(session)


def public_link_service(
    session: Annotated[AsyncSession, Depends(get_session)],
    storage: Annotated[StorageService, Depends(get_storage)],
) -> PublicLinkService:
    return PublicLinkService(session, storage)


def search_service(session: Annotated[AsyncSession, Depends(get_session)]) -> SearchService:
    return SearchService(session)


def trash_service(session: Annotated[AsyncSession, Depends(get_session)]) -> TrashService:
    return TrashService(session)


def label_service(session: Annotated[AsyncSession, Depends(get_session)]) -> LabelService:
    return LabelService(session)


CurrentUser = Annotated[User, Depends(get_current_user)]
AuthedService = Annotated[AuthService, Depends(auth_service)]
FilesService = Annotated[FileService, Depends(files_service)]
FoldersService = Annotated[FolderService, Depends(folders_service)]
SharingApi = Annotated[SharingService, Depends(sharing_service)]
PublicLinksApi = Annotated[PublicLinkService, Depends(public_link_service)]
SearchApi = Annotated[SearchService, Depends(search_service)]
TrashApi = Annotated[TrashService, Depends(trash_service)]
LabelsApi = Annotated[LabelService, Depends(label_service)]
RedisClient = Annotated[Redis, Depends(get_redis)]

"""App factory.

`create_app()` exists for tests/future multi-config needs; the module-level
`app` is what uvicorn and docker-compose run (`uvicorn app.main:app`).
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis.asyncio import Redis

from app.api.routers import (
    auth,
    files,
    folders,
    health,
    labels,
    public_links,
    search,
    sharing,
    trash,
)
from app.core.admission import InFlightLimitMiddleware
from app.core.config import Settings, get_settings
from app.core.errors import install_error_handlers
from app.core.logging import RequestIdMiddleware, configure_logging, get_logger
from app.core.metrics import register_db_pool_metrics
from app.core.metrics_middleware import MetricsMiddleware
from app.core.ops import require_ops_access
from app.core.request_limits import RequestSizeLimitMiddleware
from app.core.security_headers import (
    PublicLinkHeadersMiddleware,
    SecurityHeadersMiddleware,
)
from app.core.tracing import (
    configure_tracing,
    instrument_fastapi,
    instrument_sqlalchemy,
)
from app.db.session import engine
from app.services.storage_service import StorageService

logger = get_logger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings.LOG_LEVEL, settings.LOG_FORMAT)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Stateless API: the only "state" we keep is a connection pool, which is
        # required for N replicas behind an LB and is not user-visible state.
        # No queue connection: the API enqueues nothing to Celery — the outbox
        # + relay is the only bridge (Phase 6).
        app.state.redis = Redis.from_url(
            settings.REDIS_URL, decode_responses=True, socket_connect_timeout=2
        )
        # Object storage client (S3-compatible: SeaweedFS dev, S3/R2 prod).
        # The bucket is created idempotently here so replicas never depend on
        # an init container.
        storage = StorageService()
        await storage.start()
        app.state.storage = storage
        logger.info("startup_complete", env=settings.ENV)
        try:
            yield
        finally:
            await app.state.redis.aclose()
            await storage.close()
            await engine.dispose()
            logger.info("shutdown_complete")

    app = FastAPI(
        title="smart-file-handler",
        version="0.1.0",
        description=(
            "Drive-style file storage: folders, sharing, automated scan/label pipelines."
        ),
        lifespan=lifespan,
        # Phase 11: production publishes NO documentation surface. /docs,
        # /redoc and /openapi.json are a complete map of every route, schema and
        # parameter — free reconnaissance. Development keeps them.
        docs_url=None if settings.is_production else "/docs",
        redoc_url=None if settings.is_production else "/redoc",
        openapi_url=None if settings.is_production else "/openapi.json",
    )

    # Reject oversized JSON bodies before they are parsed. Uploads bypass this
    # entirely (presigned PUT straight to object storage).
    app.add_middleware(
        RequestSizeLimitMiddleware, max_bytes=settings.MAX_REQUEST_BODY_BYTES
    )
    # Metrics sits outside the size limit so a 413 is still measured.
    app.add_middleware(MetricsMiddleware)

    origins = settings.cors_origins
    if origins:
        # Bearer tokens, never cookies: `allow_credentials` stays False so a
        # hostile origin can never ride an ambient session. Methods/headers are
        # an explicit allowlist (no wildcard) — the API's real surface only.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=False,
            allow_methods=["GET", "POST", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=[
                "Authorization",
                "Content-Type",
                "Idempotency-Key",
                "X-Request-Id",
            ],
            expose_headers=["x-request-id", "Retry-After"],
            max_age=600,
        )

    # Order matters: PublicLink must run OUTSIDE SecurityHeaders so its
    # stricter /s/ values win on the way out (both write http.response.start).
    app.add_middleware(SecurityHeadersMiddleware, hsts=settings.is_production)
    app.add_middleware(PublicLinkHeadersMiddleware)
    # Admission control (Phase 12): a fast 503 when this process already holds
    # MAX_IN_FLIGHT_REQUESTS. Inside RequestId so the shed response carries a
    # request id, outside the application so the refused work costs ~nothing.
    if settings.MAX_IN_FLIGHT_REQUESTS > 0:
        app.add_middleware(
            InFlightLimitMiddleware,
            max_in_flight=settings.MAX_IN_FLIGHT_REQUESTS,
            retry_after_seconds=settings.ADMISSION_RETRY_AFTER_SECONDS,
        )
    # RequestId is added LAST so it is the OUTERMOST middleware: a request
    # rejected by one of the middlewares above it (the 413 fast path) still
    # gets a request id and a correlated log line.
    app.add_middleware(RequestIdMiddleware)

    provider = configure_tracing(settings, settings.OTEL_SERVICE_NAME)
    instrument_fastapi(app, provider)
    instrument_sqlalchemy(engine, provider)
    register_db_pool_metrics(engine)

    install_error_handlers(app)
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(files.router)
    app.include_router(folders.router)
    app.include_router(sharing.router)
    app.include_router(public_links.router)
    app.include_router(search.router)
    app.include_router(trash.router)
    app.include_router(labels.router)

    # Explicit route instead of mounting make_asgi_app(): a mount 307-redirects
    # /metrics -> /metrics/, which looks broken to curl and simple scrapers.
    # Bearer-gated whenever OPS_TOKEN is set (required in production).
    @app.get("/metrics", include_in_schema=False, tags=["health"])
    async def metrics(request: Request) -> Response:
        require_ops_access(request)
        return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)

    return app


app = create_app()

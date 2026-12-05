"""Application configuration.

Everything comes from environment variables (12-factor). `.env` is supported
for local development only; in production env vars win anyway (pydantic-settings
gives process env precedence over dotenv values).

NOTE: this file deliberately fixes two bugs found in the previous stage-1
implementation: the env validator now lives INSIDE the Settings class (a
module-level @model_validator never ran), and the length check no longer
compares a string to an int before calling len().
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# app/core/config.py -> app/core -> app -> project root
BASE_DIR = Path(__file__).resolve().parents[2]

SECRET_KEY_MIN_LENGTH = 32
_SECRET_KEY_PLACEHOLDERS = frozenset(
    {
        "secret",
        "change-me",
        "changeme",
        "your-secret-key",
        "your-secret-key-here",
        "replace-me",
        "placeholder",
        "test",
    }
)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        # "ignore" so compose-provided POSTGRES_* vars don't crash the app.
        extra="ignore",
    )

    # --- core ---------------------------------------------------------------
    ENV: Literal["development", "test", "production"] = "development"
    LOG_LEVEL: str = "INFO"
    LOG_FORMAT: Literal["json", "console"] = "json"

    # --- auth ----------------------------------------------------------------
    SECRET_KEY: str
    JWT_ALGORITHM: Literal["HS256"] = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 15
    REFRESH_TOKEN_EXPIRE_DAYS: int = 7

    # --- rate limiting (auth endpoints; atomic Redis Lua token bucket) --------
    # Capacity = knob per minute, refill = knob/60 per second (burst-capable,
    # same average). Keyed by IP + sha256(email) (Phase 3). Namespace isolates
    # key spaces (multi-replica shares Redis; tests get a unique per-run
    # namespace so counters never leak between runs).
    RATELIMIT_NAMESPACE: str = "rl"
    LOGIN_RATELIMIT_PER_MINUTE: int = 10
    REGISTER_RATELIMIT_PER_MINUTE: int = 5
    REFRESH_RATELIMIT_PER_MINUTE: int = 30
    # Phase 12: argon2 is CPU- and memory-heavy (64 MiB per hash). Hashing runs
    # in a worker thread; this caps how many run at once, so the process never
    # allocates more than ARGON2_CONCURRENCY * 64 MiB of hash state and the
    # event loop keeps serving requests during a login burst.
    ARGON2_CONCURRENCY: int = 4
    # Phase 8: share-by-email can reveal whether an account exists (see
    # docs/SECURITY.md) - throttled per sha256(email)+IP.
    SHARE_EMAIL_RATELIMIT_PER_MINUTE: int = 20
    # Phase 8: anonymous /s/{token} surface, keyed by token+IP. Strict on
    # purpose: a public link is unauthenticated and password guessing lands
    # here.
    PUBLIC_LINK_RATELIMIT_PER_MINUTE: int = 60
    # ... and a COARSE per-IP bucket shared by every token, spent first. The
    # fine bucket is keyed token+IP, so without this one IP could probe an
    # unlimited number of distinct tokens (each new token = a fresh bucket).
    PUBLIC_LINK_IP_RATELIMIT_PER_MINUTE: int = 120
    # Phase 11: global per-USER bucket on every authenticated request. Keyed by
    # user id (never IP, which would punish NAT and reward IP rotation), it
    # stops one account from turning search/download into a CPU/storage DoS.
    # 10 req/s sustained is far above real UI use and configurable for load
    # tests.
    USER_RATELIMIT_PER_MINUTE: int = 600
    # Phase 11: coarse per-IP bucket on register/login/refresh, on TOP of the
    # per-(email,IP) bucket. One IP can otherwise spray distinct emails (each
    # new email mints a fresh bucket); 120/min is far above a real user and
    # far below a scripted spray.
    AUTH_IP_RATELIMIT_PER_MINUTE: int = 120

    # --- infrastructure ------------------------------------------------------
    DATABASE_URL: str
    REDIS_URL: str = "redis://localhost:6379/0"

    # --- database guardrails (Phase 12) ---------------------------------------
    # The pool is the API's hard ceiling on concurrent SQL: 10 warm + 20 burst
    # per process. `pool_timeout` bounds how long a request waits for a slot, so
    # pool exhaustion becomes a fast 503 instead of an unbounded queue. 2 s is
    # measured, not guessed: at 1 000 users a 10 s wait let requests pile up for
    # ten seconds each, which is exactly the latency the admission cap exists to
    # remove. No healthy request waits 2 s for a local connection.
    # `statement_timeout` is enforced by PostgreSQL itself: a query that runs
    # past it is cancelled server-side and the connection returns to the pool
    # clean, which a client-side timeout cannot guarantee.
    DB_POOL_SIZE: int = 10
    DB_MAX_OVERFLOW: int = 20
    DB_POOL_TIMEOUT_SECONDS: float = 2.0
    DB_POOL_RECYCLE_SECONDS: int = 1800
    DB_STATEMENT_TIMEOUT_MS: int = 30_000
    # LIFO reuses the hottest connection first and lets idle ones age out
    # naturally; FIFO keeps a cold connection at the head of the queue forever.
    DB_POOL_USE_LIFO: bool = True

    # --- object storage (validated for real use in P3) ------------------------
    # S3_ENDPOINT_URL: where THIS app talks to S3 (inside the network).
    # S3_PUBLIC_ENDPOINT_URL: where UPLOAD CLIENTS must reach S3 — presigned
    # URLs are built from it. Defaults to S3_ENDPOINT_URL when empty. They
    # differ in containers: api signs with s3:8333 internally but hands out
    # http://localhost:9000 so a host browser/curl can complete the PUT.
    S3_ENDPOINT_URL: str | None = None
    S3_PUBLIC_ENDPOINT_URL: str = ""
    S3_REGION: str = "us-east-1"
    S3_BUCKET: str = "smart-file-handler"
    S3_ACCESS_KEY_ID: str | None = None
    S3_SECRET_ACCESS_KEY: str | None = None
    PRESIGNED_URL_EXPIRE_SECONDS: int = 900
    # Every S3 call is network I/O inside an async worker. botocore's defaults
    # (60 s connect, 60 s read, 5 retries) would hold a request and a DB
    # connection for minutes when object storage degrades. Bounded values turn
    # a stalled store into a fast, retryable 503 instead.
    S3_CONNECT_TIMEOUT: float = 5.0
    S3_READ_TIMEOUT: float = 30.0
    S3_MAX_ATTEMPTS: int = 3
    # A readiness probe must answer in probe time, not in S3-retry time. With
    # the store stopped behind Docker's userland proxy the TCP connect succeeds
    # and the request hangs, so /readyz took 23.5 s to say "s3: down" (measured).
    # Each dependency check is bounded by this; the probe then names the failing
    # dependency instead of timing out itself.
    READINESS_CHECK_TIMEOUT_SECONDS: float = 2.0

    @property
    def s3_public_endpoint_url(self) -> str:
        return self.S3_PUBLIC_ENDPOINT_URL or (self.S3_ENDPOINT_URL or "")

    # --- uploads ---------------------------------------------------------------
    MAX_UPLOAD_MB: int = 25
    # pending_upload window: init reserves quota + hands out a presigned PUT;
    # past this stamp the upload is abandoned (the Phase 6 sweeper reaps the
    # row and releases the reservation).
    UPLOAD_TTL_SECONDS: int = 900
    # Phase 12 backpressure: an account may hold this many unfinished uploads
    # at once. Each pending row reserves quota and a pipeline slot until it
    # completes or is reaped, so without a cap one client can park thousands of
    # reservations and starve every other account for 15 minutes.
    MAX_PENDING_UPLOADS_PER_USER: int = 50
    # The spec's 5-minute presigned GET on GET /files/{id} (separate from the
    # 15-min PUT window above).
    FILE_URL_EXPIRE_SECONDS: int = 300
    # Idempotency-Key replay TTL: retries past it are simply a new upload.
    IDEMPOTENCY_TTL_DAYS: int = 7

    # --- quotas (Phase 5 enforces; set at registration from this knob) --------
    DEFAULT_STORAGE_QUOTA_GB: int = 5

    @property
    def default_storage_quota_bytes(self) -> int:
        return self.DEFAULT_STORAGE_QUOTA_GB * 1024 * 1024 * 1024

    # --- Phase 6 pipeline: relay + Celery + sweeper -----------------------------
    # Relay: one claim cycle per poll; RELAY_BATCH_SIZE rows per claim. No
    # attempts cap on purpose: the only realistic send failure is broker
    # downtime, and a cap would strand every unpublished row after a long
    # outage — per-row send isolation plus escalating log severity instead.
    RELAY_POLL_SECONDS: float = 2.0
    RELAY_BATCH_SIZE: int = 20
    # Task limits: soft (raises inside the task, retryable) < hard (kills the
    # worker process; acks_late + reject_on_worker_lost turn that into a
    # redelivery) < broker visibility timeout (a running task must never be
    # redelivered mid-flight).
    TASK_SOFT_TIME_LIMIT: int = 90
    TASK_HARD_TIME_LIMIT: int = 120
    BROKER_VISIBILITY_TIMEOUT: int = 300
    # Retryable failures: exponential backoff + jitter; the LAST attempt
    # writes files.status='failed' + files.error (the reason), otherwise the
    # row would loop through the sweeper's rescue forever.
    CELERY_TASK_MAX_RETRIES: int = 5
    # Sweeper cadence + thresholds. Every expiry/stuck comparison runs in SQL
    # against now() — host clock skew never decides lifecycle.
    SWEEP_INTERVAL_SECONDS: int = 60
    STUCK_FILE_MINUTES: int = 10
    PENDING_SWEEP_GRACE_SECONDS: int = 60
    # Phase 10: trash retention + purge batch size. The purge deletes files
    # 500-per-transaction (rows, quota release and storage.delete events all
    # in the same tx) so a worker restart resumes at the next batch.
    TRASH_RETENTION_DAYS: int = 30
    PURGE_BATCH_SIZE: int = 500

    # --- ClamAV (scan pipeline, Phase 7) -----------------------------------------
    CLAMAV_HOST: str = "localhost"
    CLAMAV_PORT: int = 3310
    # Connection + stream timeouts: unreachable/slow clamd is RETRYABLE, so
    # these bound how long one attempt may hang (soft/hard task limits stay
    # the outer fence).
    CLAMAV_CONNECT_TIMEOUT: float = 5.0
    CLAMAV_TIMEOUT: float = 30.0
    # clamd's INSTREAM MaxStreamSize is a server cap (compose: StreamMaxLength).
    # Guard BEFORE streaming: a bigger object is deterministically unscannable.
    CLAMAV_STREAM_MAX_BYTES: int = 50 * 1024 * 1024

    # --- ML pipeline (Phase 7) -----------------------------------------------
    # ML_STUB=1: workers use fixed-delay fakes returning deterministic labels
    # instead of real models. Real models only on explicit ask, never alongside
    # the full stack + Locust (16 GB host).
    ML_STUB: bool = True
    # Decompression-bomb guard (image pipeline): declared pixels above this are
    # rejected BEFORE any decode (checked on the header probe; also set as
    # Pillow's own MAX_IMAGE_PIXELS so a decode that slips past the probe dies
    # in the library guard).
    MAX_IMAGE_PIXELS: int = 30_000_000
    # CLIP zero-shot labels below this softmax confidence are dropped.
    LABEL_CONFIDENCE_THRESHOLD: float = 0.20
    # PDF text cap: keeps the GENERATED tsvector under PG's 1 MB limit and the
    # row small; extraction stops early once the cap is reached.
    PDF_TEXT_CHAR_CAP: int = 200_000

    # --- HTTP -------------------------------------------------------------------
    # Comma-separated origins; empty string disables CORS middleware.
    CORS_ORIGINS: str = ""
    # Phase 11: maximum JSON/API request body. Upload bytes never pass through
    # the API (presigned PUT straight to object storage), so 1 MiB is generous
    # for every real body and small enough that a memory-exhaustion attempt is
    # refused before it is buffered.
    MAX_REQUEST_BODY_BYTES: int = 1024 * 1024
    # Phase 12 admission control: the most requests one process will handle at
    # once. Beyond it the API answers 503 + Retry-After in milliseconds instead
    # of queueing work it cannot finish (the 1 000-user run answered some
    # requests after 11 minutes). 0 disables the cap.
    #
    # Sized against measured throughput, not the DB pool. One process served
    # ~50 req/s on the load-test host with the event loop pinned at 100 %, so an
    # in-flight cap of 200 meant a 200-deep queue and ~4 s of self-inflicted
    # latency for requests the process had already accepted. At the cap the
    # queue is 64 deep, i.e. ~1 s of wait at that rate, and a burst of slow
    # uploads still has room. Raise it only after measuring a higher per-process
    # rate; the way to serve more users is another replica.
    MAX_IN_FLIGHT_REQUESTS: int = 64
    ADMISSION_RETRY_AFTER_SECONDS: int = 1

    # --- observability (Phase 11) ------------------------------------------------
    # Bearer token for the operational endpoints (/metrics and the detailed
    # /readyz). The API serves metrics on the SAME port as the app, so a public
    # deployment would otherwise publish route names, traffic, error rates and
    # outbox backlog. REQUIRED in production (startup refuses without it);
    # empty in development, where the stack is bound to 127.0.0.1 only.
    OPS_TOKEN: SecretStr | None = None
    # Opt-in: with OTEL_ENABLED=false the global tracer stays a no-op and no
    # traceparent is written to outbox payloads.
    OTEL_ENABLED: bool = False
    OTEL_EXPORTER_OTLP_ENDPOINT: str = ""
    OTEL_SERVICE_NAME: str = "smart-file-handler-api"
    OTEL_SAMPLE_RATIO: float = 1.0
    OTEL_EXPORT_TIMEOUT: float = 5.0
    # Prometheus scrape ports for the non-API processes (the API serves
    # /metrics on its own port). The relay also samples outbox lag and queue
    # depth on this cadence.
    WORKER_METRICS_PORT: int = 9101
    RELAY_METRICS_PORT: int = 9102
    METRICS_SAMPLE_SECONDS: float = 15.0

    @property
    def is_production(self) -> bool:
        return self.ENV == "production"

    @property
    def ops_token(self) -> str | None:
        """OPS_TOKEN as a plain string, None when unset/empty (dev)."""
        if self.OPS_TOKEN is None:
            return None
        value = self.OPS_TOKEN.get_secret_value().strip()
        return value or None

    @property
    def cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    @property
    def max_upload_bytes(self) -> int:
        return self.MAX_UPLOAD_MB * 1024 * 1024

    @model_validator(mode="after")
    def _validate_secrets(self) -> Settings:
        """Reject weak secrets in production. Dev/test stay frictionless."""
        token = self.ops_token
        if self.is_production:
            if len(self.SECRET_KEY) < SECRET_KEY_MIN_LENGTH:
                raise ValueError(
                    f"SECRET_KEY must be at least {SECRET_KEY_MIN_LENGTH} "
                    "characters in production"
                )
            if self.SECRET_KEY.strip().lower() in _SECRET_KEY_PLACEHOLDERS:
                raise ValueError("SECRET_KEY cannot be a placeholder in production")
            # Fail closed: a production API without an ops token would publish
            # /metrics (route names, traffic, error rates, backlog) on its
            # public port.
            if token is None:
                raise ValueError("OPS_TOKEN is required in production")
            if len(token) < SECRET_KEY_MIN_LENGTH:
                raise ValueError(
                    f"OPS_TOKEN must be at least {SECRET_KEY_MIN_LENGTH} characters"
                )
        elif token is not None and len(token) < SECRET_KEY_MIN_LENGTH:
            raise ValueError(
                f"OPS_TOKEN must be at least {SECRET_KEY_MIN_LENGTH} characters"
            )
        return self


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Cached accessor. Tests clear the cache when they mutate env vars."""
    return Settings()  # type: ignore[call-arg]  # populated from env

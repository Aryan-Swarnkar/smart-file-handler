"""Password hashing, JWT access tokens, refresh-token material.

Pure functions only — no DB, no HTTP.

argon2 is CPU- and memory-heavy (64 MiB, 3 passes, ~100 ms) and is NOT safe to
run on the event loop: 1 000 queued logins blocked every endpoint for minutes
and allocated 64 MiB per in-flight hash (Phase 12 load test). The async
wrappers below run it in a worker thread through a per-event-loop
`CapacityLimiter`, so the loop stays responsive and concurrent hashes are
bounded by `ARGON2_CONCURRENCY` (memory ceiling = that count * 64 MiB).

The synchronous primitives stay public: they are the unit under test and the
thread-pool body, never called from a handler.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from weakref import WeakKeyDictionary

import jwt
from anyio import CapacityLimiter, to_thread
from argon2 import PasswordHasher
from argon2.exceptions import Argon2Error, VerifyMismatchError

from app.core.config import get_settings
from app.core.errors import UnauthorizedError

# argon2id defaults: 64 MiB memory, 3 iterations, 4 lanes — OWASP-aligned for
# interactive logins. Same hasher instance reuses the precomputed params.
_password_hasher = PasswordHasher()

# Constant-cost decoy for the "unknown email" path: verify against a throwaway
# hash so real-unknown and wrong-password logins take the same wall time and
# response timing cannot reveal whether an email exists (user enumeration).
_DUMMY_HASH = PasswordHasher().hash("timing-equalizer-not-a-real-password")


def hash_password(password: str) -> str:
    return _password_hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _password_hasher.verify(password_hash, password)
    except VerifyMismatchError:
        return False
    except Argon2Error:
        # Malformed/corrupted stored hash: treat as failed login, never 500.
        return False


def dummy_verify() -> None:
    with contextlib.suppress(VerifyMismatchError):
        _password_hasher.verify(_DUMMY_HASH, "wrong-on-purpose")


# One limiter per event loop. Tests create a fresh loop per test; a module-level
# limiter would be bound to the first one and raise on the next.
_limiters: WeakKeyDictionary[asyncio.AbstractEventLoop, CapacityLimiter] = (
    WeakKeyDictionary()
)


def _limiter() -> CapacityLimiter:
    loop = asyncio.get_running_loop()
    limiter = _limiters.get(loop)
    if limiter is None:
        limiter = CapacityLimiter(get_settings().ARGON2_CONCURRENCY)
        _limiters[loop] = limiter
    return limiter


async def hash_password_async(password: str) -> str:
    """argon2 hash off the event loop, bounded by ARGON2_CONCURRENCY."""
    return await to_thread.run_sync(hash_password, password, limiter=_limiter())


async def verify_password_async(password_hash: str, password: str) -> bool:
    """argon2 verify off the event loop, bounded by ARGON2_CONCURRENCY."""
    return await to_thread.run_sync(
        verify_password, password_hash, password, limiter=_limiter()
    )


async def dummy_verify_async() -> None:
    """Enumeration-safe timing decoy, off the event loop and equally bounded."""
    await to_thread.run_sync(dummy_verify, limiter=_limiter())


def create_access_token(user_id: uuid.UUID) -> tuple[str, int]:
    """HS256 JWT. Returns (token, expires_in_seconds)."""
    settings = get_settings()
    now = datetime.now(UTC)
    expires_in = settings.ACCESS_TOKEN_EXPIRE_MINUTES * 60
    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(seconds=expires_in),
        "typ": "access",  # never accept a token of another type
    }
    token = jwt.encode(payload, settings.SECRET_KEY, algorithm=settings.JWT_ALGORITHM)
    return token, expires_in


def decode_access_token(token: str) -> uuid.UUID:
    settings = get_settings()
    try:
        payload = jwt.decode(
            token, settings.SECRET_KEY, algorithms=[settings.JWT_ALGORITHM]
        )
    except jwt.ExpiredSignatureError as exc:
        raise UnauthorizedError("Token has expired.") from exc
    except jwt.InvalidTokenError as exc:
        raise UnauthorizedError("Invalid token.") from exc
    if payload.get("typ") != "access":
        raise UnauthorizedError("Invalid token.")
    try:
        return uuid.UUID(str(payload["sub"]))
    except (KeyError, ValueError) as exc:
        raise UnauthorizedError("Invalid token subject.") from exc


def new_refresh_token() -> tuple[str, str]:
    """256-bit opaque token; only its SHA-256 ever touches the database."""
    raw = secrets.token_urlsafe(32)  # ~256 bits of entropy
    return raw, hash_refresh_token(raw)


def hash_refresh_token(raw: str) -> str:
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def new_share_token() -> tuple[str, str]:
    """Public-link token: plaintext shown ONCE, sha256 hex stored (Phase 8).

    Same construction as refresh tokens (256-bit URL-safe secret, only the
    digest at rest) but a distinct name so the two lifetimes cannot be
    confused at a call site.
    """
    raw = secrets.token_urlsafe(32)
    return raw, hashlib.sha256(raw.encode("utf-8")).hexdigest()

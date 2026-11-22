"""JWT and password hashing utilities."""

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from threading import Lock
from uuid import uuid4

import bcrypt

from app.core import _jwt
from app.core.config import settings

# In-memory blocklist — lives per process. With multiple uvicorn workers a
# logout on worker A leaves the token usable on workers B…N until expiry.
# Move to a shared store (DB / Redis) when multi-worker becomes a goal.
_blocklist: dict[str, datetime] = {}
_blocklist_lock = Lock()


def _prune_blocklist() -> None:
    now = datetime.now(UTC)
    with _blocklist_lock:
        expired = [jti for jti, exp in _blocklist.items() if exp <= now]
        for jti in expired:
            del _blocklist[jti]


def blocklist_token(jti: str, expiry: datetime) -> None:
    _prune_blocklist()
    with _blocklist_lock:
        _blocklist[jti] = expiry


def is_token_blocked(jti: str) -> bool:
    # Prune on read too — a long-running process with rare logouts otherwise
    # never clears expired entries.
    _prune_blocklist()
    with _blocklist_lock:
        return jti in _blocklist


def verify_password(plain_password: str, hashed_password: str) -> bool:
    return bcrypt.checkpw(
        plain_password.encode("utf-8"),
        hashed_password.encode("utf-8"),
    )


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def create_access_token(
    subject: str | int,
    expires_delta: timedelta | None = None,
    claims: Mapping[str, object] | None = None,
) -> str:
    if expires_delta is None:
        # Late import to avoid a security ↔ settings_service ↔ schemas cycle.
        from app.services import settings_service

        expires_delta = timedelta(
            minutes=settings_service.get_effective_access_token_expire_minutes()
        )
    expire = datetime.now(UTC) + expires_delta
    return _encode(subject, expire, "access", claims)


def create_refresh_token(subject: str | int, claims: Mapping[str, object] | None = None) -> str:
    expire = datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days)
    return _encode(subject, expire, "refresh", claims)


def _encode(
    subject: str | int, expire: datetime, kind: str, claims: Mapping[str, object] | None
) -> str:
    payload = {
        **(claims or {}),
        "sub": str(subject),
        "exp": expire,
        "type": kind,
        "jti": uuid4().hex,
    }
    return _jwt.encode(payload, settings.secret_key, algorithm=settings.algorithm)


# SSE streams and Leaflet <img> tiles cannot send an Authorization header, so
# their auth has to ride in the URL — which proxies write to access logs. A
# dedicated short-lived ticket bounds that exposure to minutes (instead of the
# access token's TTL) and is useless against every header-authenticated route.
STREAM_TICKET_TTL = timedelta(minutes=5)


def create_stream_ticket(subject: str | int, claims: Mapping[str, object] | None = None) -> str:
    return _encode(subject, datetime.now(UTC) + STREAM_TICKET_TTL, "stream", claims)


def decode_token(token: str) -> dict[str, object]:
    return _jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])

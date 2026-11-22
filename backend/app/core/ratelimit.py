"""Simple in-memory rate limiter (no external dependencies)."""

from __future__ import annotations

import functools
import re
import time
from collections import defaultdict, deque
from collections.abc import Callable
from pathlib import Path
from threading import Lock

from app.core.config import settings


class RateLimiter:
    """Sliding-window rate limiter keyed by arbitrary string (e.g. client IP).

    Thread-safe; suitable for single-process deployments.
    """

    def __init__(self, max_calls: int, window_seconds: float) -> None:
        self._max = max_calls
        self._window = window_seconds
        self._calls: dict[str, deque[float]] = defaultdict(deque)
        self._lock = Lock()

    def _prune_key(self, key: str, cutoff: float) -> deque[float] | None:
        """Drop timestamps older than cutoff; evict the key entirely when empty.

        Must be called under self._lock. Returns the still-populated deque, or
        None if the key has been evicted — preventing the _calls dict from
        growing unbounded for bursty one-off sources (NAT-masked clients,
        scanners, etc.).
        """
        q = self._calls.get(key)
        if q is None:
            return None
        while q and q[0] < cutoff:
            q.popleft()
        if not q:
            del self._calls[key]
            return None
        return q

    def is_blocked(self, key: str) -> bool:
        """Return True if the key has exceeded the limit (check only, does not record)."""
        now = time.monotonic()
        with self._lock:
            q = self._prune_key(key, now - self._window)
            return q is not None and len(q) >= self._max

    def record(self, key: str) -> None:
        """Record one failed attempt for key."""
        now = time.monotonic()
        with self._lock:
            self._prune_key(key, now - self._window)
            self._calls[key].append(now)

    def retry_after(self, key: str) -> float:
        """Seconds until the oldest recorded attempt falls outside the window."""
        now = time.monotonic()
        with self._lock:
            q = self._prune_key(key, now - self._window)
            if q is None:
                return 0.0
            return max(0.0, q[0] + self._window - now)


class ConcurrencyLimiter:
    """Caps how many resources are held at once, per key and in total.

    Where RateLimiter caps the *rate* of new acquisitions, this caps how many
    are *held simultaneously*. Thread-safe; suitable for single-process
    deployments.
    """

    def __init__(self, max_per_key: int, max_total: int | Callable[[], int]) -> None:
        self._max_per_key = max_per_key
        self._max_total = max_total
        self._counts: dict[str, int] = {}
        self._total = 0
        self._lock = Lock()

    def try_acquire(self, key: str) -> bool:
        """Reserve one slot for key; return False (reserving nothing) when full."""
        max_total = self._max_total() if callable(self._max_total) else self._max_total
        with self._lock:
            held = self._counts.get(key, 0)
            if self._total >= max_total or held >= self._max_per_key:
                return False
            self._counts[key] = held + 1
            self._total += 1
            return True

    def release(self, key: str) -> None:
        """Give back one slot previously acquired for key (no-op at zero)."""
        with self._lock:
            held = self._counts.pop(key, 0)
            if not held:
                return
            if held > 1:
                self._counts[key] = held - 1
            self._total -= 1


# 5 failed login attempts per 15 minutes per address and account, and 50 per
# address over all accounts (against spraying one password over many names).
login_limiter = RateLimiter(max_calls=5, window_seconds=15 * 60)
login_address_limiter = RateLimiter(max_calls=50, window_seconds=15 * 60)

# 30 stream handshakes per minute per authenticated user — covers typical
# reconnect storms (tab restore, laptop wake) but blocks scripted connection
# floods. Keyed by user, not IP, so users behind one NAT or office proxy don't
# share a budget.
ws_connect_limiter = RateLimiter(max_calls=30, window_seconds=60)

# Setup's Apache process tuning writes both into etc/apache/conf.d/zzz_check_mk.conf.
_MAX_CLIENTS_RE = re.compile(
    r"^[ \t]*(?:MaxClients|MaxRequestWorkers)[ \t]+(\d+)[ \t]*$", re.I | re.M
)
_SERVER_LIMIT_RE = re.compile(r"^[ \t]*ServerLimit[ \t]+(\d+)[ \t]*$", re.I | re.M)


def site_stream_limit(apache_dir: Path | None = None) -> int:
    """How many streams the site holds at once.

    Each stream pins one of the site Apache's prefork workers, so the limit
    follows the worker count Setup's process tuning sets: five eighths of it (40
    of the default 64), so the GUI and REST API always keep workers, and never
    more than ``SSE_MAX_STREAMS_TOTAL``. Without a site the setting alone counts.
    """
    configured = settings.sse_max_streams_total
    if apache_dir is None:
        if not settings.checkmk_omd_root:
            return configured
        apache_dir = Path(settings.checkmk_omd_root) / "etc" / "apache"
    return max(min(configured, _site_workers(apache_dir, int(time.monotonic() // 10)) * 5 // 8), 1)


# Keyed by a ten-second slot: a burst of stream handshakes reads the Apache
# configuration once, and a change of the tuning counts within seconds.
@functools.lru_cache(maxsize=4)
def _site_workers(apache_dir: Path, _slot: int) -> int:
    files = [apache_dir / "apache.conf", *sorted((apache_dir / "conf.d").glob("*.conf"))]
    return _apache_workers(tuple((f, mtime) for f in files if (mtime := _mtime(f)) is not None))


def _mtime(path: Path) -> int | None:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


@functools.lru_cache(maxsize=1)
def _apache_workers(stamp: tuple[tuple[Path, int], ...]) -> int:
    """The worker processes Apache runs, from the last value it reads of each directive."""
    max_clients, server_limit = 64, None
    for path, _ in stamp:
        try:
            text = path.read_text(errors="replace")
        except OSError:
            continue
        if values := _MAX_CLIENTS_RE.findall(text):
            max_clients = int(values[-1])
        if values := _SERVER_LIMIT_RE.findall(text):
            server_limit = int(values[-1])
    return max(min(max_clients, server_limit or max_clients), 1)


sse_stream_limiter = ConcurrencyLimiter(
    max_per_key=settings.sse_max_streams_per_user, max_total=site_stream_limit
)

# Worldmap tile proxy: a pan/zoom burst legitimately pulls a few hundred tiles
# per minute; the cap only stops scripted cache-fill/bandwidth abuse.
tile_fetch_limiter = RateLimiter(max_calls=600, window_seconds=60)

"""
Rate Limiting Middleware
=========================
Redis-backed distributed rate limiter for production.
Uses sliding window algorithm with atomic Redis operations.

Features:
- Distributed rate limiting across multiple instances
- Sliding window for smooth rate limiting
- Per-IP and per-user rate limits
- Stricter limits for auth endpoints
- Graceful fallback to in-memory if Redis unavailable
"""
import re
import time
import logging
from collections import defaultdict
from typing import Dict, Tuple, Optional
from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from ..config import settings

logger = logging.getLogger(__name__)

# Try to import redis, fallback to in-memory if not available
try:
    import redis.asyncio as redis

    REDIS_AVAILABLE = True
except ImportError:
    REDIS_AVAILABLE = False
    logger.warning("Redis not available, using in-memory rate limiting")


# ROW (m) 8 Nov 2026: pratinjau CW = ember sendiri. Dulu SEMUA non-GET masuk ember tulis (100/60 dtk per pengguna); pratinjau
# +-2 POST per suntingan baris -> kasir grosir yang mengetik cepat menghabiskan ember dan SIMPAN sungguhan kena 429.
# DAFTAR PUTIH templat rute PERSIS (bukan awalan/akhiran longgar). Syarat masuk: handler NOL TULIS -- diukur 8 Nov: transaksi
# READ ONLY atau jalur tulis yang sama lalu ROLLBACK. Rute baru masuk sini hanya sesudah diukur sama.
PRATINJAU_NOL_TULIS = (
    "/api/sales-invoices/calculate", "/api/bills/calculate", "/api/expenses/calculate",
    "/api/purchase-orders/calculate", "/api/sales-orders/calculate", "/api/quotes/calculate",
    "/api/sales-invoices/preview-journal", "/api/bills/preview-journal", "/api/expenses/preview-journal",
    "/api/receive-payments/preview-journal", "/api/bill-payments/preview-journal",
    "/api/receive-payments/preview", "/api/bill-payments/preview", "/api/customer-deposits/preview",
    "/api/vendor-deposits/preview", "/api/credit-notes/preview", "/api/vendor-credits/preview",
    "/api/bank-transfers/preview", "/api/proformas/preview", "/api/employee-advances/preview",
    "/api/stock-transfers/preview", "/api/customers/preview", "/api/price-lists/preview", "/api/items/preview",
    "/api/quotes/{quote_id}/edit/preview", "/api/bills/{bill_id}/edit/preview",
    "/api/purchase-orders/{po_id}/edit/preview", "/api/sales-orders/{order_id}/edit/preview",
    "/api/customer-deposits/{deposit_id}/edit/preview", "/api/vendor-deposits/{deposit_id}/edit/preview",
    "/api/price-lists/{price_list_id}/items/{line_id}/edit/preview",
    "/api/price-lists/{price_list_id}/bulk/price/preview", "/api/price-lists/{price_list_id}/import/preview", "/api/price-lists/{price_list_id}/salin/preview", "/api/price-lists/{price_list_id}/import/baca", "/api/price-lists/{price_list_id}/status/preview", "/api/price-lists/{price_list_id}/default/preview",
    "/api/price-lists/{price_list_id}/delete/preview", "/api/price-lists/{price_list_id}/edit/preview",
    "/api/price-lists/{price_list_id}/items/{line_id}/delete/preview",
    "/api/sales-invoices/{invoice_id}/post/preview", "/api/bills/{bill_id}/post/preview",
    "/api/receive-payments/{payment_id}/post/preview", "/api/bill-payments/{payment_id}/post/preview",
    "/api/vendor-deposits/{deposit_id}/post/preview", "/api/credit-notes/{credit_note_id}/post/preview",
    "/api/vendor-credits/{vendor_credit_id}/post/preview", "/api/bank-transfers/{transfer_id}/post/preview",
    "/api/inventory/stok-baris", "/api/price-lists/resolve/{modul}",
)
_POLA_PRATINJAU = re.compile("^(?:" + "|".join(
    "/".join("[^/]+" if b.startswith("{") else re.escape(b) for b in t.split("/")) for t in PRATINJAU_NOL_TULIS) + ")$")


class RedisRateLimiter:
    """
    Redis-backed rate limiter using sliding window.
    Uses sorted sets for efficient windowed counting.
    """

    def __init__(self, redis_url: str):
        self.redis_url = redis_url
        self._client: Optional[redis.Redis] = None
        self._connected = False

    async def connect(self):
        """Initialize Redis connection"""
        if not REDIS_AVAILABLE:
            return False

        try:
            self._client = redis.from_url(
                self.redis_url,
                encoding="utf-8",
                decode_responses=True,
                socket_timeout=5,
                socket_connect_timeout=5,
                retry_on_timeout=True,
            )
            # Test connection
            await self._client.ping()
            self._connected = True
            logger.info("Redis rate limiter connected")
            return True
        except Exception as e:
            # JANGAN cetak `e`: pesan galat redis-py bisa memuat potongan URL/kata sandi.
            logger.error(f"Redis rate limiter connection failed ({type(e).__name__}) target={settings.REDIS_TARGET}")
            self._connected = False
            return False

    async def close(self):
        """Close Redis connection"""
        if self._client:
            await self._client.close()
            self._connected = False

    async def is_rate_limited(
        self, key: str, max_requests: int, window_seconds: int
    ) -> Tuple[bool, int, int]:
        """
        Check if key is rate limited using Redis sorted set.
        Returns: (is_limited, remaining_requests, retry_after_seconds)
        """
        if not self._connected or not self._client:
            return False, max_requests, 0

        try:
            now = time.time()
            window_start = now - window_seconds
            redis_key = f"ratelimit:{key}"

            # Use pipeline for atomic operations
            async with self._client.pipeline(transaction=True) as pipe:
                # Remove old entries
                pipe.zremrangebyscore(redis_key, 0, window_start)
                # Count current entries
                pipe.zcard(redis_key)
                # Add current request
                pipe.zadd(redis_key, {str(now): now})
                # Set expiry
                pipe.expire(redis_key, window_seconds + 1)

                results = await pipe.execute()
                request_count = results[1]  # zcard result

            if request_count >= max_requests:
                # Get oldest timestamp in window for retry-after
                oldest = await self._client.zrange(redis_key, 0, 0, withscores=True)
                if oldest:
                    oldest_time = oldest[0][1]
                    retry_after = int(oldest_time + window_seconds - now) + 1
                else:
                    retry_after = window_seconds
                return True, 0, max(1, retry_after)

            remaining = max_requests - request_count - 1
            return False, max(0, remaining), 0

        except Exception as e:
            logger.error(f"Redis rate limit error ({type(e).__name__}) target={settings.REDIS_TARGET}")
            # Fail open - allow request on error
            return False, max_requests, 0


class InMemoryRateLimiter:
    """
    Fallback in-memory rate limiter.
    Used when Redis is not available.
    """

    def __init__(self):
        self._requests: Dict[str, list] = defaultdict(list)
        self._last_cleanup = time.time()

    def is_rate_limited(
        self, key: str, max_requests: int, window_seconds: int
    ) -> Tuple[bool, int, int]:
        """Check if key is rate limited using sliding window"""
        current_time = time.time()
        window_start = current_time - window_seconds

        # Clean old requests outside window
        self._requests[key] = [ts for ts in self._requests[key] if ts > window_start]

        request_count = len(self._requests[key])

        if request_count >= max_requests:
            oldest = min(self._requests[key]) if self._requests[key] else current_time
            retry_after = int(oldest + window_seconds - current_time) + 1
            return True, 0, max(1, retry_after)

        # Add current request
        self._requests[key].append(current_time)
        remaining = max_requests - request_count - 1

        # Periodic cleanup
        if current_time - self._last_cleanup > 60:
            self._cleanup()
            self._last_cleanup = current_time

        return False, max(0, remaining), 0

    def _cleanup(self):
        """Remove stale entries"""
        current_time = time.time()
        max_window = 3600  # 1 hour max

        keys_to_delete = []
        for key, timestamps in self._requests.items():
            self._requests[key] = [
                ts for ts in timestamps if current_time - ts < max_window
            ]
            if not self._requests[key]:
                keys_to_delete.append(key)

        for key in keys_to_delete:
            del self._requests[key]


class RateLimitMiddleware(BaseHTTPMiddleware):
    """
    Production-ready rate limiter middleware.
    Uses Redis for distributed rate limiting with in-memory fallback.
    """

    _redis_limiter: Optional[RedisRateLimiter] = None
    _memory_limiter: Optional[InMemoryRateLimiter] = None
    _initialized = False

    def __init__(self, app):
        super().__init__(app)

        # Auth endpoints get stricter limits (brute force protection)
        self.auth_paths = {
            "/api/auth/login",
            "/api/auth/login/mfa",
            "/api/auth/register",
            "/api/auth/refresh",
            "/api/auth/forgot-password",
            "/api/auth/reset-password",
        }

        # Paths exempt from rate limiting
        self.exempt_paths = {
            "/api/events/stream",  # #26: SSE -- reconnect tak boleh memakan anggaran halaman
            "/healthz",
            "/health",
            "/docs",
            "/openapi.json",
            "/redoc",
            "/metrics",
        }

        # Fast paths - skip rate limit for speed-critical endpoints
        self.fast_paths = {
            "/api/products/search/pos",  # Autocomplete <100ms
            "/api/products/search/kulakan",  # Kulakan autocomplete
            "/api/products/barcode/",  # Barcode lookup
        }

    async def _ensure_initialized(self):
        """Lazy initialization of rate limiters"""
        if self._initialized:
            return

        # Try Redis first
        if REDIS_AVAILABLE and settings.REDIS_URL:
            self._redis_limiter = RedisRateLimiter(settings.REDIS_URL)
            connected = await self._redis_limiter.connect()
            if connected:
                self._initialized = True
                return

        # Fall back to in-memory
        logger.warning("Using in-memory rate limiter (not suitable for multi-instance)")
        self._memory_limiter = InMemoryRateLimiter()
        self._initialized = True

    def _get_client_key(self, request: Request) -> str:
        """Get unique identifier for client (IP + optional user ID)"""
        # SATU SUMBER: utils/client_ip. Dulu di sini `XFF.split(",")[0]`
        # -- elemen PERTAMA XFF, yang DIKIRIM KLIEN dan bisa dipalsukan.
        # Akibatnya kuota rate-limit bisa dielakkan dengan memutar XFF palsu.
        from ..utils.client_ip import get_client_ip

        client_ip = get_client_ip(request)

        # If authenticated, include user_id for per-user limiting
        user = getattr(request.state, "user", None)
        if user and user.get("user_id"):
            return f"user:{user['user_id']}"

        return f"ip:{client_ip}"

    def _bucket(self, path: str, method: str) -> str:
        """#26: tiga ember terpisah per pengguna -- auth (ketat), read (GET/HEAD, longgar:
        satu muatan dasbor memicu puluhan GET), write (ketat). Dulu SATU ember 100/menit
        untuk semuanya, sehingga beberapa tab pemilik bisa memicu 429."""
        if path in self.auth_paths:
            return "auth"
        if path.startswith("/api/public/d/"):
            return "publik"  # P5: tautan publik tanpa login -> per-IP ketat (tebak token + pemborosan render)
        if method in ("GET", "HEAD", "OPTIONS"):
            return "read"
        if method == "POST" and _POLA_PRATINJAU.match(path):
            return "pratinjau"  # ROW (m): pratinjau nol tulis tak memakan ember SIMPAN
        return "write"

    def _get_limits(self, path: str, method: str = "POST") -> Tuple[int, int]:
        """Get rate limit settings based on path + method"""
        b = self._bucket(path, method)
        if b == "auth":
            return settings.RATE_LIMIT_AUTH_REQUESTS, settings.RATE_LIMIT_AUTH_WINDOW
        if b == "read":
            return settings.RATE_LIMIT_READ_REQUESTS, settings.RATE_LIMIT_WINDOW
        if b == "pratinjau":
            return settings.RATE_LIMIT_PREVIEW_REQUESTS, settings.RATE_LIMIT_WINDOW
        if b == "publik":
            return 30, 60  # 30/menit per IP: cukup untuk pelanggan membuka ulang + unduh + suar
        return settings.RATE_LIMIT_REQUESTS, settings.RATE_LIMIT_WINDOW

    async def _check_rate_limit(
        self, client_key: str, path: str, method: str = "POST"
    ) -> Tuple[bool, int, int]:
        """Check rate limit using appropriate backend"""
        max_requests, window_seconds = self._get_limits(path, method)
        client_key = f"{client_key}:{self._bucket(path, method)}"

        if self._redis_limiter and self._redis_limiter._connected:
            return await self._redis_limiter.is_rate_limited(
                client_key, max_requests, window_seconds
            )
        elif self._memory_limiter:
            return self._memory_limiter.is_rate_limited(
                client_key, max_requests, window_seconds
            )
        else:
            # No limiter available, allow request
            return False, max_requests, 0

    async def _cek_kunci(self, key: str, max_requests: int, window_seconds: int) -> Tuple[bool, int, int]:
        """Satu pemeriksaan ember bernama (dipakai ember laju auth); backend sama dengan _check_rate_limit."""
        if self._redis_limiter and self._redis_limiter._connected:
            return await self._redis_limiter.is_rate_limited(key, max_requests, window_seconds)
        if self._memory_limiter:
            return self._memory_limiter.is_rate_limited(key, max_requests, window_seconds)
        return False, max_requests, 0

    async def dispatch(self, request: Request, call_next):
        # Skip if rate limiting disabled
        if not settings.RATE_LIMIT_ENABLED:
            return await call_next(request)

        path = request.url.path

        # Skip exempt paths
        if path in self.exempt_paths:
            return await call_next(request)

        # Skip fast paths (autocomplete etc)
        for fast_path in self.fast_paths:
            if path.startswith(fast_path):
                return await call_next(request)

        # Ensure initialized
        await self._ensure_initialized()

        client_key = self._get_client_key(request)
        is_limited, remaining, retry_after = await self._check_rate_limit(
            client_key, path, request.method
        )

        if is_limited:
            logger.warning(
                f"Rate limit exceeded for {client_key} on {path}",
                extra={
                    "client": client_key,
                    "path": path,
                    "retry_after": retry_after,
                    "event_type": "RATE_LIMITED",
                },
            )
            return JSONResponse(
                status_code=429,
                content={
                    "error": "Terlalu banyak permintaan.",
                    "code": "RATE_LIMIT_EXCEEDED",
                    "retry_after": retry_after,
                    "message": f"Terlalu banyak permintaan. Coba lagi dalam {retry_after} detik.",
                },
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Remaining": "0",
                },
            )

        # B4 (flag gelap AUTH_LAJU_V1): ember laju per-IP untuk signup/google/undangan; MATI = tak ada kode jalan di sini
        if settings.AUTH_LAJU_V1:
            from ..services import auth_laju as AL
            from ..utils.client_ip import get_client_ip

            for nama, mx, win in AL.aturan_untuk(path, request.method):
                lim, _, ra = await self._cek_kunci(AL.kunci_ip(get_client_ip(request), nama, win), mx, win)
                if lim:
                    logger.warning(f"Auth laju exceeded: {nama} {path}", extra={"path": path, "retry_after": ra, "event_type": "AUTH_LAJU"})
                    return JSONResponse(status_code=429, content=AL.badan_429(nama, ra),
                                        headers={"Retry-After": str(ra), "X-RateLimit-Remaining": "0"})

        # Add rate limit headers to response
        response = await call_next(request)
        max_requests, _ = self._get_limits(path, request.method)
        response.headers["X-RateLimit-Limit"] = str(max_requests)
        response.headers["X-RateLimit-Remaining"] = str(remaining)

        return response

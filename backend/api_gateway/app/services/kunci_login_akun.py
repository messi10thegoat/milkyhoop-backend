"""Penguncian login PER AKUN (TIKET-keamanan-kode-kontrol-akun, bagian tanpa migrasi; pola SaaS akuntansi).

AccountLockoutMiddleware hanya mengunci per IP dan di memori proses: penyerang yang memutar IP (atau mengenai worker berbeda)
bisa menebak sandi SATU akun tanpa batas. Di sini penghitung per email (sha256, email mentah tak disimpan) di Redis, bersama
untuk semua worker: MAKS_GAGAL kali kredensial salah dalam JENDELA_DTK -> akun dikunci KUNCI_DTK (429 ACCOUNT_LOCKED, Retry-After).
Login sukses mengosongkan penghitung. HANYA dipasang di POST /api/auth/login: jalur reset/ganti sandi (kelak) TIDAK ikut
terkunci, supaya pemilik akun yang terkunci tetap bisa memulihkan akunnya (syarat MASTER 4 Des; dijaga tes). Redis tak terjangkau = gagal-terbuka (dicatat), supaya Redis mati tak mengunci semua orang.
"""
from __future__ import annotations

import hashlib
import logging

from fastapi import HTTPException

logger = logging.getLogger(__name__)

MAKS_GAGAL = 10
JENDELA_DTK = 15 * 60
KUNCI_DTK = 15 * 60
_klien = None


def _id(email: str) -> str:
    return hashlib.sha256((email or "").strip().lower().encode()).hexdigest()[:32]


async def _redis():
    global _klien
    if _klien is None:
        import redis.asyncio as redis
        from ..config import settings
        _klien = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _klien


def galat_terkunci(sisa: int) -> HTTPException:
    menit = max(1, (int(sisa) + 59) // 60)
    return HTTPException(status_code=429, headers={"Retry-After": str(int(sisa))},
                         detail={"error_code": "ACCOUNT_LOCKED", "retry_after": int(sisa),
                                 "message": f"Terlalu banyak percobaan masuk yang gagal. Coba lagi dalam {menit} menit."})


async def cek(email: str) -> None:
    """Sebelum memanggil layanan auth: akun terkunci -> 429 (sandi TIDAK diperiksa, jadi tebakan saat terkunci tak berguna)."""
    try:
        r = await _redis()
        sisa = await r.ttl(f"login:kunci:{_id(email)}")
    except Exception as e:  # gagal-terbuka
        logger.warning("kunci_login_akun: redis tak terjangkau saat cek (%s)", type(e).__name__)
        return
    if sisa and sisa > 0:
        raise galat_terkunci(sisa)


async def gagal(email: str) -> bool:
    """Kredensial salah (401 saja; galat layanan 5xx tak dihitung). -> True bila percobaan ini MENGUNCI akun (pemanggil mencatat audit)."""
    h = _id(email)
    try:
        r = await _redis()
        n = await r.incr(f"login:gagal:{h}")
        if n == 1:
            await r.expire(f"login:gagal:{h}", JENDELA_DTK)
        if n >= MAKS_GAGAL:
            await r.set(f"login:kunci:{h}", "1", ex=KUNCI_DTK)
            await r.delete(f"login:gagal:{h}")
            logger.warning("kunci_login_akun: akun %s… dikunci %d dtk", h[:8], KUNCI_DTK)
            return True
    except Exception as e:
        logger.warning("kunci_login_akun: redis tak terjangkau saat catat gagal (%s)", type(e).__name__)
    return False


async def berhasil(email: str) -> None:
    try:
        r = await _redis()
        await r.delete(f"login:gagal:{_id(email)}")
    except Exception as e:
        logger.warning("kunci_login_akun: redis tak terjangkau saat bersihkan (%s)", type(e).__name__)

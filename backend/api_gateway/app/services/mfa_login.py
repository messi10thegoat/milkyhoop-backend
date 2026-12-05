"""Langkah MFA saat login (TIKET-keamanan-kode-kontrol-akun; GO pemilik LANGSUNG 5 Des). Flag gelap mfa_login_v1 per tenant.

Alur: sandi benar + pengguna ber-MFA (UserSecurity.twoFactorEnabled + totpSecret) -> token hasil auth_service DITAHAN di Redis
(mfa_tunda:<acak>, TTL 5 mnt) dan klien hanya menerima mfa_token. POST /auth/login/mfa {mfa_token, code} -> kode TOTP / cadangan benar
-> login diselesaikan lewat jalur yang SAMA dengan login biasa. Maks 5 kode salah per mfa_token (lalu dibuang; ulang dari sandi).
Redis mati saat MFA wajib = GAGAL-TERTUTUP (503), bukan melewati MFA."""

import hashlib
import json
import logging
import secrets

from fastapi import HTTPException

logger = logging.getLogger(__name__)

FLAG = "mfa_login_v1"
TTL_DTK = 300
MAKS_SALAH = 5
_klien = None


async def _redis():
    global _klien
    if _klien is None:
        import redis.asyncio as redis
        from ..config import settings
        _klien = redis.from_url(settings.REDIS_URL, decode_responses=True)
    return _klien


async def _pool():
    from .db_pool import get_db_pool
    return await get_db_pool()


async def wajib(user_id: str, tenant_id: str) -> bool:
    """MFA wajib di login bila flag tenant nyala DAN pengguna sudah mengaktifkan MFA."""
    pool = await _pool()
    async with pool.acquire() as c:
        if not await c.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tenant_id, FLAG):
            return False
        r = await c.fetchrow('SELECT "twoFactorEnabled" AS on_, "totpSecret" AS s FROM "UserSecurity" WHERE "userId" = $1', user_id)
    return bool(r and r["on_"] and r["s"])


def _galat_redis():
    return HTTPException(status_code=503, detail={"error_code": "MFA_TAK_TERSEDIA", "message": "Verifikasi dua langkah sedang tidak tersedia. Coba lagi sebentar."})


async def simpan_tunda(data: dict) -> str:
    tok = secrets.token_urlsafe(32)
    try:
        r = await _redis()
        await r.set(f"mfa_tunda:{tok}", json.dumps({**data, "salah": 0}, default=str), ex=TTL_DTK)
    except Exception as e:
        logger.warning("mfa_login: redis tak terjangkau saat simpan (%s)", type(e).__name__)
        raise _galat_redis()
    return tok


def _galat_token():
    return HTTPException(status_code=401, detail={"error_code": "MFA_KEDALUWARSA", "message": "Sesi verifikasi berakhir. Silakan masuk lagi."})


async def ambil(tok: str) -> dict:
    try:
        r = await _redis()
        isi = await r.get(f"mfa_tunda:{tok}") if tok else None
    except Exception as e:
        logger.warning("mfa_login: redis tak terjangkau saat ambil (%s)", type(e).__name__)
        raise _galat_redis()
    if not isi:
        raise _galat_token()
    return json.loads(isi)


async def catat_salah(tok: str, data: dict) -> int:
    """Kode salah: naikkan hitungan; sisa 0 -> buang token. Kembalikan sisa percobaan."""
    r = await _redis()
    data["salah"] = int(data.get("salah", 0)) + 1
    sisa = MAKS_SALAH - data["salah"]
    if sisa <= 0:
        await r.delete(f"mfa_tunda:{tok}")
    else:
        ttl = await r.ttl(f"mfa_tunda:{tok}")
        await r.set(f"mfa_tunda:{tok}", json.dumps(data, default=str), ex=max(int(ttl or 1), 1))
    return max(sisa, 0)


async def pakai(tok: str) -> bool:
    """Sekali pakai: True hanya untuk pemanggil pertama (cegah balapan dua permintaan dengan kode benar)."""
    r = await _redis()
    return bool(await r.delete(f"mfa_tunda:{tok}"))


async def cek_kode(user_id: str, code: str) -> str | None:
    """'totp' | 'cadangan' bila benar (kode cadangan dibakar), None bila salah."""
    from ..routers.mfa import verify_totp_code
    pool = await _pool()
    async with pool.acquire() as c:
        r = await c.fetchrow('SELECT "totpSecret" AS s, "mfaBackupCodes" AS b FROM "UserSecurity" WHERE "userId" = $1', user_id)
        if not r:
            return None
        if verify_totp_code(r["s"], code or ""):
            await c.execute('UPDATE "UserSecurity" SET "lastMfaVerification" = NOW() WHERE "userId" = $1', user_id)
            return "totp"
        h = hashlib.sha256((code or "").replace("-", "").replace(" ", "").upper().encode()).hexdigest()
        kode = list(r["b"] or [])
        if h in kode:
            kode[kode.index(h)] = None
            await c.execute('UPDATE "UserSecurity" SET "mfaBackupCodes" = $2, "lastMfaVerification" = NOW() WHERE "userId" = $1', user_id, kode)
            return "cadangan"
    return None

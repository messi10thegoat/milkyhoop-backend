"""Lupa / atur ulang sandi (TIKET-keamanan-kode-kontrol-akun; GO pemilik LANGSUNG 5 Des; tabel V527). Flag gelap reset_sandi_v1 per tenant
pengguna. Pola umum SaaS (Accurate/Xero): jawaban SAMA untuk email ada/tidak (tanpa orakel akun), token acak 32 bait di tautan email,
DB hanya menyimpan sha256-nya, berlaku 30 mnt, sekali pakai, token lama dibatalkan saat minta baru; sukses -> sandi bcrypt baru, SEMUA
refresh token dicabut (sesi lain keluar), kunci login akun dibersihkan."""

import hashlib
import logging
import secrets
from datetime import datetime, timedelta, timezone

import bcrypt
from fastapi import HTTPException

logger = logging.getLogger(__name__)

FLAG = "reset_sandi_v1"
BERLAKU_MENIT = 30
MIN_PANJANG = 8
BCRYPT_ROUNDS = 12   # sama dengan auth_service PasswordHandler
JEDA_DTK = 60          # per AKUN (melengkapi ember laju auth per IP 10/60 dtk): cegah bom email dari banyak IP
MAKS_PER_JAM = 5
PESAN_UMUM = "Bila email terdaftar, tautan untuk mengatur ulang sandi sudah dikirim. Periksa kotak masuk Anda."


def _hash(tok: str) -> str:
    return hashlib.sha256(tok.encode()).hexdigest()


async def buat_token(conn, email: str, ip: str | None) -> tuple[str, str] | None:
    """(email, token) bila akun ada & flag tenant nyala; None selain itu (pemanggil tetap menjawab PESAN_UMUM)."""
    u = await conn.fetchrow('SELECT id, email, "tenantId" AS t FROM "User" WHERE lower(email) = lower($1)', (email or "").strip())
    if not u or not u["t"]:
        return None
    if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", u["t"], FLAG):
        return None
    terkini = await conn.fetchrow("""SELECT COUNT(*) AS n, MAX(created_at) > NOW() - make_interval(secs => $2) AS baru
                                     FROM password_reset_tokens WHERE user_id = $1 AND created_at > NOW() - INTERVAL '1 hour'""", u["id"], JEDA_DTK)
    if terkini and (terkini["baru"] or terkini["n"] >= MAKS_PER_JAM):
        logger.warning("reset sandi: dibatasi per akun (jeda/kuota jam)")
        return None   # jawaban rute tetap PESAN_UMUM (tanpa orakel)
    tok = secrets.token_urlsafe(32)
    async with conn.transaction():
        await conn.execute("UPDATE password_reset_tokens SET used_at = NOW() WHERE user_id = $1 AND used_at IS NULL", u["id"])
        await conn.execute("INSERT INTO password_reset_tokens (user_id, token_hash, expires_at, ip_address) VALUES ($1, $2, $3, $4)",
                           u["id"], _hash(tok), datetime.now(timezone.utc) + timedelta(minutes=BERLAKU_MENIT), (ip or "")[:45] or None)
    return u["email"], tok


def _galat(kode: str, pesan: str, status: int = 400):
    return HTTPException(status_code=status, detail={"error_code": kode, "message": pesan})


async def atur_ulang(conn, tok: str, sandi: str) -> tuple[str, str]:
    """Pakai token -> sandi baru. Kembalikan (user_id, email). Token salah/kedaluwarsa/terpakai -> 400 RESET_TOKEN_TIDAK_SAH."""
    if not sandi or len(sandi) < MIN_PANJANG:
        raise _galat("SANDI_TERLALU_PENDEK", f"Sandi minimal {MIN_PANJANG} karakter.", 422)
    async with conn.transaction():
        r = await conn.fetchrow("""UPDATE password_reset_tokens SET used_at = NOW()
                                   WHERE token_hash = $1 AND used_at IS NULL AND expires_at > NOW()
                                   RETURNING user_id""", _hash(tok or ""))
        if not r:
            raise _galat("RESET_TOKEN_TIDAK_SAH", "Tautan atur ulang sandi tidak berlaku atau sudah dipakai. Minta tautan baru.")
        h = bcrypt.hashpw(sandi.encode(), bcrypt.gensalt(rounds=BCRYPT_ROUNDS)).decode()
        email = await conn.fetchval('UPDATE "User" SET "passwordHash" = $2 WHERE id = $1 RETURNING email', r["user_id"], h)
        await conn.execute("UPDATE refresh_tokens SET revoked_at = NOW() WHERE user_id = $1 AND revoked_at IS NULL", r["user_id"])
    return r["user_id"], email

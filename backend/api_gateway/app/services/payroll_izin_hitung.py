"""Hitung gaji menulis slip, jadi butuh izin buat (payroll C), bukan baca (pemetaan lama R). Flag gelap gaji_izin_hitung_v1:
mati = perilaku lama; nyala = C diperiksa lewat tabel rute middleware (salinan izin POST /api/payroll). Putusan pemilik LANGSUNG 5 Des."""
from fastapi import HTTPException, Request

FLAG = "gaji_izin_hitung_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
JALUR_BUAT = "/api/payroll"
PESAN = "Anda belum diberi izin menghitung penggajian. Hubungi pemilik usaha."


async def wajib(pool, tid: str, user: dict) -> None:
    """Koneksi dilepas sebelum mesin izin bertanya (Law 32). Pemeriksaan gagal = tertutup (galat naik)."""
    async with pool.acquire() as conn:
        nyala = (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True
    if not nyala:
        return
    from ..middleware.permission_middleware import izin_rute_pengguna
    if (await izin_rute_pengguna(user, [JALUR_BUAT], "POST")).get(JALUR_BUAT) is not True:
        raise HTTPException(403, detail={"code": "PERMISSION_DENIED", "message": PESAN})


async def pagar(request: Request) -> None:
    """Dependensi rute /calculate (jalan sebelum handler)."""
    from .db_pool import get_db_pool
    user = getattr(request.state, "user", None) or {}
    if not user.get("tenant_id"):
        return  # handler menjawab 401
    await wajib(await get_db_pool(), user["tenant_id"], user)

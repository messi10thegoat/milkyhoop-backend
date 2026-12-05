"""Rute warisan yang tabelnya tak pernah dibuat di prod (expense_policies, recurring_expenses): dulu 500; kini 503 berkalimat.
Bila tabelnya kelak ada, pagar ini lolos sendiri."""
from fastapi import HTTPException


def wajib_tabel(tabel: str, pesan: str):
    async def _cek():
        from .db_pool import get_db_pool
        pool = await get_db_pool()
        async with pool.acquire() as conn:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{tabel}") is None:
                raise HTTPException(503, detail={"code": "FITUR_BELUM_TERSEDIA", "message": pesan})
    return _cek

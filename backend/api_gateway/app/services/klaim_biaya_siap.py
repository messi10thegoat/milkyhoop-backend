"""Klaim biaya (expense_claims*) 4 Des 2026: tabelnya TIDAK ADA di DB prod (RECOVERY_MISSING_TABLES_BACKLOG) -> semua rute lama menjawab 500
"Failed to ...". Pagar ini membalas 503 berkode FITUR_BELUM_TERSEDIA SEBELUM handler jalan bila tabel tak ada; tabel ada = tak ada perubahan perilaku.
Hasil 'ada' di-cache per proses (tabel tak hilang); hasil 'tak ada' dicek ulang tiap permintaan (migrasi bisa datang kapan saja)."""
from .galat_berkode import GalatBerkode

SQL_TABEL = "SELECT to_regclass('public.expense_claims') IS NOT NULL AND to_regclass('public.expense_claim_lines') IS NOT NULL"
PESAN = "Fitur klaim biaya karyawan belum tersedia di usaha ini."
_ada = False


async def pagar_tabel() -> None:
    """Dependensi FastAPI untuk rute /expense-claims*."""
    global _ada
    if _ada:
        return
    from .db_pool import get_db_pool
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        if (await conn.fetchval(SQL_TABEL)) is not True:
            raise GalatBerkode(503, "FITUR_BELUM_TERSEDIA", PESAN)
    _ada = True

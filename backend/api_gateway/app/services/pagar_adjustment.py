"""T27 (11 Des 2026): pagar periode fiskal untuk penulis jurnal source_type ADJUSTMENT di Kas & Bank yang belum memeriksa periode:
(1) penyesuaian saldo rekening (bank_accounts.adjust_bank_balance, tanggal = adjustment_date);
(2) void mutasi manual jenis penyesuaian (kasbank_tulis.tulis_void_manual, tanggal = tanggal jurnal pembalik).
HANYA MENOLAK. Flag per tenant `kasbank_pagar_adjustment_v1` (tenant_features; MATI = perilaku lama persis).
Kode = 400 PERIODE_TERTUTUP, sama dengan pagar reklas_kelas_beban di modul yang sama."""
from fastapi import HTTPException

from . import teks_galat as tg

FLAG = "kasbank_pagar_adjustment_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_PERIODE = """SELECT period_name, status FROM fiscal_periods WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
ORDER BY start_date DESC LIMIT 1"""


async def jaga(conn, tid, tanggal) -> None:
    """Flag MATI -> tak memeriksa apa pun. Nyala + periode CLOSED/LOCKED -> 400 PERIODE_TERTUTUP. Tanpa periode / OPEN -> lolos."""
    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        return
    p = await conn.fetchrow(SQL_PERIODE, tid, tanggal)
    if p and p["status"] in ("CLOSED", "LOCKED"):
        raise HTTPException(status_code=400, detail={"code": "PERIODE_TERTUTUP", "message": tg.periode_tertutup(p["period_name"], p["status"])})

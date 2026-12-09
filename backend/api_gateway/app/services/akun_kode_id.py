"""Isian akun pada barang boleh berupa UUID akun ATAU kode akun (mis. '4-10100'; PONTE-011: kode yang dikirim FE dulu = 500 invalid UUID).
Kode dicari persis di CoA tenant (account_code); tak ketemu / ambigu = 422 AKUN_TAK_DITEMUKAN (bukan 500)."""
from uuid import UUID

from .galat_berkode import GalatBerkode

MEDAN_AKUN = ("sales_account_id", "purchase_account_id", "inventory_account_id", "cogs_account_id")
SQL_KODE = "SELECT id FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = $2 AND COALESCE(is_active, true) LIMIT 2"


def _uuid(v) -> bool:
    try:
        UUID(str(v))
        return True
    except (ValueError, AttributeError):
        return False


async def selesaikan(conn, tid: str, d: dict) -> dict:
    """Ganti kode akun di `d` (kamus pembaruan) menjadi UUID; nilai kosong/None/UUID dibiarkan."""
    for k in MEDAN_AKUN:
        v = d.get(k)
        if v in (None, "") or _uuid(v):
            continue
        baris = await conn.fetch(SQL_KODE, tid, str(v).strip())
        if len(baris) != 1:
            raise GalatBerkode(422, "AKUN_TAK_DITEMUKAN", f"Akun '{v}' tidak ditemukan di Daftar Akun.", field=k)
        d[k] = str(baris[0]["id"])
    return d

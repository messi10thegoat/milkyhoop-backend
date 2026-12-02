"""C0 (Kas&Bank paritas, flag gelap kasbank_akun_yatim_v1): akun CoA Kas/Bank TANPA baris rekening ("yatim") tampil di Kas & Bank, baca saja (pola Accurate: semua akun
bertipe Kas/Bank muncul). Akun = kode 1-101%/1-102% (sama dgn proyeksi arus kas), aktif, BUKAN induk (tak jadi parent_code akun lain), tak ada bank_accounts.coa_id.
Saldo = jurnal EFEKTIF (POSTED + is_effective_journal; sama dgn /balance). Tak menulis apa pun; tak membuat rekening."""
from . import teks_galat as tg

FLAG = "kasbank_akun_yatim_v1"

SQL_YATIM = """
SELECT c.id, c.account_code, c.name,
       COALESCE((SELECT SUM(jl.debit - jl.credit) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                  WHERE jl.account_id = c.id AND je.tenant_id = $1 AND je.status = 'POSTED' AND is_effective_journal(je.id)), 0) AS saldo
FROM chart_of_accounts c
WHERE c.tenant_id = $1 AND COALESCE(c.is_active, true)
  AND (c.account_code LIKE '1-101%' OR c.account_code LIKE '1-102%')
  AND NOT EXISTS (SELECT 1 FROM bank_accounts b WHERE b.tenant_id = c.tenant_id AND b.coa_id = c.id)
  AND NOT EXISTS (SELECT 1 FROM chart_of_accounts k WHERE k.tenant_id = c.tenant_id AND k.parent_code = c.account_code)
ORDER BY c.account_code
"""


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, FLAG)) is True


def baris(r) -> dict:
    return {"akun_id": str(r["id"]), "kode": r["account_code"], "nama": r["name"], "tanpa_rekening": True, "saldo": float(r["saldo"]),
            "saldo_text": tg.angka_laporan(r["saldo"], 2)}


async def daftar(conn, tid: str) -> dict:
    if not await aktif(conn, tid):
        return {"aktif": False, "items": [], "total": 0, "jumlah_saldo": 0.0, "jumlah_saldo_text": tg.angka_laporan(0, 2)}
    items = [baris(r) for r in await conn.fetch(SQL_YATIM, tid)]
    jumlah = sum(i["saldo"] for i in items)
    return {"aktif": True, "items": items, "total": len(items), "jumlah_saldo": jumlah, "jumlah_saldo_text": tg.angka_laporan(jumlah, 2)}

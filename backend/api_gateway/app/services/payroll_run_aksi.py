"""Hapus run gaji yang belum terbit + pratinjau jurnal terbit (flag gelap gaji_run_aksi_v1)."""
from decimal import Decimal

from fastapi import HTTPException

from .teks_giro_anggaran import uang_text

FLAG = "gaji_run_aksi_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
BOLEH_HAPUS = ("draft", "pending_approval", "approved", "rejected")
# pembayaran / gerakan kasbon hanya lahir sesudah terbit: bila ada, run punya jejak uang -> tak boleh dihapus
SQL_JEJAK = """SELECT EXISTS (SELECT 1 FROM payroll_payments WHERE payroll_id = $1)
    OR EXISTS (SELECT 1 FROM employee_advance_movements WHERE payroll_id = $1)"""
SQL_ANAK = ("DELETE FROM payroll_slip_lines WHERE payroll_id = $1",
            "DELETE FROM payroll_run_piece_lines WHERE payroll_id = $1",
            "DELETE FROM payroll_run_inputs WHERE payroll_id = $1",
            "DELETE FROM payroll_run_employees WHERE payroll_id = $1",
            "DELETE FROM payroll_allocations WHERE payroll_id = $1")
SQL_HAPUS = "DELETE FROM payroll_runs WHERE id = $1 AND tenant_id = $2"
SQL_JURNAL = """SELECT je.journal_number, je.journal_date, c.account_code, c.name AS akun, jl.debit, jl.credit, jl.memo
FROM journal_entries je
JOIN journal_lines jl ON jl.journal_id = je.id
JOIN chart_of_accounts c ON c.id = jl.account_id
WHERE je.id = $2 AND je.tenant_id = $1
ORDER BY jl.line_number"""


class HasilPratinjau(Exception):
    """Dilempar DI DALAM transaksi posting sesudah semua tulisan -> transaksi batal, hasil dibawa keluar."""

    def __init__(self, data):
        super().__init__("pratinjau")
        self.data = data


async def aktif(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def hapus(conn, tid: str, run) -> None:
    """run = baris payroll_runs yang SUDAH dikunci; dipanggil di dalam transaksi."""
    if run["status"] not in BOLEH_HAPUS or run["journal_id"] is not None:
        raise HTTPException(409, detail={"code": "RUN_GAJI_TIDAK_BISA_DIHAPUS",
                                         "message": "Penggajian yang sudah diterbitkan atau dibatalkan tidak bisa dihapus."})
    if await conn.fetchval(SQL_JEJAK, run["id"]):
        raise HTTPException(409, detail={"code": "RUN_GAJI_PUNYA_JEJAK",
                                         "message": "Penggajian ini sudah punya pembayaran atau potongan kasbon, jadi tidak bisa dihapus."})
    for q in SQL_ANAK:
        await conn.execute(q, run["id"])
    await conn.execute(SQL_HAPUS, run["id"], tid)


def susun_jurnal(rows) -> dict:
    """MURNI. Baris jurnal pratinjau -> baris + total debit/kredit."""
    baris, d, k = [], Decimal(0), Decimal(0)
    for r in rows:
        db, cr = Decimal(str(r["debit"] or 0)), Decimal(str(r["credit"] or 0))
        d, k = d + db, k + cr
        baris.append({"account_code": r["account_code"], "account_name": r["akun"], "debit": float(db), "credit": float(cr),
                      "debit_text": uang_text(int(round(db))), "credit_text": uang_text(int(round(cr))), "memo": r["memo"]})
    kepala = rows[0] if rows else None
    return {"journal_number": kepala["journal_number"] if kepala else None,
            "journal_date": kepala["journal_date"].isoformat() if kepala else None,
            "lines": baris, "total_debit": float(d), "total_credit": float(k),
            "total_debit_text": uang_text(int(round(d))), "total_credit_text": uang_text(int(round(k)))}


async def lempar_pratinjau(conn, tid: str, journal_id) -> None:
    raise HasilPratinjau(susun_jurnal(await conn.fetch(SQL_JURNAL, tid, journal_id)))

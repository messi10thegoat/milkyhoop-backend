"""Selisih rekonsiliasi — SATU rumus (ikut Accurate/QBO; tiket MASTER 3 Des, temuan FE3):
selisih = saldo akhir rekening koran − (saldo awal rekening koran + Σ baris tercocok BERTANDA), sampai sen.
Dipakai statistik sesi, respons sesi (detail/ringkasan/daftar) DAN /complete -> tombol Selesai tak bisa aktif lalu 409.
Baris rekening koran disimpan nominal positif + type credit/debit -> kredit (uang masuk) +, debit (uang keluar) −."""

from decimal import Decimal
from typing import Optional

from . import teks_galat as tg

SQL_TERCOCOK_BERTANDA = """SELECT COALESCE(SUM(CASE WHEN l.type = 'credit' THEN l.amount ELSE -l.amount END)
                                    FILTER (WHERE l.match_status = 'matched'), 0)
                           FROM bank_statement_lines_v2 l JOIN reconciliation_sessions s ON s.id = l.session_id
                           WHERE l.session_id = $1 AND s.tenant_id = $2"""


# + butir penyesuaian rekonsiliasi (jurnal REK-… terbit, services/rekon_penyesuaian) supaya sesi yang diselesaikan dengan penyesuaian tetap selisih 0
SQL_TERCOCOK_BANYAK = """SELECT x.session_id, COALESCE(SUM(x.v), 0) AS tercocok FROM (
    SELECT l.session_id, CASE WHEN l.type = 'credit' THEN l.amount ELSE -l.amount END AS v
    FROM bank_statement_lines_v2 l JOIN reconciliation_sessions s ON s.id = l.session_id
    WHERE l.session_id = ANY($1::uuid[]) AND s.tenant_id = $2 AND l.match_status = 'matched'
    UNION ALL
    SELECT ra.session_id, ra.amount FROM reconciliation_adjustments ra
    JOIN journal_entries je ON je.id = ra.journal_entry_id AND je.tenant_id = ra.tenant_id
    WHERE ra.session_id = ANY($1::uuid[]) AND ra.tenant_id = $2 AND je.status = 'POSTED' AND je.journal_number LIKE 'REK-%'
) x GROUP BY x.session_id"""


async def selisih_sesi(conn, tid: str, rows) -> dict:
    """SATU fungsi server untuk daftar DAN detail: {id sesi: (tercocok bertanda, selisih)} dari BARIS rekening koran, bukan kolom
    cache cleared_balance (bisa basi). rows: baris reconciliation_sessions (id + saldo awal/akhir). Sesi tanpa baris -> tercocok 0."""
    rows = list(rows)
    if not rows:
        return {}
    peta = {r["session_id"]: r["tercocok"] for r in await conn.fetch(SQL_TERCOCOK_BANYAK, [r["id"] for r in rows], tid)}
    out = {}
    for r in rows:
        t = _d(peta.get(r["id"]) or 0)
        out[r["id"]] = (t, hitung(r["statement_beginning_balance"], r["statement_ending_balance"], t))
    return out


def _d(x) -> Decimal:
    return Decimal(str(x)).quantize(Decimal("0.01"))


def hitung(awal, akhir, tercocok) -> Optional[Decimal]:
    """None bila saldo rekening koran belum lengkap."""
    if akhir is None or awal is None:
        return None
    return _d(akhir) - (_d(awal) + _d(tercocok or 0))


def saldo_tercocok(awal, tercocok) -> Optional[Decimal]:
    """Saldo buku yang sudah tercocok = saldo awal rekening koran + Σ baris tercocok BERTANDA (rumus TUNGGAL yang sama dengan hitung():
    selisih = akhir − saldo_tercocok). Sumber untuk header FE; kolom lama cleared_balance BUKAN sumber. None bila saldo awal belum ada."""
    if awal is None:
        return None
    return _d(awal) + _d(tercocok or 0)


def status_selesai(selisih: Optional[Decimal]) -> dict:
    """{can_complete, blocked_code, blocked_message} -- penentu SAMA untuk respons dan /complete."""
    if selisih is None:
        return {"can_complete": False, "blocked_code": "SELISIH_REKONSILIASI",
                "blocked_message": "Saldo rekening koran belum lengkap, jadi selisihnya belum bisa dihitung. Isi saldo awal dan akhir dulu."}
    if selisih != 0:
        return {"can_complete": False, "blocked_code": "SELISIH_REKONSILIASI",
                "blocked_message": f"Selisih {tg.rp(abs(selisih))} harus nol sebelum rekonsiliasi diselesaikan. Cocokkan atau catat "
                                   "transaksi yang belum ada di buku lewat Kas & Bank dulu."}
    return {"can_complete": True, "blocked_code": None, "blocked_message": None}

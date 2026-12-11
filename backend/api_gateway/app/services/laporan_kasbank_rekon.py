"""Laporan Kas & Bank: Transaksi Bank Terekonsiliasi / belum Terekonsiliasi (flag laporan_kasbank_v1, GET saja, tanpa migrasi).

Angka = baris jurnal pada akun kas/bank rekening itu (journal-derived, Iron Law 1/16). Status rekonsiliasi dibaca dari baris
bank_transactions yang tertaut ke jurnal itu (is_reconciled OR reconciliation_status='RECONCILED' — kedua penanda dipakai kode lain,
mis. kasbank_void_bisa). Jurnal pada akun kas/bank TANPA baris bank_transactions (mis. jurnal manual) tak bisa direkonsiliasi lewat modul ->
dihitung BELUM terekonsiliasi dan ditandai `tanpa_catatan_bank` (jujur, bukan disembunyikan).
Kontrol: terekonsiliasi + belum == seluruh mutasi periode pada akun itu (masuk/keluar), tak ada baris hilang/ganda.
"""
from datetime import date
from decimal import Decimal

from .laporan_kasbank import MAKS_BARIS, U, rek_dict

SQL_REKON = """SELECT jl.id AS line_id, jl.debit, jl.credit, je.id AS journal_id, je.journal_number, je.journal_date, je.description, je.source_type,
       bt.id AS bank_transaction_id,
       (bt.id IS NOT NULL AND (COALESCE(bt.is_reconciled, false) OR bt.reconciliation_status = 'RECONCILED')) AS rekon,
       bt.reconciled_at, bt.reconciled_session_id, (bt.id IS NULL) AS tanpa_catatan_bank
FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
LEFT JOIN LATERAL (SELECT b.id, b.is_reconciled, b.reconciliation_status, b.reconciled_at, b.reconciled_session_id
                   FROM bank_transactions b
                   WHERE b.tenant_id = $1 AND b.journal_id = je.id AND b.bank_account_id = $6 AND b.status <> 'VOIDED'
                   ORDER BY b.created_at LIMIT 1) bt ON true
WHERE je.tenant_id = $1 AND jl.account_id = $2 AND is_effective_journal(je.id)
  AND je.journal_date >= $3::date AND je.journal_date <= $4::date
ORDER BY je.journal_date, je.created_at, je.journal_number, jl.line_number
LIMIT $5"""

# kontrol INDEPENDEN: agregat langsung dari buku besar (bukan dari baris di atas)
SQL_TOTAL_GL = """SELECT COALESCE(SUM(jl.debit), 0) AS masuk, COALESCE(SUM(jl.credit), 0) AS keluar
FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
WHERE je.tenant_id = $1 AND jl.account_id = $2 AND is_effective_journal(je.id)
  AND je.journal_date >= $3::date AND je.journal_date <= $4::date"""

STATUS = ("terekonsiliasi", "belum")


def _baris(r) -> dict:
    d, k = Decimal(str(r["debit"])), Decimal(str(r["credit"]))
    return {"tanggal": str(r["journal_date"]), "nomor": r["journal_number"], "uraian": r["description"], "sumber": r["source_type"],
            "journal_id": str(r["journal_id"]), "bank_transaction_id": str(r["bank_transaction_id"]) if r["bank_transaction_id"] else None,
            "masuk": U(d), "keluar": U(k), "tanpa_catatan_bank": bool(r["tanpa_catatan_bank"]),
            "tanggal_rekon": str(r["reconciled_at"])[:10] if r["rekon"] and r["reconciled_at"] else None,
            "sesi_id": str(r["reconciled_session_id"]) if r["rekon"] and r["reconciled_session_id"] else None}


def laporan(status: str, rekening, sql_rows: list, dari: date, sampai: date, terpotong: bool, total_gl=None) -> dict:
    """status 'terekonsiliasi' | 'belum'. Satu rekening (Accurate: per bank). `sql_rows` = hasil SQL_REKON (semua status) agar kontrol bisa membandingkan."""
    assert status in STATUS
    pilih = [r for r in sql_rows if bool(r["rekon"]) == (status == "terekonsiliasi")]
    lain = [r for r in sql_rows if bool(r["rekon"]) != (status == "terekonsiliasi")]
    s = lambda rows, f: sum((Decimal(str(r[f])) for r in rows), Decimal(0))
    masuk, keluar = s(pilih, "debit"), s(pilih, "credit")
    gl_masuk, gl_keluar = (Decimal(str(total_gl["masuk"])), Decimal(str(total_gl["keluar"]))) if total_gl is not None else (s(sql_rows, "debit"), s(sql_rows, "credit"))
    kelompok_lain = "belum" if status == "terekonsiliasi" else "terekonsiliasi"
    return {"status": status, "rekening": rek_dict(rekening), "dari": str(dari), "sampai": str(sampai),
            "baris": [_baris(r) for r in pilih], "jumlah_baris": len(pilih), "total_masuk": U(masuk), "total_keluar": U(keluar), "bersih": U(masuk - keluar),
            "lawan_status": {"status": kelompok_lain, "jumlah_baris": len(lain), "total_masuk": U(s(lain, "debit")), "total_keluar": U(s(lain, "credit"))},
            "kontrol": {"mutasi_periode_masuk": U(gl_masuk), "mutasi_periode_keluar": U(gl_keluar),
                        "selisih": U(Decimal(0) if terpotong else abs(s(sql_rows, "debit") - gl_masuk) + abs(s(sql_rows, "credit") - gl_keluar)),
                        "dihitung": not terpotong},
            "terpotong": terpotong, "maks_baris": MAKS_BARIS, "satuan_text": "Rupiah"}

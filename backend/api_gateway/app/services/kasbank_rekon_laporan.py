"""C3-laporan Kas&Bank: Laporan Rekonsiliasi Bank per sesi (pola Accurate/QBO "Reconciliation Report"). READ ONLY, tanpa migrasi.
Bentuk Accurate: Saldo rekening koran + setoran dalam perjalanan - pembayaran belum cair = saldo bank disesuaikan; dibanding saldo buku (jurnal efektif s.d. tanggal rekening koran).
Penentu MURNI `susun` (angka dari SQL router); `csv_dari` hanya penyajian. Angka mentah tetap; *_text ADITIF (angka_laporan)."""
import csv
import io
from decimal import Decimal

from .teks_giro_anggaran import uang_text

SQL_BUKU = """SELECT COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
              WHERE jl.account_id = $1 AND je.tenant_id = $2 AND je.status = 'POSTED' AND is_effective_journal(je.id) AND je.journal_date <= $3"""
SQL_BELUM_CAIR = """SELECT bt.id, bt.transaction_date, bt.description, bt.reference_number, jl.debit - jl.credit AS amount
                    FROM bank_transactions bt JOIN journal_entries je ON je.id = bt.journal_id
                    JOIN journal_lines jl ON jl.journal_id = je.id AND jl.account_id = $1
                    WHERE bt.bank_account_id = $2 AND bt.tenant_id = $3 AND bt.transaction_date <= $4
                      AND COALESCE(bt.is_cleared, false) = false AND je.status = 'POSTED' AND is_effective_journal(je.id)
                    ORDER BY bt.transaction_date, bt.created_at"""
SQL_TERCOCOK = """SELECT bsl.date, bsl.description, bsl.reference, bsl.amount, bsl.type FROM bank_statement_lines_v2 bsl
                  WHERE bsl.session_id = $1 AND bsl.tenant_id = $2 AND bsl.match_status = 'matched' ORDER BY bsl.date, bsl.created_at"""
SQL_TAK_COCOK = """SELECT bsl.date, bsl.description, bsl.reference, bsl.amount, bsl.type FROM bank_statement_lines_v2 bsl
                   WHERE bsl.session_id = $1 AND bsl.tenant_id = $2 AND bsl.match_status IN ('unmatched','partially_matched') ORDER BY bsl.date, bsl.created_at"""


def _baris(r, buku: bool) -> dict:
    jumlah = Decimal(str(r["amount"]))
    if not buku and r["type"] == "debit":
        jumlah = -jumlah  # baris rekening koran: debit = uang keluar
    return {"tanggal": str(r["date"] if not buku else r["transaction_date"]), "keterangan": r["description"],
            "referensi": r["reference_number"] if buku else r["reference"], "jumlah": jumlah, "jumlah_text": uang_text(jumlah)}


def susun(sesi: dict, saldo_buku, belum_cair: list, tercocok: list, tak_cocok: list) -> dict:
    """sesi = {account_name, statement_date, statement_end_date, statement_ending_balance, status}. belum_cair/tercocok/tak_cocok = baris SQL (dict-like)."""
    bank = Decimal(str(sesi["statement_ending_balance"]))
    dlm = [_baris(r, True) for r in belum_cair]
    masuk = sum((b["jumlah"] for b in dlm if b["jumlah"] > 0), Decimal(0))
    keluar = sum((b["jumlah"] for b in dlm if b["jumlah"] < 0), Decimal(0))  # negatif
    disesuaikan = bank + masuk + keluar
    buku = Decimal(str(saldo_buku))
    selisih = disesuaikan - buku
    rk = {"saldo_rekening_koran": bank, "setoran_dalam_perjalanan": masuk, "pembayaran_belum_cair": keluar,
          "saldo_bank_disesuaikan": disesuaikan, "saldo_buku": buku, "selisih": selisih}
    return {"rekening": sesi["account_name"], "tanggal_rekening_koran": str(sesi["statement_end_date"]), "status": sesi["status"],
            "ringkasan": {**rk, **{k + "_text": uang_text(v) for k, v in rk.items()}}, "seimbang": selisih == 0,
            "belum_cair": dlm, "tercocok": [_baris(r, False) for r in tercocok], "tak_cocok": [_baris(r, False) for r in tak_cocok]}


def csv_dari(lap: dict) -> str:
    o = io.StringIO()
    w = csv.writer(o)
    w.writerow(["Laporan Rekonsiliasi Bank", lap["rekening"], lap["tanggal_rekening_koran"]])
    for k, label in (("saldo_rekening_koran", "Saldo rekening koran"), ("setoran_dalam_perjalanan", "Setoran dalam perjalanan"),
                     ("pembayaran_belum_cair", "Pembayaran belum cair"), ("saldo_bank_disesuaikan", "Saldo bank disesuaikan"),
                     ("saldo_buku", "Saldo buku"), ("selisih", "Selisih")):
        w.writerow([label, lap["ringkasan"][k + "_text"]])
    for judul, kunci in (("Belum cair (buku)", "belum_cair"), ("Tercocok", "tercocok"), ("Belum dicocokkan (rekening koran)", "tak_cocok")):
        w.writerow([])
        w.writerow([judul])
        w.writerow(["Tanggal", "Keterangan", "Referensi", "Jumlah"])
        for b in lap[kunci]:
            w.writerow([b["tanggal"], b["keterangan"], b["referensi"] or "", b["jumlah_text"]])
    return o.getvalue()

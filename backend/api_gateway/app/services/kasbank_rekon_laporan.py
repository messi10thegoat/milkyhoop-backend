"""C3-laporan Kas&Bank: Laporan Rekonsiliasi Bank per sesi (pola Accurate/QBO "Reconciliation Report"). READ ONLY, tanpa migrasi.
Bentuk Accurate: Saldo rekening koran + setoran dalam perjalanan - pembayaran belum cair = saldo bank disesuaikan; dibanding saldo buku (jurnal efektif s.d. tanggal rekening koran).
Penentu MURNI `susun` (angka dari SQL router); `csv_dari` hanya penyajian. Angka mentah tetap; *_text ADITIF (angka_laporan)."""
import io
from decimal import Decimal

from .netral_formula import PenulisCsv
from .teks_giro_anggaran import uang_text
from .teks_galat import tanggal_panjang, tanggal_pendek


def _tgl_text(x) -> str:
    """Teks tanggal server (format laporan K&B lain: '12 Okt 2026'); kosong -> ''."""
    return tanggal_pendek(x) if x else ""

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
    tgl = r["date"] if not buku else r["transaction_date"]
    return {"tanggal": str(tgl), "tanggal_text": _tgl_text(tgl), "keterangan": r["description"],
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
    return {"rekening": sesi["account_name"], "tanggal_rekening_koran": str(sesi["statement_end_date"]),
            "tanggal_rekening_koran_text": tanggal_panjang(sesi["statement_end_date"]) if sesi["statement_end_date"] else "", "status": sesi["status"],
            "ringkasan": {**rk, **{k + "_text": uang_text(v) for k, v in rk.items()}}, "seimbang": selisih == 0,
            "belum_cair": dlm, "tercocok": [_baris(r, False) for r in tercocok], "tak_cocok": [_baris(r, False) for r in tak_cocok]}


def csv_dari(lap: dict) -> str:
    o = io.StringIO()
    w = PenulisCsv(o)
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


# ---------------------------------------------------------------- #4/#5 dua tampilan arah rekonsiliasi (pola Accurate)
# #4 "Jurnal terhadap Rekening Koran" (sisi=jurnal): SEMUA mutasi buku rekening sampai tanggal rekening koran, tiap baris cocok/belum + pasangannya di koran.
# #5 "Rekening Koran terhadap Jurnal" (sisi=koran): SEMUA baris rekening koran sesi, tiap baris cocok/belum/dikecualikan + pasangannya di buku. READ ONLY.
SQL_SISI_JURNAL = """SELECT bt.id, bt.transaction_date AS tanggal, bt.description AS keterangan, bt.reference_number AS referensi, jl.debit - jl.credit AS jumlah,
       COALESCE(bt.is_cleared, false) AS cocok, bsl.date AS p_tanggal, bsl.description AS p_keterangan, bsl.amount AS p_jumlah, bsl.type AS p_tipe
FROM bank_transactions bt JOIN journal_entries je ON je.id = bt.journal_id
JOIN journal_lines jl ON jl.journal_id = je.id AND jl.account_id = $1
LEFT JOIN bank_statement_lines_v2 bsl ON bsl.id = bt.matched_statement_line_id AND bsl.tenant_id = $3
WHERE bt.bank_account_id = $2 AND bt.tenant_id = $3 AND bt.transaction_date <= $4 AND je.status = 'POSTED' AND is_effective_journal(je.id)
ORDER BY bt.transaction_date, bt.created_at"""
SQL_SISI_KORAN = """SELECT bsl.id, bsl.date AS tanggal, bsl.description AS keterangan, bsl.reference AS referensi, bsl.amount AS jumlah, bsl.type AS tipe, bsl.match_status AS status_koran,
       bt.transaction_date AS p_tanggal, bt.description AS p_keterangan, bt.reference_number AS p_referensi
FROM bank_statement_lines_v2 bsl
LEFT JOIN LATERAL (SELECT b.transaction_date, b.description, b.reference_number FROM reconciliation_matches rm JOIN bank_transactions b ON b.id = rm.transaction_id
                   WHERE rm.statement_line_id = bsl.id ORDER BY rm.created_at LIMIT 1) bt ON true
WHERE bsl.session_id = $1 AND bsl.tenant_id = $2 ORDER BY bsl.date, bsl.created_at"""


def susun_sisi(sisi: str, status: str, rows: list) -> dict:
    """MURNI. sisi=jurnal|koran; status=semua|cocok|belum. -> {sisi, status, jumlah, total, total_cocok, total_belum, baris[...]}. Baris koran debit = keluar (negatif)."""
    out, t_c, t_b = [], Decimal(0), Decimal(0)
    for r in rows:
        j = Decimal(str(r["jumlah"]))
        if sisi == "koran":
            if r["tipe"] == "debit":
                j = -j
            st = "dikecualikan" if r["status_koran"] == "excluded" else ("cocok" if r["status_koran"] == "matched" else "belum")
            pas = {"tanggal": str(r["p_tanggal"]), "tanggal_text": _tgl_text(r["p_tanggal"]), "keterangan": r["p_keterangan"], "referensi": r["p_referensi"]} if r["p_tanggal"] else None
        else:
            st = "cocok" if r["cocok"] else "belum"
            pj = None
            if r["p_tanggal"]:
                pj = Decimal(str(r["p_jumlah"]))
                pj = -pj if r["p_tipe"] == "debit" else pj
            pas = {"tanggal": str(r["p_tanggal"]), "tanggal_text": _tgl_text(r["p_tanggal"]), "keterangan": r["p_keterangan"], "jumlah": pj, "jumlah_text": uang_text(pj)} if r["p_tanggal"] else None
        if status != "semua" and st != status:
            continue
        if st == "cocok":
            t_c += j
        elif st == "belum":
            t_b += j
        out.append({"tanggal": str(r["tanggal"]), "tanggal_text": _tgl_text(r["tanggal"]), "keterangan": r["keterangan"], "referensi": r["referensi"], "jumlah": j, "jumlah_text": uang_text(j), "status": st, "pasangan": pas})
    return {"sisi": sisi, "status": status, "jumlah": len(out), "total_cocok": t_c, "total_belum": t_b, "total": t_c + t_b, "total_cocok_text": uang_text(t_c),
            "total_belum_text": uang_text(t_b), "baris": out}


def csv_sisi(lap: dict, rekening: str) -> str:
    o = io.StringIO()
    w = PenulisCsv(o)
    w.writerow(["Rekonsiliasi Bank - " + ("Jurnal terhadap Rekening Koran" if lap["sisi"] == "jurnal" else "Rekening Koran terhadap Jurnal"), rekening])
    w.writerow(["Tanggal", "Keterangan", "Referensi", "Jumlah", "Status", "Pasangan tanggal", "Pasangan keterangan"])
    for b in lap["baris"]:
        p = b["pasangan"] or {}
        w.writerow([b["tanggal"], b["keterangan"], b["referensi"] or "", b["jumlah_text"], b["status"], p.get("tanggal", ""), p.get("keterangan", "")])
    w.writerow([])
    w.writerow(["Total cocok", lap["total_cocok_text"]])
    w.writerow(["Total belum cocok", lap["total_belum_text"]])
    return o.getvalue()

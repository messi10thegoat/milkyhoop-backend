"""1211d (MASTER): laporan rekonsiliasi /report + /report/detail memuat teks tanggal server: tanggal_text, tanggal_rekening_koran_text, pasangan.tanggal_text. Medan lama tetap."""
from datetime import date

from app.services import kasbank_rekon_laporan as KR

SESI = {"account_name": "BCA", "statement_date": date(2026, 11, 1), "statement_end_date": date(2026, 11, 30), "statement_ending_balance": 1000, "status": "in_progress"}


def test_report_tanggal_text_dan_medan_lama_tetap():
    bc = [{"id": 1, "transaction_date": date(2026, 11, 28), "description": "Setor", "reference_number": "R1", "amount": 500}]
    tc = [{"date": date(2026, 11, 3), "description": "Bunga", "reference": None, "amount": 10, "type": "credit"}]
    r = KR.susun(SESI, 1500, bc, tc, [])
    assert r["tanggal_rekening_koran"] == "2026-11-30" and r["tanggal_rekening_koran_text"] == "30 November 2026"
    assert r["belum_cair"][0]["tanggal"] == "2026-11-28" and r["belum_cair"][0]["tanggal_text"] == "28 Nov 2026"
    assert r["tercocok"][0]["tanggal_text"] == "3 Nov 2026"


def test_detail_sisi_tanggal_text_baris_dan_pasangan():
    koran = [{"tanggal": date(2026, 11, 3), "keterangan": "Bunga", "referensi": None, "jumlah": 10, "tipe": "credit", "status_koran": "matched",
              "p_tanggal": date(2026, 11, 4), "p_keterangan": "Bunga bank", "p_referensi": "J9"},
             {"tanggal": date(2026, 11, 5), "keterangan": "Biaya", "referensi": None, "jumlah": 5, "tipe": "debit", "status_koran": "unmatched",
              "p_tanggal": None, "p_keterangan": None, "p_referensi": None}]
    r = KR.susun_sisi("koran", "semua", koran)
    assert r["baris"][0]["tanggal_text"] == "3 Nov 2026" and r["baris"][0]["pasangan"]["tanggal_text"] == "4 Nov 2026"
    assert r["baris"][0]["pasangan"]["tanggal"] == "2026-11-04" and r["baris"][1]["pasangan"] is None
    jurnal = [{"tanggal": date(2026, 11, 3), "keterangan": "Setor", "referensi": "R1", "jumlah": 10, "cocok": True,
               "p_tanggal": date(2026, 11, 2), "p_keterangan": "Setoran", "p_jumlah": 10, "p_tipe": "credit"}]
    assert KR.susun_sisi("jurnal", "semua", jurnal)["baris"][0]["pasangan"]["tanggal_text"] == "2 Nov 2026"

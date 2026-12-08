"""Asap U2 kaos 8 Des: panel Biaya 'Total —' karena dokumen_biaya mengirim jumlah ANGKA; FE (biaya.ts teks()) menampilkan teks server apa adanya."""
import asyncio
import os

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

from app.milkybook.paket import pembelian as PB


def test_jumlah_biaya_teks_rupiah_server():
    d, _ = asyncio.run(PB.dokumen_biaya({}, {"untuk": "BBM", "jumlah": 100000, "tanggal": "2026-12-08", "siap": True}, None))
    assert d["jumlah"] == "Rp 100.000"


def test_jumlah_kosong_tetap_none():
    d, _ = asyncio.run(PB.dokumen_biaya({}, {"untuk": "BBM", "jumlah": None}, None))
    assert d["jumlah"] is None


def test_jurnal_rencana_biaya_debit_beban_kredit_kas():
    """U2b: panel Biaya menampilkan jurnal otomatis dari SERVER (D beban / K kas), sama seperti pembelian."""
    d, _ = asyncio.run(PB.dokumen_biaya({}, {"untuk": "BBM", "jumlah": 100000, "siap": True,
                                             "akun": {"id": "a", "nama": "Beban Transportasi"}, "dari": {"id": "k", "nama": "Kas Kecil"}}, None))
    j = d["jurnal_rencana"]["baris"]
    assert j[0]["akun"]["nama"] == "Beban Transportasi" and j[0]["debit"]["teks"] == "Rp 100.000" and j[0]["kredit"] is None
    assert j[1]["akun"]["nama"] == "Kas Kecil" and j[1]["kredit"]["teks"] == "Rp 100.000" and j[1]["debit"] is None


def test_jurnal_rencana_biaya_belum_siap_none():
    d, _ = asyncio.run(PB.dokumen_biaya({}, {"untuk": "BBM", "jumlah": 100000, "siap": False, "akun": None}, None))
    assert d["jurnal_rencana"] is None

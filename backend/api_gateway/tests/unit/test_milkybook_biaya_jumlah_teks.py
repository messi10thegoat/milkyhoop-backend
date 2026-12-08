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

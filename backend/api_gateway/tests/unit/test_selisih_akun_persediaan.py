"""Laporan Selisih saldo akun persediaan vs nilai barang (ikut Accurate) -- penyusun murni."""
from decimal import Decimal as D

from app.services.laporan_selisih_akun_persediaan import susun

COA = {"a1": ("1-10600", "Persediaan Barang"), "a2": ("1-10610", "Persediaan Bahan")}


def test_cocok_dan_selisih_per_akun():
    r = susun({"a1": [(10, D("1000"))], "a2": [(5, D("200"))]}, {"a1": D("10000"), "a2": D("900")}, COA, 0)
    b = {x["akun"]["id"]: x for x in r["baris"]}
    assert b["a1"]["status"] == "cocok" and b["a1"]["selisih"] == 0
    assert b["a2"]["status"] == "selisih" and b["a2"]["selisih"] == 100.0
    assert r["jumlah_selisih"] == 1 and r["total_selisih"] == 100.0
    assert b["a2"]["akun"]["text"] == "1-10610 Persediaan Bahan"


def test_toleransi_pembulatan_wac():
    r = susun({"a1": [(3, D("333.333"))]}, {"a1": D("1000.00")}, COA, 0)
    assert r["baris"][0]["status"] == "cocok"


def test_akun_bersaldo_tanpa_barang_tetap_tampil():
    r = susun({}, {"a1": D("500")}, COA, 0)
    assert r["baris"][0]["status"] == "selisih" and r["baris"][0]["selisih"] == -500.0


def test_tanpa_akun_tak_terpetakan():
    r = susun({None: [(2, D("10"))]}, {}, COA, 0)
    assert r["baris"][0]["akun"] is None and r["baris"][0]["status"] == "tak_terpetakan"

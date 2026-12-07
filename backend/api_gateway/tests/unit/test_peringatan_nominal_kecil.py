"""Pratinjau Uang Masuk/Keluar: nominal < Rp 100 = peringatan NOMINAL_SANGAT_KECIL (bukan blok); jalur tulis tak diberi apa pun."""
from decimal import Decimal

from app.services import kasbank_tulis as KT


def _jalan(sebelum, sesudah, pratinjau=True):
    bl = KT.Blok(pratinjau)
    KT._peringatan_kecil(bl, {"saldo": [{"sebelum": Decimal(sebelum), "sesudah": Decimal(sesudah)}]}, pratinjau)
    return bl


def test_di_bawah_seratus_diperingatkan_masuk_dan_keluar():
    for a, b in (("1000", "1099.99"), ("1000", "999")):
        bl = _jalan(a, b)
        assert [w["code"] for w in bl.peringatan] == ["NOMINAL_SANGAT_KECIL"] and bl.daftar == []


def test_seratus_ke_atas_dan_jalur_tulis_tanpa_peringatan():
    assert _jalan("1000", "1100").peringatan == []
    assert _jalan("1000", "1001", pratinjau=False).peringatan == []

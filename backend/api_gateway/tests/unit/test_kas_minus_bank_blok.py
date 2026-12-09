"""Putusan pemilik 9 Des: flag kasbank_saldo_minus_izin_v1 NYALA = HANYA KAS boleh minus; bank/e-wallet tetap diblok (SALDO_TIDAK_CUKUP); flag MATI = perilaku LIVE persis."""
from decimal import Decimal as D

import pytest

from app.services import kasbank_tulis as KT


def akun(tipe, saldo=1000):
    return {"id": 1, "account_name": "Rek", "account_type": tipe, "saldo": D(saldo)}


def jalan(tipe, izin, keluar=5000, saldo=1000):
    bl = KT.Blok(True)
    KT._kas_minus(bl, akun(tipe, saldo), D(keluar), izin)
    return [(b["code"]) for b in bl.daftar], [w["code"] for w in bl.peringatan]


@pytest.mark.parametrize("tipe", ["cash", "petty_cash"])
def test_kas_flag_mati_blok_flag_nyala_peringatan(tipe):
    assert jalan(tipe, False) == (["KAS_MINUS"], [])
    assert jalan(tipe, True) == ([], ["SALDO_MINUS"])


@pytest.mark.parametrize("tipe", ["bank", "e_wallet"])
def test_bank_ewallet_flag_nyala_diblok_flag_mati_tetap_peringatan(tipe):
    assert jalan(tipe, True) == (["SALDO_TIDAK_CUKUP"], [])
    assert jalan(tipe, False) == ([], ["SALDO_MINUS"])           # perilaku LIVE (overdraft B8) tak berubah


def test_kartu_kredit_bukan_saldo_kas_tetap_peringatan():
    assert jalan("credit_card", True) == ([], ["SALDO_MINUS"])
    assert jalan("credit_card", False) == ([], ["SALDO_MINUS"])


@pytest.mark.parametrize("tipe,izin", [("bank", True), ("cash", True), ("cash", False), ("bank", False)])
def test_saldo_cukup_tak_ada_apa_apa(tipe, izin):
    assert jalan(tipe, izin, keluar=500, saldo=1000) == ([], [])

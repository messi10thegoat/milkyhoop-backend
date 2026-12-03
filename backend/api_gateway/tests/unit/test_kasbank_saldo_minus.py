"""Butir 26: SATU penentu saldo minus (KT._kas_minus). Matriks tipe akun x flag kasbank_saldo_minus_izin_v1 x jalur (tulis/pratinjau)."""
import asyncio
from decimal import Decimal

import pytest

from app.services import kasbank_tulis as KT
from app.services.bayar_keluar_rencana import Blok, GalatBerkode


def _a(tipe, saldo):
    return {"account_type": tipe, "account_name": "Rek", "saldo": Decimal(saldo)}


@pytest.mark.parametrize("tipe", ["cash", "petty_cash"])
def test_kas_flag_mati_blok_kas_minus_pratinjau(tipe):
    bl = Blok(True)
    KT._kas_minus(bl, _a(tipe, 100), Decimal(500), False)
    assert [b["code"] for b in bl.daftar] == ["KAS_MINUS"] and bl.peringatan == []


def test_kas_flag_mati_tulis_melempar():
    with pytest.raises(GalatBerkode) as e:
        KT._kas_minus(Blok(False), _a("cash", 100), Decimal(500), False)
    assert e.value.code == "KAS_MINUS"


@pytest.mark.parametrize("tipe", ["cash", "petty_cash", "bank", "e_wallet"])
def test_flag_nyala_tak_ada_blok_hanya_peringatan(tipe):
    for pratinjau in (True, False):
        bl = Blok(pratinjau)
        KT._kas_minus(bl, _a(tipe, 100), Decimal(500), True)
        assert bl.daftar == [] and [p["code"] for p in bl.peringatan] == ["SALDO_MINUS"]
        assert "-" in bl.peringatan[0]["message"] and "akan menjadi" in bl.peringatan[0]["message"]


def test_bank_flag_mati_tak_diblok_hanya_peringatan():          # putusan B8: bank boleh minus (transfer-bank tak lagi SALDO_TIDAK_CUKUP)
    bl = Blok(False)
    KT._kas_minus(bl, _a("bank", 100), Decimal(500), False)
    assert bl.daftar == [] and len(bl.peringatan) == 1


@pytest.mark.parametrize("izin", [False, True])
@pytest.mark.parametrize("tipe", ["cash", "bank"])
def test_saldo_cukup_tak_ada_apa_apa(tipe, izin):
    bl = Blok(True)
    KT._kas_minus(bl, _a(tipe, 500), Decimal(500), izin)         # sesudah = 0 bukan minus
    assert bl.daftar == [] and bl.peringatan == []


def test_transfer_bank_tak_punya_blok_terpisah():
    import inspect
    assert 'bl.galat("SALDO_TIDAK_CUKUP"' not in inspect.getsource(KT.rencana_posting_transfer)
    assert "_kas_minus(bl, asal, total" in inspect.getsource(KT.rencana_posting_transfer)


def test_keluaran_pratinjau_memuat_peringatan():
    import inspect
    assert '"peringatan"' in inspect.getsource(KT.keluaran)


def test_minus_izin_membaca_flag_tenant():
    class C:
        async def fetchval(self, sql, tid, f):
            assert f == "kasbank_saldo_minus_izin_v1" and "tenant_features" in sql
            return True
    assert asyncio.run(KT.minus_izin(C(), "t")) is True

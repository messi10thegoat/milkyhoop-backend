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


@pytest.mark.parametrize("tipe", ["cash", "petty_cash"])
def test_flag_nyala_tak_ada_blok_hanya_peringatan(tipe):          # putusan pemilik 9 Des: flag nyala = HANYA KAS boleh minus (bank/e-wallet: lihat test_kas_minus_bank_blok)
    for pratinjau in (True, False):
        bl = Blok(pratinjau)
        KT._kas_minus(bl, _a(tipe, 100), Decimal(500), True)
        assert bl.daftar == [] and [p["code"] for p in bl.peringatan] == ["SALDO_MINUS"]
        assert "-" in bl.peringatan[0]["message"] and "akan menjadi" in bl.peringatan[0]["message"]


def test_bank_flag_mati_tak_diblok_hanya_peringatan():          # uang keluar bank (overdraft B8) tak berubah; peringatan aditif
    bl = Blok(False)
    KT._kas_minus(bl, _a("bank", 100), Decimal(500), False)
    assert bl.daftar == [] and len(bl.peringatan) == 1


@pytest.mark.parametrize("izin", [False, True])
@pytest.mark.parametrize("tipe", ["cash", "bank"])
def test_saldo_cukup_tak_ada_apa_apa(tipe, izin):
    bl = Blok(True)
    KT._kas_minus(bl, _a(tipe, 500), Decimal(500), izin)         # sesudah = 0 bukan minus
    assert bl.daftar == [] and bl.peringatan == []


class _CT:
    def __init__(self, izin):
        self.izin = izin

    async def fetchval(self, sql, *a):
        return self.izin if "tenant_features" in sql else None

    async def fetchrow(self, sql, *a):
        return {"id": "b1", "account_name": "BCA", "account_type": "bank", "saldo": Decimal(100)}

    async def execute(self, sql, *a):
        pass


def _trf_bank(saldo=100, jumlah=500):
    return {"status": "draft", "amount": jumlah, "fee_amount": 0, "total_amount": jumlah, "transfer_date": __import__("datetime").date(2026, 12, 3),
            "transfer_number": "T", "from_bank_id": "b1", "from_name": "BCA", "from_type": "bank", "from_balance": saldo, "from_coa_id": "c1",
            "to_bank_id": "b2", "to_name": "X", "to_coa_id": "c2", "to_balance": 0}


def _post(izin, monkeypatch):
    async def _periode(conn, tid, tgl, bl):
        return None
    monkeypatch.setattr(KT, "periode_terbuka", _periode)
    bl = Blok(True)
    asyncio.run(KT.rencana_posting_transfer(_CT(izin), "t", _trf_bank(), bl))
    return bl


def test_transfer_bank_flag_mati_respons_identik_live(monkeypatch):
    bl = _post(False, monkeypatch)
    assert [b["code"] for b in bl.daftar] == ["SALDO_TIDAK_CUKUP"] and bl.daftar[0]["status"] == 400
    assert bl.daftar[0]["message"] == "Saldo BCA Rp 100 tidak cukup untuk Rp 500." and bl.peringatan == []


def test_transfer_bank_flag_nyala_tetap_diblok_saldo_tidak_cukup(monkeypatch):   # putusan pemilik 9 Des: bank tetap diblok walau flag kas-minus nyala
    bl = _post(True, monkeypatch)
    assert [b["code"] for b in bl.daftar] == ["SALDO_TIDAK_CUKUP"] and bl.peringatan == []


def test_keluaran_pratinjau_memuat_peringatan():
    import inspect
    assert '"peringatan"' in inspect.getsource(KT.keluaran)


def test_minus_izin_membaca_flag_tenant():
    class C:
        async def fetchval(self, sql, tid, f):
            assert f == "kasbank_saldo_minus_izin_v1" and "tenant_features" in sql
            return True
    assert asyncio.run(KT.minus_izin(C(), "t")) is True

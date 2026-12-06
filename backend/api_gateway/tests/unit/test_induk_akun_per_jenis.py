"""Induk akun perkiraan per JENIS rekening (putusan pemilik 6 Des). Induk dipakai hanya bila kode DAN nama cocok; pratinjau == tulis (satu penentu)."""
import asyncio
from types import SimpleNamespace as NS

import pytest

from app.services import kasbank_rekening as KR
from app.services.bayar_keluar_rencana import Blok

AKUN = {"1-10100": "Kas", "1-10200": "Bank", "1-10300": "Kas Kecil", "2-10600": "Hutang Kartu Kredit"}


class C:
    def __init__(self, akun=None, terakhir=None):
        self.akun, self.terakhir = AKUN if akun is None else akun, terakhir or {}

    async def fetchrow(self, sql, kode, tid):
        return {"id": kode, "account_code": kode, "name": self.akun[kode]} if kode in self.akun else None

    async def fetchval(self, sql, tid, like):
        return self.terakhir.get(like.rstrip("%"))


def rencana(jenis, **kw):
    return asyncio.run(KR._rencana_coa(C(**kw), "t", NS(coa_id=None, account_type=jenis, account_name="UJI"), bl := Blok(True))), bl


@pytest.mark.parametrize("jenis,induk,kode,tipe", [("cash", "1-10100", "1-10101", "ASSET"), ("petty_cash", "1-10300", "1-10301", "ASSET"),
                                                   ("bank", "1-10200", "1-10201", "ASSET"), ("e_wallet", "1-10200", "1-10201", "ASSET"),
                                                   ("credit_card", "2-10600", "2-10601", "LIABILITY")])
def test_induk_per_jenis(jenis, induk, kode, tipe):
    r, bl = rencana(jenis)
    assert not bl.daftar and r["parent_code"] == induk and r["account_code"] == kode and r["account_type"] == tipe


def test_kode_berikut_dalam_awalan_induk():
    r, _ = rencana("cash", terakhir={"1-101": "1-10104"})
    assert r["account_code"] == "1-10105"


@pytest.mark.parametrize("jenis", ["cash", "petty_cash"])
def test_kas_induk_tak_cocok_jatuh_ke_bank(jenis):
    r, bl = rencana(jenis, akun={**AKUN, "1-10100": "Kas Besar", "1-10300": "Piutang Usaha"})
    assert not bl.daftar and r["parent_code"] == "1-10200"


def test_kartu_induk_salah_nama_diblok_bukan_di_bawah_ppn():
    r, bl = rencana("credit_card", akun={**AKUN, "2-10600": "PPN Keluaran"})
    assert r == {} and [b["code"] for b in bl.daftar] == ["COA_INDUK_TIDAK_SESUAI"] and "PPN Keluaran" in bl.daftar[0]["message"]


def test_bank_induk_hilang_diblok():
    r, bl = rencana("bank", akun={})
    assert r == {} and bl.daftar[0]["code"] == "COA_INDUK_TIDAK_ADA"


def test_pratinjau_dan_tulis_satu_penentu():
    import inspect
    assert "_rencana_coa" in inspect.getsource(KR.rencana_buat_rekening) and "induk_untuk_jenis" in inspect.getsource(KR._rencana_coa)
    assert "BANK_PARENT_CODE" not in inspect.getsource(KR._rencana_coa)

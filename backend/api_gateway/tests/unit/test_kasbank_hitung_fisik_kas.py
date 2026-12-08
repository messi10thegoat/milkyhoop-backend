"""kasbank_hitung_fisik_kas_v1: hitung fisik hanya akun kas; rekening bank diarahkan ke Rekonsiliasi. Flag mati = perilaku lama."""
import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace as NS

import pytest

from app.services import kasbank_daftar as KD
from app.services import kasbank_tulis as KT


class Kon:
    def __init__(self, flag):
        self.flag, self.tanya = flag, []

    async def fetchval(self, sql, *a):
        self.tanya.append(a)
        return self.flag


def _stub(monkeypatch, tipe):
    async def akun(*a, **k):
        return {"account_type": tipe, "is_active": True, "saldo": Decimal(1000), "account_name": "A", "coa_id": "c"}
    monkeypatch.setattr(KT, "akun", akun)


def _jalan(flag, **body):
    d = {"jumlah_fisik": None, "adjustment_amount": None, "adjustment_date": date(2026, 12, 8), "reason": "x", **body}
    return asyncio.run(KT.rencana_hitung_fisik(Kon(flag), "t", "ba", NS(**d), True))


@pytest.mark.parametrize("tipe", ["bank", "e_wallet", "credit_card"])
def test_flag_nyala_non_kas_ditolak(monkeypatch, tipe):
    _stub(monkeypatch, tipe)
    r = _jalan(True, jumlah_fisik=900)
    assert [(b["code"], b["message"]) for b in r["blocks"]] == [("REKENING_BUKAN_KAS", "Untuk rekening bank gunakan Rekonsiliasi.")]
    assert r["baris"] == []


@pytest.mark.parametrize("flag,tipe,body", [
    (False, "bank", {"jumlah_fisik": 1000}),          # flag mati
    (True, "cash", {"jumlah_fisik": 1000}),
    (True, "petty_cash", {"jumlah_fisik": 1000}),
    (True, "bank", {"adjustment_amount": 0}),         # bentuk lama tak disentuh
])
def test_tidak_ditolak(monkeypatch, flag, tipe, body):
    _stub(monkeypatch, tipe)
    assert [b["code"] for b in _jalan(flag, **body)["blocks"]] == ["SELISIH_NOL"]


@pytest.mark.parametrize("flag,tipe,tersedia", [(True, "bank", False), (True, "cash", True), (True, "petty_cash", True), (False, "bank", True)])
def test_aksi_tersedia_detail(monkeypatch, flag, tipe, tersedia):
    async def nol(*a):
        return 0

    async def tidak(*a):
        return False

    monkeypatch.setattr(KD, "jumlah_mutasi_nyata", nol)
    monkeypatch.setattr(KD, "coa_terbukukan", tidak)
    h = asyncio.run(KD.aksi_tersedia_rekening(Kon(flag), "t", {"id": "x", "is_active": True, "account_type": tipe}))["hitung_fisik"]
    assert h["tersedia"] is tersedia
    assert tersedia or h["alasan"] == "Untuk rekening bank gunakan Rekonsiliasi."

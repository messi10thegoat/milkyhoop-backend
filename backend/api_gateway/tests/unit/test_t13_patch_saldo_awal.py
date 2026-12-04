"""T13: PATCH pelanggan/vendor tak boleh menulis saldo awal tanpa jurnal. Sama = dibuang diam; beda = 409."""
import asyncio
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.services.saldo_awal_patch import KODE_SALDO_AWAL_LEWAT_ALUR, saring_saldo_awal
from app.routers import customers as C, vendors as V
from app.schemas.customers import UpdateCustomerRequest
from app.schemas.vendors import UpdateVendorRequest

A = {"ar_opening_balance": "ar_opening_balance"}
T = {"opening_balance_date": "opening_balance_date"}
ROW = {"ar_opening_balance": Decimal("150000.00"), "opening_balance_date": date(2026, 1, 1)}


def test_sama_dibuang_diam():
    d = {"ar_opening_balance": 150000, "opening_balance_date": "2026-01-01", "nama": "x"}
    saring_saldo_awal(d, ROW, A, T)
    assert d == {"nama": "x"}


def test_nol_vs_null_sama():
    d = {"ar_opening_balance": 0, "opening_balance_date": None}
    saring_saldo_awal(d, {"ar_opening_balance": None, "opening_balance_date": None}, A, T)
    assert d == {}


@pytest.mark.parametrize("d,f", [({"ar_opening_balance": 7777777}, "ar_opening_balance"),
                                 ({"opening_balance_date": "2026-02-01"}, "opening_balance_date")])
def test_beda_409(d, f):
    with pytest.raises(HTTPException) as e:
        saring_saldo_awal(d, ROW, A, T)
    assert e.value.status_code == 409 and e.value.detail["code"] == KODE_SALDO_AWAL_LEWAT_ALUR and e.value.detail["field"] == f


class _Conn:
    def __init__(self, row):
        self.row = row

    async def fetchrow(self, *a):
        return self.row

    async def fetchval(self, *a):
        return None

    async def execute(self, *a):
        return None


def test_pelanggan_patch_beda_409(monkeypatch):
    async def nop(*a, **k):
        return None
    for n in ("tolak_nama_dipakai", "tolak_nomor_dipakai", "pastikan_daftar_harga"):
        monkeypatch.setattr(C, n, nop)
    row = {**ROW, "nama": "UJI", "jenis_id": None, "nomor_dokumen": None}
    with pytest.raises(HTTPException) as e:
        asyncio.run(C._siapkan_ubah_pelanggan(_Conn(row), "t", "id", UpdateCustomerRequest(ar_opening_balance=9)))
    assert e.value.status_code == 409


def test_vendor_patch_beda_409(monkeypatch):
    async def nop(*a, **k):
        return None
    monkeypatch.setattr(V.VU, "tolak_nama_dipakai", nop)
    monkeypatch.setattr(V.VU, "tolak_kode_dipakai", nop)
    if hasattr(V, "_kunci_vendor"):
        monkeypatch.setattr(V, "_kunci_vendor", nop)
    row = {"opening_balance": Decimal("0"), "opening_balance_date": None, "name": "UJI", "vendor_type": "BADAN"}
    with pytest.raises(HTTPException) as e:
        asyncio.run(V._siapkan_ubah_vendor(_Conn(row), "t", "id", UpdateVendorRequest(opening_balance=5)))
    assert e.value.status_code == 409

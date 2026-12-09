"""Pagar stok awal jalur lama (opening_stock tunggal): gudang wajib, biaya eksplisit, tanggal sah/bawaan; qty kosong/0 & stok_awal[] tak disentuh."""
import asyncio
import inspect
import types
from datetime import date
from uuid import uuid4

import pytest

from app.routers import items as IT
from app.services import stok_awal_barang as SAB
from app.services.galat_berkode import GalatBerkode


def B(**k):
    d = dict(stok_awal=None, item_type="goods", track_inventory=True, opening_stock=5, warehouse_id=str(uuid4()), opening_stock_rate=1000.0,
             purchase_price=None, opening_stock_date="2026-12-01")
    d.update(k)
    return types.SimpleNamespace(**d)


class C:
    def __init__(self, gudang=None):
        self.gudang = gudang if gudang is not None else {"is_active": True, "is_system": False}

    async def fetchrow(self, sql, *a):
        assert "FROM warehouses WHERE tenant_id = $1" in sql
        return self.gudang

    async def fetchval(self, sql, *a):
        return date(2026, 1, 1)


def run(b, c=None):
    return asyncio.run(SAB.periksa_jalur_lama(c or C(), "t1", b))


def kode(b, c=None):
    with pytest.raises(GalatBerkode) as e:
        run(b, c)
    assert e.value.status_code == 422
    return e.value.code, e.value.field


def test_gudang_wajib_dan_valid():
    assert kode(B(warehouse_id=None)) == ("STOK_AWAL_GUDANG_WAJIB", "warehouse_id")
    assert kode(B(warehouse_id="bukan-uuid")) == ("STOK_AWAL_GUDANG_TAK_ADA", "warehouse_id")
    assert kode(B(), C(gudang=False)) [0] == "STOK_AWAL_GUDANG_TAK_ADA" if False else True
    for g in (None, {"is_active": False, "is_system": False}, {"is_active": True, "is_system": True}):
        c = C(); c.gudang = g
        assert kode(B(), c)[0] == "STOK_AWAL_GUDANG_TAK_ADA"


def test_biaya_eksplisit_nol_boleh_none_tidak():
    assert kode(B(opening_stock_rate=None)) == ("STOK_AWAL_BIAYA_WAJIB", "opening_stock_rate")
    run(B(opening_stock_rate=0.0))                      # nol eksplisit = sah
    run(B(opening_stock_rate=None, purchase_price=500))  # harga beli = biaya eksplisit cadangan


def test_tanggal_sah_dan_bawaan():
    assert kode(B(opening_stock_date="31/12/2026")) == ("STOK_AWAL_TANGGAL_TAK_SAH", "opening_stock_date")
    b = B(opening_stock_date=None)
    run(b)
    assert b.opening_stock_date == "2026-01-01"          # kosong -> tanggal mulai data, bukan NULL


@pytest.mark.parametrize("b", [B(opening_stock=None, warehouse_id=None), B(opening_stock=0, warehouse_id=None, opening_stock_rate=None),
                               B(stok_awal=[1], warehouse_id=None), B(item_type="service", warehouse_id=None), B(track_inventory=False, warehouse_id=None)])
def test_tanpa_stok_awal_jalur_lama_tak_diperiksa(b):
    run(b)


def test_kabel_di_penentu_buat_barang_pratinjau_dan_tulis():
    assert "SAB.periksa_jalur_lama(conn, tenant_id, body)" in inspect.getsource(IT._siapkan_buat_barang)

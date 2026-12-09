"""PONTE-b: PUT /items mencatat riwayat untuk bendera jual/beli, kode/SKU, dan akun bawaan (dulu tak tercatat)."""
import asyncio
import inspect
from uuid import uuid4

from app.routers import items as IT
from app.services import item_riwayat as IR

A, B = str(uuid4()), str(uuid4())


class C:
    async def fetch(self, sql, tid, ids):
        assert sql == IR.SQL_AKUN
        n = {A: ("4-10100", "Penjualan"), B: ("4-10150", "Pendapatan Jasa")}
        return [{"id": i, "account_code": n[i][0], "name": n[i][1]} for i in ids if i in n]


def jalan(lama, baru):
    return asyncio.run(IR.perubahan_tambahan(C(), "t1", lama, baru))


def test_bendera_jual_beli_berubah_dicatat_tak_berubah_tidak():
    assert jalan({"for_sales": False, "for_purchases": True}, {"for_sales": True, "for_purchases": True}) == ["Dapat dijual: Tidak → Ya"]
    assert jalan({"for_sales": True}, {"for_sales": True}) == []
    assert jalan({"for_sales": None, "for_purchases": None}, {"for_sales": True}) == []          # NULL = bawaan dijual -> tak berubah
    assert jalan({"for_sales": None}, {"for_sales": False}) == ["Dapat dijual: Ya → Tidak"]
    assert jalan({"is_returnable": False}, {"is_returnable": True}) == ["Bisa diretur: Tidak → Ya"]


def test_kode_sku_dicatat():
    assert jalan({"item_code": "BRG-1", "sku": None}, {"item_code": "BRG-2", "sku": "X"}) == ["Kode: BRG-1 → BRG-2", "SKU: - → X"]
    assert jalan({"item_code": "BRG-1"}, {"item_code": "BRG-1"}) == []


def test_akun_bawaan_ditulis_kode_nama_dan_tanpa_perubahan_kosong():
    assert jalan({"sales_account_id": None}, {"sales_account_id": A}) == ["Akun penjualan: - → 4-10100 - Penjualan"]
    assert jalan({"sales_account_id": A}, {"sales_account_id": B}) == ["Akun penjualan: 4-10100 - Penjualan → 4-10150 - Pendapatan Jasa"]
    assert jalan({"sales_account_id": A}, {"sales_account_id": A}) == []
    assert jalan({"sales_account_id": A}, {}) == []                     # tak dikirim = tak berubah


def test_kabel_update_item_pakai_penentu_dan_baca_kolom_lama():
    src = inspect.getsource(IT.update_item)
    assert "_IR.perubahan_tambahan(" in src and src.index("_IR.perubahan_tambahan(") < src.index("INSERT INTO item_activities")
    assert "for_sales, for_purchases, item_code, sku" in inspect.getsource(IT._periksa_ubah)

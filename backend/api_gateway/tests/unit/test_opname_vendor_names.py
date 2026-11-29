"""Lembar hitung/detail opname: cakupan_saring.vendor_names urut sama dgn vendor_ids (ikut Accurate; tampil saja)."""
import asyncio

from app.routers import stock_opnames as SO


class _C:
    async def fetch(self, sql, *a):
        assert "tenant_id = $1" in sql and a[0] == "t"
        return [{"id": "v2", "name": "Beta"}, {"id": "v1", "name": "Alfa"}]


def test_urut_dan_terhapus():
    r = asyncio.run(SO._cakupan_tampil(_C(), "t", '{"kategori": [], "vendor_ids": ["v1", "v2", "v9"], "merek": []}'))
    assert r["vendor_names"] == ["Alfa", "Beta", None] and r["vendor_ids"] == ["v1", "v2", "v9"]


def test_kosong_tetap():
    assert asyncio.run(SO._cakupan_tampil(_C(), "t", None)) is None
    assert asyncio.run(SO._cakupan_tampil(_C(), "t", {"kategori": ["A"], "vendor_ids": [], "merek": []}))["vendor_names"] == []

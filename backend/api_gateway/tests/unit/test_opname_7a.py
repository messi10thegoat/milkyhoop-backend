"""PARITAS-7a/7b (V518): penanggung jawab tervalidasi pengguna usaha; cakupan_saring disimpan; lembar hitung tanpa qty sistem."""
import asyncio, inspect, uuid
from app.routers import stock_opnames as SO
from app.services.bayar_keluar_rencana import Blok


class Conn:
    def __init__(self, ada):
        self.ada = ada
    async def fetchrow(self, sql, *a):
        assert "utr.tenant_id = $1" in sql
        return {"id": a[1], "name": "Budi"} if self.ada else None


def test_pj_kosong_none():
    assert asyncio.run(SO._penanggung_jawab(Conn(True), "t", None, Blok(True))) is None


def test_pj_pengguna_usaha():
    u = uuid.uuid4()
    assert asyncio.run(SO._penanggung_jawab(Conn(True), "t", str(u), Blok(True))) == {"id": str(u), "nama": "Budi"}


def test_pj_bukan_pengguna_usaha_blok():
    bl = Blok(True)
    asyncio.run(SO._penanggung_jawab(Conn(False), "t", str(uuid.uuid4()), bl))
    assert bl.daftar[0]["code"] == "OPNAME_PJ_TIDAK_DITEMUKAN"
    bl = Blok(True)
    asyncio.run(SO._penanggung_jawab(Conn(True), "t", "x", bl))
    assert bl.daftar[0]["code"] == "OPNAME_PJ_TIDAK_VALID"


def test_cakupan_saring_disimpan_hanya_semua():
    b = SO.BuatOpname(warehouse_id="w", opname_date="2026-11-29", kategori=[" Kaos "], merek=["Gildan"])
    assert SO.cakupan_saring(b) == {"kategori": ["Kaos"], "vendor_ids": [], "merek": ["Gildan"]}
    assert SO.cakupan_saring(SO.BuatOpname(warehouse_id="w", opname_date="2026-11-29")) is None
    assert SO.cakupan_saring(SO.BuatOpname(warehouse_id="w", opname_date="2026-11-29", cakupan="daftar", product_ids=["a"], merek=["X"])) is None


def test_lembar_hitung_tanpa_qty_sistem():
    src = inspect.getsource(SO.lembar_hitung)
    assert "system_quantity" not in src and "_muat(" in src


def test_insert_menulis_kolom_v518():
    src = inspect.getsource(SO.buat_opname)
    for k in ("penanggung_jawab_id", "dikerjakan_oleh", "cakupan_saring"):
        assert k in src

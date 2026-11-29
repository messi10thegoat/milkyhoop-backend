"""PARITAS-7b/BUG-410: saringan cakupan Stok Opname per kategori/pemasok/merek (murni, tanpa DB)."""
import uuid
import pytest
from app.routers.stock_opnames import _saring_cakupan, BuatOpname
from app.services.bayar_keluar_rencana import Blok


def test_kosong_tanpa_saringan():
    assert _saring_cakupan(None, Blok(True)) == ("", [])
    assert _saring_cakupan({"kategori": [" "], "merek": [], "vendor_ids": None}, Blok(True)) == ("", [])


def test_tiga_saringan_nomor_parameter_mulai_3():
    v = uuid.uuid4()
    sql, prm = _saring_cakupan({"kategori": ["Kaos "], "vendor_ids": [str(v)], "merek": ["Gildan"]}, Blok(True))
    assert "lower(p.kategori) = ANY($3::text[])" in sql
    assert "p.preferred_vendor_id = ANY($4::uuid[])" in sql
    assert "p.merek = ANY($5::text[])" in sql
    assert prm == [["kaos"], [v], ["Gildan"]]


def test_pemasok_tidak_valid_pratinjau_blok():
    bl = Blok(True)
    assert _saring_cakupan({"vendor_ids": ["x"]}, bl) == ("", [])
    assert bl.daftar[0]["code"] == "OPNAME_PEMASOK_TIDAK_VALID"


def test_model_terima_saringan_bawaan_none():
    b = BuatOpname(warehouse_id="w", opname_date="2026-11-29")
    assert b.kategori is None and b.vendor_ids is None and b.merek is None

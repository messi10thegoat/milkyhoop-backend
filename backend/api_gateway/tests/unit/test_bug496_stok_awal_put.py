"""BUG-496: PUT/pratinjau Ubah barang menolak opening_stock* non-null (422), membuang null; tak lagi 500 untuk tanggal string."""
import pytest
from fastapi import HTTPException

from app.routers.items import tolak_stok_awal_ubah
from app.schemas.items import UpdateItemRequest


@pytest.mark.parametrize("medan,nilai", [("opening_stock", 10), ("opening_stock_rate", 5000), ("opening_stock_date", "01/12/2026"), ("opening_stock_date", "2026-12-01")])
def test_nilai_ditolak_422(medan, nilai):
    b = UpdateItemRequest(**{medan: nilai})
    with pytest.raises(HTTPException) as e:
        tolak_stok_awal_ubah(b)
    assert e.value.status_code == 422 and e.value.detail["code"] == "STOK_AWAL_LEWAT_PENYESUAIAN" and e.value.detail["field"] == medan


def test_null_form_lama_dibuang_bukan_ditolak():
    b = UpdateItemRequest(name="Kaos", opening_stock=None, opening_stock_rate=None, opening_stock_date=None)
    tolak_stok_awal_ubah(b)
    d = b.model_dump(exclude_unset=True)
    assert d == {"name": "Kaos"}


def test_put_tak_memetakan_stok_awal():
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[2] / "app/routers/items.py").read_text()
    blok = src.split("field_mappings = {", 1)[1].split("}", 1)[0]
    assert "opening_stock" not in blok

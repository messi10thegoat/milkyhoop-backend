"""Nilai satuan Penambahan diisi pengguna (flag nilai_penyesuaian_v1; ikut Accurate; putusan pemilik LANGSUNG 29 Nov)."""
import inspect
from decimal import Decimal

import pytest
from pydantic import ValidationError

from app.schemas.stock_adjustments import StockAdjustmentItemCreate as I
from app.services import stok_sesuai as SS


def test_skema_menerima_unit_cost_dan_menolak_negatif():
    assert I(product_id="p", quantity_adjustment=Decimal(2), unit_cost=Decimal("1500.5")).unit_cost == Decimal("1500.5")
    assert I(product_id="p", quantity_adjustment=Decimal(2)).unit_cost is None
    with pytest.raises(ValidationError):
        I(product_id="p", quantity_adjustment=Decimal(2), unit_cost=Decimal(-1))


def test_penentu_flag_dan_hanya_penambahan():
    src = inspect.getsource(SS.susun_baris)
    assert SS.FLAG_NILAI == "nilai_penyesuaian_v1"
    assert "NILAI_SATUAN_TIDAK_AKTIF" in src and "NILAI_SATUAN_HANYA_PENAMBAHAN" in src and "if ubah <= 0:" in src
    # kosong = perilaku lama persis (int harga, total dibulatkan rupiah)
    assert '{"unit_cost": int(harga), "total_value": (abs(ubah) * harga).quantize(Decimal("1"))} if diisi is None' in src


def test_total_diisi_half_up_2dp():
    harga = Decimal("1333.335").quantize(SS.SEN2, rounding=SS.ROUND_HALF_UP)
    assert harga == Decimal("1333.34") and (Decimal(3) * harga).quantize(SS.SEN2) == Decimal("4000.02")


def test_ubah_draf_juga_menerima_unit_cost():
    from app.schemas.stock_adjustments import StockAdjustmentItemUpdate as U
    assert U(product_id="p", quantity_adjustment=Decimal(1), unit_cost=Decimal(10)).unit_cost == Decimal(10)


def test_bug472_pratinjau_meneruskan_unit_cost_diisi():
    """BUG-472: baris_draf[] pratinjau membawa unit_cost_diisi (dulu _draf_json membuangnya -> FE tanpa label 'diisi')."""
    b = {"product_id": "p", "product_name": "UJI", "unit": "Pcs", "quantity_before": Decimal(0), "quantity_adjustment": Decimal(2),
         "quantity_after": Decimal(2), "unit_cost": Decimal("15000.00"), "total_value": Decimal("30000.00"), "unit_cost_diisi": True}
    d = SS._draf_json(b)
    assert d["unit_cost_diisi"] is True and d["unit_cost"] == "15000.00" and d["total_value"] == "30000.00"
    b.pop("unit_cost_diisi")
    assert SS._draf_json(b)["unit_cost_diisi"] is False

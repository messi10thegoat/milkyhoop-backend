"""V517 celah: Ubah yang hanya mengubah berat/dimensi/min qty -> rincian perubahan (bukan TANPA_PERUBAHAN), teks server."""
from decimal import Decimal as D

from app.services import barang_aksi as BA

LAMA = {"nama_produk": "UJI", "base_unit": "Pcs", "weight": D("2"), "weight_unit": "kg", "length": None, "width": None, "height": None,
        "dimension_unit": None, "min_qty_jual": None, "min_qty_beli": D("5")}


def _r(baru):
    return BA.beri_teks_ubah(BA.rencana_ubah(dict(LAMA), baru), {})


def test_berat_min_beli_dimensi():
    r = _r({"weight": D("3"), "min_qty_beli": D("6"), "length": D("10"), "width": D("20"), "height": D("5"), "dimension_unit": "cm"})
    p = {x["medan"]: x for x in r["rencana"]["perubahan"]}
    assert (p["berat"]["dari"], p["berat"]["ke"], p["berat"]["medan_text"]) == ("2 kg", "3 kg", "Berat")
    assert (p["min_qty_beli"]["dari"], p["min_qty_beli"]["ke"], p["min_qty_beli"]["medan_text"]) == ("5 Pcs", "6 Pcs", "Min beli")
    assert p["dimensi"]["dari_text"] == "(kosong)" and p["dimensi"]["ke"] == "10 × 20 × 5 cm" and p["dimensi"]["medan_text"] == "Dimensi"
    assert not any(b["code"] == "TANPA_PERUBAHAN" for b in r["peringatan"])


def test_satuan_berat_saja_dan_min_jual_baru():
    p = {x["medan"]: x for x in _r({"weight_unit": "g", "min_qty_jual": D("2")})["rencana"]["perubahan"]}
    assert (p["berat"]["dari"], p["berat"]["ke"]) == ("2 kg", "2 g") and (p["min_qty_jual"]["dari"], p["min_qty_jual"]["ke"]) == ("", "2 Pcs")


def test_sama_tetap_tanpa_perubahan_kontrol():
    r = _r({"weight": D("2"), "min_qty_beli": D("5")})
    assert r["rencana"]["perubahan"] == [] and any(b["code"] == "TANPA_PERUBAHAN" for b in r["peringatan"])

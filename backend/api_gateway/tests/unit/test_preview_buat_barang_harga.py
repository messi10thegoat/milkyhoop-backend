"""Pratinjau 'Buat barang': harga jual/beli + satuan/konversi TEKS SERVER di rencana (aksi uang memperlihatkan angka sebelum simpan)."""
import pathlib
from decimal import Decimal
from types import SimpleNamespace as N

SRC = (pathlib.Path(__file__).parents[2] / "app/routers/items.py").read_text()


def _fn():
    i, j = SRC.index("def _satuan_text"), SRC.index('@router.post("/items/preview")')
    ns = {}
    exec(SRC[i:j], ns)
    return ns["_satuan_text"]


def test_satuan_text_konversi():
    b = N(base_unit="pcs", conversions=[N(conversion_unit="dus", conversion_factor=Decimal("12.000000"))])
    assert _fn()(b) == "Satuan dasar pcs; 1 dus = 12 pcs"
    assert _fn()(N(base_unit="kg", conversions=[])) == "Satuan dasar kg"


def test_rencana_memuat_harga_text_server():
    for k in ('"harga_jual_text": tg.rp(b.sales_price)', '"harga_beli_text": tg.rp(b.purchase_price)', '"satuan_text": _satuan_text(b)', '"purchase_price": b.purchase_price'):
        assert k in SRC, k


def test_konversi_text_per_satuan():
    i, j = SRC.index("def _konversi_rinci"), SRC.index('@router.post("/items/preview")')
    ns = {"tg": N(rp=lambda x: {100000.5: "Rp 100.000,50", 90000.25: "Rp 90.000,25"}[x])}
    exec(SRC[i:j], ns)
    c = N(conversion_unit="karung", conversion_factor=Decimal("50.000000"), sales_price=100000.5, purchase_price=90000.25)
    r = ns["_konversi_rinci"](N(base_unit="kg", conversions=[c]))
    assert r[0]["konversi_text"] == "1 karung = 50 kg · jual Rp 100.000,50 · beli Rp 90.000,25"
    assert ns["_konversi_rinci"](N(base_unit="kg", conversions=[])) == []
    assert '"konversi": _konversi_rinci(b)' in SRC

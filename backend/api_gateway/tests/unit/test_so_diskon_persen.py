"""SO diskon dokumen PERSEN (aditif, 10 Des 2026): server hitung dari neto baris dgn kalkulator SAMA dgn Faktur/Penawaran; nominal lama identik; keduanya = 422."""
import inspect
from decimal import Decimal as D

import pytest
from fastapi import HTTPException

from app.routers import sales_orders as SO
from app.schemas.sales_orders import CreateSalesOrderRequest, UpdateSalesOrderRequest
from app.services import sales_doc_calc as C

ITEMS = lambda: [{"quantity": 3, "unit_price": 100000, "discount_percent": 10, "tax_rate": 11, "dpp_factor": 1},
                 {"quantity": 2, "unit_price": 55000, "discount_percent": 0, "tax_rate": 0}]


def test_persen_sama_dengan_kalkulator_faktur_untuk_input_sama():
    a = SO._so_doc(ITEMS(), 0, 5000, None, 2, discount_percent=D("12.5"))
    b = C.compute_document(ITEMS(), doc_discount_amount=0, doc_discount_percent=D("12.5"), shipping_amount=5000, shipping_tax=None, presisi=2)
    for k in ("net_subtotal", "doc_discount", "tax_amount", "total_amount"):
        assert a[k] == b[k], k
    assert a["doc_discount"] == C.bulat((D(270000) + D(110000)) * D("12.5") / 100, 2)    # persen dari SIGMA neto baris


def test_nominal_lama_identik_dengan_dan_tanpa_kunci_persen():
    lama = SO._so_doc(ITEMS(), 15000, 0, None, 2)
    for pct in (None, 0, D(0)):
        baru = SO._so_doc(ITEMS(), 15000, 0, None, 2, discount_percent=pct)
        for k in ("net_subtotal", "doc_discount", "tax_amount", "total_amount"):
            assert baru[k] == lama[k], (pct, k)
    assert lama["doc_discount"] == D(15000)


def test_ganda_ditolak_422_berkode_dan_satu_isi_lolos():
    with pytest.raises(HTTPException) as e:
        SO._periksa_diskon_ganda(D(10), 5000)
    assert e.value.status_code == 422 and e.value.detail["code"] == "DISKON_GANDA"
    for p, n in ((D(10), 0), (None, 5000), (None, None), (0, 0), (D(10), None)):
        SO._periksa_diskon_ganda(p, n)


def test_skema_menerima_persen_opsional_dan_batas_0_100():
    base = {"order_date": "2026-12-10", "customer_id": "c", "customer_name": "x", "items": [{"description": "a", "quantity": 1, "unit_price": 1000}]}
    assert CreateSalesOrderRequest(**base).discount_percent is None
    assert CreateSalesOrderRequest(**base, discount_percent="12.5").discount_percent == D("12.5")
    assert UpdateSalesOrderRequest(discount_percent="5").discount_percent == D("5")
    for bad in ("-1", "100.01"):
        with pytest.raises(Exception):
            CreateSalesOrderRequest(**base, discount_percent=bad)


def _urut(src, *p):
    pos = [src.index(x) for x in p]
    assert pos == sorted(pos), p


def test_kabel_buat_calculate_update():
    buat = inspect.getsource(SO.create_sales_order)
    _urut(buat, "_periksa_diskon_ganda(body.discount_percent, body.discount_amount)", "discount_percent=body.discount_percent", '_doc["doc_discount"] if body.discount_percent else body.discount_amount')
    hit = inspect.getsource(SO.calculate_sales_order)
    _urut(hit, "_periksa_diskon_ganda(", "discount_percent=body.discount_percent")
    up = inspect.getsource(SO.update_sales_order)
    _urut(up, 'field == "discount_percent"', '"discount_percent", "shipping_amount"', "_periksa_diskon_ganda(_pct, body.discount_amount)", "discount_percent=_pct", 'params.append(_doc["doc_discount"])')

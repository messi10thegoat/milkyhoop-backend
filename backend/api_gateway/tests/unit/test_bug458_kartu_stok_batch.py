"""BUG-458 (2 Des 2026): kartu stok GET /api/items/{id}/history — batch_text siap tampil + warehouse_text selalu terisi (aditif)."""
import copy
import pathlib

from app.services import teks_laporan_persediaan as T

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _kartu(baris):
    return {"saldo_awal": 0, "ringkasan": None, "filter": {"warehouse_id": None, "date_from": None, "date_to": None}, "item": {"id": "i"},
            "data": [dict({"movement_date": "2026-11-03", "quantity_in": 1, "quantity_out": 0, "quantity_balance": 1, "unit_cost": 1, "total_cost": 1,
                           "average_cost": None}, **b) for b in baris]}


def test_batch_text_dan_warehouse_text():
    k = T.tambah_teks_kartu_stok(_kartu([
        {"batch_number": "B-2611-01", "batch_expiry_date": "2026-12-31", "warehouse_name": "Gudang Utama"},
        {"batch_number": "B-2", "batch_expiry_date": None, "warehouse_name": "Transit"},
        {"batch_number": None, "batch_expiry_date": None, "warehouse_name": None},
    ]), "pcs", 0)
    a, b, c = k["data"]
    assert (a["batch_text"], a["warehouse_text"]) == ("B-2611-01 · exp 31 Des 2026", "Gudang Utama")
    assert (b["batch_text"], b["warehouse_text"]) == ("B-2", "Transit")
    assert (c["batch_text"], c["warehouse_text"], c["warehouse_name"]) == (None, "Tanpa gudang", None)   # medan lama utuh


def test_tanpa_medan_batch_aman():
    k = T.tambah_teks_kartu_stok(_kartu([{}]), "pcs", 0)
    assert k["data"][0]["batch_text"] is None and k["data"][0]["warehouse_text"] == "Tanpa gudang"


def test_rute_join_batch_ber_tenant():
    it = (APP / "routers" / "items.py").read_text()
    assert "LEFT JOIN item_batches ib ON ib.id = il.batch_id AND ib.tenant_id = il.tenant_id" in it
    assert '"batch_number": row.get("batch_number")' in it and "ib.expiry_date AS batch_expiry_date" in it

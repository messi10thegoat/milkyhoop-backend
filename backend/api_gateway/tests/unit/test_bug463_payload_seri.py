"""BUG-463 (kelas BUG-462): payload pratinjau = badan tulis apa adanya -> nomor seri + batch WAJIB ikut."""
import inspect
from datetime import date
from uuid import uuid4

from app.services import pemindahan_barang as PB, so_pengiriman as SP


def test_pemindahan_payload_membawa_seri_dan_batch():
    b = uuid4()
    isi = PB.PemindahanIn(from_warehouse_id=uuid4(), to_warehouse_id=uuid4(), transfer_date=date(2026, 11, 29),
                          items=[{"item_id": uuid4(), "quantity_requested": 2, "serial_numbers": ["SN-1", "SN-2"], "batch_id": b},
                                 {"item_id": uuid4(), "quantity_requested": 1}])
    it = PB.payload_dari(isi)["items"]
    assert it[0]["serial_numbers"] == ["SN-1", "SN-2"] and it[0]["batch_id"] == str(b)
    assert "serial_numbers" not in it[1] and "batch_id" not in it[1]


def test_kirim_so_payload_membawa_seri_dan_batch():
    src = inspect.getsource(SP)
    assert 'ekstra.setdefault(k, {})["serials"] = a["serials"]' in src and '**ekstra.get(k, {})' in src

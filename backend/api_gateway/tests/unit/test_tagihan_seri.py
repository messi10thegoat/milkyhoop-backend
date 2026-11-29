"""BUG-449 V519: seri di Faktur Pembelian -- penentu pratinjau == pintu kartu; posting wajib, draf hanya menilai yang diisi."""
import asyncio, inspect
from app.services import tagihan_seri as TS, serial_gerak as SG, satuan_dasar as SD, bills_service as BS
import pathlib


def _pasang(monkeypatch, wajib=True):
    async def wb(conn, tid, ids):
        return {"p1"} if wajib else set()
    async def w(conn, tid, pid):
        return wajib
    async def muat(conn, tid, ids):
        return {}
    monkeypatch.setattr(SG, "wajib_banyak", wb)
    monkeypatch.setattr(SG, "wajib", w)
    monkeypatch.setattr(SD, "muat", muat)
    monkeypatch.setattr(SD, "hitung", lambda ktx, pid, unit, qty, mode: {"faktor": 1})


def test_draf_tanpa_nomor_lolos_posting_wajib(monkeypatch):
    _pasang(monkeypatch)
    it = [{"product_id": "p1", "product_name": "HP", "qty": 2}]
    info, bl = asyncio.run(TS.nilai(None, "t", it, False))
    assert info[0]["track_serial"] and bl == []
    _, bl = asyncio.run(TS.nilai(None, "t", it, True))
    assert bl[0]["code"] == "SERIAL_WAJIB" and bl[0]["field"] == "items[0].serials"


def test_jumlah_dan_tampil(monkeypatch):
    _pasang(monkeypatch)
    info, bl = asyncio.run(TS.nilai(None, "t", [{"product_id": "p1", "product_name": "HP", "quantity": 2, "serials": ["A", "B"]}], True))
    assert bl == [] and info[0]["serial_text"] == "A, B"
    _, bl = asyncio.run(TS.nilai(None, "t", [{"product_id": "p1", "product_name": "HP", "qty": 2, "serials": ["A"]}], False))
    assert bl[0]["code"] == "SERIAL_JUMLAH_TAK_SAMA"


def test_tak_dilacak(monkeypatch):
    _pasang(monkeypatch, wajib=False)
    _, bl = asyncio.run(TS.nilai(None, "t", [{"product_id": "p1", "product_name": "Kaos", "qty": 1, "serials": ["A"]}], False))
    assert bl[0]["code"] == "SERIAL_TAK_DILACAK"


def test_tulis_dan_posting_membawa_serials():
    src = inspect.getsource(BS)
    assert src.count("bi.serials") >= 2 and 'serials=inv_item.get("serials")' in src and 'serials=item.get("serials")' in src
    r = (pathlib.Path(__file__).parents[2] / 'app/routers/bills.py').read_text()
    assert r.count("TS.nilai(") == 3

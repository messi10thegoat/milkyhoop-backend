"""BUG-449 masukan seri GRN: pratinjau == tulis (serial_gerak.blok_serial), track_serial per baris."""
import asyncio
from decimal import Decimal
from app.services import grn_rencana as G, serial_gerak as SG


class Conn:
    def __init__(self, ada=()):
        self.ada = ada
    async def fetch(self, sql, *a):
        return [{"serial_number": s} for s in self.ada]


def _baris(qty="2", faktor=Decimal(1)):
    return [{"po_item_id": "p1", "item_id": "i1", "nama": "HP", "ber_stok": True, "qty": Decimal(qty), "faktor": faktor}]


def _jalan(monkeypatch, serials, wajib=True, ada=(), qty="2", faktor=Decimal(1)):
    async def wb(conn, tid, ids):
        return {"i1"} if wajib else set()
    async def w(conn, tid, pid):
        return wajib
    monkeypatch.setattr(SG, "wajib_banyak", wb)
    monkeypatch.setattr(SG, "wajib", w)
    b, bl = _baris(qty, faktor), []
    asyncio.run(G._nilai_seri(Conn(ada), "t", b, serials, bl))
    return b, bl


def test_wajib_tanpa_seri(monkeypatch):
    b, bl = _jalan(monkeypatch, {})
    assert b[0]["track_serial"] and bl[0]["code"] == "SERIAL_WAJIB"


def test_jumlah_satuan_dasar(monkeypatch):
    _, bl = _jalan(monkeypatch, {"p1": ["A", "B"]}, qty="1", faktor=Decimal(2))
    assert bl == []
    _, bl = _jalan(monkeypatch, {"p1": ["A"]})
    assert bl[0]["code"] == "SERIAL_JUMLAH_TAK_SAMA"


def test_kembar_dan_sudah_ada(monkeypatch):
    _, bl = _jalan(monkeypatch, {"p1": ["A", "a"]})
    assert bl[0]["code"] == "SERIAL_KEMBAR"
    _, bl = _jalan(monkeypatch, {"p1": ["A", "B"]}, ada=["A"])
    assert bl[0]["code"] == "SERIAL_SUDAH_ADA"


def test_tak_dilacak(monkeypatch):
    b, bl = _jalan(monkeypatch, {"p1": ["A", "B"]}, wajib=False)
    assert not b[0]["track_serial"] and bl[0]["code"] == "SERIAL_TAK_DILACAK"
    b, bl = _jalan(monkeypatch, {}, wajib=False)
    assert bl == []

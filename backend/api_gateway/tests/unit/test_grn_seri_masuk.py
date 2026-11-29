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


def test_bug462_payload_membawa_serials():
    """BUG-462: payload pratinjau = badan /receive apa adanya -> nomor seri wajib ikut (dulu hilang -> tulis SERIAL_WAJIB)."""
    import inspect
    from app.services import po_rencana as PR
    src = inspect.getsource(PR.rencana_terima)
    assert '**({"serials": seri[k]} if k in seri else {})' in src and '"serials": seri,' in src


def test_ag_ctx_aman_untuk_websocket():
    """Dependensi aplikasi dipanggil juga di rute WebSocket: anotasi Request -> TypeError (device /ws)."""
    import inspect, pathlib
    t = (pathlib.Path(__file__).parents[2] / "app" / "main.py").read_text()
    assert "async def _ag_ctx(request: _Conn)" in t and "HTTPConnection as _Conn" in t

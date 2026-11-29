"""BUG-463 REOPEN: Kirim (draf -> Transit) dan Terima (Transit -> tujuan) Pemindahan dua langkah meneruskan nomor seri ke kartu stok."""
import asyncio
import inspect

from app.services import pemindahan_dua_langkah as PD


def test_kirim_dan_terima_meneruskan_seri():
    k = inspect.getsource(PD.kirim)
    assert k.count('serials=it.get("serials")') == 2
    t = inspect.getsource(PD.terima) if hasattr(PD, "terima") else inspect.getsource(PD)
    assert t.count("serials=seri") >= 2


class _C:
    def __init__(self, rows):
        self.rows, self.args = rows, None

    async def fetch(self, sql, *a):
        self.args = (sql, a)
        return [{"serial_number": s} for s in self.rows][:int(a[4])]


def test_seri_di_transit():
    c = _C(["SN-1", "SN-2"])
    assert asyncio.run(PD.seri_di_transit(c, "t", "i", ["sn-1", "SN-2"], "tr", 1)) == ["SN-1"]
    assert "tenant_id = $1" in c.args[0] and c.args[1][3] == ["SN-1", "SN-2"]
    assert asyncio.run(PD.seri_di_transit(c, "t", "i", None, "tr", 2)) is None


# ---- Alur PERSIS langkah TESTER (usulan WORKSPACE #46): draf ber-seri tersimpan -> Kirim (/ship) -> Terima; kartu stok + letak seri dinilai
from decimal import Decimal as _D

ASAL, TUJ, TRANSIT, ITEM = "g-asal", "g-tujuan", "g-transit", "brg-uji-seri"


class _Gerbang:
    """Pintu kartu stok tiruan: barang wajib seri -> nomor wajib, jumlah = qty, keluar harus dari gudang itu; seri dipindah gudangnya."""
    def __init__(self):
        self.letak = {"UJI-SN-1": ASAL, "UJI-SN-2": ASAL, "UJI-SN-3": ASAL}
        self.kartu = []

    async def tulis(self, conn, tid, uid, *, tipe, masuk, saldo, gudang_id, catatan, serials=None, batch_id=None, **kw):
        if serials is None:
            raise AssertionError(f"SERIAL_WAJIB: {tipe} tanpa nomor seri")
        assert len(serials) == kw["qty"], (tipe, serials, kw["qty"])
        for s in serials:
            if not masuk:
                assert self.letak[s] == gudang_id, (tipe, s, self.letak[s], gudang_id)
            else:
                self.letak[s] = gudang_id
        self.kartu.append((tipe, gudang_id, tuple(serials)))


class _Conn:
    def __init__(self, g):
        self.g = g

    async def execute(self, *a):
        return None

    async def fetchval(self, sql, *a):
        return _D(0) if "weighted" in sql else "Gudang"

    async def fetch(self, sql, tid, item_id, gudang, nomor, batas):
        return [{"serial_number": s} for s in sorted(self.g.letak) if self.g.letak[s] == gudang and s.upper() in nomor][:int(batas)]


def _pasang(monkeypatch, g, status):
    hdr = {"status": status, "transfer_number": "ST-UJI", "from_warehouse_id": ASAL, "to_warehouse_id": TUJ}
    it = {"id": "baris-1", "item_id": ITEM, "serials": ["UJI-SN-1", "UJI-SN-2"], "unit_cost": _D(1000), "batch_id": None}

    async def draf(*a): return hdr
    async def baris(*a): return [it]
    async def nol(*a, **k): return _D(10)
    async def transit(*a): return TRANSIT
    async def hari(*a): return "2026-11-29"
    async def riwayat(*a, **k): return None
    async def rk(conn, tid, h, items, kunci=False):
        return {"blocks": [], "dari": {"name": "Asal"}, "ke": {"name": "Tujuan"},
                "lines": [{"item_id": ITEM, "item_code": "BRG", "name": "UJI Seri", "quantity": _D(2), "unit_cost": _D(1000), "value": _D(2000), "batches": []}]}
    async def rt(conn, tid, h, items, b, kunci=False):
        return {"blocks": [], "tujuan": {"name": "Tujuan"}, "tuntas": True, "total_quantity": _D(2), "peringatan": [],
                "lines": [{"item_id": ITEM, "item_code": "BRG", "name": "UJI Seri", "akan_diterima": _D(2)}]}
    async def pt(conn, tid, trf, tr, item, qty, nilai): return [(qty, nilai, None)]
    monkeypatch.setattr(PD.pb, "_draf_terkunci", draf)
    monkeypatch.setattr(PD, "item_baris", baris)
    monkeypatch.setattr(PD.pb, "_saldo_produk", nol)
    monkeypatch.setattr(PD.GT, "pastikan_transit", transit)
    monkeypatch.setattr(PD.GT, "id_transit", transit)
    monkeypatch.setattr(PD, "tanggal_dokumen", hari)
    monkeypatch.setattr(PD, "catat_riwayat", riwayat)
    monkeypatch.setattr(PD, "rencana_kirim", rk)
    monkeypatch.setattr(PD, "rencana_terima", rt)
    monkeypatch.setattr(PD, "potong_terima", pt)
    monkeypatch.setattr(PD.pb, "_tulis_ledger", g.tulis)
    async def fase(*a, **k): return None
    monkeypatch.setattr(PD.pb, "_fase_so", fase)


def test_alur_tester_draf_kirim_terima(monkeypatch):
    g = _Gerbang()
    _pasang(monkeypatch, g, "draft")
    asyncio.run(PD.kirim(_Conn(g), {"tenant_id": "t", "user_id": "u"}, "trf"))
    assert g.letak == {"UJI-SN-1": TRANSIT, "UJI-SN-2": TRANSIT, "UJI-SN-3": ASAL}
    _pasang(monkeypatch, g, "in_transit")
    asyncio.run(PD.terima(_Conn(g), {"tenant_id": "t", "user_id": "u"}, "trf"))
    assert g.letak == {"UJI-SN-1": TUJ, "UJI-SN-2": TUJ, "UJI-SN-3": ASAL}
    assert [k[0] for k in g.kartu] == [PD.KIRIM_KELUAR, PD.KIRIM_MASUK, PD.TERIMA_KELUAR, PD.TERIMA_MASUK]
    assert all(k[2] == ("UJI-SN-1", "UJI-SN-2") for k in g.kartu)


def test_kontrol_merah_tanpa_fix_gagal(monkeypatch):
    """Kontrol: kirim tanpa seri (perilaku sebelum fix) ditolak pintu kartu tiruan -> tes di atas memang menguji fix."""
    g = _Gerbang()
    _pasang(monkeypatch, g, "draft")
    async def tanpa_seri(conn, tid, tr):
        return [{"id": "baris-1", "item_id": ITEM, "serials": None, "unit_cost": _D(1000), "batch_id": None}]
    monkeypatch.setattr(PD, "item_baris", tanpa_seri)
    try:
        asyncio.run(PD.kirim(_Conn(g), {"tenant_id": "t", "user_id": "u"}, "trf"))
        assert False, "harus ditolak"
    except AssertionError as e:
        assert "SERIAL_WAJIB" in str(e)

"""B2: GET /api/production/fg-receipts -- ringkasan sum_good/sum_scrap/sum_cost + total_baris atas SEMUA baris tenant (bukan halaman limit); aditif."""
import asyncio
import inspect
from types import SimpleNamespace as NS

from app.routers import production as P


class _Conn:
    def __init__(self, rows, rk):
        self.rows, self.rk, self.sql = rows, rk, []

    async def fetch(self, sql, *a):
        self.sql.append(sql); return self.rows

    async def fetchrow(self, sql, *a):
        self.sql.append(sql); assert sql == P.SQL_RINGKASAN_FG_RECEIPTS and a == ("t1",); return self.rk


class _Pool:
    def __init__(self, c): self.c = c
    def acquire(self): return self
    async def __aenter__(self): return self.c
    async def __aexit__(self, *a): return False


def _jalan(rows, rk, monkeypatch):
    c = _Conn(rows, rk)

    async def pool(): return _Pool(c)
    monkeypatch.setattr(P, "get_pool", pool)
    monkeypatch.setattr(P, "get_user_context", lambda r: {"tenant_id": "t1"})
    return asyncio.run(P.list_fg_receipts_aggregate(NS(), limit=500)), c


def test_ringkasan_dari_kueri_agregat_bukan_dari_halaman(monkeypatch):
    out, c = _jalan([], {"total_baris": 1234, "baris_batal": 3, "sum_good": 10.5, "sum_scrap": 2, "sum_cost": 99000}, monkeypatch)
    assert out["items"] == [] and out["total"] == 0          # aditif: total lama = len(items) tak berubah
    assert out["total_baris"] == 1234                        # total nyata > halaman
    assert out["ringkasan"] == {"sum_good": 10.5, "sum_scrap": 2.0, "sum_cost": 99000.0, "baris_batal": 3}


def test_tabel_kosong_nol_bukan_none(monkeypatch):
    out, _ = _jalan([], {"total_baris": 0, "baris_batal": None, "sum_good": None, "sum_scrap": None, "sum_cost": None}, monkeypatch)
    assert out["total_baris"] == 0 and out["ringkasan"] == {"sum_good": 0.0, "sum_scrap": 0.0, "sum_cost": 0.0, "baris_batal": 0}


def test_sql_ringkasan_saring_tenant_dan_tanpa_limit():
    q = " ".join(P.SQL_RINGKASAN_FG_RECEIPTS.split())
    assert "po.tenant_id = $1" in q and "LIMIT" not in q.upper()
    for f in ("SUM(pc.good_quantity)", "SUM(pc.scrap_quantity)", "SUM(pc.total_cost)", "FROM production_completions pc"):
        assert f in q


def test_sql_ringkasan_batal_tak_ikut_jumlah():
    """Syarat MASTER: WO 'cancelled' tetap tampil di daftar, tetapi tak ikut sum_*; tiap SUM berfilter."""
    q = " ".join(P.SQL_RINGKASAN_FG_RECEIPTS.split())
    for k in ("good_quantity", "scrap_quantity", "total_cost"):
        assert f"SUM(pc.{k}) FILTER (WHERE po.status <> 'cancelled')" in q, k
    assert "FILTER (WHERE po.status = 'cancelled') AS baris_batal" in q

"""Tiket KEPALA FE: GET /api/bank-deposits summary{total_disetor, total_disetor_text, jumlah_setoran_aktif}. SQL dikunci tes teks + uji nyata PG (uji-nyata-kasbank-setor-ringkasan.py)."""
import asyncio
import pathlib
import re
from decimal import Decimal as D

from app.routers import bank_deposits as BD
from app.services import kasbank_setor as KS

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def test_sql_aktif_seluruh_tenant_tanpa_batas_halaman():
    s = re.sub(r"\s+", " ", KS.SQL_RINGKASAN)
    assert "b.status <> 'void'" in s and "bt.status <> 'VOIDED'" in s                    # aturan SAMA dgn status di _ringkas
    assert "b.tenant_id = $1" in s and "bt.tenant_id = b.tenant_id" in s
    assert "LIMIT" not in s and "OFFSET" not in s and "$2" not in s                      # seluruh tenant, bukan per halaman
    assert "COALESCE(SUM(b.total), 0)" in s


class _Conn:
    def __init__(self, rows, ringkas): self.rows, self.ringkas = rows, ringkas
    async def fetch(self, sql, *a): return self.rows
    async def fetchval(self, sql, *a): return 99
    async def fetchrow(self, sql, *a):
        assert sql == KS.SQL_RINGKASAN and a == ("t1",)
        return self.ringkas
    async def execute(self, *a): return None
    def transaction(self): return self
    async def __aenter__(self): return self
    async def __aexit__(self, *a): return False


def test_daftar_membawa_summary_yang_bukan_hasil_halaman(monkeypatch):
    class Pool:
        def acquire(s): return _CM()
    class _CM:
        async def __aenter__(s): return _Conn([], {"jumlah": 7, "total": D("12500000")})
        async def __aexit__(s, *a): return False
    async def gp(): return Pool()
    async def siap(conn, tid): return None
    monkeypatch.setattr(BD, "get_pool", gp)
    monkeypatch.setattr(KS, "siap", siap)
    from starlette.requests import Request
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": "t1", "user_id": "00000000-0000-0000-0000-000000000001"}
    out = asyncio.run(BD.daftar(r, limit=1, offset=0))
    assert out["data"] == [] and out["total"] == 99                                          # halaman kosong, tetapi
    assert out["summary"] == {"total_disetor": 12_500_000, "total_disetor_text": "12.500.000", "jumlah_setoran_aktif": 7}
    assert set(out) == {"success", "data", "total", "limit", "offset", "summary"}           # aditif: kunci lama tak hilang


def test_kabel_ringkasan_di_daftar_saja():
    src = (APP / "routers" / "bank_deposits.py").read_text()
    daftar = src.split("async def daftar")[1].split("@router")[0]
    assert "KS.SQL_RINGKASAN" in daftar and src.count("KS.SQL_RINGKASAN") == 1

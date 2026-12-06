"""Tiket MASTER 6 Des: difference daftar sesi == detail (satu fungsi server), walau kolom cache cleared_balance basi. SQL diuji nyata di PG."""
import asyncio
import inspect
from decimal import Decimal as D
from uuid import uuid4

from app.routers import bank_reconciliation as R
from app.services import rekon_selisih as RS


class C:
    def __init__(self, baris):
        self.baris, self.a = baris, None

    async def fetch(self, sql, *a):
        assert sql == RS.SQL_TERCOCOK_BANYAK
        self.a = a
        return [{"session_id": k, "tercocok": v} for k, v in self.baris.items() if k in a[0]]


def _sesi(i, awal=100, akhir=500, cache=999999):
    return {"id": i, "statement_beginning_balance": awal, "statement_ending_balance": akhir, "cleared_balance": cache}


def test_dari_baris_bukan_cache_dan_sampai_sen():
    a, b, c = uuid4(), uuid4(), uuid4()
    k = C({a: D("250.25")})
    out = asyncio.run(RS.selisih_sesi(k, "t", [_sesi(a), _sesi(b), _sesi(c, awal=None)]))
    assert out[a] == (D("250.25"), D("149.75")) and out[b] == (D("0.00"), D("400.00")) and out[c][1] is None
    assert k.a == ([a, b, c], "t") and "s.tenant_id = $2" in RS.SQL_TERCOCOK_BANYAK
    assert asyncio.run(RS.selisih_sesi(k, "t", [])) == {}


def test_daftar_dan_detail_memakai_fungsi_yang_sama():
    for f in (R.list_sessions, R.get_session):
        src = inspect.getsource(f)
        assert "RS.selisih_sesi(" in src and 'row.get("cleared_balance")' not in src and "RS.hitung(" not in src

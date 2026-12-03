"""Ringkasan mutasi rekening: baris saldo awal masuk saldo_awal, bukan masuk/keluar (ikut Accurate/QBO; putusan pemilik 2 Des 20:15)."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal
from uuid import UUID

from app.routers import bank_accounts as BA
from tests.unit.test_kasbank_mutasi_a2 import _Pool, _Req


class _Conn:
    def __init__(self, awal_dalam):
        self.awal_dalam, self.sql = awal_dalam, []

    async def fetchrow(self, sql, *a):
        if "FROM bank_accounts" in sql:
            return {"id": a[0], "coa_id": UUID(int=7)}
        self.sql.append(sql)
        return {"masuk": Decimal(9_000_000), "keluar": Decimal(-2_900_000), "awal_dalam": self.awal_dalam}

    async def fetchval(self, sql, *a):
        return Decimal(0) if "journal_date < $3" in sql else 3

    async def fetch(self, sql, *a):
        self.sql.append(sql)
        return []


def _panggil(monkeypatch, awal_dalam, **kw):
    c = _Conn(awal_dalam)

    async def pool():
        return _Pool(c)
    monkeypatch.setattr(BA, "get_pool", pool)
    monkeypatch.setattr(BA, "get_user_context", lambda r: {"tenant_id": "t"})
    base = dict(transaction_type=None, date_from=None, date_to=None, is_reconciled=None, skip=0, limit=50, tanpa_batal=False,
                direction=None, period=None)
    base.update(kw)
    return asyncio.run(BA.get_bank_transactions(_Req(), UUID(int=1), **base))["summary"], c


def test_tanpa_periode_opening_jadi_saldo_awal(monkeypatch):
    s, _ = _panggil(monkeypatch, Decimal(1_000_000))
    assert (s["saldo_awal"], s["total_masuk"], s["total_keluar"], s["saldo_akhir"]) == (1_000_000, 9_000_000, 2_900_000, 7_100_000)
    assert s["saldo_awal"] + s["total_masuk"] - s["total_keluar"] == s["saldo_akhir"]


def test_periode_sesudah_opening_tak_berubah(monkeypatch):
    s, c = _panggil(monkeypatch, Decimal(0), date_from=date(2026, 12, 1))
    assert (s["saldo_awal"], s["total_masuk"], s["saldo_akhir"]) == (0, 9_000_000, 6_100_000)
    # saldo berjalan tetap mulai dari saldo pembuka jurnal (bukan saldo_awal ringkasan)
    assert any("running_balance" in q for q in c.sql)


def test_saringan_opening_di_sql_ringkasan():
    src = inspect.getsource(BA.get_bank_transactions)
    assert 'amount > 0 AND " + SQL_BUKAN_SALDO_AWAL' in src and 'amount < 0 AND " + SQL_BUKAN_SALDO_AWAL' in src
    assert 'FILTER (WHERE NOT " + SQL_BUKAN_SALDO_AWAL' in src
    assert "KMR.ringkasan(Decimal(str(saldo_awal or 0)) + Decimal(str(_rk.get(\"awal_dalam\")" in src
    assert "params.append(saldo_awal)" in src  # running_balance memakai saldo pembuka jurnal, tak ditambah

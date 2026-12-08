"""Kartu "bulan ini" daftar Biaya = angka JURNAL (putusan MASTER 8 Des), bukan SUM dokumen. Semantik SQL diuji juga di milkydb_dryrun."""
import asyncio
import re
from datetime import date
from decimal import Decimal

import pytest
from starlette.requests import Request

from app.routers import expenses as EX
from app.services import biaya_daftar as BD


class _Conn:
    def __init__(self):
        self.jurnal = []

    async def execute(self, *a):
        return None

    async def fetch(self, *a):
        return []

    async def fetchval(self, *a):
        return 0

    async def fetchrow(self, sql, *a):
        n = max(int(x) for x in re.findall(r"\$(\d+)", sql))
        assert n == len(a), (n, len(a))
        if "expense_journals" in sql and "total_count" in sql:
            self.jurnal.append((sql, a))
            return {"total_count": 2, "total_amount": Decimal("45678")}
        if "bulan_ini_value" in sql:                       # kueri dokumen: draf ikut -> 49011
            return {f"{k}_{m}": (3 if m == "count" else 49011) for k in BD.SEMUA_KUNCI for m in ("count", "value")}
        return {"vendor_count": 0, "billable_count": 0}


@pytest.mark.parametrize("cari", [None, "kopi susu"])
def test_ringkasan_bulan_ini_value_dari_jurnal(monkeypatch, cari):
    c = _Conn()

    class _Acq:
        async def __aenter__(self):
            return c

        async def __aexit__(self, *a):
            return False

    class _Pool:
        def acquire(self):
            return _Acq()

    async def pool():
        return _Pool()

    async def hari(*a):
        return date(2026, 12, 8)

    async def kosong(*a, **k):
        return None

    monkeypatch.setattr(EX, "get_pool", pool)
    monkeypatch.setattr(EX, "tanggal_dokumen", hari)
    monkeypatch.setattr(EX, "paid_through_bawaan", kosong)
    monkeypatch.setattr(EX, "resolve_account_id_by_role_if_pkp", kosong)
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    r.state.user = {"tenant_id": "t1", "user_id": "00000000-0000-0000-0000-000000000001"}
    d = asyncio.run(EX.get_expenses_summary(r, period="year", search=cari))["data"]
    assert d["bulan_ini_value"] == 45678.0 and d["bulan_ini_count"] == 2 and d["draf_value"] == 49011.0
    sql, arg = c.jurnal[-1]
    assert "DATE_TRUNC('month'" in sql and "je.journal_date" in sql   # selalu BULAN ini, walau period=year
    assert ("expenses.notes ILIKE $3" in sql) == bool(cari) and len(arg) == (4 if cari else 2)


def test_definisi_jurnal_tanpa_draf_ppn_dan_batal():
    s = BD.sql_jurnal_beban("TRUE")
    for syarat in ("je.status = 'POSTED'", "je.source_type = 'EXPENSE'", "je.reversal_of_id IS NULL", "je.reversed_by_id IS NULL",
                   "coa.account_type IN ('EXPENSE', 'OTHER_EXPENSE', 'COGS')"):
        assert syarat in s


@pytest.mark.parametrize("cari,aksi", [(None, None), ("kopi", "bulan_ini")])
def test_daftar_beban_bulan_ini_memakai_definisi_kartu(monkeypatch, cari, aksi):
    kueri = []

    class C:
        async def execute(self, *a):
            return None

        async def _catat(self, sql, a):
            assert max(int(x) for x in re.findall(r"\$(\d+)", sql)) == len(a)
            kueri.append(sql)

        async def fetchval(self, sql, *a):
            await self._catat(sql, a)
            return 0

        async def fetch(self, sql, *a):
            await self._catat(sql, a)
            return []

    class _Acq:
        async def __aenter__(self):
            return C()

        async def __aexit__(self, *a):
            return False

    class _Pool:
        def acquire(self):
            return _Acq()

    async def pool():
        return _Pool()

    async def hari(*a):
        return date(2026, 12, 8)

    monkeypatch.setattr(EX, "get_pool", pool)
    monkeypatch.setattr(EX, "tanggal_dokumen", hari)
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": []})
    r.state.user = {"tenant_id": "t1", "user_id": "00000000-0000-0000-0000-000000000001"}
    asyncio.run(EX.list_expenses(r, skip=0, limit=5, status="all", vendor_id=None, account_id=None, date_from=None, date_to=None,
                                 search=cari, sort_by="expense_date", sort_order="desc", is_billable=None, billing_status=None,
                                 aksi=aksi, with_totals=True, beban_bulan_ini=True))
    assert len(kueri) == 3
    for q in kueri:   # hitung, Σ, baris: ketiganya tersaring sama
        assert "expenses.id IN (" in q and "SELECT ej.source_id" in q and "je.reversed_by_id IS NULL" in q

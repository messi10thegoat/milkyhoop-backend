"""BUG-529: void run yang masih punya pembayaran terbit dulu 500 (UUID di detail galat tak bisa di-JSON-kan)."""
import asyncio
import json
import pathlib
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.routers import payroll_runs as R

RUN = UUID("c13ea03c-2191-426d-9201-a9b97eb10790")
BAYAR = UUID("77535046-8f5c-4b54-9f81-6e54c227dbc7")


class Conn:
    tulis = []

    async def execute(self, sql, *a):
        if not sql.startswith("SET LOCAL"):
            self.tulis.append(sql)

    async def fetchrow(self, sql, *a):
        return {"id": RUN, "status": "posted", "journal_id": None}

    async def fetch(self, sql, *a):
        return [{"id": BAYAR, "payment_type": "salary", "status": "posted"}]


def test_void_dengan_pembayaran_terbit_400_berkalimat_tanpa_tulis(monkeypatch):
    conn = Conn()

    class Pool:
        def acquire(self):
            class C:
                async def __aenter__(s):
                    return conn

                async def __aexit__(s, *a):
                    return False
            return C()

    async def pool():
        return Pool()

    async def cakupan(*a):
        return True

    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(R, "run_dalam_cakupan", cakupan)
    req = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1", "user_id": "u1"}))
    with pytest.raises(HTTPException) as e:
        asyncio.run(R.void_payroll(req, RUN, SimpleNamespace(reason="uji")))
    d = json.loads(json.dumps(e.value.detail))
    assert e.value.status_code == 400 and d["error"] == "VOID_BLOCKED_BY_PAYMENTS" and d["message"] == "Pay-run belum bisa dibatalkan: masih ada 1 pembayaran aktif. Batalkan pembayarannya dulu."
    assert d["active_payments"] == [{"id": str(BAYAR), "payment_type": "salary", "status": "posted"}]
    assert conn.tulis == []


def test_totals_ada_di_dalam_data_dan_di_akar():
    s = (pathlib.Path(R.__file__).parent / "payroll_payments.py").read_text()
    assert '"data": {**dict(row), "totals": totals}, "totals": totals}' in s

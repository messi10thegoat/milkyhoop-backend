"""Daftar Rekonsiliasi: saldo = saldo buku jurnal EFEKTIF, satu definisi dgn /bank-accounts (Law 1/16; tiket MASTER r201)."""
import asyncio
import inspect
from decimal import Decimal

from app.routers import bank_accounts as BA
from app.routers import bank_reconciliation as BR
from app.schemas.bank_reconciliation import AccountSummary
from app.services import saldo_rekening as SR


class _Conn:
    def __init__(self):
        self.sql = []

    async def execute(self, *a):
        pass

    async def fetch(self, sql, *a):
        self.sql.append(sql)
        return [{"id": "r1", "name": "BCA", "account_number": "1", "current_balance": Decimal("-108861122"),
                 "ledger_balance": Decimal("-108912970.50"), "last_reconciled_date": None, "last_reconciled_balance": None,
                 "active_session_id": None, "active_session_status": None}]


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return _A()


def test_daftar_rekon_kirim_saldo_buku(monkeypatch):
    c = _Conn()

    async def pool():
        return _Pool(c)
    monkeypatch.setattr(BR, "get_pool", pool)
    monkeypatch.setattr(BR, "get_user_context", lambda r: {"tenant_id": "t"})
    out = asyncio.run(BR.list_accounts(object(), needs_reconciliation=None))
    a = out["data"][0]
    assert a["ledger_balance"] == -108912970.5 and a["saldo_text"] and a["current_balance"] == -108861122
    assert SR.lateral_saldo_buku("$1") in c.sql[0] and "is_effective_journal(je.id)" in c.sql[0]
    AccountSummary(**a)


def test_satu_definisi_dipakai_kedua_rute():
    assert inspect.getsource(BA).count("SR.lateral_saldo_buku(") == 4
    assert "COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) AS ledger_balance" not in inspect.getsource(BA)
    src = inspect.getsource(BR.list_accounts)
    assert "SR.lateral_saldo_buku('$1')" in src and "je.status='POSTED') as current_balance" not in src
    assert '"ledger_balance": float(row["ledger_balance"] or 0)' in src

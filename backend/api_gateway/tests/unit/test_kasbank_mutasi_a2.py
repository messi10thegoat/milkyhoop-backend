"""A2 Detail Rekening: saringan arah/periode, saldo pembuka, ringkasan periode, teks, transaction_count."""
import asyncio
import inspect
from datetime import date, datetime
from decimal import Decimal
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.routers import bank_accounts as BA
from app.schemas import bank_accounts as S
from app.services import kasbank_mutasi_ringkas as KMR


def test_periode_dari():
    h = date(2026, 12, 3)
    assert KMR.periode_dari("7d", h) == date(2026, 11, 26) and KMR.periode_dari("30d", h) == date(2026, 11, 3)
    assert KMR.periode_dari("3m", h) == date(2026, 9, 3) and KMR.periode_dari("all", h) is None and KMR.periode_dari(None, h) is None
    with pytest.raises(ValueError):
        KMR.periode_dari("1y", h)


def test_arah():
    assert KMR.cek_arah("in") == "in" and KMR.cek_arah("all") is None and KMR.cek_arah(None) is None
    with pytest.raises(ValueError):
        KMR.cek_arah("sideways")
    assert KMR.sql_arah("in") == "amount > 0" and KMR.sql_arah("out") == "amount < 0" and KMR.sql_arah(None) == ""


def test_ringkasan_saldo_akhir_dan_teks():
    r = KMR.ringkasan(1_000_000, 500_000, -200_000)      # keluar boleh negatif: dipositifkan
    assert r["total_keluar"] == 200_000 and r["saldo_akhir"] == 1_300_000
    assert r["saldo_awal_text"] == "1.000.000" and r["total_keluar_text"] == "200.000" and r["saldo_akhir_text"] == "1.300.000"
    assert KMR.ringkasan(-50, 0, 0)["saldo_akhir_text"] == "(50)"          # negatif dalam kurung (angka_laporan)


def test_skema_memuat_medan_baru():
    assert {"amount_text", "running_balance_text"} <= set(S.BankTransactionListItem.model_fields)
    assert "summary" in S.BankTransactionListResponse.model_fields and "transaction_count" in S.BankAccountDetail.model_fields


class _Req:
    state = type("S", (), {})()


class _Conn:
    def __init__(self):
        self.sql, self.saldo_q = [], None

    async def fetchrow(self, sql, *a):
        if "FROM bank_accounts" in sql:
            return {"id": a[0], "coa_id": UUID(int=7)}
        self.sql.append((sql, a))
        return {"masuk": Decimal(300), "keluar": Decimal(-100), "awal_dalam": Decimal(0)}

    async def fetchval(self, sql, *a):
        if "journal_date < $3" in sql:
            self.saldo_q = a
            return Decimal(1000)
        self.sql.append((sql, a))
        return 2

    async def fetch(self, sql, *a):
        self.sql.append((sql, a))
        return []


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


def _panggil(monkeypatch, **kw):
    c = _Conn()

    async def pool():
        return _Pool(c)
    monkeypatch.setattr(BA, "get_pool", pool)
    monkeypatch.setattr(BA, "get_user_context", lambda r: {"tenant_id": "t"})
    base = dict(transaction_type=None, date_from=None, date_to=None, is_reconciled=None, skip=0, limit=50, tanpa_batal=False, direction=None, period=None)
    base.update(kw)
    out = asyncio.run(BA.get_bank_transactions(_Req(), UUID(int=1), **base))
    return out, c


def test_endpoint_tanpa_date_from_saldo_awal_nol(monkeypatch):
    out, c = _panggil(monkeypatch)
    assert c.saldo_q is None and out["summary"]["saldo_awal"] == 0 and out["summary"]["saldo_akhir"] == 200
    assert out["summary"]["total_masuk_text"] == "300" and out["summary"]["total_keluar"] == 100


def test_endpoint_date_from_pakai_saldo_pembuka_dari_jurnal(monkeypatch):
    out, c = _panggil(monkeypatch, date_from=date(2026, 12, 1))
    assert c.saldo_q[2] == date(2026, 12, 1) and out["summary"]["saldo_awal"] == 1000 and out["summary"]["saldo_akhir"] == 1200
    q = [s for s, a in c.sql if "running_balance" in s][0]
    assert "::numeric + SUM(amount) OVER" in q                       # saldo berjalan mulai dari saldo pembuka
    assert Decimal(1000) in [a for s, args in c.sql if "running_balance" in s for a in args]


def test_endpoint_arah_menyaring_tampilan_bukan_saldo_berjalan(monkeypatch):
    _, c = _panggil(monkeypatch, direction="out")
    q = [s for s, a in c.sql if "running_balance" in s][0]
    assert "_x WHERE amount < 0" in q                                  # saring SESUDAH window: saldo tetap saldo rekening
    assert any("COUNT(*) FROM txn_data WHERE amount < 0" in s for s, a in c.sql)
    assert not any("FILTER" in s and "FROM txn_data WHERE" in s for s, a in c.sql)   # ringkasan = seluruh periode


def test_endpoint_period_jadi_date_from_dan_tolak_tak_sah(monkeypatch):
    _, c = _panggil(monkeypatch, period="7d")
    assert c.saldo_q is not None and (datetime.now().date() - c.saldo_q[2]).days in (6, 7, 8)
    for kw in ({"period": "1y"}, {"direction": "x"}):
        with pytest.raises(HTTPException) as e:
            _panggil(monkeypatch, **kw)
        assert e.value.status_code == 400


def test_transaction_count_dikirim_router_dan_dideklarasikan():
    assert '"transaction_count": transaction_count' in inspect.getsource(BA.get_bank_account)

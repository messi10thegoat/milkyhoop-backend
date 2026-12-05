"""Klaim biaya: tabel tak ada -> 503 FITUR_BELUM_TERSEDIA (bukan 500 'Failed to ...'); tabel ada -> tak ada perubahan perilaku."""
import asyncio
import pathlib
import re

import pytest

from app.services import klaim_biaya_siap as K
from app.services.galat_berkode import GalatBerkode

SRC = (pathlib.Path(__file__).resolve().parents[2] / "app" / "routers" / "expense_extended.py").read_text()


class _Conn:
    def __init__(self, ada):
        self.ada, self.n = ada, 0

    async def fetchval(self, sql):
        assert sql == K.SQL_TABEL
        self.n += 1
        return self.ada


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class CM:
            async def __aenter__(s): return c
            async def __aexit__(s, *a): return False
        return CM()


def _pasang(monkeypatch, ada):
    c = _Conn(ada)

    async def gp():
        return _Pool(c)
    from app.services import db_pool
    monkeypatch.setattr(db_pool, "get_db_pool", gp)
    monkeypatch.setattr(K, "_ada", False)
    return c


def test_tabel_tak_ada_503_berkode_dan_dicek_ulang_tiap_kali(monkeypatch):
    c = _pasang(monkeypatch, False)
    for _ in range(2):
        with pytest.raises(GalatBerkode) as e:
            asyncio.run(K.pagar_tabel())
        assert (e.value.status_code, e.value.code) == (503, "FITUR_BELUM_TERSEDIA") and "belum tersedia" in e.value.detail
    assert c.n == 2 and K._ada is False


def test_tabel_ada_lolos_dan_di_cache(monkeypatch):
    c = _pasang(monkeypatch, True)
    asyncio.run(K.pagar_tabel()); asyncio.run(K.pagar_tabel())
    assert c.n == 1 and K._ada is True


def test_sql_memeriksa_kedua_tabel():
    assert "expense_claims" in K.SQL_TABEL and "expense_claim_lines" in K.SQL_TABEL


def test_semua_rute_expense_claims_dipagari_dan_rute_lain_tidak():
    rute = re.findall(r'^@router\.(?:get|post|delete|put|patch)\("([^"]+)"(.*)$', SRC, flags=re.M)
    klaim = [(p, x) for p, x in rute if p.startswith("/expense-claims")]
    assert len(klaim) == 10 and all("dependencies=[Depends(_pagar_tabel_klaim)]" in x for _, x in klaim)
    lain = [(p, x) for p, x in rute if not p.startswith("/expense-claims")]
    assert lain and all("_pagar_tabel_klaim" not in x for _, x in lain)  # pagar klaim hanya klaim (policy/recurring punya pagar sendiri: test_pagar_tabel_biaya)

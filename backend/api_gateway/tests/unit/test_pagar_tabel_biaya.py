"""Rute kebijakan biaya / biaya berulang tanpa tabel = 503 berkalimat (dulu 500)."""
import asyncio

import pytest
from fastapi import HTTPException

from app.routers import expense_extended as R
from app.services import db_pool, pagar_tabel


def _pool(monkeypatch, ada):
    class Conn:
        async def fetchval(self, sql, nama):
            assert "to_regclass" in sql and nama == "public.x"
            return "x" if ada else None

    class Pool:
        def acquire(self):
            class C:
                async def __aenter__(s):
                    return Conn()

                async def __aexit__(s, *a):
                    return False
            return C()

    async def get():
        return Pool()

    monkeypatch.setattr(db_pool, "get_db_pool", get)


def test_503_bila_tabel_tak_ada_lolos_bila_ada(monkeypatch):
    _pool(monkeypatch, False)
    with pytest.raises(HTTPException) as e:
        asyncio.run(pagar_tabel.wajib_tabel("x", "Belum tersedia.")())
    assert e.value.status_code == 503 and e.value.detail == {"code": "FITUR_BELUM_TERSEDIA", "message": "Belum tersedia."}
    _pool(monkeypatch, True)
    assert asyncio.run(pagar_tabel.wajib_tabel("x", "p")()) is None


def test_semua_rute_dua_keluarga_berpagar_dan_hanya_itu():
    kena = [r for r in R.router.routes if r.path.startswith(("/expense-policy", "/recurring-expenses"))]
    assert len(kena) == 10
    for r in R.router.routes:
        deps = [d.dependency for d in r.dependencies]
        harus = R.PAGAR_KEBIJAKAN if r.path.startswith("/expense-policy") else R.PAGAR_BERULANG if r.path.startswith("/recurring-expenses") else None
        assert deps == ([harus.dependency] if harus else [])

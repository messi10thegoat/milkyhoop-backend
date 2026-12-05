"""Hitung gaji butuh payroll C di balik flag gelap gaji_izin_hitung_v1."""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.middleware import permission_middleware as PM
from app.routers import payroll_runs as R
from app.services import payroll_izin_hitung as IH


def _jalan(monkeypatch, flag, boleh):
    diminta = []

    class Conn:
        async def fetchval(self, sql, *a):
            assert a == ("t", "gaji_izin_hitung_v1")
            return flag

    class Pool:
        def acquire(self):
            class C:
                async def __aenter__(s):
                    return Conn()

                async def __aexit__(s, *a):
                    return False
            return C()

    class PE:
        async def get_user_context(self, **kw):
            return SimpleNamespace(membership_active=True, business_role_id="r", business_role_code="COLLABORATOR")

        async def can(self, ctx, aksi, modul):
            diminta.append((modul, aksi))
            return (modul, aksi) in boleh

    monkeypatch.setattr(PM, "get_policy_engine", lambda: PE())
    asyncio.run(IH.wajib(Pool(), "t", {"user_id": "u", "tenant_id": "t"}))
    return diminta


def test_flag_mati_tak_bertanya(monkeypatch):
    assert _jalan(monkeypatch, False, set()) == []


def test_flag_nyala_baca_saja_ditolak_403(monkeypatch):
    with pytest.raises(HTTPException) as e:
        _jalan(monkeypatch, True, {("payroll", "R")})
    assert e.value.status_code == 403 and e.value.detail == {"code": "PERMISSION_DENIED", "message": IH.PESAN}


def test_flag_nyala_berizin_buat_lolos(monkeypatch):
    assert _jalan(monkeypatch, True, {("payroll", "C")}) == [("payroll", "C")]


def test_terpasang_sebagai_dependensi_rute_hitung_dan_jalur_C():
    rute = [r for r in R.router.routes if r.path == "/{run_id}/calculate"]
    assert [d.dependency for d in rute[0].dependencies] == [R._pagar_hitung]
    assert PM.izin_untuk_jalur(IH.JALUR_BUAT, "POST") == ("payroll", "C")


def test_dependensi_tanpa_sesi_diam(monkeypatch):
    assert asyncio.run(IH.pagar(SimpleNamespace(state=SimpleNamespace()), None)) is None

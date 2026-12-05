"""GET /api/payroll/{id}: payments[].aksi_tersedia.batalkan = status + izin payroll V (tabel rute middleware)."""
import asyncio
import inspect
from types import SimpleNamespace

import pytest

from app.middleware import permission_middleware as PM
from app.routers import payroll_runs as R
from app.services import payroll_aksi_bayar as AB

BARIS = [{"id": "11111111-1111-1111-1111-111111111111", "status": s, "amount": 1} for s in ("posted", "draft", "voided")]


def _mesin(monkeypatch, boleh, gagal=False):
    class PE:
        async def get_user_context(self, **kw):
            if gagal:
                raise RuntimeError("db")
            return SimpleNamespace(membership_active=True, business_role_id="r", business_role_code="STAFF")

        async def can(self, ctx, aksi, modul):
            return (modul, aksi) in boleh

    monkeypatch.setattr(PM, "get_policy_engine", lambda: PE())
    return asyncio.run(AB.lengkapi({"user_id": "u", "tenant_id": "t"}, BARIS))


def test_berizin_hanya_posted_boleh(monkeypatch):
    out = _mesin(monkeypatch, {("payroll", "V")})
    a = [p["aksi_tersedia"]["batalkan"] for p in out]
    assert [x["boleh"] for x in a] == [True, False, False] and [x["alasan"] for x in a] == [None, AB.ALASAN_DRAF, AB.ALASAN_BATAL]
    assert out[0]["amount"] == 1


@pytest.mark.parametrize("kw,alasan", [(dict(boleh={("payroll", "R"), ("payroll", "P")}), AB.ALASAN_IZIN),
                                       (dict(boleh=set(), gagal=True), AB.ALASAN_GAGAL)])
def test_tanpa_izin_atau_gagal_tertutup(monkeypatch, kw, alasan):
    x = _mesin(monkeypatch, **kw)[0]["aksi_tersedia"]["batalkan"]
    assert x == {"boleh": False, "tersedia": False, "alasan": alasan}


def test_tanpa_pembayaran_tak_bertanya_izin():
    assert asyncio.run(AB.lengkapi({}, [])) == []


def test_jalur_terpetakan_payroll_V_dan_dipanggil_di_luar_koneksi():
    assert PM.izin_untuk_jalur("/api/payroll-payments/11111111-1111-1111-1111-111111111111/void", "POST") == ("payroll", "V")
    assert '\n    hasil["data"]["payments"] = await AB.lengkapi(' in inspect.getsource(R.get_payroll_run)

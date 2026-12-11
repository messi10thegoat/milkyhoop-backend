"""Pensiun jalur giro lama di balik ENV GIRO_JALUR_LAMA_PENSIUN: mati = lolos, nyala = 410 (7 rute lama); B1 tak terpengaruh."""
import pytest
from fastapi import HTTPException
from backend.api_gateway.app.routers import cheques as C

LAMA = {("POST", "/receive"), ("POST", "/issue"), ("POST", "/{cheque_id}/deposit"), ("POST", "/{cheque_id}/clear"),
        ("POST", "/{cheque_id}/bounce"), ("POST", "/{cheque_id}/cancel"), ("DELETE", "/{cheque_id}")}


def _rute(m, p):
    return next(r for r in C.router.routes if getattr(r, "path", None) == p and m in r.methods)


def _punya(r):
    return any(d.dependency is C._jalur_lama_pensiun for d in r.dependencies)


def test_tujuh_rute_lama_berpagar_b1_tidak():
    for m, p in LAMA:
        assert _punya(_rute(m, p)), (m, p)
    for m, p in [("POST", "/{cheque_id}/cairkan"), ("POST", "/{cheque_id}/tolak"), ("POST", "/{cheque_id}/cairkan/preview"), ("GET", "")]:
        r = next((x for x in C.router.routes if getattr(x, "path", None) == p and m in x.methods), None)
        assert r is None or not _punya(r), (m, p)


def test_env_mati_lolos(monkeypatch):
    monkeypatch.delenv("GIRO_JALUR_LAMA_PENSIUN", raising=False)
    assert C._jalur_lama_pensiun() is None


def test_env_nyala_410(monkeypatch):
    monkeypatch.setenv("GIRO_JALUR_LAMA_PENSIUN", "1")
    with pytest.raises(HTTPException) as e:
        C._jalur_lama_pensiun()
    assert e.value.status_code == 410 and e.value.detail["code"] == "JALUR_GIRO_LAMA_PENSIUN"

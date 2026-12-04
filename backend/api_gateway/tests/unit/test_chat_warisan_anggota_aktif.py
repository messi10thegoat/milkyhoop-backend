"""TIKET-keamanan-kode-rute-chat-warisan-bebas-izin: POST /api/tenant/{id}/chat ada di
WRITE_EXEMPT permission_middleware -> anggota SUSPENDED (token lama 7 hari) tetap bisa
memanggil orkestrator. Kini rute membawa require_active_membership: nonaktif -> 403
SEBELUM handler; aktif -> handler tercapai."""
import pytest
from fastapi import FastAPI, HTTPException
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.testclient import TestClient

from app.routers import tenant_chat as TC
from app.services import role_resolution as RR

SUSPENDED = "11111111-1111-1111-1111-111111111111"
AKTIF = "22222222-2222-2222-2222-222222222222"


class _SetUser(BaseHTTPMiddleware):
    async def dispatch(self, req, nxt):
        req.state.user = {"user_id": req.headers["x-u"], "tenant_id": "t", "role": "ADMIN"}
        return await nxt(req)


class _Acq:
    async def __aenter__(self):
        return object()

    async def __aexit__(self, *a):
        return False


class _Pool:
    def acquire(self):
        return _Acq()


@pytest.fixture
def klien(monkeypatch):
    sampai = []

    async def pool():
        return _Pool()

    async def peran(conn, user_id, tenant_id):
        if user_id == SUSPENDED:
            raise HTTPException(status_code=403, detail={"error_code": "MEMBERSHIP_INACTIVE"})
        return "STAFF"

    def niat(pesan):
        sampai.append("handler")
        raise HTTPException(status_code=418, detail="handler tercapai")

    import app.services.db_pool as DBP
    monkeypatch.setattr(DBP, "get_db_pool", pool)
    monkeypatch.setattr(RR, "resolve_business_role", peran)
    monkeypatch.setattr(TC, "parse_sales_intent", niat)
    app = FastAPI()
    app.add_middleware(_SetUser)
    app.include_router(TC.router, prefix="/api/tenant")
    return TestClient(app, raise_server_exceptions=False), sampai


def test_suspended_ditolak_sebelum_handler(klien):
    c, sampai = klien
    r = c.post("/api/tenant/t/chat", json={"message": "halo"}, headers={"x-u": SUSPENDED})
    assert r.status_code == 403
    assert sampai == []


def test_aktif_sampai_handler(klien):
    c, sampai = klien
    c.post("/api/tenant/t/chat", json={"message": "halo"}, headers={"x-u": AKTIF})
    assert sampai == ["handler"]

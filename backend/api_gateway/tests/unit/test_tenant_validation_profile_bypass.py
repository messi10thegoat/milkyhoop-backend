"""4 Des 2026 (TIKET keamanan isolasi-tenant-5): tenant ber-id berawalan 'profile' TIDAK boleh melewati TenantValidationMiddleware.
Rute profil yang sah (bukan tenant_id) = persis /api/tenant/profile, /profile/logo, /profile/logo/{filename}."""
import asyncio
import os

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.requests import Request

from app.middleware.tenant_validation_middleware import TenantValidationMiddleware as TV


class _Isi:
    def __init__(self, app, user): self.app, self.user = app, user
    async def __call__(self, scope, receive, send):
        if scope["type"] == "http":
            scope.setdefault("state", {})["user"] = self.user
        await self.app(scope, receive, send)


def _klien(user):
    async def ok(request: Request): return PlainTextResponse("lewat")
    app = Starlette(routes=[Route("/{p:path}", ok, methods=["GET", "POST", "PUT", "DELETE", "PATCH"])], middleware=[Middleware(TV)])
    inner = app
    class W:
        async def __call__(self, scope, receive, send):
            if scope["type"] == "http":
                scope["state"] = {"user": user}
            await inner(scope, receive, send)
    return TestClient(W())


def test_rute_profil_sah_tetap_publik_bagi_validasi_tenant():
    t = TV(None)
    for p in ("/api/tenant/profile", "/api/tenant/profile/logo", "/api/tenant/profile/logo/abc.png"):
        assert t._is_public_tenant_endpoint(p), p


def test_tenant_berawalan_profile_tidak_dikecualikan():
    t = TV(None)
    for p in ("/api/tenant/profile-xyz/transactions", "/api/tenant/profile/transactions", "/api/tenant/profileabc/info", "/api/tenant/profile/chat/x", "/api/tenant/profile/logoX/a"):
        assert not t._is_public_tenant_endpoint(p), p


def test_idor_ke_tenant_berawalan_profile_ditolak_403():
    c = _klien({"tenant_id": "tenant-a", "user_id": "u1"})
    r = c.get("/api/tenant/profile-korban/transactions")
    assert r.status_code == 403 and r.json()["code"] == "TENANT_MISMATCH"
    assert c.get("/api/tenant/tenant-a/transactions").text == "lewat"           # tenant sendiri tetap lolos
    assert c.get("/api/tenant/profile").text == "lewat"                          # rute profil sah tetap lolos

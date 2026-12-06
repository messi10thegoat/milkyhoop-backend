"""1 Des 2026: (A) middleware invalidasi cache dasbor TERDAFTAR; tulis sukses -> invalidasi dipanggil. (B) seed rekening awal menyalakan is_cash akun tertaut."""
import asyncio

import pytest


def test_middleware_terdaftar_di_app():
    """import app.main butuh weasyprint (lingkungan Mac) -> periksa sumber: baris add_middleware AKTIF (bukan komentar)."""
    import pathlib
    src = (pathlib.Path(__file__).resolve().parents[2] / "app/main.py").read_text().splitlines()
    assert any(l.strip() == "app.add_middleware(DashboardCacheInvalidationMiddleware)" for l in src)


def test_void_sukses_memicu_invalidasi(monkeypatch):
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse
    from starlette.routing import Route
    from starlette.testclient import TestClient
    from app.middleware import dashboard_cache_middleware as M
    from app.services import cache as C
    dipanggil = []

    async def palsu(tid):
        dipanggil.append(tid)
        return 1
    monkeypatch.setattr(C, "invalidate_dashboard_cache", palsu)

    async def void(request):
        request.state.user = {"tenant_id": "uji-t"}
        return JSONResponse({"ok": True})
    app = Starlette(routes=[Route("/api/stock-adjustments/{i}/void", void, methods=["POST"])])
    app.add_middleware(M.DashboardCacheInvalidationMiddleware)
    with TestClient(app) as c:
        assert c.post("/api/stock-adjustments/x/void").status_code == 200
    assert dipanggil == ["uji-t"]


class _Conn:
    def __init__(self):
        self.sql = []

    async def fetchval(self, sql, *a):
        return "coa-" + a[1]

    async def execute(self, sql, *a):
        self.sql.append((sql, a))
        return "INSERT 0 1"


def test_seed_menyalakan_is_cash_akun_tertaut():
    from app.services.rekening_awal import seed_rekening_awal
    c = _Conn()
    asyncio.run(seed_rekening_awal(c, "t1", "00000000-0000-0000-0000-000000000001"))
    kas = [a for s, a in c.sql if "is_cash = true" in s]
    assert kas == [("t1",), ("t1", "coa-1-10100"), ("t1", "coa-1-10200")]  # V532: Kas Kecil (by kode+nama) lebih dulu

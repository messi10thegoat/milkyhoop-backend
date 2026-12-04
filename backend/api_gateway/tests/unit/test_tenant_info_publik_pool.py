"""4 Des 2026 (TIKET keamanan isolasi-tenant-8 / authz-peran-9 / gateway-logika-audit-8): GET /api/tenant/{id}/info (publik, dipakai landing/chat pelanggan)
tak lagi membuka koneksi Postgres BARU per permintaan anonim (habiskan max_connections) dan 404-nya tak memantulkan slug yang ditebak."""
import ast
import asyncio
import os
import pathlib

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
SRC = pathlib.Path(__file__).resolve().parents[2] / "app" / "routers" / "tenant_chat.py"


def _fungsi():
    t = ast.parse(SRC.read_text())
    return next(n for n in ast.walk(t) if isinstance(n, ast.AsyncFunctionDef) and n.name == "get_tenant_info")


def test_info_tanpa_koneksi_baru_dan_404_tanpa_slug():
    f = _fungsi()
    panggilan = {ast.unparse(n.func) for n in ast.walk(f) if isinstance(n, ast.Call)}      # hanya KODE (komentar tak ikut)
    assert not any("asyncpg.connect" in c or c.endswith("get_db_config") for c in panggilan), panggilan
    assert "get_db_pool" in panggilan and "pool.fetchrow" in panggilan, panggilan
    galat = [n for n in ast.walk(f) if isinstance(n, ast.Call) and ast.unparse(n.func) == "HTTPException"]
    assert galat and all(not any(isinstance(x, ast.JoinedStr) for x in ast.walk(g)) for g in galat if "404" in ast.unparse(g)), "404 memantulkan slug (f-string)"


def test_info_fungsional_pool_tiruan():
    try:
        from app.routers import tenant_chat as TC
        from app.services import db_pool
    except Exception as e:  # noqa: BLE001  (libgobject/grpc di Mac; gerbang server menjalankannya)
        pytest.skip(f"tenant_chat tak bisa diimpor di sini: {type(e).__name__}")
    from fastapi import HTTPException

    class Pool:
        def __init__(self, row): self.row, self.dipanggil = row, []
        async def fetchrow(self, sql, *a): self.dipanggil.append(a); return self.row

    async def jalan(row, slug):
        p = Pool(row)
        async def gp(): return p
        asli = db_pool.get_db_pool; db_pool.get_db_pool = gp
        try:
            return p, await TC.get_tenant_info(slug)
        finally:
            db_pool.get_db_pool = asli

    ada = {"id": "usaha-a", "alias": "a", "display_name": "Usaha A", "menu_items": [], "status": "active"}
    p, r = asyncio.run(jalan(ada, "usaha-a"))
    assert r["status"] == "success" and r["data"] == {"tenant_id": "usaha-a", "alias": "a", "display_name": "Usaha A", "menu_items": [], "status": "active"} and p.dipanggil == [("usaha-a",)]
    with pytest.raises(HTTPException) as e:
        asyncio.run(jalan(None, "tebakan-rahasia"))
    assert e.value.status_code == 404 and "tebakan-rahasia" not in str(e.value.detail)

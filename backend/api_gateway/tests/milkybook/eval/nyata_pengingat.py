"""UJI NYATA pengingat t3 (MASTER 6 Des): router ASLI /api/milkybook/v2/pengingat + DB nyata. Konteks tenant internal (TANPA token/sandi).
Tulis HANYA baris milkybook_pengingat UJI di KAOS (dihapus di akhir bila baru). Kontrol: nyawit (tanpa flag) = 404 + 0 baris tenant lain.
Pakai (kontainer gateway):  cd /app/backend/api_gateway && python -m tests.milkybook.eval.nyata_pengingat
"""
from __future__ import annotations

import asyncio
import json

import httpx
from fastapi import FastAPI
from starlette.middleware.base import BaseHTTPMiddleware

KAOS, NYAWIT = "kaos-biru-konveksi", "pt-kita-nyawit-bersama"


async def main():
    from app.milkybook.pasang import milkybook_router
    from app.services import milkybook_pengingat as MP
    from app.services.db_pool import get_db_pool

    pool = await get_db_pool()
    async with pool.acquire() as c:
        uid = {t: str(await c.fetchval('SELECT id FROM "User" WHERE "tenantId"=$1 ORDER BY (upper(coalesce(role::text,\'\'))=\'OWNER\') DESC, id LIMIT 1', t))
               for t in (KAOS, NYAWIT)}
        bill = await c.fetchrow("SELECT id, invoice_number, due_date FROM bills WHERE tenant_id=$1 AND due_date IS NOT NULL "
                                "ORDER BY (coalesce(vendor_name,'') ILIKE 'UJI%') DESC, created_at DESC LIMIT 1", KAOS)
        lain_pra = await c.fetchval("SELECT count(*) FROM milkybook_pengingat WHERE tenant_id <> $1", KAOS)
        flag = [r["tenant_id"] for r in await c.fetch("SELECT tenant_id FROM tenant_features WHERE feature=$1 AND enabled", MP.FLAG)]

    app = FastAPI()

    class Konteks(BaseHTTPMiddleware):
        async def dispatch(self, req, nxt):
            t = req.headers.get("x-uji-tenant")
            req.state.user = {"tenant_id": t, "user_id": uid[t], "role": "OWNER"}
            return await nxt(req)
    app.add_middleware(Konteks)
    app.include_router(milkybook_router(), prefix="/api/milkybook")

    out = {"flag_tenant": flag, "bill": {"no": bill["invoice_number"], "jatuh_tempo": str(bill["due_date"])}}
    pid = MP.rencana(bill["due_date"], MP.hari_ini_wib())["pilihan"][0]["id"]
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://uji") as h:
        K, N = {"x-uji-tenant": KAOS}, {"x-uji-tenant": NYAWIT}
        r1 = await h.post("/api/milkybook/v2/pengingat", headers=K, json={"bill_id": str(bill["id"]), "pilihan_id": pid})
        r2 = await h.post("/api/milkybook/v2/pengingat", headers=K, json={"bill_id": str(bill["id"]), "pilihan_id": pid})
        r3 = await h.post("/api/milkybook/v2/pengingat", headers=K, json={"bill_id": str(bill["id"]), "pilihan_id": "rem_asing"})
        g = await h.get("/api/milkybook/v2/pengingat", headers=K)
        n1 = await h.get("/api/milkybook/v2/pengingat", headers=N)
        n2 = await h.post("/api/milkybook/v2/pengingat", headers=N, json={"bill_id": str(bill["id"]), "pilihan_id": pid})
    out.update(kaos_post=r1.status_code, kaos_post_ulang=r2.status_code, sama_id=r1.json().get("id") == r2.json().get("id"),
               kaos_teks=r1.json().get("teks"), kaos_pilihan_asing=r3.status_code, kaos_get=g.status_code,
               nyawit_get=n1.status_code, nyawit_post=n2.status_code)
    try:
        await asyncio.wait_for(MP.putaran(pool), timeout=MP.BATAS_DETIK)
        out["putaran"] = "ok"
    except Exception as e:  # noqa: BLE001
        out["putaran"] = type(e).__name__
    async with pool.acquire() as c:
        out["baris_kaos"] = await c.fetchval("SELECT count(*) FROM milkybook_pengingat WHERE tenant_id=$1", KAOS)
        out["baris_tenant_lain"] = await c.fetchval("SELECT count(*) FROM milkybook_pengingat WHERE tenant_id <> $1", KAOS)
        out["baris_tenant_lain_pra"] = lain_pra
        out["percakapan_kaos"] = await c.fetchval("SELECT count(*) FROM milkybook_percakapan WHERE tenant_id=$1", KAOS)
        if r1.status_code == 201:
            out["dibersihkan"] = await c.execute("DELETE FROM milkybook_pengingat WHERE id=$1 AND tenant_id=$2", r1.json()["id"], KAOS)
    ok = (out["kaos_post"] == 201 and out["kaos_post_ulang"] == 200 and out["sama_id"] and out["kaos_pilihan_asing"] == 422
          and out["kaos_get"] == 200 and out["nyawit_get"] == 404 and out["nyawit_post"] == 404 and out["baris_tenant_lain"] == 0
          and out["putaran"] == "ok")
    out["VONIS"] = "LULUS" if ok else "GAGAL"
    print(json.dumps(out, ensure_ascii=False, default=str))


if __name__ == "__main__":
    asyncio.run(main())

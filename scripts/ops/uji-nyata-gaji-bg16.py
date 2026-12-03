"""UJI NYATA BG-16 (4 Des 2026) status bayar run gaji: kaos-biru-konveksi, PG nyata, semua dalam transaksi yang di-ROLLBACK (net 0).
Run draf ber-slip dijadikan 'posted' di transaksi, pembayaran disisipkan; status dibaca lewat router asli (daftar + detail)."""
import asyncio, os, sys
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from starlette.requests import Request

T = "kaos-biru-konveksi"
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid, role):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": role}
    return r


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    assert await c.fetchval('SELECT 1 FROM "Tenant" WHERE id = $1', T)
    await c.execute("SELECT set_config('app.tenant_id', $1, false)", T)

    class Kon:
        def __getattr__(s, a): return getattr(c, a)
        def transaction(s, **kw): return c.transaction()
    k = Kon()

    class CM:
        async def __aenter__(s): return k
        async def __aexit__(s, *a): return False
    class Pool:
        def acquire(s): return CM()
    async def gp(): return Pool()
    from app.routers import payroll_runs as PR
    PR.get_pool = gp
    adm = await c.fetchrow('SELECT id, role FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    awal = await c.fetchval("SELECT count(*) FROM payroll_payments WHERE tenant_id = $1", T)
    tx = c.transaction(); await tx.start()
    try:
        dr = await c.fetchrow("SELECT id, period_start FROM payroll_runs pr WHERE tenant_id = $1 AND status = 'draft' AND EXISTS (SELECT 1 FROM payroll_slip_lines s WHERE s.payroll_id = pr.id) ORDER BY created_at LIMIT 1", T)
        cek(dr is not None, "prasyarat: run draf ber-slip", str(dr and dr["id"]))
        rid = dr["id"]
        neto = await c.fetchval("SELECT SUM(CASE WHEN component_type='earning' THEN amount WHEN component_type='deduction' THEN -amount ELSE 0 END) FROM payroll_slip_lines WHERE payroll_id = $1", rid)
        cek(float(neto) > 0, "prasyarat: neto run > 0", str(neto))

        async def status():
            d = (await PR.get_payroll_run(req(adm["id"], "ADMIN"), rid))["data"]
            lst = (await PR.list_payroll_runs(req(adm["id"], "ADMIN"), status=None, year=None, page=1, page_size=200))["data"]
            baris = [x for x in lst if str(x["id"]) == str(rid)]
            return d["status_bayar"], d["jumlah_pembayaran"], (baris[0]["status_bayar"], baris[0]["jumlah_pembayaran"]) if baris else None

        async def bayar(jenis, jumlah, st):
            await c.execute("INSERT INTO payroll_payments (tenant_id, payroll_id, payment_type, payment_date, amount, status) VALUES ($1,$2,$3,$4,$5,$6)", T, rid, jenis, dr["period_start"], jumlah, st)

        s = await status()
        cek(s[0] is None and s[2][0] is None, "run DRAF: status_bayar None (daftar = detail)", str(s))
        await c.execute("UPDATE payroll_runs SET status = 'posted' WHERE id = $1", rid)
        s = await status()
        cek(s[0] == "belum_dibayar" and s[1] == 0 and s[2] == ("belum_dibayar", 0), "terbit tanpa pembayaran: belum_dibayar", str(s))
        await bayar("salary", neto, "draft")
        await bayar("pph21", neto, "posted")
        s = await status()
        cek(s[0] == "belum_dibayar" and s[1] == 0, "pembayaran DRAF dan pembayaran pph21 terbit TIDAK dihitung", str(s))
        await bayar("salary", neto, "voided")
        s = await status()
        cek(s[0] == "belum_dibayar", "pembayaran gaji VOID tidak dihitung", str(s))
        await bayar("salary", float(neto) / 2, "posted")
        s = await status()
        cek(s[0] == "sebagian" and s[1] == 1 and s[2] == ("sebagian", 1), "setengah neto terbit: sebagian", str(s))
        await bayar("salary", float(neto) / 2, "posted")
        s = await status()
        cek(s[0] == "terbayar" and s[1] == 2 and s[2] == ("terbayar", 2), "dua pembayaran terbit menutup neto: terbayar", str(s))
        await c.execute("UPDATE payroll_payments SET status = 'voided' WHERE payroll_id = $1 AND payment_type = 'salary' AND status = 'posted'", rid)
        s = await status()
        cek(s[0] == "belum_dibayar", "semua pembayaran gaji di-void: kembali belum_dibayar", str(s))
        await c.execute("UPDATE payroll_runs SET status = 'voided' WHERE id = $1", rid)
        s = await status()
        cek(s[0] is None, "run VOID: status_bayar None", str(s))
    finally:
        await tx.rollback()
    akhir = await c.fetchval("SELECT count(*) FROM payroll_payments WHERE tenant_id = $1", T)
    cek(akhir == awal, "NET 0", f"{awal}->{akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

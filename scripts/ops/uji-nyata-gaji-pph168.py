"""UJI NYATA PPh21 PMK168 (6 Des 2026): kaos, kode CALON, PG nyata, SATU transaksi ROLLBACK. Run Desember 2025 dengan potongan lama 5.000.000 -> lebih potong; hitung, terbit, jurnal, catatan potong, void."""
import asyncio, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from fastapi import HTTPException
from starlette.requests import Request

T = "kaos-biru-konveksi"
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": "ADMIN"}
    return r


def kode(e):
    d = getattr(e, "detail", None)
    return getattr(e, "code", None) or (d.get("code") if isinstance(d, dict) else None)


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
        def __await__(s): return asyncio.sleep(0, k).__await__()

    class Pool:
        def acquire(s): return CM()
    async def gp(): return Pool()
    from app.routers import payroll_runs as PR
    from app.schemas.payroll import VoidPayrollRequest as VReq
    PR.get_pool = gp; 
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    qawal = {"runs": "SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1",
             "wtr": "SELECT count(*) FROM withholding_tax_records WHERE tenant_id = $1", "je": "SELECT count(*) FROM journal_entries WHERE tenant_id = $1", "emp": "SELECT md5(string_agg(id::text || tax_method || ptkp_status, ',' ORDER BY id)) FROM employees WHERE tenant_id = $1",
             "tc": "SELECT count(*) FROM tax_codes WHERE tenant_id = $1", "sl": "SELECT count(*) FROM payroll_slip_lines WHERE tenant_id = $1",
             "stat": "SELECT md5(string_agg(id::text || status, ',' ORDER BY id)) FROM payroll_runs WHERE tenant_id = $1"}
    awal = {t: await c.fetchval(q, T) for t, q in qawal.items()}

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:170]}", e

    async def flag(on):
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,'gaji_pph21_pmk168_v1',$2) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = $2", T, on)

    tx = c.transaction(); await tx.start()
    try:
        dr = await c.fetchrow("SELECT pr.* FROM payroll_runs pr WHERE pr.tenant_id = $1 AND pr.status = 'draft' AND (SELECT count(*) FROM payroll_run_employees e WHERE e.payroll_id = pr.id) >= 1 "
                              "AND EXISTS (SELECT 1 FROM payroll_slip_lines s WHERE s.payroll_id = pr.id AND s.component_type = 'earning') ORDER BY pr.created_at DESC LIMIT 1", T)
        cek(dr is not None, "prasyarat: run draf kaos berisi karyawan", str(dr and dr["payroll_number"]))
        emp = await c.fetchval("SELECT employee_id FROM payroll_slip_lines WHERE payroll_id = $1 AND component_type = 'earning' LIMIT 1", dr["id"])
        kol = [r_["column_name"] for r_ in await c.fetch("SELECT column_name FROM information_schema.columns WHERE table_name = 'payroll_runs' AND is_generated = 'NEVER' ORDER BY ordinal_position")]
        lama = uuid.uuid4()
        ganti = {"id": f"'{lama}'::uuid", "payroll_number": "'UJI-PPH168-LAMA'", "status": "'posted'", "period_start": "'2025-01-01'::date", "period_end": "'2025-01-31'::date", "journal_id": "NULL"}
        await c.execute(f"INSERT INTO payroll_runs ({', '.join(kol)}) SELECT {', '.join(ganti.get(x, x) for x in kol)} FROM payroll_runs WHERE id = $1", dr["id"])
        for cat, jenis, n in (("gaji_pokok", "earning", 1000000), ("pph21", "deduction", 5000000)):
            await c.execute("INSERT INTO payroll_slip_lines (tenant_id, payroll_id, employee_id, component_name, component_type, component_category, amount, is_taxable, sort_order) "
                            "VALUES ($1,$2,$3,'UJI',$4,$5,$6,false,1)", T, lama, emp, jenis, cat, n)
        await c.execute("UPDATE payroll_runs SET period_start = '2025-12-01', period_end = '2025-12-31' WHERE id = $1", dr["id"])
        for tax, on in (("gross", False), ("gross", True), ("nett", True)):
            sp = c.transaction(); await sp.start()
            try:
                await flag(on)
                await c.execute("UPDATE employees SET tax_method = $2 WHERE id = $1", emp, tax)
                r, e = await coba(PR.calculate_payroll(req(adm), dr["id"]))
                cek(r == "OK", f"{tax} flag {on}: Hitung", f"{r} {str(getattr(e, 'detail', ''))[:200] if r != 'OK' else ''}")
                pph = await c.fetchval("SELECT COALESCE(SUM(amount),0) FROM payroll_slip_lines WHERE payroll_id = $1 AND employee_id = $2 AND component_category IN ('pph21','pph21_employer')", dr["id"], emp)
                cek((pph == -5000000) if on else (pph >= 0), f"{tax} flag {on}: PPh Desember karyawan uji", str(pph))
                total = await c.fetchval("SELECT COALESCE(SUM(amount),0) FROM payroll_slip_lines WHERE payroll_id = $1 AND component_category IN ('pph21','pph21_employer')", dr["id"])
                await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", dr["id"])
                r, e = await coba(PR.post_payroll(req(adm), dr["id"]))
                cek(r == "OK", f"{tax} flag {on}: terbit", f"{r} {str(getattr(e, 'detail', ''))[:250] if r != 'OK' else ''}")
                if r != "OK": continue
                await c.execute("SET CONSTRAINTS ALL IMMEDIATE"); await c.execute("SET CONSTRAINTS ALL DEFERRED")
                j = await c.fetchrow("SELECT je.id, je.status, je.total_debit, je.total_credit, SUM(jl.debit) d, SUM(jl.credit) k FROM payroll_runs pr JOIN journal_entries je ON je.id = pr.journal_id JOIN journal_lines jl ON jl.journal_id = je.id WHERE pr.id = $1 GROUP BY je.id", dr["id"])
                cek(j["status"] == "POSTED" and j["d"] == j["k"] == j["total_debit"] == j["total_credit"], f"{tax} flag {on}: jurnal POSTED seimbang baris = header", f"{j['d']} {j['k']} {j['total_debit']}")
                for l in await c.fetch("SELECT memo, debit, credit FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", j["id"]):
                    print("    ", l["memo"], l["debit"], l["credit"])
                w = await c.fetchval("SELECT COALESCE(SUM(tax_amount),0) FROM withholding_tax_records WHERE document_id = $1 AND tenant_id = $2", dr["id"], T)
                ee = await c.fetchval("SELECT COALESCE(SUM(amount),0) FROM payroll_slip_lines WHERE payroll_id = $1 AND component_category = 'pph21'", dr["id"])
                cek(w == ee, f"{tax} flag {on}: catatan potong = Σ PPh karyawan (boleh negatif)", f"{w} vs {ee} total {total}")
                r, e = await coba(PR.void_payroll(req(adm), dr["id"], VReq(reason="UJI void pph168")))
                cek(r == "OK", f"{tax} flag {on}: void run", f"{r} {str(getattr(e, 'detail', ''))[:200] if r != 'OK' else ''}")
            finally:
                await sp.rollback()
    finally:
        await tx.rollback()
    akhir = {t: await c.fetchval(q, T) for t, q in qawal.items()}
    cek(akhir == awal, "NET 0: data kaos sama sebelum dan sesudah", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

"""UJI NYATA pratinjau jurnal terbit + hapus run draf + slip PDF (6 Des 2026): kaos, kode LIVE, PG nyata, SATU transaksi ROLLBACK.
Jalankan: uji-nyata-gaji-pratinjau.sh (dari Mac). Flag diisi DI DALAM transaksi (ikut ROLLBACK)."""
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
    from app.routers import payroll_payments as PP
    from app.schemas.payroll import CreatePayrollPaymentRequest as Req, VoidPayrollRequest as Batal
    from app.utils.tanggal_tenant import tanggal_dokumen
    PP.get_pool = gp
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    hitung = {t: f"SELECT count(*) FROM {t} WHERE tenant_id = $1" for t in ("journal_entries", "payroll_runs", "tenant_features", "withholding_tax_records", "employee_advance_movements")}
    hitung["slip"] = "SELECT count(*) FROM payroll_slip_lines WHERE tenant_id = $1"
    awal = {t: await c.fetchval(q, T) for t, q in hitung.items()}
    from app.routers import payroll_runs as PR
    PR.get_pool = gp
    tx = c.transaction(); await tx.start()
    try:
        for f in ("gaji_run_aksi_v1", "gaji_slip_pdf_v1"):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)
        drafs = await c.fetch("SELECT id, payroll_number FROM payroll_runs WHERE tenant_id = $1 AND status = 'draft' ORDER BY created_at DESC LIMIT 25", T)
        run = None
        for d in drafs:
            sp = c.transaction(); await sp.start()
            try:
                await PR.calculate_payroll(req(adm), d["id"])
                await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", d["id"])
                sebelum = {t: await c.fetchval(q, T) for t, q in hitung.items()}
                pr = (await PR.preview_post_payroll(req(adm), d["id"]))["data"]
                await sp.commit(); run = d; break
            except Exception as e:  # noqa: BLE001
                await sp.rollback(); print("lewati", d["payroll_number"], str(getattr(e, "detail", e))[:120])
        assert run, "tak ada run draf yang bisa dipratinjau"
        print("run", run["payroll_number"], "pratinjau", pr["journal_number"], pr["total_debit_text"], "baris", len(pr["lines"]))
        cek(len(pr["lines"]) >= 2 and pr["total_debit"] == pr["total_credit"] > 0, "pratinjau: jurnal seimbang", f'{pr["total_debit"]} / {pr["total_credit"]}')
        sesudah = {t: await c.fetchval(q, T) for t, q in hitung.items()}
        cek(sesudah == sebelum, "pratinjau: NOL tulisan tersisa", f"{sebelum} -> {sesudah}")
        r = await c.fetchrow("SELECT status, journal_id FROM payroll_runs WHERE id = $1", run["id"])
        cek(r["status"] == "approved" and r["journal_id"] is None, "pratinjau: run tetap disetujui tanpa jurnal", str(dict(r)))
        p = await PR.post_payroll(req(adm), run["id"])
        nyata = await c.fetch("SELECT c.account_code, jl.debit, jl.credit FROM journal_lines jl JOIN chart_of_accounts c ON c.id = jl.account_id WHERE jl.journal_id = $1 ORDER BY jl.line_number", uuid.UUID(p["journal_id"]))
        cek([(x["account_code"], float(x["debit"]), float(x["credit"])) for x in nyata] == [(x["account_code"], x["debit"], x["credit"]) for x in pr["lines"]], "terbit nyata = pratinjau (akun, debit, kredit)")
        pdf = await PR.get_slips_pdf(req(adm), run["id"], None)
        cek(pdf.body[:4] == b"%PDF" and len(pdf.body) > 5000, "slip PDF data nyata terbentuk", str(len(pdf.body)))
        try:
            await PR.delete_payroll_run(req(adm), run["id"]); cek(False, "hapus run terbit ditolak")
        except HTTPException as e:
            cek(e.status_code == 409, "hapus run terbit ditolak 409", str(kode(e)))
        lain = next((d for d in drafs if d["id"] != run["id"]), None)
        if lain:
            await PR.delete_payroll_run(req(adm), lain["id"])
            sisa = await c.fetchval("SELECT (SELECT count(*) FROM payroll_runs WHERE id = $1) + (SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1) + (SELECT count(*) FROM payroll_run_employees WHERE payroll_id = $1)", lain["id"])
            cek(sisa == 0, "hapus run draf: run + anak hilang", f'{lain["payroll_number"]} sisa={sisa}')
        else:
            print("LEWAT hapus: tak ada run draf kedua")
    finally:
        await tx.rollback()
    akhir = {t: await c.fetchval(q, T) for t, q in hitung.items()}
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

"""UJI NYATA BG-3 + BG-5 (4 Des 2026): kaos-biru-konveksi, kode CALON, PG nyata, SATU transaksi ROLLBACK (flag disisip di dalam transaksi).
  BG-3a void run: catatan potong PPh21 (withholding_tax_records) -> 'void' (flag nyala); flag mati = tetap 'recorded' (lama)
  BG-3b terbit run ber-PPh21 tanpa tax_code pph21 aktif: 422 KODE_PAJAK_PPH21_TIDAK_ADA (flag nyala); flag mati = lolos tanpa catatan (lama)
  BG-5a PUT /bpjs: tarif negatif/komponen aneh/efektif mundur = 422 berkode (flag nyala); flag mati = lolos (lama); sah = OK
  BG-5b Hitung di periode tahun tanpa tabel TER: 422 TER_TAHUN_KOSONG (flag nyala); flag mati = hitung dengan TER 2024 (lama)
Run asli tak diubah (NET 0)."""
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
    from app.routers import payroll_runs as PR, payroll_config as CF
    from app.schemas.payroll import VoidPayrollRequest as VReq, UpdateBpjsConfigRequest as BReq
    PR.get_pool = gp; CF.get_pool = gp
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    qawal = {"runs": "SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1",
             "wtr": "SELECT count(*) FROM withholding_tax_records WHERE tenant_id = $1", "bpjs": "SELECT count(*) FROM bpjs_config WHERE tenant_id = $1",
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
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,'gaji_validasi_v1',$2) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = $2", T, on)

    tx = c.transaction(); await tx.start()
    try:
        # ------------------------------------------------ BG-3a void ikut catatan potong
        v = None
        for r_ in await c.fetch("SELECT id, payroll_number, period_end FROM payroll_runs WHERE tenant_id = $1 AND status = 'posted' ORDER BY period_end DESC LIMIT 25", T):
            if not await c.fetchval("SELECT count(*) FROM payroll_payments WHERE payroll_id = $1 AND status = 'posted'", r_["id"]):
                v = r_; break
        cek(v is not None, "BG-3a: prasyarat: ada run terbit tanpa pembayaran aktif (bisa di-void)", str(v and v["payroll_number"]))
        tc = await c.fetchval("SELECT id FROM tax_codes WHERE tenant_id = $1 AND tax_type = 'pph21' AND is_active = true LIMIT 1", T)
        for on, harap in ((False, "recorded"), (True, "void")):
            sp = c.transaction(); await sp.start()
            try:
                await flag(on)
                wid = await c.fetchval("INSERT INTO withholding_tax_records (tenant_id, direction, tax_code_id, document_type, document_id, tax_period, base_amount, tax_amount, status) "
                                       "VALUES ($1,'cut',$2,'PAYROLL',$3,'2026-09',1000000,50000,'recorded') RETURNING id", T, tc, v["id"])
                r, e = await coba(PR.void_payroll(req(adm), v["id"], VReq(reason="UJI void BG-3")))
                st = await c.fetchval("SELECT status FROM withholding_tax_records WHERE id = $1", wid)
                cek(r == "OK" and st == harap, f"BG-3a: void run, flag {'NYALA' if on else 'MATI'}: catatan potong = {harap}", f"{r} status={st}")
            finally:
                await sp.rollback()

        # ------------------------------------------------ BG-3b terbit tanpa tax_code pph21
        pr = await c.fetchrow("SELECT pr.id, pr.payroll_number FROM payroll_runs pr WHERE pr.tenant_id = $1 AND pr.status = 'draft' AND EXISTS "
                              "(SELECT 1 FROM payroll_slip_lines s WHERE s.payroll_id = pr.id AND s.component_category = 'pph21' AND s.amount > 0) ORDER BY pr.created_at LIMIT 1", T)
        if pr is None:      # data uji: salin satu baris slip run draf menjadi potongan PPh21 (di dalam transaksi, ikut ROLLBACK)
            dr0 = await c.fetchrow("SELECT pr.id, pr.payroll_number FROM payroll_runs pr WHERE pr.tenant_id = $1 AND pr.status = 'draft' AND EXISTS (SELECT 1 FROM payroll_slip_lines s WHERE s.payroll_id = pr.id) ORDER BY pr.created_at LIMIT 1", T)
            kol = [r_["column_name"] for r_ in await c.fetch("SELECT column_name FROM information_schema.columns WHERE table_name = 'payroll_slip_lines' AND column_name NOT IN ('id','created_at','updated_at') ORDER BY ordinal_position")]
            sel = ", ".join("'pph21'" if x == "component_category" else ("50000" if x == "amount" else ("'deduction'" if x == "component_type" else x)) for x in kol)
            await c.execute(f"INSERT INTO payroll_slip_lines ({', '.join(kol)}) SELECT {sel} FROM payroll_slip_lines WHERE payroll_id = $1 LIMIT 1", dr0["id"])
            pr = dr0
        cek(pr is not None and await c.fetchval("SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1 AND component_category = 'pph21' AND amount > 0", pr["id"]) >= 1,
            "BG-3b: prasyarat: run draf dengan potongan PPh21 > 0 (disisipkan di transaksi uji)", str(pr and pr["payroll_number"]))
        if pr:
            for on, harap in ((True, "422:KODE_PAJAK_PPH21_TIDAK_ADA"), (False, "OK")):
                sp = c.transaction(); await sp.start()
                try:
                    await flag(on)
                    await c.execute("UPDATE tax_codes SET is_active = false WHERE tenant_id = $1 AND tax_type = 'pph21'", T)
                    await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", pr["id"])
                    n0 = await c.fetchval("SELECT count(*) FROM withholding_tax_records WHERE tenant_id = $1 AND document_id = $2", T, pr["id"])
                    r, e = await coba(PR.post_payroll(req(adm), pr["id"]))
                    n1 = await c.fetchval("SELECT count(*) FROM withholding_tax_records WHERE tenant_id = $1 AND document_id = $2", T, pr["id"])
                    cek(r == harap or (harap == "OK" and r.startswith("OK")), f"BG-3b: terbit tanpa kode PPh21, flag {'NYALA' if on else 'MATI'} = {harap}", f"{r} catatan {n0}->{n1} {str(getattr(e, 'detail', ''))[:80] if r != 'OK' else ''}")
                    if on:
                        st = await c.fetchval("SELECT status FROM payroll_runs WHERE id = $1", pr["id"])
                        cek(st == "approved" and n1 == n0, "BG-3b: galat membatalkan terbit (status tetap approved, tak ada catatan)", f"{st} {n0}->{n1}")
                finally:
                    await sp.rollback()

        # ------------------------------------------------ BG-5a PUT /bpjs
        terakhir = await c.fetchval("SELECT MAX(period_end) FROM payroll_runs WHERE tenant_id = $1 AND status = 'posted'", T)
        sah = {"component": "kes", "employer_rate": 4, "employee_rate": 1, "ceiling_amount": 12000000, "effective_date": "2031-01-01"}
        for nama, cfg, harap in (("tarif negatif", {**sah, "employee_rate": -1}, "422:BPJS_TIDAK_VALID"), ("komponen aneh", {**sah, "component": "xyz"}, "422:BPJS_TIDAK_VALID"),
                                 ("tarif >100", {**sah, "employer_rate": 150}, "422:BPJS_TIDAK_VALID"),
                                 ("efektif mundur", {**sah, "effective_date": terakhir.isoformat() if terakhir else "2020-01-01"}, "422:BPJS_EFEKTIF_MUNDUR" if terakhir else "OK"),
                                 ("sah", sah, "OK")):
            sp = c.transaction(); await sp.start()
            try:
                await flag(True)
                r, e = await coba(CF.update_bpjs_config(req(adm), BReq(configs=[cfg])))
                cek(r == harap, f"BG-5a: PUT /bpjs {nama} (flag nyala) = {harap}", f"{r} {str(getattr(e, 'detail', ''))[:90] if r != 'OK' else ''}")
            finally:
                await sp.rollback()
        sp = c.transaction(); await sp.start()
        try:
            await flag(False)
            r, e = await coba(CF.update_bpjs_config(req(adm), BReq(configs=[{**sah, "employee_rate": -1}])))
            cek(r == "OK", "BG-5a: flag MATI = tarif negatif lolos persis seperti dulu (perilaku lama)", r)
        finally:
            await sp.rollback()

        # ------------------------------------------------ BG-5b TER tahun kosong
        dr = await c.fetchrow("SELECT id FROM payroll_runs WHERE tenant_id = $1 AND status = 'draft' ORDER BY created_at LIMIT 1", T)
        for on, harap in ((True, "422:TER_TAHUN_KOSONG"), (False, "OK")):
            sp = c.transaction(); await sp.start()
            try:
                await flag(on)
                await c.execute("UPDATE payroll_runs SET period_start = '2031-01-01', period_end = '2031-01-31' WHERE id = $1", dr["id"])
                n_sl0 = await c.fetchval("SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1", dr["id"])
                r, e = await coba(PR.calculate_payroll(req(adm), dr["id"]))
                ok_ = (r == harap) if on else (r == "OK" or not r.startswith("422:TER"))
                cek(ok_, f"BG-5b: Hitung periode 2031 (tabel TER kosong), flag {'NYALA' if on else 'MATI'} = {harap if on else 'tak ditolak TER (lama)'}", f"{r} {str(getattr(e, 'detail', ''))[:90] if r != 'OK' else ''}")
                if on:
                    n_sl1 = await c.fetchval("SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1", dr["id"])
                    cek(n_sl1 == n_sl0, "BG-5b: galat TER membatalkan seluruh Hitung (slip tak berubah)", f"{n_sl0}->{n_sl1}")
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

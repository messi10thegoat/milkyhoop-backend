"""UJI NYATA cermin mutasi bank gaji (5 Des 2026): kaos, kode LIVE, PG nyata, SATU transaksi ROLLBACK. Jalankan: uji-nyata-gaji-cermin.sh (dari Mac)."""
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
    bank = await c.fetchrow("SELECT id, coa_id, account_name FROM bank_accounts WHERE tenant_id = $1 AND account_type = 'bank' AND is_active ORDER BY created_at LIMIT 1", T)
    kas = await c.fetchrow("SELECT id, coa_id FROM bank_accounts WHERE tenant_id = $1 AND account_type = 'cash' AND is_active ORDER BY created_at LIMIT 1", T)
    hitung = {"bt": "SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", "je": "SELECT count(*) FROM journal_entries WHERE tenant_id = $1", "pp": "SELECT count(*) FROM payroll_payments WHERE tenant_id = $1", "pr": "SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", "fp": "SELECT count(*) FROM fiscal_periods WHERE tenant_id = $1"}
    awal = {t: await c.fetchval(q, T) for t, q in hitung.items()}
    SALDO = "SELECT COALESCE(sum(jl.debit - jl.credit), 0) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id WHERE je.tenant_id = $1 AND je.status = 'POSTED' AND jl.account_id = $2"
    # baris register = mutasi (x baris jurnal CoA) + jurnal tanpa mutasi, sama dengan union di GET statement
    REG = """SELECT (SELECT count(*) FROM bank_transactions bt JOIN journal_lines jl ON jl.journal_id = bt.journal_id AND jl.account_id = $3 WHERE bt.journal_id = $1 AND bt.bank_account_id = $2)
                  + (SELECT count(DISTINCT jl.journal_id) FROM journal_lines jl WHERE jl.journal_id = $1 AND jl.account_id = $3
                       AND NOT EXISTS (SELECT 1 FROM bank_transactions bx WHERE bx.journal_id = $1 AND bx.bank_account_id = $2))"""
    tx = c.transaction(); await tx.start()
    try:
        hari = await tanggal_dokumen(c, T)
        # run uji dibuat DI DALAM transaksi (ikut ROLLBACK)
        from app.routers import payroll_runs as PR
        from app.schemas.payroll import CreatePayrollRequest as Run
        PR.get_pool = gp
        await c.execute("INSERT INTO fiscal_periods (tenant_id, period_name, start_date, end_date, status) VALUES ($1,'UJI Feb 2031',$2,$3,'OPEN')", T, date(2031, 2, 1), date(2031, 2, 28))
        run = None
        for d in await c.fetch("SELECT id, payroll_number FROM payroll_runs WHERE tenant_id = $1 AND status = 'draft' ORDER BY created_at DESC LIMIT 25", T):
            sp = c.transaction(); await sp.start()
            try:
                await PR.calculate_payroll(req(adm), d["id"])
                await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", d["id"])
                await PR.post_payroll(req(adm), d["id"])
                net = await c.fetchval("SELECT sum(CASE WHEN component_type='earning' THEN amount WHEN component_type='deduction' THEN -amount ELSE 0 END) FROM payroll_slip_lines WHERE payroll_id = $1", d["id"])
                assert net and net > 0, "net nol"
                await sp.commit(); run = d; break
            except Exception as e:  # noqa: BLE001
                await sp.rollback(); print("lewati", d["payroll_number"], str(getattr(e, "detail", e))[:100])
        assert run, "tak bisa menerbitkan run uji"
        await c.execute("UPDATE employees SET payment_method = 'transfer' WHERE tenant_id = $1 AND id IN (SELECT employee_id FROM payroll_slip_lines WHERE payroll_id = $2)", T, run["id"])  # ikut ROLLBACK
        s0 = await c.fetchval(SALDO, T, bank["coa_id"])
        r = await PP.create_payment(req(adm), Req(payroll_id=run["id"], payment_type="salary", payment_date=hari, bank_account_id=bank["id"], cash_account_id=kas["id"], notes="UJI cermin"))
        pid = r["data"]["id"]; tf = r["totals"]["transfer"]; tn = r["totals"]["cash"]
        print("run", run["payroll_number"], "transfer", tf, "tunai", tn, "rekening", bank["account_name"])
        p = await PP.post_payment(req(adm), pid)
        j = uuid.UUID(p["journal_id"])
        bts = await c.fetch("SELECT bank_account_id, amount, transaction_type, reference_type FROM bank_transactions WHERE journal_id = $1", j)
        diharap = int(tf > 0) + int(tn > 0)
        cek(len(bts) == diharap and diharap >= 1, "mutasi = satu per rekening yang dikredit", str([(str(b["amount"]), b["transaction_type"]) for b in bts]))
        s1 = await c.fetchval(SALDO, T, bank["coa_id"])
        cek(float(s0 - s1) == float(tf), "saldo rekening (jurnal) turun TEPAT sebesar transfer, tidak ganda", f"{s0} -> {s1}")
        cek(tf > 0, "prasyarat: pembayaran transfer", str(tf))
        if tf > 0:
            cek(await c.fetchval(REG, j, bank["id"], bank["coa_id"]) == 1, "register rekening: 1 baris")
        await PP.void_payment(req(adm), pid, Batal(reason="UJI cermin"))
        n = await c.fetchval("SELECT count(*) FROM bank_transactions WHERE reference_id = $1", uuid.UUID(str(pid)))
        net = await c.fetchval("SELECT COALESCE(sum(amount), 0) FROM bank_transactions WHERE reference_id = $1", uuid.UUID(str(pid)))
        cek(n == 2 * diharap and net == 0, "void: tiap mutasi dibalik, jumlah 0", f"n={n} net={net}")
        cek(await c.fetchval(SALDO, T, bank["coa_id"]) == s0, "void: saldo kembali")
    finally:
        await tx.rollback()
    akhir = {t: await c.fetchval(q, T) for t, q in hitung.items()}
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

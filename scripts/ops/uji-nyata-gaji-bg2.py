"""UJI NYATA BG-2 (4 Des 2026) pagar run & pembayaran gaji: kaos-biru-konveksi, kode LIVE, PG nyata, SATU transaksi ROLLBACK (flag disisip di dalam transaksi).
  1 terbit run beririsan dengan run terbit lain (karyawan sama) = 409 RUN_GAJI_TUMPANG_TINDIH (flag nyala); flag mati = lolos pagar ini
  2 terbit run di periode CLOSED = 403 PERIODE_TERTUTUP (flag nyala)
  3 nomor run: dua run = nomor berurutan; nomor bentrok (run dihapus) -> nomor berikut yang bebas, bukan kembar
  4 Hitung: gaji bersih negatif (slip dipaksa) = 422 GAJI_BERSIH_NEGATIF (flag nyala) dan seluruh Hitung batal; flag mati = lolos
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
    from app.routers import payroll_runs as PR
    from app.schemas.payroll import CreatePayrollRequest as Req
    PR.get_pool = gp
    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    posted = await c.fetchrow("SELECT id, payroll_number FROM payroll_runs WHERE tenant_id = $1 AND status = 'posted' AND payroll_number = 'PAY-2026-09-012'", T)
    draf = await c.fetchrow("SELECT id, payroll_number FROM payroll_runs WHERE tenant_id = $1 AND status = 'draft' AND payroll_number = 'PAY-2026-09-003'", T)
    assert posted and draf, "run uji tak ditemukan"
    bersama = await c.fetchval("SELECT count(*) FROM payroll_run_employees a JOIN payroll_run_employees b ON a.employee_id = b.employee_id WHERE a.payroll_id = $1 AND b.payroll_id = $2", posted["id"], draf["id"])
    emp = await c.fetchval("SELECT employee_id FROM payroll_run_employees WHERE payroll_id = $1", draf["id"])
    awal = {t: await c.fetchval(q, T) for t, q in {"runs": "SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1",
                                                    "fp": "SELECT count(*) FROM fiscal_periods WHERE tenant_id = $1", "sl": "SELECT count(*) FROM payroll_slip_lines WHERE tenant_id = $1"}.items()}

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:150]}", e

    async def flag(on):
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,'gaji_pagar_periode_v1',$2) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = $2", T, on)

    tx = c.transaction(); await tx.start()
    try:
        if not bersama:      # data uji: karyawan run terbit dimasukkan ke roster draf (di dalam transaksi, ikut ROLLBACK)
            e_post = await c.fetchval("SELECT employee_id FROM payroll_run_employees WHERE payroll_id = $1", posted["id"])
            await c.execute("INSERT INTO payroll_run_employees (tenant_id, payroll_id, employee_id) VALUES ($1,$2,$3) ON CONFLICT DO NOTHING", T, draf["id"], e_post)
        bersama = await c.fetchval("SELECT count(*) FROM payroll_run_employees a JOIN payroll_run_employees b ON a.employee_id = b.employee_id WHERE a.payroll_id = $1 AND b.payroll_id = $2", posted["id"], draf["id"])
        cek(bersama >= 1, "prasyarat: run draf dan run terbit berbagi karyawan", f"bersama={bersama}")
        await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", draf["id"])
        await flag(True)
        r, e = await coba(PR.post_payroll(req(adm), draf["id"]))
        cek(r.startswith("409:RUN_GAJI_TUMPANG_TINDIH"), "1: terbit run beririsan (flag nyala) = 409 RUN_GAJI_TUMPANG_TINDIH", f"{r} {str(getattr(e, 'detail', ''))[:110]}")
        await flag(False)
        r, e = await coba(PR.post_payroll(req(adm), draf["id"]))
        cek(not r.startswith("409:RUN_GAJI_TUMPANG_TINDIH"), "1b: flag MATI = pagar tumpang-tindih tak aktif (perilaku lama)", r)

        # 2 periode tertutup
        await c.execute("INSERT INTO fiscal_periods (tenant_id, period_name, start_date, end_date, status) VALUES ($1,'UJI Jan 2031',$2,$3,'CLOSED')", T, date(2031, 1, 1), date(2031, 1, 31))
        body = Req(period_start=date(2031, 1, 1), period_end=date(2031, 1, 31), payment_date=date(2031, 1, 31), description="UJI BG2", employee_ids=[emp])
        r, h = await coba(PR.create_payroll_run(req(adm), body))
        n1 = h["data"]["payroll_number"] if r == "OK" else None
        rid1 = h["data"]["id"] if r == "OK" else None
        cek(r == "OK" and n1 == "PAY-2031-01-001", "3: nomor run pertama tahun itu", f"{r} {n1}")
        r, h = await coba(PR.create_payroll_run(req(adm), body))
        n2 = h["data"]["payroll_number"] if r == "OK" else None
        cek(r == "OK" and n2 == "PAY-2031-01-002", "3: nomor run kedua berurutan", f"{r} {n2}")
        await c.execute("DELETE FROM payroll_slip_lines WHERE payroll_id = $1", uuid.UUID(str(rid1)))
        await c.execute("DELETE FROM payroll_run_employees WHERE payroll_id = $1", uuid.UUID(str(rid1)))
        await c.execute("DELETE FROM payroll_runs WHERE id = $1", uuid.UUID(str(rid1)))     # sisa: -002 saja; COUNT=1 -> kandidat -002 BENTROK
        r, h = await coba(PR.create_payroll_run(req(adm), body))
        n3 = h["data"]["payroll_number"] if r == "OK" else None
        cek(r == "OK" and n3 == "PAY-2031-01-003", "3: nomor bentrok dilewati (bukan kembar PAY-2031-01-002)", f"{r} {n3}")
        rid3 = uuid.UUID(str(h["data"]["id"])) if r == "OK" else None
        await flag(True)
        await c.execute("UPDATE payroll_runs SET status = 'approved' WHERE id = $1", rid3)
        r, e = await coba(PR.post_payroll(req(adm), rid3))
        cek(r.startswith("403:PERIODE_TERTUTUP"), "2: terbit run di periode CLOSED (flag nyala) = 403 PERIODE_TERTUTUP", f"{r}")
        await flag(False)
        r, e = await coba(PR.post_payroll(req(adm), rid3))
        cek(not r.startswith("403:PERIODE_TERTUTUP"), "2b: flag MATI = pagar periode tak aktif (perilaku lama; trigger DB bisa tetap menolak)", r)

        # 4 hitung bersih negatif (slip dipaksa negatif; sisanya jalur nyata)
        # pilih run draf yang Hitung-nya berhasil di jalur nyata (flag MATI), lalu paksa net negatif dengan flag NYALA
        await flag(False)
        pilih = None
        for rid_ in [r_["id"] for r_ in await c.fetch("SELECT id FROM payroll_runs WHERE tenant_id = $1 AND status = 'draft' ORDER BY created_at LIMIT 14", T)]:
            await c.execute("UPDATE payroll_runs SET status = 'draft' WHERE id = $1", rid_)
            rr, _ = await coba(PR.calculate_payroll(req(adm), rid_))
            if rr == "OK":
                pilih = rid_
                break
        cek(pilih is not None, "4: prasyarat: ada run draf yang Hitung-nya berhasil (flag mati, jalur nyata)", str(pilih))
        asli = PR.calculate_employee_slip

        async def negatif(*a, **kw):
            s = await asli(*a, **kw)
            s = dict(s); s["net"] = -125000
            return s
        n_sl0 = await c.fetchval("SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1", pilih)
        PR.calculate_employee_slip = negatif
        try:
            await flag(False)
            r_off, _ = await coba(PR.calculate_payroll(req(adm), pilih))
            await flag(True)
            r, e = await coba(PR.calculate_payroll(req(adm), pilih))
        finally:
            PR.calculate_employee_slip = asli
        n_sl1 = await c.fetchval("SELECT count(*) FROM payroll_slip_lines WHERE payroll_id = $1", pilih)
        cek(r_off == "OK", "4b: flag MATI = net negatif tetap lolos (perilaku lama)", r_off)
        cek(r.startswith("422:GAJI_BERSIH_NEGATIF") and n_sl1 > 0, "4: Hitung gaji bersih negatif (flag nyala) = 422 GAJI_BERSIH_NEGATIF dan slip utuh (transaksi Hitung batal)", f"{r} slip {n_sl0}->{n_sl1} {str(getattr(e, 'detail', ''))[:90]}")
    finally:
        await tx.rollback()
    akhir = {t: await c.fetchval(q, T) for t, q in {"runs": "SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1",
                                                     "fp": "SELECT count(*) FROM fiscal_periods WHERE tenant_id = $1", "sl": "SELECT count(*) FROM payroll_slip_lines WHERE tenant_id = $1"}.items()}
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

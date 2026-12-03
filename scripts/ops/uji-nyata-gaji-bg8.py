"""UJI NYATA BG-8 (4 Des 2026) laporan penggajian: kaos-biru-konveksi, kode CALON, PG nyata, read-only (TANPA tulis; tetap dalam transaksi ROLLBACK).
  rekap-tahunan: SQL jalan, Σ pendapatan/PPh21 sama dengan agregat independen dari slip run terbit; run void tak ikut
  pembayaran-gaji: SQL jalan, total = Σ payroll_payments terbit; paginasi
  pagar: pengguna non-ADMIN tanpa akses pay-group = daftar kosong + 404 untuk employee_id; tak ada kebocoran."""
import asyncio, os, sys
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from fastapi import HTTPException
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


def kode(e):
    d = getattr(e, "detail", None)
    return getattr(e, "code", None) or (d if isinstance(d, str) else None)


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
    from app.routers import payroll_config as CF
    CF.get_pool = gp
    adm = await c.fetchrow('SELECT id, role FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    biasa = await c.fetchrow('SELECT id, role FROM "User" WHERE "tenantId" = $1 AND role <> \'ADMIN\' AND role <> \'OWNER\' ORDER BY "createdAt" LIMIT 1', T)
    assert adm and biasa
    awal = await c.fetchval("SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", T)

    async def coba(aw):
        try:
            return "OK", await aw
        except HTTPException as e:
            return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            return f"GALAT {type(e).__name__}: {str(e)[:170]}", e

    tx = c.transaction(); await tx.start()
    try:
        tahun = await c.fetchval("SELECT EXTRACT(YEAR FROM MAX(period_start))::int FROM payroll_runs WHERE tenant_id = $1 AND status = 'posted'", T)
        cek(tahun is not None, "prasyarat: ada run terbit", str(tahun))
        r, h = await coba(CF.rekap_tahunan(req(adm["id"], "ADMIN"), year=tahun, employee_id=None))
        d = h["data"] if r == "OK" else {}
        ind = await c.fetchrow("SELECT COALESCE(SUM(CASE WHEN s.component_type = 'earning' THEN s.amount END),0) AS pend, COALESCE(SUM(CASE WHEN s.component_category = 'pph21' THEN s.amount END),0) AS pph, "
                               "COUNT(DISTINCT s.employee_id) AS n FROM payroll_slip_lines s JOIN payroll_runs p ON p.id = s.payroll_id AND p.status = 'posted' AND p.tenant_id = $1 "
                               "AND EXTRACT(YEAR FROM p.period_start) = $2 WHERE s.tenant_id = $1", T, tahun)
        cek(r == "OK" and d["total"]["pendapatan"] == int(round(float(ind["pend"]))) and d["total"]["pph21"] == int(round(float(ind["pph"]))) and d["jumlah_karyawan"] == ind["n"],
            "rekap-tahunan (ADMIN): total pendapatan/PPh21 + jumlah karyawan = agregat independen dari slip run terbit", f"{r} {d.get('total', {}).get('pendapatan')} vs {ind['pend']} n={d.get('jumlah_karyawan')} vs {ind['n']}")
        cek(r == "OK" and all(x["bersih"] == x["pendapatan"] - x["potongan"] for x in d["karyawan"]) and d["total"]["pendapatan_text"], "rekap-tahunan: bersih = pendapatan - potongan; *_text ada")
        r1, h1 = await coba(CF.rekap_tahunan(req(adm["id"], "ADMIN"), year=1999 + 1, employee_id=None))
        cek(r1 == "OK" and h1["data"]["karyawan"] == [] and h1["data"]["total"]["bersih"] == 0, "rekap-tahunan: tahun tanpa run = kosong (bukan galat)", r1)
        emp = d["karyawan"][0]["employee_id"] if r == "OK" and d["karyawan"] else None
        import uuid
        r2, h2 = await coba(CF.rekap_tahunan(req(adm["id"], "ADMIN"), year=tahun, employee_id=uuid.UUID(emp)))
        cek(r2 == "OK" and h2["data"]["jumlah_karyawan"] == 1, "rekap-tahunan per karyawan (ADMIN) = 1 baris", r2)
        # pagar: pengguna non-ADMIN tanpa pay-group
        rb, hb = await coba(CF.rekap_tahunan(req(biasa["id"], biasa["role"]), year=tahun, employee_id=None))
        cek(rb == "OK" and hb["data"]["karyawan"] == [] and hb["data"]["total"]["pendapatan"] == 0, f"pagar: rekap-tahunan non-ADMIN ({biasa['role']}) tanpa akses grup = kosong", f"{rb} {len((hb['data'] if rb == 'OK' else {}).get('karyawan', []))} baris")
        rc_, hc = await coba(CF.rekap_tahunan(req(biasa["id"], biasa["role"]), year=tahun, employee_id=uuid.UUID(emp)))
        rn, hn = await coba(CF.rekap_tahunan(req(adm["id"], "ADMIN"), year=tahun, employee_id=uuid.uuid4()))
        cek(rc_.startswith("404:") and rn == "OK" or rc_.startswith("404:"), "pagar: employee_id di luar cakupan = 404", rc_)
        # pembayaran
        r3, h3 = await coba(CF.pembayaran_gaji(req(adm["id"], "ADMIN"), date_from=None, date_to=None, limit=50, offset=0))
        ind2 = await c.fetchrow("SELECT count(*) AS n, COALESCE(SUM(amount),0) AS tot FROM payroll_payments WHERE tenant_id = $1 AND status = 'posted'", T)
        cek(r3 == "OK" and h3["jumlah"] == ind2["n"] and h3["total"] == int(round(float(ind2["tot"]))), "pembayaran-gaji (ADMIN): jumlah + total = agregat independen payroll_payments terbit", f"{r3} {h3.get('jumlah')}/{h3.get('total')} vs {ind2['n']}/{ind2['tot']}")
        r4, h4 = await coba(CF.pembayaran_gaji(req(adm["id"], "ADMIN"), date_from=None, date_to=None, limit=1, offset=0))
        cek(r4 == "OK" and len(h4["data"]) <= 1 and h4["jumlah"] == ind2["n"], "pembayaran-gaji: paginasi limit=1, total tetap total filter", f"{r4} {len(h4.get('data', []))}")
        r5, h5 = await coba(CF.pembayaran_gaji(req(biasa["id"], biasa["role"]), date_from=None, date_to=None, limit=50, offset=0))
        cek(r5 == "OK" and h5["data"] == [] and h5["jumlah"] == 0 and h5["total"] == 0, f"pagar: pembayaran-gaji non-ADMIN ({biasa['role']}) tanpa akses grup = kosong, total 0", f"{r5} {h5.get('jumlah') if r5 == 'OK' else ''}")
    finally:
        await tx.rollback()
    akhir = await c.fetchval("SELECT count(*) FROM payroll_runs WHERE tenant_id = $1", T)
    cek(akhir == awal, "NET 0", f"{awal}->{akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

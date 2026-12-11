import asyncio, sys, uuid
from datetime import date
from decimal import Decimal as D
sys.path.insert(0, "/app/backend/api_gateway"); sys.path.insert(0, "/tanda")
import uji_c3_tanda as UT  # noqa
import httpuji
from app.services.db_pool import get_db_pool

TENANT = ("uji-sint",); HASIL = []
BULAN = date(2026, 11, 1); AKHIR = date(2026, 11, 30)   # bulan uji: Nov 2026 (periode terbuka?) -- bila ditolak periode tertutup, ganti ke bulan berjalan


def cek(nama, ok, info=""):
    HASIL.append(bool(ok)); print(("PASS " if ok else "FAIL ") + nama + (f" -- {info}" if info else ""), flush=True)


HTTP = httpuji.Klien()
import app.services.pay_group_access as _PG
_ORI = _PG.get_user_role_code
USER_B = str(uuid.uuid4())   # pengguna izin terbatas (non-OWNER); grup diberi lewat user_pay_group_access NYATA


async def _peran(user_id, tenant_id, conn):
    if str(user_id) == UT.USER:
        return "OWNER"        # pemilik uji (J1-J6); aturan pay-group tetap diuji lewat USER_B (J7)
    if str(user_id) == USER_B:
        return "ACCOUNTANT"   # non-OWNER/ADMIN: bypass TIDAK berlaku, cakupan dari user_pay_group_access
    return await _ORI(user_id, tenant_id, conn)
_PG.get_user_role_code = _peran
import app.routers.payroll_runs as _PRM   # payroll_runs mengimpor NAMA fungsi saat import -> patch juga di sana
_PRM.get_user_role_code = _peran
_POOL = None


def _ids(r):
    d = r.get("data") if isinstance(r, dict) else r
    if isinstance(d, dict):
        d = d.get("items") or d.get("runs") or []
    return [x.get("id") for x in (d or []) if isinstance(x, dict)]


async def baris_generik(c, tabel, nilai):
    kol = await c.fetch("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = $1 AND table_schema = 'public'", tabel)
    ada = {k["column_name"] for k in kol}
    for k in kol:
        n, t = k["column_name"], k["data_type"]
        if n in nilai or k["is_nullable"] == "YES" or k["column_default"]:
            continue
        nilai[n] = ("UJI-" + uuid.uuid4().hex[:6]) if t in ("text", "character varying") else 0 if ("int" in t or t in ("numeric", "double precision")) else date(2024, 1, 1) if t == "date" else False if t == "boolean" else None
    nilai = {k: v for k, v in nilai.items() if k in ada}
    await c.execute(f"INSERT INTO {tabel} ({', '.join(nilai)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(nilai)))})", *nilai.values())
    return nilai


async def beri_gaji_dasar(c, tid, emp):
    """employee_salary_config: satu komponen earning TETAP aktif, 5.000.000, berlaku sejak 2024 (agar run reguler bisa dihitung)."""
    comp = await c.fetchval("SELECT id FROM salary_components WHERE tenant_id = $1 AND is_active AND type = 'earning' AND is_fixed ORDER BY sort_order LIMIT 1", tid)
    if not comp:   # tenant tanpa komponen tetap (kaos hanya komponen harian) -> buat UJI-POKOK di salinan
        comp = uuid.uuid4()
        await baris_generik(c, "salary_components", {"id": comp, "tenant_id": tid, "code": "UJI-POKOK-" + uuid.uuid4().hex[:4], "name": "UJI Gaji Pokok", "type": "earning", "category": "basic", "is_fixed": True, "is_taxable": True, "is_active": True, "sort_order": 0})
    if comp:
        await baris_generik(c, "employee_salary_config", {"id": uuid.uuid4(), "tenant_id": tid, "employee_id": emp, "component_id": comp, "amount": D("5000000"), "effective_date": date(2024, 1, 1)})
    return comp


async def buat_karyawan(c, tid, nama, pay_group=None):
    kol = await c.fetch("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'employees' AND table_schema = 'public'")
    nilai = {"id": uuid.uuid4(), "tenant_id": tid, "name": nama, "is_active": True, "join_date": date(2024, 1, 1), "ptkp_status": "TK0"}
    if pay_group:
        nilai["pay_group_id"] = pay_group
    for k in kol:
        n = k["column_name"]
        if n in nilai or k["is_nullable"] == "YES" or k["column_default"]:
            continue
        t = k["data_type"]
        nilai[n] = "UJI-" + uuid.uuid4().hex[:6] if t in ("text", "character varying") else 0 if "int" in t or t in ("numeric", "double precision") else date(2024, 1, 1) if t == "date" else False if t == "boolean" else None
    ada = {k["column_name"] for k in kol}
    nilai = {k: v for k, v in nilai.items() if k in ada}
    await c.execute(f"INSERT INTO employees ({', '.join(nilai)}) VALUES ({', '.join(f'${i + 1}' for i in range(len(nilai)))})", *nilai.values())
    return nilai["id"]




async def tenant_generik(c, tid):
    kol = await c.fetch("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'Tenant' AND table_schema = 'public'")
    nilai = {"id": tid, "name": "UJI SINT", "slug": tid}
    for k in kol:
        n, t = k["column_name"], k["data_type"]
        if n in nilai or k["is_nullable"] == "YES" or k["column_default"]:
            continue
        nilai[n] = ("UJI-" + uuid.uuid4().hex[:6]) if t in ("text", "character varying") else False if t == "boolean" else 0 if ("int" in t or t in ("numeric", "double precision")) else None
    ada = {k["column_name"] for k in kol}
    nilai = {k: v for k, v in nilai.items() if k in ada}
    await c.execute('INSERT INTO "Tenant" (' + ", ".join('"%s"' % k for k in nilai) + ") VALUES (" + ", ".join(f"${i + 1}" for i in range(len(nilai))) + ")", *nilai.values())


async def seed(c, tid):
    """tenant sintetis + 1 karyawan + gaji dasar; flag gaji_pagar_periode_v1 NYALA; periode fiskal Okt 2026 CLOSED."""
    try:
        await tenant_generik(c, tid)
    except Exception as e:  # noqa
        print("catatan Tenant:", str(e)[:140], flush=True)
    e1 = await buat_karyawan(c, tid, "UJI Sint Satu"); await beri_gaji_dasar(c, tid, e1)
    await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, 'gaji_pagar_periode_v1', true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", tid)
    return e1


async def utama():
    pool = await get_db_pool(); tid = TENANT[0]
    async with pool.acquire() as c:
        e1 = await seed(c, tid)
    B = lambda ps, pe: {"period_start": str(ps), "period_end": str(pe), "payment_date": str(pe), "description": "UJI SINT", "employee_ids": [str(e1)], "run_type": "regular"}
    N0, N1 = date(2026, 11, 1), date(2026, 11, 30)
    s1, r1 = await HTTP(tid, "POST", "/api/payroll", B(N0, N1)); s2, r2 = await HTTP(tid, "POST", "/api/payroll", B(N0, N1))
    cek("G1 run pertama dibuat 200", s1 == 200, f"{s1} {str(r1)[:120]}")
    print("JAWABAN-1 (run ganda):", s2, str(r2)[:400], flush=True)
    cek("G2 run ganda periode+karyawan sama -> 409 RUN_GAJI_SUDAH_ADA", s2 == 409 and "RUN_GAJI_SUDAH_ADA" in str(r2), f"{s2}")
    # periode tertutup: run 'approved' (disiapkan langsung di DB sintetis) dgn period_end di periode fiskal CLOSED -> POST /post harus 403
    O0, O1 = date(2026, 10, 1), date(2026, 10, 31)
    async with pool.acquire() as c:
        await c.execute("INSERT INTO fiscal_periods (tenant_id, period_name, start_date, end_date, status) VALUES ($1, 'Oktober 2026', $2, $3, 'CLOSED')", tid, O0, O1)
        n = await baris_generik(c, "payroll_runs", {"tenant_id": tid, "payroll_number": "PAY-UJI-OKT", "period_start": O0, "period_end": O1, "payment_date": O1, "status": "approved", "run_type": "regular"})
        rid = await c.fetchval("SELECT id FROM payroll_runs WHERE tenant_id = $1 AND payroll_number = 'PAY-UJI-OKT'", tid)
        await baris_generik(c, "payroll_run_employees", {"tenant_id": tid, "payroll_id": rid, "employee_id": e1})
    s3, r3 = await HTTP(tid, "POST", f"/api/payroll/{rid}/post")
    print("JAWABAN-2 (periode tertutup):", s3, str(r3)[:400], flush=True)
    cek("G3 terbit run di periode CLOSED -> 403 PERIODE_TERTUTUP", s3 == 403 and "PERIODE_TERTUTUP" in str(r3), f"{s3}")
    print("HASIL", sum(HASIL), "/", len(HASIL), flush=True); sys.exit(0 if HASIL and all(HASIL) else 1)

asyncio.run(utama())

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




async def kolom(c, t):
    return {r["column_name"]: r for r in await c.fetch("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = $1 AND table_schema = 'public'", t)}


async def tenant_generik(c, tid):
    kol = await c.fetch("SELECT column_name, data_type, is_nullable, column_default FROM information_schema.columns WHERE table_name = 'Tenant' AND table_schema = 'public'")
    nilai = {"id": tid, "name": "UJI SINT", "slug": tid}
    for k in kol:
        n, t = k["column_name"], k["data_type"]
        if n in nilai or k["is_nullable"] == "YES" or k["column_default"]:
            continue
        nilai[n] = ("UJI-" + uuid.uuid4().hex[:6]) if t in ("text", "character varying") else False if t == "boolean" else 0 if ("int" in t or t in ("numeric", "double precision")) else uuid.uuid4() if t == "uuid" else "{}" if t in ("jsonb", "json") else date.today() if t == "date" else False if t == "boolean" else None
    ada = {k["column_name"] for k in kol}
    nilai = {k: v for k, v in nilai.items() if k in ada}
    await c.execute('INSERT INTO "Tenant" (' + ", ".join('"%s"' % k for k in nilai) + ") VALUES (" + ", ".join(f"${i + 1}" for i in range(len(nilai))) + ")", *nilai.values())


async def seed(c, tid):
    """tenant sintetis, 2 akun CoA (bank ASSET + beban EXPENSE), 1 rekening bank tertaut CoA, flag kasbank_draf_v1 NYALA."""
    try:
        await tenant_generik(c, tid)
    except Exception as e:  # noqa
        print("catatan Tenant:", str(e)[:140], flush=True)
    for k in ("BANK_TRANSACTION", "MANUAL", "ADJUSTMENT", "BANK_TRANSFER"):   # lookup konstanta (skema-saja tak membawa data)
        await c.execute("INSERT INTO journal_source_types (source_type, description) VALUES ($1, $1) ON CONFLICT DO NOTHING", k)
    a = await c.fetchval("SELECT gen_random_uuid()"); b = await c.fetchval("SELECT gen_random_uuid()")
    await baris_generik(c, "chart_of_accounts", {"id": a, "tenant_id": tid, "account_code": "1-10100", "name": "Bank UJI", "account_type": "ASSET", "normal_balance": "DEBIT", "is_header": False, "is_active": True})
    await baris_generik(c, "chart_of_accounts", {"id": b, "tenant_id": tid, "account_code": "6-10100", "name": "Beban UJI", "account_type": "EXPENSE", "normal_balance": "DEBIT", "is_header": False, "is_active": True})
    ba = await c.fetchval("SELECT gen_random_uuid()")
    await baris_generik(c, "bank_accounts", {"id": ba, "tenant_id": tid, "account_name": "Bank UJI", "account_number": "000111", "bank_name": "UJI", "account_type": "bank", "coa_id": a, "is_active": True, "created_by": (uuid.UUID(UT.USER) if await c.fetchval("select data_type from information_schema.columns where table_name=$1 and column_name=$2", "bank_accounts", "created_by") == "uuid" else UT.USER)})
    await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, 'kasbank_draf_v1', false) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = false", tid)
    return ba, a, b


async def jumlah(c, tid):
    return (await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id = $1", tid), await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", tid))


async def utama():
    pool = await get_db_pool(); tid = TENANT[0]
    async with pool.acquire() as c:
        ba, a, b = await seed(c, tid)
    B = {"direction": "out", "amount": 250000, "transaction_date": "2026-12-05", "description": "UJI draf sintetis", "contra_account_id": str(b)}
    st, r = await HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts", B)
    cek("D1 flag MATI -> 403 DRAF_NONAKTIF", st == 403 and "DRAF_NONAKTIF" in str(r), f"{st} {str(r)[:120]}")
    async with pool.acquire() as c:
        await c.execute("UPDATE tenant_features SET enabled = true WHERE tenant_id = $1 AND feature = 'kasbank_draf_v1'", tid)
        n0 = await jumlah(c, tid)
    st, r = await HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts", B)
    did = (r.get("data") or r).get("id") if st in (200, 201) and isinstance(r, dict) else None
    cek("D2 simpan draf -> 200/201 + status draf", bool(did), f"{st} {str(r)[:160]}")
    async with pool.acquire() as c:
        n1 = await jumlah(c, tid)
    cek("D3 draf TAK menjurnal & TAK membuat mutasi (journal_entries, bank_transactions tak berubah)", n1 == n0, f"{n0} -> {n1}")
    st, r = await HTTP(tid, "GET", "/api/bank-transactions?limit=100")
    cek("D4 draf TAK muncul di daftar mutasi manual", st == 200 and "UJI draf sintetis" not in str(r), f"{st}")
    st, r = await HTTP(tid, "GET", f"/api/bank-accounts/{ba}/drafts")
    cek("D5 draf muncul di daftar draf", st == 200 and did in str(r), f"{st} {str(r)[:120]}")
    if not did:
        print("HASIL", sum(HASIL), "/", len(HASIL), flush=True); sys.exit(1)
    # posting serentak (klik ganda): tepat satu berhasil
    a1, a2 = await asyncio.gather(HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts/{did}/post"), HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts/{did}/post"))
    print("JAWABAN-POST:", a1[0], str(a1[1])[:200], "|", a2[0], str(a2[1])[:200], flush=True)
    cek("D6 dobel-posting serentak -> tepat satu 2xx, satu 409 DRAF_SUDAH_SELESAI", sorted([a1[0], a2[0]]) == [200, 409] and "DRAF_SUDAH_SELESAI" in str([a1[1], a2[1]]), f"{a1[0]} {a2[0]}")
    async with pool.acquire() as c:
        n2 = await jumlah(c, tid)
    cek("D7 sesudah dobel-posting: tepat +1 jurnal dan +1 mutasi", n2 == (n0[0] + 1, n0[1] + 1), f"{n0} -> {n2}")
    st, r = await HTTP(tid, "GET", "/api/bank-transactions?limit=100")
    cek("D8 setelah posting mutasi muncul di daftar", st == 200 and "UJI draf sintetis" in str(r), f"{st}")
    # buang draf
    st, r = await HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts", {**B, "description": "UJI draf buang"}); d2 = (r.get("data") or r).get("id") if st in (200, 201) else None
    st1, _ = await HTTP(tid, "DELETE", f"/api/bank-accounts/{ba}/drafts/{d2}"); st2, r2 = await HTTP(tid, "POST", f"/api/bank-accounts/{ba}/drafts/{d2}/post")
    cek("D9 draf dibuang lalu diposting -> 409 DRAF_SUDAH_SELESAI", st1 in (200, 204) and st2 == 409, f"{st1} {st2} {str(r2)[:100]}")
    async with pool.acquire() as c:
        n3 = await jumlah(c, tid)
    cek("D10 draf dibuang tak menambah jurnal/mutasi", n3 == n2, f"{n2} -> {n3}")
    print("HASIL", sum(HASIL), "/", len(HASIL), flush=True); sys.exit(0 if HASIL and all(HASIL) else 1)

asyncio.run(utama())

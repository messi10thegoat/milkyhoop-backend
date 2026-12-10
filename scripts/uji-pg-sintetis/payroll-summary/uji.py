import asyncio, os, sys, uuid
from datetime import date
from decimal import Decimal as D
sys.path.insert(0, "/app/backend/api_gateway")
import asyncpg
from app.routers import payroll_runs as PR
H = []; ROLE = {"v": "OWNER", "ids": []}; TEN = {"v": "ta"}
def ok(n, c, i=""): H.append(bool(c)); print(("PASS " if c else "FAIL ") + n + (f" -- {i}" if i else ""), flush=True)
async def run(c, t, status, net, th, emp=None):
    rid = await c.fetchval("INSERT INTO payroll_runs (tenant_id,payroll_number,period_start,period_end,status,total_net_salary) VALUES ($1,$2,$3,$4,$5,$6) RETURNING id", t, "P-" + uuid.uuid4().hex[:6], date(th, 3, 1), date(th, 3, 31), status, net)
    if emp: await c.execute("INSERT INTO payroll_slip_lines (tenant_id,payroll_id,employee_id) VALUES ($1,$2,$3)", t, rid, emp)
async def main():
    pool = await asyncpg.create_pool(host=os.environ["PGH"], user="postgres", password="x", database="uji", min_size=2, max_size=4)
    g1, g2 = uuid.uuid4(), uuid.uuid4()
    async with pool.acquire() as c:
        e1 = await c.fetchval("INSERT INTO employees (tenant_id,name,pay_group_id) VALUES ('ta','A',$1) RETURNING id", g1)
        e2 = await c.fetchval("INSERT INTO employees (tenant_id,name,pay_group_id) VALUES ('ta','B',$1) RETURNING id", g2)
        await run(c, "ta", "draft", D("1000.00"), 2031, e1); await run(c, "ta", "posted", D("2000.50"), 2031, e2)
        await run(c, "ta", "voided", D("99999.00"), 2031, e1); await run(c, "ta", "posted", D("500.25"), 2032, e1)
        await run(c, "tb", "posted", D("7777.00"), 2031)
    async def get_pool(): return pool
    async def pg(conn, ctx): return (ROLE["v"], ROLE["ids"])
    async def sb(conn, tid, p): return {str(a): {} for a, _ in p}
    PR.get_pool = get_pool; PR._pg_filter = pg; PR.peta_status_bayar = sb
    PR.get_user_context = lambda req: {"tenant_id": TEN["v"], "user_id": "u"}
    async def L(**k):
        a = dict(status=None, year=None, page=1, page_size=50); a.update(k); return await PR.list_payroll_runs(object(), **a)
    s = lambda r: D(r["summary"]["total_net_salary"])
    r = await L(year=2031); ok("J1 BATAL tak ikut, DRAF ikut -> 3000.50", s(r) == D("3000.50"), r["summary"])
    ok("J2 Decimal-string + label server", isinstance(r["summary"]["total_net_salary"], str) and r["summary"]["total_net_salary"] == "3000.50" and r["summary"]["label"] == "Total gaji bersih")
    ok("J3 status=posted -> 2000.50", s(await L(year=2031, status="posted")) == D("2000.50"))
    ok("J4 status=draft -> 1000.00", s(await L(year=2031, status="draft")) == D("1000.00"))
    ok("J5 status=voided -> 0", s(await L(year=2031, status="voided")) == 0)
    ok("J6 filter tahun 2032 -> 500.25", s(await L(year=2032)) == D("500.25"))
    r = await L(year=2031, page_size=1); ok("J7 Σ semua halaman (page_size=1: 1 baris, Σ 3000.50)", len(r["data"]) == 1 and s(r) == D("3000.50"))
    r = await L(year=2040); ok("J8 daftar kosong -> \"0\"", r["summary"]["total_net_salary"] == "0" and r["data"] == [])
    TEN["v"] = "tb"; ok("J9 tenant lain hanya miliknya (7777.00)", s(await L(year=2031)) == D("7777.00")); TEN["v"] = "tc"; ok("J10 tenant tanpa run -> 0", s(await L(year=2031)) == 0); TEN["v"] = "ta"
    ROLE.update(v="ACCOUNTANT", ids=[g1]); r = await L(year=2031); ok("J11 non-OWNER grup g1 -> hanya run berslip e1 non-void (1000.00)", s(r) == D("1000.00"), r["summary"])
    ROLE.update(v="ACCOUNTANT", ids=[]); r = await L(year=2031); ok("J12 non-OWNER tanpa grup -> \"0\"", r["summary"]["total_net_salary"] == "0")
    print("HASIL", sum(H), "/", len(H), flush=True); sys.exit(0 if H and all(H) else 1)
asyncio.run(main())

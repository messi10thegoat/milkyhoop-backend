"""UJI NYATA PUT jurnal draf + history/documents, kaos, kode CALON, SELALU ROLLBACK. 5 Des 2026."""
import asyncio, json, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); sys.path.insert(0, "/app"); os.environ.setdefault("OPENAI_API_KEY", "x")
import asyncpg
from decimal import Decimal as D
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

T = "kaos-biru-konveksi"
HARI = date.today()
gagal = []


def cek(ok, l, i=""):
    print(("PASS " if ok else "FAIL ") + l + (f" | {i}" if i else ""), flush=True)
    if not ok: gagal.append(l)


def req(uid, role="ADMIN"):
    async def receive(): return {"type": "http.request", "body": b"", "more_body": False}
    r = Request({"type": "http", "method": "POST", "path": "/", "headers": [], "query_string": b""}, receive)
    r.state.user = {"tenant_id": T, "user_id": str(uid), "role": role}
    return r


def kode(e):
    return getattr(e, "code", None) or (e.detail.get("code") if isinstance(getattr(e, "detail", None), dict) else None)


async def main():
    c = await asyncpg.connect(os.environ["DATABASE_URL"])
    assert await c.fetchval('SELECT 1 FROM "Tenant" WHERE id = $1', T), "tenant tak ada -- harness menolak"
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
    from app.routers import approvals as AP, bank_accounts as BA, bank_recurring as BR
    from app.services import kasbank_tulis as KT
    for m in (AP, BA, BR):
        m.get_pool = gp
    from app.schemas.bank_accounts import CreateManualTransactionRequest as MReq
    from app.schemas.approvals import ApproveRequestBody as ABody, RejectRequestBody as RBody

    adm = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role = \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    biasa = await c.fetchval('SELECT id FROM "User" WHERE "tenantId" = $1 AND role <> \'ADMIN\' ORDER BY "createdAt" LIMIT 1', T)
    assert adm and biasa, "butuh dua pengguna uji"
    ba = {r["account_name"]: r for r in await c.fetch("SELECT id, account_name, coa_id FROM bank_accounts WHERE tenant_id = $1 AND is_active", T)}
    A, B2, KAS = ba["BCA Operasional"], ba["BCA Pengeluaran"], ba["Bendahara"]
    modal = await c.fetchval("SELECT id FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = '3-10100'", T)

    async def hitung():
        return {t: await c.fetchval(q, T) for t, q in {
            "bt": "SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", "je": "SELECT count(*) FROM journal_entries WHERE tenant_id = $1",
            "tf": "SELECT count(*) FROM tenant_features WHERE tenant_id = $1", "aw": "SELECT count(*) FROM approval_workflows WHERE tenant_id = $1",
            "ar": "SELECT count(*) FROM approval_requests WHERE tenant_id = $1", "btr": "SELECT count(*) FROM bank_transfers WHERE tenant_id = $1",
            "coa": "SELECT count(*) FROM chart_of_accounts WHERE tenant_id = $1"}.items()}
    awal = await hitung()

    async def coba(aw):
        sp = c.transaction(); await sp.start()
        try:
            r = await aw; await sp.commit(); return "OK", r
        except HTTPException as e:
            await sp.rollback(); return f"{e.status_code}:{kode(e)}", e
        except Exception as e:  # noqa: BLE001
            await sp.rollback(); return f"GALAT {type(e).__name__}: {str(e)[:160]}", e

    async def saldo(b):
        return await c.fetchval("SELECT COALESCE(SUM(jl.debit - jl.credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id "
                                "WHERE je.tenant_id = $1 AND jl.account_id = $2 AND je.status = 'POSTED' AND is_effective_journal(je.id)", T, b["coa_id"])

    async def isi(bank, jumlah, nomor):      # modal awal uji (jurnal Dr bank / Cr modal), ikut ROLLBACK
        jid = uuid.uuid4()
        await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                        "VALUES ($1,$2,$3,$4,'UJI modal awal','MANUAL',$5,'DRAFT',$6,$6)", jid, T, nomor, HARI, str(uuid.uuid4()), jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, bank["coa_id"], jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, modal, jumlah)
        await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)

    async def isi_keluar(bank, jumlah, nomor):
        jid = uuid.uuid4()
        await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                        "VALUES ($1,$2,$3,$4,'UJI kuras','MANUAL',$6,'DRAFT',$5,$5)", jid, T, nomor, HARI, jumlah, str(uuid.uuid4()))
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, modal, jumlah)
        await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, bank["coa_id"], jumlah)
        await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)

    from app.routers import journals as RJ
    from app.schemas.journals import CreateJournalRequest as CJ, ReverseJournalRequest as RV
    RJ.get_pool = gp
    tx = c.transaction(); await tx.start()
    try:
        akun = [str(r["id"]) for r in await c.fetch("SELECT id FROM chart_of_accounts WHERE tenant_id=$1 AND account_code IN ('3-10100') UNION ALL (SELECT id FROM chart_of_accounts WHERE tenant_id=$1 AND account_code LIKE '6-%' AND is_active AND NOT COALESCE(is_header,false) ORDER BY account_code LIMIT 2)", T)]
        def badan(n, ket, draft=True): return CJ(entry_date=HARI, description=ket, save_as_draft=draft, lines=[{"account_id": akun[1], "debit": n}, {"account_id": akun[0], "credit": n}])
        r, h = await coba(RJ.create_journal(req(adm), badan(1000, "UJI B2 draf"), Response()))
        d = h["data"] if r == "OK" else None
        jid = uuid.UUID(d.id) if d else None
        cek(r == "OK" and d.status == "draft" and d.aksi_tersedia["ubah"]["tersedia"] if isinstance(d.aksi_tersedia, dict) else r == "OK" and d.status == "draft", "buat draf", f"{r} {getattr(h,'detail','')}")
        s0 = await saldo({"coa_id": uuid.UUID(akun[0])})
        r, h = await coba(RJ.update_draft_journal(req(adm), jid, badan(2500, "UJI B2 diubah")))
        e = h["data"] if r == "OK" else None
        cek(r == "OK" and e.status == "draft" and e.journal_number == d.journal_number and float(e.total_debit) == 2500 and e.description == "UJI B2 diubah" and len(e.lines) == 2, "PUT draf: nomor tetap, total & keterangan berubah", f"{r} {getattr(h,'detail','')}")
        cek(await saldo({"coa_id": uuid.UUID(akun[0])}) == s0, "draf diubah: saldo buku tak bergerak")
        rh, hh = await coba(RJ.get_journal_history(req(adm), jid, 200))
        cek(rh == "OK" and {x["jenis"] for x in hh["data"]["events"]} >= {"JURNAL_DIBUAT", "JURNAL_DRAF_DIUBAH"}, "history: dibuat + diubah", f"{rh} {rh == 'OK' and [x['jenis'] for x in hh['data']['events']]} {getattr(hh,'detail','')}")
        rp, hp = await coba(RJ.post_journal(req(adm), jid))
        cek(rp == "OK" and await saldo({"coa_id": uuid.UUID(akun[0])}) - s0 == -2500, "posting draf terubah = nilai BARU masuk buku", f"{rp} {getattr(hp,'detail','')}")
        r, h = await coba(RJ.update_draft_journal(req(adm), jid, badan(9, "x")))
        cek(r.startswith("409"), "PUT sesudah posting = 409", f"{r} {getattr(h,'detail','')}")
        rv, hv = await coba(RJ.reverse_journal(req(adm), jid, RV(reason="UJI B2 balik")))
        g = await coba(RJ.get_journal(req(adm), jid))
        gd = g[1]["data"] if g[0] == "OK" else None
        cek(rv == "OK" and gd and gd.reversed_at and gd.reversal_reason == "UJI B2 balik", "GET: reversed_at + alasan sesudah dibalik", f"{rv} {getattr(hv,'detail','')} {gd and (gd.reversed_at, gd.reversal_reason)}")
        rd, hd = await coba(RJ.get_journal_documents(req(adm), jid))
        cek(rd == "OK" and [x["key"] for x in hd["data"]["groups"]] == ["jurnal", "pembalik"], "documents: jurnal + pembalik", f"{rd} {getattr(hd,'detail','')}")
        rh, hh = await coba(RJ.get_journal_history(req(adm), jid, 200))
        cek(rh == "OK" and "JURNAL_DIBALIK" in {x["jenis"] for x in hh["data"]["events"]}, "history: dibalik", rh)
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

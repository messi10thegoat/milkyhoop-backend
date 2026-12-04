"""UJI NYATA rute penuh BUG-508 draf Uang Masuk/Keluar, kaos, kode CALON (KODE=), SELALU ROLLBACK. 4 Des 2026."""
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

    tx = c.transaction(); await tx.start()
    try:
        await isi(A, 500_000_000, "UJI-MODAL-A"); await isi(KAS, 5_000_000, "UJI-MODAL-KAS")
        def mreq(arah, jumlah, ket): return MReq(direction=arah, amount=jumlah, transaction_date=HARI, description=ket, contra_account_id=str(modal))
        async def flag(nama, on=True): await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1,$2,$3) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled=$3", T, nama, on)
        async def nbt(): return await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", T)
        async def nje(): return await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id = $1", T)
        await flag("kasbank_draf_v1", False); await flag("kasbank_persetujuan_v1", False)
        r, h = await coba(BA.create_draft_transaction(req(adm), A["id"], mreq("in", 7000, "UJI draf"), Response()))
        cek(r.startswith("403:DRAF_NONAKTIF"), "flag mati = 403", r)
        await flag("kasbank_draf_v1")
        n0, j0, s0 = await nbt(), await nje(), await saldo(A)
        r, h = await coba(BA.create_draft_transaction(req(adm), A["id"], mreq("in", 7000, "UJI draf"), Response()))
        d = h["data"] if r == "OK" else {}
        cek(r == "OK" and d.get("status") == "draf" and await nbt() == n0 and await nje() == j0 and await saldo(A) == s0, "simpan draf = tanpa jurnal/mutasi/saldo", f"{r} {d} {getattr(h,'detail','')}")
        rl, hl = await coba(BA.list_draft_transactions(req(adm), A["id"], None))
        cek(rl == "OK" and [x["id"] for x in hl["data"]] == [d.get("id")] and hl["data"][0]["status"] == "draf", "daftar draf", f"{rl}")
        rp, hp = await coba(BA.list_pending_transactions(req(adm), A["id"], None))
        cek(rp == "OK" and d.get("id") not in [x["id"] for x in hp["data"]], "draf tak muncul di daftar pengajuan", rp)
        rx, _ = await coba(BA.post_pending_transaction(req(adm), A["id"], uuid.UUID(d["id"])))
        cek(rx.startswith("409:TX_BELUM_DISETUJUI"), "draf tak bisa diposting lewat rute pengajuan", rx)
        ro, _ = await coba(BA.post_draft_transaction(req(adm), B2["id"], uuid.UUID(d["id"])))
        cek(ro.startswith("404:DRAF_TIDAK_ADA"), "rekening lain tak bisa memposting draf", ro)
        r2, h2 = await coba(BA.post_draft_transaction(req(adm), A["id"], uuid.UUID(d["id"])))
        x = h2["data"] if r2 == "OK" else {}
        cek(r2 == "OK" and x.get("status") == "diposting" and await nbt() - n0 == 1 and await saldo(A) - s0 == 7000, "posting draf = 1 mutasi + saldo +7000", f"{r2} {x} {getattr(h2,'detail','')}")
        r3, _ = await coba(BA.post_draft_transaction(req(adm), A["id"], uuid.UUID(d["id"])))
        cek(r3.startswith("409:DRAF_SUDAH_SELESAI") and await nbt() - n0 == 1, "tap kedua tak dobel", r3)
        # kas minus: draf boleh disimpan, posting ditolak, draf tetap
        r, h = await coba(BA.create_draft_transaction(req(adm), KAS["id"], mreq("out", int(await saldo(KAS)) + 1000, "UJI draf minus"), Response()))
        kid = h["data"]["id"] if r == "OK" else None
        r4, _ = await coba(BA.post_draft_transaction(req(adm), KAS["id"], uuid.UUID(kid)))
        st = await c.fetchval("SELECT status FROM bank_transaction_pending WHERE id=$1", uuid.UUID(kid))
        cek(r4.startswith("400:KAS_MINUS") and st == "menunggu", "kas minus: ditolak saat posting, draf tetap", f"{r4} {st}")
        r5, _ = await coba(BA.discard_draft_transaction(req(adm), KAS["id"], uuid.UUID(kid)))
        cek(r5 == "OK", "buang draf", r5)
        # di atas ambang persetujuan
        await flag("kasbank_persetujuan_v1")
        wf = await c.fetchval("INSERT INTO approval_workflows (tenant_id, name, document_type, min_amount, is_active) VALUES ($1,'UJI draf','bank_transaction',1000000,true) RETURNING id", T)
        await c.execute("INSERT INTO approval_levels (workflow_id, level_order, name, approver_type, approver_user_id) VALUES ($1,1,'UJI','user',$2)", wf, adm)
        n0, s0 = await nbt(), await saldo(A)
        r, h = await coba(BA.create_draft_transaction(req(biasa, "FREE"), A["id"], mreq("in", 2_000_000, "UJI draf besar"), Response()))
        b = h["data"]["id"] if r == "OK" else None
        r6, h6 = await coba(BA.post_draft_transaction(req(biasa, "FREE"), A["id"], uuid.UUID(b)))
        y = h6["data"] if r6 == "OK" else {}
        cek(r6 == "OK" and y.get("status") == "menunggu_persetujuan" and await nbt() == n0, "di atas ambang: draf jadi pengajuan, tanpa jurnal", f"{r6} {y} {getattr(h6,'detail','')}")
        rp, hp = await coba(BA.list_pending_transactions(req(adm), A["id"], None))
        cek(b in [q["id"] for q in hp["data"]], "kini muncul di daftar pengajuan")
        rid = await c.fetchval("SELECT id FROM approval_requests WHERE document_id=$1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(b))
        r7, h7 = await coba(AP.approve_request(req(adm, "ADMIN"), rid, ABody(comments="UJI")))
        cek(r7 == "OK" and await nbt() - n0 == 1 and await saldo(A) - s0 == 2_000_000, "disetujui = diposting", f"{r7} {getattr(h7,'detail','')}")
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

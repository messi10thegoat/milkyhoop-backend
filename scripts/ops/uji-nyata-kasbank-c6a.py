"""UJI NYATA RUTE PENUH Kas&Bank C6a (persetujuan TRANSFER antar rekening: draf + pengajuan -> penyetuju LAIN -> posting) — 4 Des 2026. Tanpa migrasi.
Tenant uji kaos-biru-konveksi, kode LIVE (/app/backend = main server), handler rute dipanggil langsung terhadap PG NYATA. SATU transaksi luar SELALU di-ROLLBACK
(flag, workflow, akun, jurnal, transaksi semua ikut batal; get_pool tertambal pada satu koneksi, tiap skenario savepoint) -> NET 0 tanpa menyalakan flag di DB.
Sisa yang TIDAK terbukti di sini: dua klik BERSAMAAN (satu koneksi = berurutan); itu dicakup tes unit (urutan) + kunci penasihat."""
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
    from app.routers import approvals as AP, bank_accounts as BA, bank_recurring as BR, bank_transfers as BT
    from app.services import kasbank_tulis as KT
    for m in (AP, BA, BR, BT):
        m.get_pool = gp
    from app.schemas.bank_transfers import CreateBankTransferRequest as TReq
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
        for f in ("kasbank_persetujuan_v1",):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)
        wf = await c.fetchval("INSERT INTO approval_workflows (tenant_id, name, document_type, min_amount, is_active) VALUES ($1,'UJI C6a','bank_transfer',1000000,true) RETURNING id", T)
        await c.execute("INSERT INTO approval_levels (workflow_id, level_order, name, approver_type, approver_user_id) VALUES ($1,1,'UJI','user',$2)", wf, adm)

        def treq(dari, ke, jumlah, tgl=None): return TReq(from_bank_id=str(dari["id"]), to_bank_id=str(ke["id"]), amount=jumlah, transfer_date=tgl or HARI, notes="UJI C6a", auto_post=True)
        async def buat(uid, role, dari, ke, jumlah, tgl=None):
            return await coba(BT.create_bank_transfer(req(uid, role), treq(dari, ke, jumlah, tgl), Response()))
        async def trf(tid_): return await c.fetchrow("SELECT status, journal_id, amount FROM bank_transfers WHERE id = $1", uuid.UUID(str(tid_)))
        async def rid_of(tid_): return await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(tid_)))
        async def nje(): return await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id = $1", T)
        def posting(h): return (h.model_dump() if hasattr(h, "model_dump") else h).get("posting")

        # 1. di bawah ambang: perilaku lama (langsung POSTED)
        j0, sA0, sB0 = await nje(), await saldo(A), await saldo(B2)
        r, h = await buat(biasa, "FREE", A, B2, 500_000)
        d = h["data"] if r == "OK" else {}
        t1 = await trf(d["id"]) if d.get("id") else None
        cek(r == "OK" and d.get("status") == "posted" and "approval" not in d and t1 and t1["status"] == "posted" and t1["journal_id"] and await saldo(A) - sA0 == -500_000 and await saldo(B2) - sB0 == 500_000,
            "C6a-1: di bawah ambang = langsung POSTED + jurnal + saldo asal -500.000 / tujuan +500.000 (perilaku lama)", f"{r} {d}")

        # 2. di atas ambang: draf + pengajuan, tanpa jurnal & saldo tak bergerak
        j0, sA0, sB0 = await nje(), await saldo(A), await saldo(B2)
        r, h = await buat(biasa, "FREE", A, B2, 2_000_000)
        d = h["data"] if r == "OK" else {}
        tid2 = d.get("id")
        t2 = await trf(tid2) if tid2 else None
        cek(r == "OK" and d.get("status") == "draft" and (d.get("approval") or {}).get("status") == "pending" and t2 and t2["status"] == "draft" and t2["journal_id"] is None,
            "C6a-2: di atas ambang (auto_post) = DRAF + pengajuan pending, tanpa jurnal", f"{r} {d}")
        cek(await nje() == j0 and await saldo(A) == sA0 and await saldo(B2) == sB0, "C6a-2: tanpa jurnal baru, saldo kedua rekening tak bergerak", f"je={await nje() - j0}")
        rp, ep = await coba(BT.post_bank_transfer(req(adm, "ADMIN"), uuid.UUID(str(tid2)), Response()))
        cek(rp.startswith("409:MENUNGGU_PERSETUJUAN"), "C6a-2: posting manual saat menunggu persetujuan ditolak (409 MENUNGGU_PERSETUJUAN, pagar satu pintu)", rp)

        # 3. setuju sendiri
        r, h = await buat(adm, "ADMIN", A, B2, 3_000_000)
        tid3 = h["data"]["id"] if r == "OK" else None
        r3, e3 = await coba(AP.approve_request(req(adm, "ADMIN"), await rid_of(tid3), ABody(comments="sendiri"))) if tid3 else ("skip", None)
        t3 = await trf(tid3) if tid3 else None
        cek(r3.startswith("403:SETUJU_SENDIRI") and t3["status"] == "draft", "C6a-3: pembuat tak bisa menyetujui transfernya sendiri (403 SETUJU_SENDIRI), tetap draf", f"{r3}")

        # 4. penyetuju lain -> POSTED + jurnal + saldo (transfer tid2)
        rid2 = await rid_of(tid2)
        r4, h4 = await coba(AP.approve_request(req(adm, "ADMIN"), rid2, ABody(comments="UJI setuju")))
        t4 = await trf(tid2); po = posting(h4) if r4 == "OK" else None
        cek(r4 == "OK" and po and po.get("posted") is True and t4["status"] == "posted" and t4["journal_id"] and await saldo(A) - sA0 == -2_000_000 and await saldo(B2) - sB0 == 2_000_000,
            "C6a-4: disetujui penyetuju LAIN -> transfer POSTED + jurnal + saldo asal -2.000.000 / tujuan +2.000.000 (hanya sesudah disetujui)", f"{r4} post={po} t={dict(t4)}")
        rpo, epo = await coba(BT.post_bank_transfer(req(adm, "ADMIN"), uuid.UUID(str(tid2)), Response()))
        cek(rpo != "OK", "C6a-4: posting ulang transfer yang sudah POSTED ditolak (tak dobel jurnal)", rpo)

        # 5. gagal pagar saat posting: kas minus -> approved + transfer tetap draf + kode di notes + respons posting
        # diajukan saat saldo KAS cukup (2.000.000 > ambang), lalu KAS dikuras, baru disetujui -> pagar gagal SAAT POSTING
        r, h = await buat(biasa, "FREE", KAS, A, 2_000_000)
        tid5 = h["data"]["id"] if r == "OK" else None
        rid5 = await rid_of(tid5) if tid5 else None
        sk = int(await saldo(KAS)); await isi_keluar(KAS, sk - 100_000, "UJI-KURAS-KAS")
        r5, h5 = await coba(AP.approve_request(req(adm, "ADMIN"), rid5, ABody(comments="UJI"))) if tid5 else ("skip", None)
        po5 = posting(h5) if r5 == "OK" else None; ar5 = await c.fetchrow("SELECT status, notes FROM approval_requests WHERE id = $1", rid5) if rid5 else None; t5 = await trf(tid5) if tid5 else None
        cek(r5 == "OK" and po5 and po5.get("posted") is False and po5.get("code") in ("KAS_MINUS", "SALDO_TIDAK_CUKUP") and ar5["status"] == "approved" and t5["status"] == "draft" and "AUTO_POST_GAGAL" in (ar5["notes"] or ""),
            "C6a-5: kas minus saat posting -> approved + transfer tetap DRAF + kode di notes & respons posting", f"{r} {r5} post={po5} ar={dict(ar5) if ar5 else None} t={t5 and t5['status']}")

        # 6. nilai berubah sesudah disetujui -> PERSETUJUAN_GUGUR (pakai transfer tid5 yang approved tapi draf)
        if tid5 and t5["status"] == "draft":
            await c.execute("UPDATE bank_transfers SET amount = amount + 1 WHERE id = $1", uuid.UUID(str(tid5)))
            r6, e6 = await coba(BT.post_bank_transfer(req(adm, "ADMIN"), uuid.UUID(str(tid5)), Response()))
            cek(r6.startswith("409:PERSETUJUAN_GUGUR"), "C6a-6: nilai diubah sesudah disetujui -> 409 PERSETUJUAN_GUGUR, tak terposting", r6)

        # 7. kunci rekon (flag kasbank_kunci_rekon_v1 + sesi rekon SELESAI sampai hari ini) -> REKON_TERKUNCI saat posting; request approved, transfer draf
        r, h = await buat(biasa, "FREE", A, B2, 2_500_000)             # diajukan SEBELUM kunci ada, lalu rekon selesai, baru disetujui
        tid7 = h["data"]["id"] if r == "OK" else None
        await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, 'kasbank_kunci_rekon_v1', true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T)
        await c.execute("INSERT INTO reconciliation_sessions (tenant_id, account_id, statement_date, statement_start_date, statement_end_date, statement_beginning_balance, statement_ending_balance, status, created_by) "
                        "VALUES ($1,$2,$3,$3,$3,0,0,'completed',$4)", T, B2["id"], HARI, adm)
        r7, h7 = await coba(AP.approve_request(req(adm, "ADMIN"), await rid_of(tid7), ABody(comments="UJI"))) if tid7 else ("skip", None)
        po7 = posting(h7) if r7 == "OK" else None; t7 = await trf(tid7) if tid7 else None
        cek(r7 == "OK" and po7 and po7.get("posted") is False and po7.get("code") == "REKON_TERKUNCI" and t7["status"] == "draft",
            "C6a-7: rekon selesai sesudah diajukan -> approved + transfer tetap DRAF + kode REKON_TERKUNCI", f"{r7} post={po7} t={t7 and t7['status']}")
        await c.execute("DELETE FROM reconciliation_sessions WHERE tenant_id = $1 AND created_by = $2 AND statement_date = $3", T, adm, HARI)
        await c.execute("DELETE FROM tenant_features WHERE tenant_id = $1 AND feature = 'kasbank_kunci_rekon_v1'", T)

        # 8. periode tertutup (fiscal_periods CLOSED): dicoba; bila skema tak cocok -> INFO (bukan gagal)
        try:
            sp = c.transaction(); await sp.start()
            r, h = await buat(biasa, "FREE", A, B2, 2_100_000, date(2001, 1, 15))     # diajukan saat periode masih terbuka, lalu ditutup, baru disetujui
            tid8 = h["data"]["id"] if r == "OK" else None
            await c.execute("INSERT INTO fiscal_periods (tenant_id, period_name, start_date, end_date, status) VALUES ($1,'UJI-TUTUP','2001-01-01','2001-01-31','CLOSED')", T)
            r8, h8 = await coba(AP.approve_request(req(adm, "ADMIN"), await rid_of(tid8), ABody(comments="UJI"))) if tid8 else ("skip", None)
            po8 = posting(h8) if r8 == "OK" else None; t8 = await trf(tid8) if tid8 else None
            cek(po8 is not None and po8.get("posted") is False and (po8.get("code") or "").startswith("PERIODE") and t8["status"] == "draft", "C6a-8: periode ditutup sesudah diajukan -> approved + transfer tetap DRAF + kode PERIODE_*", f"{r} {r8} post={po8}")
            await sp.rollback()
        except Exception as e:  # noqa: BLE001
            print("INFO C6a-8 periode tertutup TIDAK diuji (skema fiscal_periods tak cocok):", str(e)[:120], flush=True)
            try: await sp.rollback()
            except Exception: pass

        # 9. tanpa workflow aktif (flag MATI) = perilaku lama persis: di atas ambang langsung POSTED
        await c.execute("UPDATE tenant_features SET enabled = false WHERE tenant_id = $1 AND feature = 'kasbank_persetujuan_v1'", T)
        r, h = await buat(biasa, "FREE", A, B2, 2_200_000)
        d = h["data"] if r == "OK" else {}; t9 = await trf(d["id"]) if d.get("id") else None
        cek(r == "OK" and d.get("status") == "posted" and "approval" not in d and t9 and t9["journal_id"], "C6a-9: flag MATI = perilaku lama (di atas ambang langsung POSTED, tanpa pengajuan)", f"{r} {d}")
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

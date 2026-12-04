"""UJI NYATA RUTE PENUH Kas&Bank C6b (persetujuan Uang Masuk/Keluar, migrasi V526 dijalankan DI DALAM transaksi uji -> ikut ROLLBACK) — 4 Des 2026.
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
        await c.execute(open("/app/backend/migrations/V526__bank_transaction_pending.sql").read())      # DDL di dalam transaksi uji (ROLLBACK)
        await isi(A, 500_000_000, "UJI-MODAL-A"); await isi(KAS, 5_000_000, "UJI-MODAL-KAS")
        for f in ("kasbank_persetujuan_v1", "kasbank_berulang_v1"):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)
        wf = await c.fetchval("INSERT INTO approval_workflows (tenant_id, name, document_type, min_amount, is_active) VALUES ($1,'UJI C6b','bank_transaction',1000000,true) RETURNING id", T)
        await c.execute("INSERT INTO approval_levels (workflow_id, level_order, name, approver_type, approver_user_id) VALUES ($1,1,'UJI','user',$2)", wf, adm)

        def mreq(arah, jumlah, ket): return MReq(direction=arah, amount=jumlah, transaction_date=HARI, description=ket, contra_account_id=str(modal))
        async def buat(uid, role, arah, jumlah, ket, rek=A):
            return await coba(BA.create_manual_transaction(req(uid, role), rek["id"], mreq(arah, jumlah, ket), Response()))
        async def nbt(): return await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1", T)
        async def nje(): return await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id = $1", T)
        async def tunda(pid): return await c.fetchrow("SELECT status, bank_transaction_id FROM bank_transaction_pending WHERE id = $1", uuid.UUID(str(pid)))

        # 1. di bawah ambang: perilaku lama persis (langsung posting)
        n0, j0, s0 = await nbt(), await nje(), await saldo(A)
        r, h = await buat(biasa, "FREE", "in", 5000, "UJI C6b bawah ambang")
        cek(r == "OK" and h["data"].get("journal_number") and "approval" not in h["data"] and await nbt() - n0 == 1 and await saldo(A) - s0 == 5000,
            "C6b-1: di bawah ambang = langsung POSTED + jurnal + saldo +5000 (perilaku lama)", f"{r} {str(h.get('data') if r == 'OK' else getattr(h, 'detail', h))[:120]}")

        # 2. di atas ambang: ditahan (tanpa jurnal / bank_transactions / saldo)
        n0, j0, s0 = await nbt(), await nje(), await saldo(A)
        r, h = await buat(biasa, "FREE", "in", 2_000_000, "UJI C6b atas ambang")
        d = h["data"] if r == "OK" else {}
        pid = d.get("id")
        tp = await tunda(pid) if pid else None
        cek(r == "OK" and d.get("status") == "menunggu_persetujuan" and (d.get("approval") or {}).get("status") == "pending" and tp and tp["status"] == "menunggu",
            "C6b-2: di atas ambang = ditahan, pengajuan pending, permintaan tersimpan 'menunggu'", f"{r} {d.get('status')} {d.get('approval')}")
        cek(await nbt() == n0 and await nje() == j0 and await saldo(A) == s0, "C6b-2: TANPA bank_transactions, TANPA jurnal, saldo tak bergerak", f"bt={await nbt() - n0} je={await nje() - j0} ds={await saldo(A) - s0}")
        rl, hl = await coba(BA.list_pending_transactions(req(biasa, "FREE"), A["id"], None))
        row = next((x for x in hl["data"] if x["id"] == str(pid)), None) if rl == "OK" else None
        cek(row and row["approval_status"] == "pending" and row["status"] == "menunggu" and row["amount"] == 2_000_000 and row["description"] == "UJI C6b atas ambang",
            "C6b-2: GET pending-transactions memuat permintaan + status persetujuan", f"{rl} {row}")

        # 3. PAGAR SATU PINTU: penulis lain (berulang) di atas ambang = 409; penulis langsung tanpa tanda lewat = 409
        sp = c.transaction(); await sp.start()
        try:
            pl = {"direction": "in", "amount": 2_000_000, "description": "UJI berulang besar", "contra_account_id": str(modal)}
            rb, hb = await coba(BR.buat(req(adm), BR.TemplatBaru(nama="UJI Besar C6b", bank_account_id=A["id"], payload=pl, frequency="monthly", interval_count=1, start_date=HARI)))
            t_ = hb["data"] if rb == "OK" else {}
            n0 = await nbt()
            rj, ej = await coba(BR.jalankan(req(adm), uuid.UUID(t_["id"]), BR.Jalankan(tanggal_jadwal=HARI))) if t_ else ("skip", None)
            cek(rj.startswith("409:TX_PERLU_PERSETUJUAN") and await nbt() == n0, "C6b-3: transaksi berulang di atas ambang = 409 TX_PERLU_PERSETUJUAN, tanpa transaksi (tak bisa melewati pagar)", f"{rj}")
        finally:
            await sp.rollback()
        sp = c.transaction(); await sp.start()
        try:
            body = mreq("in", 2_000_000, "UJI langsung"); rr_ = await KT.rencana_tx_manual(k, T, A["id"], body, pratinjau=False)
            rt, et = await coba(KT.tulis_tx_manual(k, {"tenant_id": T, "user_id": str(adm)}, A["id"], body, rr_))
            cek(rt.startswith("409:TX_PERLU_PERSETUJUAN"), "C6b-3: KT.tulis_tx_manual langsung (tanpa lewat_persetujuan) di atas ambang = 409", rt)
        finally:
            await sp.rollback()

        # 4. setuju sendiri ditolak (pembuat = penyetuju)
        r, h = await buat(adm, "ADMIN", "in", 3_000_000, "UJI C6b setuju sendiri")
        pid_s = h["data"]["id"] if r == "OK" else None
        rid_s = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(pid_s))) if pid_s else None
        r4, e4 = await coba(AP.approve_request(req(adm, "ADMIN"), rid_s, ABody(comments="sendiri")))
        tp4 = await tunda(pid_s)
        cek(r4.startswith("403:SETUJU_SENDIRI") and tp4["status"] == "menunggu", "C6b-4: pembuat tak bisa menyetujui permintaannya sendiri (403 SETUJU_SENDIRI), permintaan tetap menunggu", f"{r4}")
        rdis, edis = await coba(BA.discard_pending_transaction(req(adm, "ADMIN"), A["id"], uuid.UUID(str(pid_s))))
        cek(rdis.startswith("409:TX_MASIH_MENUNGGU"), "C6b-4: buang saat masih menunggu persetujuan ditolak (409 TX_MASIH_MENUNGGU)", rdis)

        # 5. penyetuju lain -> POSTED lewat penulis yang sama
        rid = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(pid)))
        r5, h5 = await coba(AP.approve_request(req(adm, "ADMIN"), rid, ABody(comments="UJI setuju")))
        tp = await tunda(pid)
        post = (h5.model_dump() if hasattr(h5, "model_dump") else h5).get("posting") if r5 == "OK" else None
        bt = await c.fetchrow("SELECT origin_type, amount, journal_id, status FROM bank_transactions WHERE id = $1", tp["bank_transaction_id"]) if tp and tp["bank_transaction_id"] else None
        cek(r5 == "OK" and tp["status"] == "diposting" and post and post.get("posted") is True and bt and bt["origin_type"] == "MANUAL" and D(bt["amount"]) == 2_000_000 and bt["journal_id"] and bt["status"] == "POSTED",
            "C6b-5: disetujui penyetuju lain -> permintaan 'diposting' + bank_transactions MANUAL POSTED 2.000.000 + jurnal", f"{r5} {tp and tp['status']} post={post} bt={bt}")
        cek(await saldo(A) - s0 == 2_000_000, "C6b-5: saldo rekening naik 2.000.000 hanya SESUDAH disetujui", f"ds={await saldo(A) - s0}")
        rdis, edis = await coba(BA.discard_pending_transaction(req(biasa, "FREE"), A["id"], uuid.UUID(str(pid))))
        cek(rdis.startswith("409:TX_TUNDA_SUDAH_SELESAI"), "C6b-5: permintaan yang sudah diposting tak bisa dibuang", rdis)

        # 6. posting otomatis GAGAL pagar (kas minus saat posting): approved, permintaan tetap menunggu, kode dicatat; posting ulang sesudah saldo cukup
        r, h = await buat(biasa, "FREE", "out", 3_000_000, "UJI C6b kas minus", rek=KAS)
        pid6 = h["data"]["id"] if r == "OK" else None
        cek(r == "OK" and pid6, "C6b-6: prasyarat: Uang Keluar kas 3.000.000 (saldo cukup saat diajukan) ditahan", f"{r} {str(getattr(h, 'detail', ''))[:100]}")
        sk = await saldo(KAS)
        await isi_keluar(KAS, int(sk) - 100_000, "UJI-KURAS-KAS")         # sisakan 100.000 < 3.000.000 (saldo kas bawaan kaos tak diketahui -> kuras sesuai saldo nyata)
        cek(await saldo(KAS) == 100_000, "C6b-6: prasyarat: saldo kas dikuras jadi 100.000", str(await saldo(KAS)))
        rid6 = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(pid6)))
        r6, h6 = await coba(AP.approve_request(req(adm, "ADMIN"), rid6, ABody(comments="UJI")))
        post6 = (h6.model_dump() if hasattr(h6, "model_dump") else h6).get("posting") if r6 == "OK" else None
        tp6 = await tunda(pid6); ar6 = await c.fetchrow("SELECT status, notes FROM approval_requests WHERE id = $1", rid6)
        cek(r6 == "OK" and post6 and post6.get("posted") is False and post6.get("code") == "KAS_MINUS" and tp6["status"] == "menunggu" and ar6["status"] == "approved" and "AUTO_POST_GAGAL:KAS_MINUS" in (ar6["notes"] or ""),
            "C6b-6: pagar gagal saat posting (KAS_MINUS) -> approved + permintaan tetap menunggu + kode di notes (tak hilang)", f"{r6} post={post6} tunda={tp6['status']} ar={ar6['status']}")
        rp1, ep1 = await coba(BA.post_pending_transaction(req(adm, "ADMIN"), KAS["id"], uuid.UUID(str(pid6))))
        cek(rp1.startswith("400:KAS_MINUS") or rp1.startswith("409:KAS_MINUS"), "C6b-6: posting ulang selagi saldo kurang = ditolak berkode KAS_MINUS", rp1)
        await isi(KAS, 10_000_000, "UJI-ISI-KAS2")
        rp2, hp2 = await coba(BA.post_pending_transaction(req(adm, "ADMIN"), KAS["id"], uuid.UUID(str(pid6))))
        tp6b = await tunda(pid6)
        cek(rp2 == "OK" and tp6b["status"] == "diposting" and tp6b["bank_transaction_id"], "C6b-6: posting ulang sesudah saldo cukup = POSTED", f"{rp2} {tp6b and tp6b['status']}")

        # 7. ditolak penyetuju: tak bisa diposting, boleh dibuang
        r, h = await buat(biasa, "FREE", "in", 4_000_000, "UJI C6b ditolak")
        pid7 = h["data"]["id"] if r == "OK" else None
        rid7 = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(pid7)))
        rr, er = await coba(AP.reject_request(req(adm, "ADMIN"), rid7, RBody(comments="UJI tolak")))
        n0 = await nbt()
        rp, ep = await coba(BA.post_pending_transaction(req(adm, "ADMIN"), A["id"], uuid.UUID(str(pid7))))
        cek(rr == "OK" and rp.startswith("409:PERSETUJUAN_DITOLAK") and await nbt() == n0, "C6b-7: ditolak -> posting ulang 409 PERSETUJUAN_DITOLAK, tanpa transaksi", f"{rr} {rp}")
        rdis, hdis = await coba(BA.discard_pending_transaction(req(biasa, "FREE"), A["id"], uuid.UUID(str(pid7))))
        cek(rdis == "OK" and (await tunda(pid7))["status"] == "dibuang", "C6b-7: ditolak lalu dibuang = status 'dibuang'", rdis)
        rl, hl = await coba(BA.list_pending_transactions(req(biasa, "FREE"), A["id"], "dibuang"))
        cek(rl == "OK" and any(x["id"] == str(pid7) for x in hl["data"]) and all(x["status"] == "dibuang" for x in hl["data"]), "C6b-7: GET ?status=dibuang menyaring", f"{rl}")

        # 8. flag MATI: perilaku lama persis walau di atas ambang
        await c.execute("UPDATE tenant_features SET enabled = false WHERE tenant_id = $1 AND feature = 'kasbank_persetujuan_v1'", T)
        n0 = await nbt()
        r, h = await buat(biasa, "FREE", "in", 2_500_000, "UJI C6b flag mati")
        cek(r == "OK" and "approval" not in h["data"] and await nbt() - n0 == 1, "C6b-8: flag MATI = langsung POSTED walau di atas ambang (perilaku lama persis)", f"{r}")
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0: jumlah baris kaos sama sebelum dan sesudah", f"{awal} -> {akhir}")
    cek(await c.fetchval("SELECT to_regclass('bank_transaction_pending')") is None, "NET 0: tabel V526 tidak tersisa (DDL ikut ROLLBACK)")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

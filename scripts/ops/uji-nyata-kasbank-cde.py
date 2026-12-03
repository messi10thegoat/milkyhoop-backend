"""UJI NYATA RUTE PENUH Kas&Bank C6a (persetujuan Transfer) + C5 (transaksi berulang) + C4 (setoran bank) — 4 Des 2026.
Tenant uji kaos-biru-konveksi, kode LIVE (/app/backend = main server), handler rute dipanggil langsung terhadap PG NYATA. SATU transaksi luar SELALU di-ROLLBACK
(flag, workflow, akun, jurnal, transaksi semua ikut batal; get_pool tertambal pada satu koneksi, tiap skenario savepoint) -> NET 0 tanpa menyalakan flag di DB.
Sisa yang TIDAK terbukti di sini: dua klik BERSAMAAN (satu koneksi = berurutan); itu dicakup tes unit (urutan) + kunci penasihat."""
import asyncio, json, os, sys, uuid
from datetime import date
sys.path.insert(0, "/app/backend/api_gateway"); os.environ.setdefault("OPENAI_API_KEY", "x")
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
    from app.routers import approvals as AP, bank_deposits as BD, bank_recurring as BR, bank_transfers as BT
    for m in (AP, BD, BR, BT):
        m.get_pool = gp
    from app.schemas.bank_transfers import CreateBankTransferRequest as TReq
    from app.schemas.approvals import ApproveRequestBody as ABody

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
        await isi(A, 500_000_000, "UJI-MODAL-A")
        for f in ("kasbank_persetujuan_v1", "kasbank_berulang_v1", "kasbank_setor_v1", "kasbank_multibaris_v1"):
            await c.execute("INSERT INTO tenant_features (tenant_id, feature, enabled) VALUES ($1, $2, true) ON CONFLICT (tenant_id, feature) DO UPDATE SET enabled = true", T, f)

        # ------------------------------------------------------------ C6a persetujuan Transfer
        wf = await c.fetchval("INSERT INTO approval_workflows (tenant_id, name, document_type, min_amount, is_active) VALUES ($1,'UJI C6a','bank_transfer',1000,true) RETURNING id", T)
        await c.execute("INSERT INTO approval_levels (workflow_id, level_order, name, approver_type, approver_user_id) VALUES ($1,1,'UJI','user',$2)", wf, adm)
        sp = c.transaction(); await sp.start()
        try:
            body = TReq(from_bank_id=str(A["id"]), to_bank_id=str(B2["id"]), amount=5000, transfer_date=HARI, notes="UJI C6a", auto_post=True)
            r, h = await coba(BT.create_bank_transfer(req(biasa, "FREE"), body, Response()))
            d = h["data"] if r == "OK" and isinstance(h, dict) else (h.model_dump()["data"] if r == "OK" else {})
            tid = d.get("id")
            if not tid:
                raise SystemExit("C6a: transfer tak terbuat, skenario berhenti: " + str(r) + str(getattr(h, "detail", h))[:200])
            st = await c.fetchval("SELECT status FROM bank_transfers WHERE id = $1", uuid.UUID(str(tid))) if tid else None
            cek(r == "OK" and st == "draft" and (d.get("approval") or {}).get("status") == "pending", "C6a: buat auto_post di atas ambang = draf + approval pending", f"{r} st={st} appr={d.get('approval')}")
            s0 = await saldo(A)
            r, e = await coba(BT.post_bank_transfer(req(biasa, "FREE"), uuid.UUID(str(tid)), Response()))
            cek(r.startswith("409") or r.startswith("400") or r.startswith("403"), "C6a: posting langsung sebelum disetujui DITOLAK", r)
            rid = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", uuid.UUID(str(tid)))
            r, e = await coba(AP.approve_request(req(biasa, "FREE"), rid, ABody(comments="sendiri")))
            cek(r.startswith("403"), "C6a: pembuat (bukan penyetuju) tak bisa menyetujui", r)
            r, e = await coba(AP.approve_request(req(adm, "ADMIN"), rid, ABody(comments="UJI setuju")))
            st2 = await c.fetchval("SELECT status FROM bank_transfers WHERE id = $1", uuid.UUID(str(tid)))
            ar_st = await c.fetchval("SELECT status FROM approval_requests WHERE id = $1", rid)
            je = await c.fetchval("SELECT count(*) FROM journal_entries WHERE tenant_id = $1 AND source_id = $2", T, str(tid))
            s1 = await saldo(A)
            cek(r == "OK" and st2 == "posted" and ar_st == "approved" and je >= 1 and s0 - s1 == 5000, "C6a: penyetuju lain setuju -> transfer POSTED + jurnal + saldo turun 5000", f"{r} st={st2} ar={ar_st} je={je} dsaldo={s0 - s1}")
            # di bawah ambang: perilaku lama (langsung posting)
            await c.execute("UPDATE approval_workflows SET min_amount = 1000000 WHERE id = $1", wf)
            body2 = TReq(from_bank_id=str(A["id"]), to_bank_id=str(B2["id"]), amount=3000, transfer_date=HARI, notes="UJI C6a bawah", auto_post=True)
            r, h = await coba(BT.create_bank_transfer(req(biasa, "FREE"), body2, Response()))
            d2 = (h["data"] if isinstance(h, dict) else h.model_dump()["data"]) if r == "OK" else {}
            st3 = await c.fetchval("SELECT status FROM bank_transfers WHERE id = $1", uuid.UUID(str(d2.get("id")))) if d2.get("id") else None
            cek(r == "OK" and st3 == "posted" and not d2.get("approval"), "C6a: di bawah ambang = langsung posted tanpa persetujuan", f"{r} st={st3}")
        finally:
            await sp.rollback()
        # C6a: persetujuan terakhir tetapi pagar gagal saat posting (saldo habis) dan nilai berubah (gugur)
        await c.execute("UPDATE approval_workflows SET min_amount = 1000 WHERE id = $1", wf)
        for skenario in ("saldo", "nilai"):
            sp = c.transaction(); await sp.start()
            try:
                b3 = TReq(from_bank_id=str(A["id"]), to_bank_id=str(B2["id"]), amount=5000, transfer_date=HARI, notes="UJI C6a " + skenario, auto_post=True)
                r, h = await coba(BT.create_bank_transfer(req(biasa, "FREE"), b3, Response()))
                d3 = (h["data"] if isinstance(h, dict) else h.model_dump()["data"]) if r == "OK" else {}
                t3 = uuid.UUID(str(d3["id"]))
                rid = await c.fetchval("SELECT id FROM approval_requests WHERE document_id = $1 ORDER BY requested_at DESC LIMIT 1", t3)
                if skenario == "saldo":
                    await isi_keluar(A, 2_000_000_000, "UJI-HABIS")
                else:
                    await c.execute("UPDATE bank_transfers SET amount = 9000 WHERE id = $1", t3)
                r, h = await coba(AP.approve_request(req(adm, "ADMIN"), rid, ABody(comments="UJI")))
                st = await c.fetchval("SELECT status FROM bank_transfers WHERE id = $1", t3)
                ar_st = await c.fetchval("SELECT status FROM approval_requests WHERE id = $1", rid)
                nt = await c.fetchval("SELECT notes FROM approval_requests WHERE id = $1", rid)
                cek(r == "OK" and st == "draft" and ar_st in ("approved", "cancelled"), f"C6a: {skenario}: pagar/nilai gagal saat posting -> transfer tetap draf (tak hilang)", f"{r} transfer={st} request={ar_st} notes={str(nt)[:90]}")
            finally:
                await sp.rollback()

        # ------------------------------------------------------------ C5 berulang
        sp = c.transaction(); await sp.start()
        try:
            payload = {"direction": "in", "amount": 7000, "description": "UJI Sewa bulanan", "contra_account_id": str(modal)}
            r, h = await coba(BR.buat(req(adm), BR.TemplatBaru(nama="UJI Sewa", bank_account_id=A["id"], payload=payload, frequency="monthly", interval_count=1, start_date=HARI)))
            tpl = h["data"] if r == "OK" else {}
            cek(r == "OK" and tpl.get("next_date") == HARI.isoformat(), "C5: buat templat", r)
            r, h = await coba(BR.jatuh_tempo(req(adm)))
            cek(r == "OK" and any(x["id"] == tpl.get("id") for x in h["data"]), "C5: /due memuat templat jatuh tempo", r)
            it = next((x for x in h["data"] if x["id"] == tpl.get("id")), {}) if r == "OK" else {}
            cek(it.get("bank_account_name") == "BCA Operasional" and it.get("contra_account_name") == "Modal Pemilik" and it.get("amount") == 7000 and it.get("amount_text") == "7.000"
                and it.get("frekuensi_text") == "Setiap bulan" and it.get("next_date_text") and h.get("count", 0) >= 1 and h.get("total_text"), "C5: teks tampil server di /due (nama, amount_text, frekuensi_text, next_date_text, count, total_text)", f"{it} count={h.get('count') if r == 'OK' else ''} total={h.get('total_text') if r == 'OK' else ''}")
            rl, hl = await coba(BR.daftar(req(adm)))
            cek(rl == "OK" and any(x["id"] == tpl.get("id") and x["amount_text"] == "7.000" for x in hl["data"]), "C5: daftar templat memuat teks tampil", rl)
            n0, s0 = await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1 AND description = 'UJI Sewa bulanan'", T), await saldo(A)
            r, h = await coba(BR.jalankan(req(adm), uuid.UUID(tpl["id"]), BR.Jalankan(tanggal_jadwal=HARI)))
            n1, s1 = await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1 AND description = 'UJI Sewa bulanan'", T), await saldo(A)
            cek(r == "OK" and n1 - n0 == 1 and s1 - s0 == 7000 and h["data"]["jumlah_dibuat"] == 1, "C5: generate = 1 transaksi + saldo +7000 + jadwal maju", f"{r} n={n1 - n0} ds={s1 - s0} {h['data'] if r == 'OK' else ''}")
            r2, e = await coba(BR.jalankan(req(adm), uuid.UUID(tpl["id"]), BR.Jalankan(tanggal_jadwal=HARI)))
            n2 = await c.fetchval("SELECT count(*) FROM bank_transactions WHERE tenant_id = $1 AND description = 'UJI Sewa bulanan'", T)
            cek(r2.startswith("409:BERULANG_SUDAH_DIBUAT") and n2 == n1, "C5: klik ganda (tanggal_jadwal basi) = 409 dan tetap 1 transaksi", f"{r2} n={n2 - n0}")
            r3, _ = await coba(BR.jeda(req(adm), uuid.UUID(tpl["id"])))
            nd = (await c.fetchval("SELECT next_date FROM recurring_bank_templates WHERE id = $1", uuid.UUID(tpl["id"])))
            r4, _ = await coba(BR.jalankan(req(adm), uuid.UUID(tpl["id"]), BR.Jalankan(tanggal_jadwal=nd)))
            cek(r3 == "OK" and r4.startswith("409:BERULANG_TIDAK_AKTIF"), "C5: dijeda -> generate ditolak", f"{r3} {r4}")
            # pagar penulis: Uang Keluar kas melebihi saldo -> KAS_MINUS, jadwal tak maju
            p2 = {"direction": "out", "amount": 10 ** 12, "description": "UJI keluar besar", "contra_account_id": str(modal)}
            r, h = await coba(BR.buat(req(adm), BR.TemplatBaru(nama="UJI Besar", bank_account_id=KAS["id"], payload=p2, frequency="weekly", interval_count=1, start_date=HARI)))
            t2 = h["data"] if r == "OK" else {}
            r5, e = await coba(BR.jalankan(req(adm), uuid.UUID(t2["id"]), BR.Jalankan(tanggal_jadwal=HARI))) if t2 else ("skip", None)
            nd2 = await c.fetchval("SELECT next_date FROM recurring_bank_templates WHERE id = $1", uuid.UUID(t2["id"])) if t2 else None
            cek(r5.startswith("400:KAS_MINUS") and nd2 == HARI, "C5: pagar penulis Uang Keluar (KAS_MINUS) menolak dan jadwal tak maju", f"{r5} next={nd2}")
        finally:
            await sp.rollback()

        # ------------------------------------------------------------ C4 setoran
        sp = c.transaction(); await sp.start()
        try:
            pen = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance) VALUES ($1,'UJI-1-DBD','UJI Dana Belum Disetor','ASSET','DEBIT') RETURNING id", T)

            async def terima(jumlah, nomor):
                jid = uuid.uuid4()
                await c.execute("INSERT INTO journal_entries (id, tenant_id, journal_number, journal_date, description, source_type, source_id, status, total_debit, total_credit) "
                                "VALUES ($1,$2,$3,$4,'UJI penerimaan','RECEIVE_PAYMENT',$5,'DRAFT',$6,$6)", jid, T, nomor, HARI, str(uuid.uuid4()), jumlah)
                await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,1,$3,$4,0,'UJI')", uuid.uuid4(), jid, pen, jumlah)
                await c.execute("INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,2,$3,0,$4,'UJI')", uuid.uuid4(), jid, modal, jumlah)
                await c.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)
            await terima(300000, "UJI-RCV-1"); await terima(200000, "UJI-RCV-2")
            r, h = await coba(BD.menunggu(req(adm), pen))
            items = [uuid.UUID(x["id"]) for x in h["data"]] if r == "OK" else []
            cek(r == "OK" and h["total"] == 500000 and len(items) == 2, "C4: /pending = 2 penerimaan Rp 500.000", f"{r} {h.get('total') if r == 'OK' else ''}")
            r, h = await coba(BD.akun_penampung(req(adm)))
            mine = next((x for x in h["data"] if x["id"] == str(pen)), None) if r == "OK" else None
            ids_sah = {x["id"] for x in h["data"]} if r == "OK" else set()
            cek(mine is not None and mine["total"] == 500000 and mine["jumlah_item"] == 2 and mine["total_text"] == "500.000" and str(A["coa_id"]) not in ids_sah and str(modal) not in ids_sah,
                "C4: /clearing-accounts memuat penampung dengan total tertahan 500.000 (2 item); rekening bank dan akun EQUITY tak ada", f"{r} {mine}")
            sb = BD.SetorBaru(bank_account_id=A["id"], clearing_account_id=pen, deposit_date=HARI, item_ids=items, memo="UJI setoran")
            r, h = await coba(BD.pratinjau(req(adm), sb))
            cek(r == "OK" and h["data"]["ok"] is True, "C4: preview ok (read only)", f"{r} {h['data'].get('blocks') if r == 'OK' else ''}")
            s0 = await saldo(A)
            r, h = await coba(BD.buat(req(adm), sb))
            sid = uuid.UUID(h["data"]["id"]) if r == "OK" else None
            s1 = await saldo(A)
            dr = await c.fetchval("SELECT COALESCE(SUM(jl.debit),0) FROM journal_lines jl JOIN bank_transactions bt ON bt.journal_id = jl.journal_id WHERE bt.id = $1 AND jl.account_id = $2",
                                  uuid.UUID(h["data"]["bank_transaction_id"]), A["coa_id"]) if r == "OK" else None
            sm = await c.fetchval("SELECT COALESCE(SUM(amount),0) FROM bank_deposit_items WHERE batch_id = $1", sid) if sid else None
            cek(r == "OK" and s1 - s0 == 500000 and dr == 500000 and sm == 500000, "C4: setoran: saldo bank +500000, Dr Bank = Σ item = 500000", f"{r} ds={s1 - s0} dr={dr} sum={sm}")
            r, _ = await coba(BD.menunggu(req(adm), pen))
            r2, e = await coba(BD.buat(req(adm), sb))
            cek(r2.startswith("409:SETORAN_ITEM_TIDAK_TERSEDIA"), "C4: setoran ulang penerimaan yang sama = 409", r2)
            r3, h3 = await coba(BD.menunggu(req(adm), pen))
            cek(r3 == "OK" and h3["total"] == 0, "C4: /pending kosong sesudah disetor", f"{r3}")
            r4, h4 = await coba(BD.batal(req(adm), sid, BD.BatalSetor(reason="UJI batal")))
            s2 = await saldo(A)
            r5, h5 = await coba(BD.menunggu(req(adm), pen))
            cek(r4 == "OK" and s2 == s0 and r5 == "OK" and h5["total"] == 500000, "C4: void setoran: saldo kembali + penerimaan menunggu lagi", f"{r4} ds={s2 - s0} total={h5.get('total') if r5 == 'OK' else r5}")
            r6, h6 = await coba(BD.buat(req(adm), sb))
            cek(r6 == "OK", "C4: disetor ulang setelah void", r6)
            rd, hd = await coba(BD.daftar(req(adm), limit=5, offset=0))
            row = hd["data"][0] if rd == "OK" and hd["data"] else {}
            cek(rd == "OK" and row.get("bank_nama") == "BCA Operasional" and row.get("penampung_nama") == "UJI Dana Belum Disetor" and row.get("jumlah_item") == 2 and row.get("total_text") == "500.000" and hd["total"] >= 2,
                "C4: daftar setoran: nama rekening + nama penampung + jumlah_item + total_text + paginasi (total)", f"{rd} {row} total={hd.get('total') if rd == 'OK' else ''}")
            for nama, akun, harap in (("bank", A["coa_id"], "PENAMPUNG_AKUN_BANK"), ("modal(EQUITY)", modal, "PENAMPUNG_BUKAN_ASET")):
                rr, ee = await coba(BD.buat(req(adm), BD.SetorBaru(bank_account_id=B2["id"], clearing_account_id=akun, deposit_date=HARI, item_ids=items)))
                cek(rr.startswith("400:" + harap), f"C4: penampung {nama} ditolak", rr)
        finally:
            await sp.rollback()

        # ------------------------------------------------------------ C4b Terima Pembayaran ke id CoA penampung (putusan MASTER 4 Des: (b))
        from app.routers import receive_payments as RP
        from app.schemas.receive_payments import CreateReceivePaymentRequest as RReq, ReceivePaymentPreviewRequest as RPrev, AllocationInput as RAlloc
        RP.get_pool = gp
        sp = c.transaction(); await sp.start()
        try:
            pen = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance) VALUES ($1,'UJI-1-DBD2','UJI Dana Belum Disetor B','ASSET','DEBIT') RETURNING id", T)
            hdr = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance, is_header) VALUES ($1,'UJI-1-HDR','UJI Induk Aset','ASSET','DEBIT',true) RETURNING id", T)
            non = await c.fetchval("INSERT INTO chart_of_accounts (tenant_id, account_code, name, account_type, normal_balance) VALUES ($1,'UJI-1-PRS','UJI Persediaan Lain','ASSET','DEBIT') RETURNING id", T)
            fak = None
            for r_ in await c.fetch("SELECT id, customer_id FROM sales_invoices WHERE tenant_id = $1 AND status = 'posted' ORDER BY created_at DESC LIMIT 40", T):
                sisa = await RP.get_invoice_remaining_from_journal(k, T, r_["id"])
                if sisa >= 5000:
                    fak = (r_["id"], str(r_["customer_id"]), sisa)
                    break
            cek(fak is not None, "C4b: prasyarat: ada faktur posted dengan sisa >= 5.000", str(fak))

            def rq(akun, jumlah, **kw):
                return RReq(customer_id=fak[1], payment_date=HARI, bank_account_id=str(akun), total_amount=D(jumlah),
                            allocations=[RAlloc(invoice_id=str(fak[0]), amount_applied=D(jumlah))], **kw)
            sisa0 = fak[2]
            # flag MATI: perilaku lama persis (akun aset apa pun lolos) -> tiket terpisah, TIDAK diubah
            await c.execute("UPDATE tenant_features SET enabled = false WHERE tenant_id = $1 AND feature = 'kasbank_setor_v1'", T)
            r0, h0 = await coba(RP.create_receive_payment(req(adm), rq(non, 1000)))
            cek(r0 == "OK", "C4b: flag setor MATI = akun aset non-rekening lolos persis seperti dulu (celah lama, tiket terpisah)", r0)
            await c.execute("UPDATE tenant_features SET enabled = true WHERE tenant_id = $1 AND feature = 'kasbank_setor_v1'", T)
            for nama, akun, harap in (("header", hdr, "PENAMPUNG_HEADER"), ("INVENTORY-like non aktif", None, None)):
                if akun is None:
                    await c.execute("UPDATE chart_of_accounts SET is_active = false WHERE id = $1", non)
                    akun, harap, nama = non, "PENAMPUNG_NONAKTIF", "nonaktif"
                    ia = await c.fetchval("SELECT is_active FROM chart_of_accounts WHERE id = $1", non)
                    cek(ia is False, "C4b: prasyarat: akun uji benar-benar nonaktif", str(ia))
                rr, ee = await coba(RP.create_receive_payment(req(adm), rq(akun, 1100)))     # nominal beda: hindari replay idempotensi
                cek(rr.startswith("400:" + harap), f"C4b: flag NYALA: penerimaan ke akun {nama} ditolak berkode", rr)
            rp_, ep_ = await coba(RP.preview_create_receive_payment(req(adm), RPrev(customer_id=fak[1], payment_date=HARI, bank_account_id=str(hdr), total_amount=D(1000),
                                                                                      allocations=[RAlloc(invoice_id=str(fak[0]), amount_applied=D(1000))])))
            bl = (ep_ if isinstance(ep_, dict) else {}).get("data", {}).get("blocks", []) if rp_ == "OK" else []
            cek(rp_ == "OK" and not ep_["data"]["can_proceed"] and any("induk" in (b_.get("message") or "") or b_.get("code") == "PENAMPUNG_HEADER" for b_ in bl),
                "C4b: preview Terima Pembayaran memakai pagar yang sama (blok, tak bisa lanjut)", f"{rp_} {bl}")
            sa0 = await saldo(A)
            r1, h1 = await coba(RP.create_receive_payment(req(adm), rq(pen, 3000)))
            dd = ((h1.get("data") if isinstance(h1, dict) else h1.data) or {}) if r1 == "OK" else {}
            rid = dd.get("id") or dd.get("receive_payment_id") or dd.get("payment_id")
            cek(r1 == "OK" and rid, "C4b: flag NYALA: Terima Pembayaran ke id CoA penampung sah = OK", r1 if r1 != "OK" else f"id={rid} metode={dd.get('payment_method')} kunci={sorted(dd)[:14]}")
            cek(dd.get("payment_method") == "cash", "C4b: metode bayar bawaan penampung (flag nyala) = cash (Tunai)", str(dd.get("payment_method")))
            d0 = ((h0.get("data") if isinstance(h0, dict) else h0.data) or {}) if r0 == "OK" else {}
            cek(d0.get("payment_method") == "bank_transfer", "C4b: flag MATI = metode bawaan lama persis (bank_transfer)", str(d0.get("payment_method")))
            r1b, h1b = await coba(RP.create_receive_payment(req(adm), rq(pen, 500, payment_method="e_wallet")))
            d1b = ((h1b.get("data") if isinstance(h1b, dict) else h1b.data) or {}) if r1b == "OK" else {}
            cek(r1b == "OK" and d1b.get("payment_method") == "e_wallet", "C4b: klien boleh override metode (e_wallet) ke penampung", f"{r1b} {d1b.get('payment_method')}")
            jr = await c.fetch("SELECT jl.debit, jl.credit, coa.id AS aid, coa.account_type FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id JOIN chart_of_accounts coa ON coa.id = jl.account_id "
                               "WHERE je.tenant_id = $1 AND je.source_type = 'RECEIVE_PAYMENT' AND je.source_id = $2 AND je.status = 'POSTED'", T, str(rid)) if rid else []
            dr_pen = sum(x["debit"] for x in jr if x["aid"] == pen); cr_ar = sum(x["credit"] for x in jr if x["account_type"] == "RECEIVABLE")
            cek(dr_pen == 3000 and cr_ar == 3000, "C4b: jurnal = Dr penampung 3.000 / Cr Piutang 3.000", f"dr_pen={dr_pen} cr_ar={cr_ar} baris={len(jr)}")
            sisa1 = await RP.get_invoice_remaining_from_journal(k, T, fak[0])
            cek(sisa0 - sisa1 == 4500, "C4b: sisa piutang faktur turun = penerimaan (1.000 flag-mati + 3.000 + 500)", f"{sisa0} -> {sisa1}")
            rpd, hpd = await coba(BD.menunggu(req(adm), pen))
            items = [uuid.UUID(x["id"]) for x in hpd["data"]] if rpd == "OK" else []
            cek(rpd == "OK" and hpd["total"] == 3500 and len(items) == 2, "C4b: dua penerimaan itu muncul di /pending penampung (Rp 3.500)", f"{rpd} {hpd.get('total') if rpd == 'OK' else ''}")
            await isi(A, 10_000_000, "UJI-MODAL-C4B")
            sa1 = await saldo(A)
            rs, hs = await coba(BD.buat(req(adm), BD.SetorBaru(bank_account_id=A["id"], clearing_account_id=pen, deposit_date=HARI, item_ids=items, memo="UJI setoran C4b")))
            sa2 = await saldo(A)
            sisa2 = await RP.get_invoice_remaining_from_journal(k, T, fak[0])
            cek(rs == "OK" and sa2 - sa1 == 3500 and sisa2 == sisa1, "C4b: setoran: saldo bank +3.500 dan sisa piutang faktur TIDAK berubah oleh setoran", f"{rs} dsaldo={sa2 - sa1} sisa {sisa1} -> {sisa2}")
            rpe, hpe = await coba(BD.menunggu(req(adm), pen))
            cek(rpe == "OK" and hpe["total"] == 0, "C4b: /pending penampung kosong sesudah disetor", f"{rpe}")
        finally:
            await sp.rollback()
    finally:
        await tx.rollback()
    akhir = await hitung()
    cek(akhir == awal, "NET 0: jumlah baris kaos sama sebelum dan sesudah", f"{awal} -> {akhir}")
    await c.close()
    print("HASIL:", "LULUS" if not gagal else f"GAGAL {gagal}")
    sys.exit(1 if gagal else 0)

asyncio.run(main())

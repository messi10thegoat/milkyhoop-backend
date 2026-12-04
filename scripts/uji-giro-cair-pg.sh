#!/usr/bin/env bash
# B1b CAIRKAN + TOLAK + B1c GIRO KELUAR + B1d-a/B1d-b TOLAK SESUDAH CAIR end-to-end di Postgres SEKALI-PAKAI (skema prod pg_dump -s, NOL data prod) lewat kode gateway asli.
# Pemakaian di server: bash scripts/uji-giro-cair-pg.sh [pohon]. Lulus = "GIRO CAIR UJI: LULUS", rc 0.
set -e
W=${1:-$(cd "$(dirname "$0")/.." && pwd)}; SRC=milkyhoop-dev-postgres-1; IMG=$(docker inspect -f '{{.Config.Image}}' $SRC)
DB=$(docker exec $SRC sh -c 'echo ${POSTGRES_DB:-milkydb}'); U=$(docker exec $SRC sh -c 'echo ${POSTGRES_USER:-postgres}')
NET=milkyhoop_dev_network; GW=milkyhoop-dev-api_gateway:latest
docker rm -f girocpg >/dev/null 2>&1 || true
docker run -d --rm --name girocpg --network $NET --memory 700m -e POSTGRES_PASSWORD=x $IMG >/dev/null
trap 'docker rm -f girocpg >/dev/null 2>&1' EXIT
for i in $(seq 60); do docker exec girocpg psql -h localhost -U postgres -c 'select 1' >/dev/null 2>&1 && break; sleep 1; done
docker exec $SRC pg_dump -U "$U" -d "$DB" --schema-only --no-owner --no-privileges | docker exec -i girocpg psql -U postgres -q -o /dev/null 2>/dev/null || true
docker exec $SRC pg_dump -U "$U" -d "$DB" --data-only -t journal_source_types | docker exec -i girocpg psql -U postgres -q -o /dev/null  # referensi (bukan data tenant)
docker exec -i girocpg psql -U postgres -v ON_ERROR_STOP=1 -qAt <<'S'
DO $$ DECLARE r record; BEGIN
  FOR r IN SELECT conrelid::regclass t, conname FROM pg_constraint WHERE contype='f' AND confrelid IN ('"Tenant"'::regclass, '"User"'::regclass) LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.t, r.conname); END LOOP; END $$;
S
docker run --rm -i --network $NET -e PGURL=postgresql://postgres:x@girocpg:5432/postgres -v $W/backend:/app/backend:ro -w /app/backend/api_gateway $GW python - <<'PY'
import asyncio, os, uuid, sys
from datetime import date
from decimal import Decimal
import asyncpg
sys.path.insert(0, "/app/backend/api_gateway")
from app.services import giro_aksi as GA
from app.routers.cheques import create_journal_entry
from app.services.bank_sync import create_bank_transaction_for_journal
T = "tuji"
UID = uuid.uuid4()
async def main():
    c = await asyncpg.connect(os.environ["PGURL"])
    async def coa(code, name, typ, nb):
        return await c.fetchval("""INSERT INTO chart_of_accounts(tenant_id,account_code,name,account_type,normal_balance,level,is_header,is_active)
                                   VALUES($1,$2,$3,$4,$5,2,false,true) RETURNING id""", T, code, name, typ, nb)
    await c.execute("INSERT INTO chart_of_accounts(tenant_id,account_code,name,account_type,normal_balance,level,is_header,is_active) VALUES($1,'1-10000','Aset Lancar','ASSET','DEBIT',1,true,true)", T)
    await c.execute("INSERT INTO fiscal_periods(tenant_id,period_name,start_date,end_date) VALUES($1,'Des 2026',$2,$3)", T, date(2026,12,1), date(2026,12,31))
    bca = await coa("1-10201", "BCA", "ASSET", "DEBIT")
    giro = await c.fetchval("SELECT pastikan_akun_giro($1,'CHEQUE_RECEIVABLE')", T)
    ba = await c.fetchval("""INSERT INTO bank_accounts(tenant_id,account_name,coa_id,is_active,created_by) VALUES($1,'BCA',$2,true,$3) RETURNING id""", T, bca, UID)
    rp = uuid.uuid4(); jr = uuid.uuid4()
    await c.execute("""INSERT INTO receive_payments(id,tenant_id,payment_number,customer_name,payment_date,payment_method,bank_account_id,total_amount,status,journal_id,bank_account_name)
                       VALUES($1,$2,'RCV-U1','Toko',$3,'giro',$4,20000,'posted',$5,'Giro Diterima')""", rp, T, date(2026,12,3), giro, jr)
    ch = await c.fetchval("""INSERT INTO cheques(tenant_id,cheque_number,cheque_date,cheque_type,amount,party_name,status,received_date,reference_type,reference_id,reference_number)
                             VALUES($1,'UJI-GR-001',$2,'received',20000,'Toko','pending',$3,'payment_receipt',$4,'RCV-U1') RETURNING id""",
                          T, date(2026,12,20), date(2026,12,3), rp)
    ctx = {"tenant_id": T, "user_id": str(UID)}
    async with c.transaction():
        r = await GA.rencana_cair(c, ctx, ch, ba, date(2026,12,3), kunci=True)
        assert not r["blocks"], r["blocks"]
        d = await GA.tulis_cair(c, ctx, r, create_journal_entry, create_bank_transaction_for_journal)
    st = await c.fetchrow("SELECT status, clear_journal_id FROM cheques WHERE id=$1", ch)
    je = await c.fetchrow("SELECT status, source_type, total_debit FROM journal_entries WHERE id=$1", st["clear_journal_id"])
    ln = await c.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id=$1 ORDER BY line_number", st["clear_journal_id"])
    bt = await c.fetchrow("SELECT amount, bank_account_id FROM bank_transactions WHERE journal_id=$1", st["clear_journal_id"])
    assert st["status"] == "cleared" and je["status"] == "POSTED" and je["source_type"] == "CHEQUE_DEPOSIT", (st, je)
    assert [(l["account_id"], l["debit"], l["credit"]) for l in ln] == [(bca, Decimal("20000"), 0), (giro, 0, Decimal("20000"))], ln
    assert bt and bt["amount"] == Decimal("20000") and bt["bank_account_id"] == ba, bt
    print("cair:", d)
    # Giro r2: riwayat pembuatan (ditulis aplikasi) + tolak tanpa status antara (pemicu V058 nyata)
    from types import SimpleNamespace as NS
    from app.services.giro_penerimaan import catat_lembar_giro
    from app.schemas.receive_payments import GiroPenerimaanInput
    body = NS(giro=GiroPenerimaanInput(nomor="UJI-GR-003", tanggal_jatuh_tempo=date(2026,12,20), bank="BCA"), total_amount=Decimal("5000"),
              customer_id=None, customer_name="Toko", payment_date=date(2026,12,3), notes=None)
    cid = await catat_lembar_giro(c, ctx, body, rp, "RCV-U1", st["clear_journal_id"])  # jurnal nyata apa pun (FK)
    lembar = await c.fetchrow("SELECT * FROM cheques WHERE id=$1", uuid.UUID(cid))
    async with c.transaction():
        await GA.tandai_tolak(c, lembar, "Dana kurang", date(2026,12,4), None)
    h = [(x["old_status"], x["new_status"]) for x in await c.fetch("SELECT old_status,new_status FROM cheque_status_history WHERE cheque_id=$1 ORDER BY changed_at, (old_status IS NOT NULL)", uuid.UUID(cid))]
    assert h == [(None, "pending"), ("pending", "bounced")], h
    print("riwayat:", h)
    # B1c GIRO KELUAR: Dr Hutang / Cr Giro Diberikan saat diberikan (tanpa mutasi bank) -> cair Dr Giro Diberikan / Cr Bank (−)
    from types import SimpleNamespace as NS2
    from app.routers.bill_payments import create_bill_payment_journal
    from app.services import giro_keluar as GK
    from app.schemas.bill_payments import GiroKeluarInput
    hut = await coa("2-10100", "Hutang Usaha", "PAYABLE", "CREDIT")
    await c.execute("INSERT INTO chart_of_accounts(tenant_id,account_code,name,account_type,normal_balance,level,is_header,is_active) VALUES($1,'2-10000','Liabilitas Jangka Pendek','LIABILITY','CREDIT',1,true,true)", T)
    await c.execute("INSERT INTO account_roles(tenant_id,role_key,account_id) VALUES($1,'AP_TRADE',$2)", T, hut)
    await c.execute("INSERT INTO tenant_features(tenant_id,feature) VALUES($1,$2)", T, GK.FLAG)
    pk = NS2(source_type="cash", save_as_draft=False, discount_amount=0, bank_fee_amount=0, pph_amount=0, pph_tax_code_id=None,
             giro=GiroKeluarInput(nomor="UJI-GK-001", tanggal_jatuh_tempo=date(2026,12,20), bank="BCA"), total_amount=Decimal("5000"),
             vendor_id=None, payment_date=date(2026,12,3), notes=None)
    bp = uuid.uuid4()
    async with c.transaction():
        g = await GK.periksa_giro_keluar(c, T, pk, tulis=True)
        await c.execute("""INSERT INTO bill_payments_v2(id,tenant_id,payment_number,vendor_name,payment_date,payment_method,total_amount,allocated_amount,status)
                           VALUES($1,$2,'BP-U1','Pemasok',$3,'giro',5000,5000,'posted')""", bp, T, date(2026,12,3))
        jid, _ = await create_bill_payment_journal(c, ctx, bp, "BP-U1", date(2026,12,3), "Pemasok", None, Decimal("5000"), Decimal("5000"),
                                                   kredit_giro_id=g["akun_id"])
        await c.execute("UPDATE bill_payments_v2 SET journal_id=$1 WHERE id=$2", jid, bp)
        gid = await GK.catat_lembar_giro_keluar(c, ctx, pk, "Pemasok", bp, "BP-U1", jid)
    gdb = await c.fetchval("SELECT account_id FROM account_roles WHERE tenant_id=$1 AND role_key='CHEQUE_PAYABLE'", T)
    assert str(gdb) == g["akun_id"] and await c.fetchval("SELECT account_type FROM chart_of_accounts WHERE id=$1", gdb) == "LIABILITY"
    ln = await c.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id=$1 ORDER BY line_number", jid)
    assert [(l["account_id"], l["debit"], l["credit"]) for l in ln] == [(hut, Decimal("5000"), 0), (gdb, 0, Decimal("5000"))], ln
    assert await c.fetchval("SELECT status FROM journal_entries WHERE id=$1", jid) == "POSTED"
    assert await c.fetchval("SELECT count(*) FROM bank_transactions WHERE journal_id=$1", jid) == 0
    saldo0 = await c.fetchval("SELECT COALESCE(SUM(debit-credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=$1 AND je.status='POSTED'", bca)
    async with c.transaction():
        r2 = await GA.rencana_cair(c, ctx, uuid.UUID(gid), ba, date(2026,12,5), kunci=True)
        assert not r2["blocks"] and r2["keluar"], r2["blocks"]
        await GA.tulis_cair(c, ctx, r2, create_journal_entry, create_bank_transaction_for_journal)
    s2 = await c.fetchrow("SELECT status, clear_journal_id FROM cheques WHERE id=$1", uuid.UUID(gid))
    ln2 = await c.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id=$1 ORDER BY line_number", s2["clear_journal_id"])
    bt2 = await c.fetchrow("SELECT amount, transaction_type FROM bank_transactions WHERE journal_id=$1", s2["clear_journal_id"])
    assert s2["status"] == "cleared" and [(l["account_id"], l["debit"], l["credit"]) for l in ln2] == [(gdb, Decimal("5000"), 0), (bca, 0, Decimal("5000"))], ln2
    assert await c.fetchval("SELECT source_type FROM journal_entries WHERE id=$1", s2["clear_journal_id"]) == "CHEQUE_ISSUED"
    assert bt2["amount"] == Decimal("-5000") and bt2["transaction_type"] == "payment_made", bt2
    saldo1 = await c.fetchval("SELECT COALESCE(SUM(debit-credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=$1 AND je.status='POSTED'", bca)
    nol = await c.fetchval("SELECT COALESCE(SUM(credit-debit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=$1 AND je.status='POSTED'", gdb)
    assert saldo0 - saldo1 == Decimal("5000") and nol == 0, (saldo0, saldo1, nol)
    # kas-negatif (K1, hanya rekening bertipe KAS): cair dari Kas Kecil bersaldo 0 ditolak
    kk = await coa("1-10101", "Kas Kecil", "ASSET", "DEBIT")
    kas = await c.fetchval("""INSERT INTO bank_accounts(tenant_id,account_name,coa_id,account_type,is_active,created_by) VALUES($1,'Kas Kecil',$2,'cash',true,$3) RETURNING id""", T, kk, UID)
    pk.giro = GiroKeluarInput(nomor="UJI-GK-002", tanggal_jatuh_tempo=date(2026,12,20)); pk.total_amount = Decimal("1000")
    async with c.transaction():
        gid2 = await GK.catat_lembar_giro_keluar(c, ctx, pk, "Pemasok", bp, "BP-U1", jid)
        r3 = await GA.rencana_cair(c, ctx, uuid.UUID(gid2), kas, date(2026,12,5), kunci=True)
    assert [b["code"] for b in r3["blocks"]] == ["KAS_MINUS"], r3["blocks"]
    print("giro keluar:", [b["code"] for b in r3["blocks"]])
    # B1d-a TOLAK SESUDAH CAIR (giro masuk): pengembalian bank Dr Giro / Cr Bank (−) lalu void penerimaan -> piutang kembali
    from app.routers import cheques as CH
    from app.routers import receive_payments as RP
    piu = await coa("1-10300", "Piutang Usaha", "RECEIVABLE", "DEBIT")
    def saldo(akun):
        return c.fetchval("SELECT COALESCE(SUM(jl.debit-jl.credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=$1 AND is_effective_journal(je.id)", akun)
    rp2 = uuid.uuid4()
    b0, g0, p0 = await saldo(bca), await saldo(giro), await saldo(piu)  # SEBELUM penerimaan: tolak = seolah tak pernah dibayar
    async with c.transaction():
        await c.execute("""INSERT INTO receive_payments(id,tenant_id,payment_number,customer_name,payment_date,payment_method,bank_account_id,total_amount,status,bank_account_name,source_type)
                           VALUES($1,$2,'RCV-U2','Toko',$3,'giro',$4,8000,'posted','Giro Diterima','cash')""", rp2, T, date(2026,12,3), giro)
        jr2 = await create_journal_entry(c, T, date(2026,12,3), "Terima giro RCV-U2", "RECEIVE_PAYMENT", rp2,
                                         [{"account_id": giro, "debit": Decimal("8000"), "credit": 0, "memo": "giro"},
                                          {"account_id": piu, "debit": 0, "credit": Decimal("8000"), "memo": "piutang"}], str(UID))
        await c.execute("UPDATE receive_payments SET journal_id=$1 WHERE id=$2", jr2, rp2)
        ch2 = await c.fetchval("""INSERT INTO cheques(tenant_id,cheque_number,cheque_date,cheque_type,amount,party_name,status,received_date,reference_type,reference_id,reference_number)
                                  VALUES($1,'UJI-GR-004',$2,'received',8000,'Toko','pending',$3,'payment_receipt',$4,'RCV-U2') RETURNING id""",
                               T, date(2026,12,3), date(2026,12,3), rp2)
    async with c.transaction():
        rc = await GA.rencana_cair(c, ctx, ch2, ba, date(2026,12,3), kunci=True)
        assert not rc["blocks"], rc["blocks"]
        await GA.tulis_cair(c, ctx, rc, create_journal_entry, create_bank_transaction_for_journal)
    assert await saldo(bca) - b0 == Decimal("8000")
    # void penerimaan LANGSUNG tetap diblok selama giro cair
    async with c.transaction():
        rvl = await RP._rencana_void_pembayaran(c, ctx, rp2, "x", wajib_alasan=True, kunci=False)
    assert "GIRO_SUDAH_CAIR" in [b["code"] for b in rvl["blocks"]], rvl["blocks"]
    async with c.transaction():
        r4, rv4 = await CH._rencana_tolak_lengkap(c, ctx, ch2, "Dana tidak cukup", kunci=True)
        assert not r4["blocks"] and r4["balik_cair"], r4["blocks"]
        jbc = await GA.tulis_balik_cair(c, ctx, r4["cheque"], r4["balik_cair"], rv4["hari_ini"], create_journal_entry,
                                        create_bank_transaction_for_journal)
        h4 = await RP._tulis_void_pembayaran(c, ctx, rp2, "Dana tidak cukup", rv4, lewati_lembar_giro=True)
        await GA.tandai_tolak(c, r4["cheque"], "Dana tidak cukup", rv4["hari_ini"], uuid.UUID(h4["data"]["void_journal_id"]),
                              jurnal_balik_cair=jbc, user_id=str(UID))
    ln4 = await c.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id=$1 ORDER BY line_number", jbc)
    assert [(l["account_id"], l["debit"], l["credit"]) for l in ln4] == [(giro, Decimal("8000"), 0), (bca, 0, Decimal("8000"))], ln4
    je4 = await c.fetchrow("SELECT status, source_type FROM journal_entries WHERE id=$1", jbc)
    assert je4["status"] == "POSTED" and je4["source_type"] == "CHEQUE_BOUNCE_REVERSAL", je4
    bt4 = await c.fetchrow("SELECT amount, transaction_type, bank_account_id FROM bank_transactions WHERE journal_id=$1", jbc)
    assert bt4["amount"] == Decimal("-8000") and bt4["transaction_type"] == "payment_made" and bt4["bank_account_id"] == ba, bt4
    assert (await saldo(bca), await saldo(giro), await saldo(piu)) == (b0, g0, p0), (await saldo(bca), await saldo(giro), await saldo(piu), b0, g0, p0)
    assert await c.fetchval("SELECT status FROM receive_payments WHERE id=$1", rp2) == "voided"
    st4 = await c.fetchrow("SELECT status, bounce_journal_id FROM cheques WHERE id=$1", ch2)
    assert st4["status"] == "bounced" and str(st4["bounce_journal_id"]) == h4["data"]["void_journal_id"], st4
    hh = [(x["old_status"], x["new_status"], x["journal_id"]) for x in await c.fetch("SELECT old_status,new_status,journal_id FROM cheque_status_history WHERE cheque_id=$1 AND new_status='bounced'", ch2)]
    assert ("cleared", "bounced", jbc) in hh, hh
    print("tolak sesudah cair:", {"bank_kembali": str(await saldo(bca)), "giro": str(await saldo(giro)), "piutang": str(await saldo(piu))})
    # B1d-b TOLAK SESUDAH CAIR (giro KELUAR UJI-GK-001, cair 5000 di atas): void langsung tetap diblok; tolak = bank kembali
    # (Dr Bank / Cr Giro Diberikan, mutasi +) lalu void pembayaran asal -> bank, Giro Diberikan, Hutang = sebelum pembayaran
    from app.services import bayar_keluar_rencana as BKR
    async with c.transaction():
        rbl = await BKR.rencana_batal_bayar(c, T, str(bp), pratinjau=True)
    assert "GIRO_SUDAH_CAIR" in [b["code"] for b in rbl["blocks"]], rbl["blocks"]
    async with c.transaction():
        h5 = await CH._tolak_keluar(c, ctx, uuid.UUID(gid), NS(alasan="Rekening pemasok ditutup"))
    jb5 = uuid.UUID(h5["data"]["bank_return_journal_id"])
    ln5 = await c.fetch("SELECT account_id, debit, credit FROM journal_lines WHERE journal_id=$1 ORDER BY line_number", jb5)
    assert [(l["account_id"], l["debit"], l["credit"]) for l in ln5] == [(bca, Decimal("5000"), 0), (gdb, 0, Decimal("5000"))], ln5
    assert await c.fetchval("SELECT source_type FROM journal_entries WHERE id=$1 AND status='POSTED'", jb5) == "CHEQUE_BOUNCE_REVERSAL"
    bt5 = await c.fetchrow("SELECT amount, transaction_type, bank_account_id FROM bank_transactions WHERE journal_id=$1", jb5)
    assert bt5["amount"] == Decimal("5000") and bt5["transaction_type"] == "deposit" and bt5["bank_account_id"] == ba, bt5
    assert await c.fetchval("SELECT status FROM bill_payments_v2 WHERE id=$1", bp) == "voided"
    assert (await saldo(gdb), await saldo(hut)) == (0, 0), (await saldo(gdb), await saldo(hut))
    assert await saldo(bca) == b0 + Decimal("5000"), (await saldo(bca), b0)  # b0 diukur SESUDAH cair keluar (−5000): bank kembali +5000
    st5 = await c.fetchrow("SELECT status, bounce_journal_id FROM cheques WHERE id=$1", uuid.UUID(gid))
    assert st5["status"] == "bounced" and str(st5["bounce_journal_id"]) == h5["data"]["payment_void"]["void_journal_id"], st5
    print("tolak keluar sesudah cair:", {"bank": str(await saldo(bca)), "giro_diberikan": str(await saldo(gdb)), "hutang": str(await saldo(hut))})
    print("GIRO CAIR UJI: LULUS")
asyncio.run(main())
PY

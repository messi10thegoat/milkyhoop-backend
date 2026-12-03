#!/usr/bin/env bash
# B1b CAIRKAN + TOLAK end-to-end di Postgres SEKALI-PAKAI (skema prod pg_dump -s, NOL data prod) lewat kode gateway asli.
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
    print("GIRO CAIR UJI: LULUS")
asyncio.run(main())
PY

#!/usr/bin/env bash
# V522 giro (skema saja + pastikan_akun_giro) di Postgres SEKALI-PAKAI: SKEMA prod (pg_dump -s, NOL baris data) + 2 tenant tiruan.
# Bukan prod (arahan MASTER 3 Des). Pemakaian di server: bash scripts/uji-v522-pg.sh [pohon]. Lulus = baris akhir "V522 UJI: LULUS", rc 0.
set -e
W=${1:-$(cd "$(dirname "$0")/.." && pwd)}; SRC=milkyhoop-dev-postgres-1; IMG=$(docker inspect -f '{{.Config.Image}}' $SRC)
DB=$(docker exec $SRC sh -c 'echo ${POSTGRES_DB:-milkydb}'); U=$(docker exec $SRC sh -c 'echo ${POSTGRES_USER:-postgres}')
docker rm -f v522pg >/dev/null 2>&1 || true
docker run -d --rm --name v522pg --memory 600m -e POSTGRES_PASSWORD=x $IMG >/dev/null
trap 'docker rm -f v522pg >/dev/null 2>&1' EXIT
for i in $(seq 60); do docker exec v522pg psql -h localhost -U postgres -c 'select 1' >/dev/null 2>&1 && break; sleep 1; done
docker exec $SRC pg_dump -U "$U" -d "$DB" --schema-only --no-owner --no-privileges | docker exec -i v522pg psql -U postgres -q -o /dev/null 2>/dev/null || true
Q() { docker exec -i v522pg psql -U postgres -v ON_ERROR_STOP=1 -qAt "$@"; }
[ "$(Q -c "select count(*) from pg_proc where proname in ('seed_default_coa','seed_default_account_roles')")" = 2 ] || { echo "skema tak lengkap"; exit 2; }
# tenant tiruan: tA lengkap tanpa tabrakan; tB kode 1-10480 sudah dipakai akun lain (harus dapat 1-10481)
Q <<'S'
-- DB sekali-pakai: FK tenant dilepas (baris "Tenant" punya banyak kolom wajib yang tak relevan untuk uji ini)
DO $$ DECLARE r record; BEGIN
  FOR r IN SELECT conrelid::regclass t, conname FROM pg_constraint WHERE contype='f' AND confrelid='"Tenant"'::regclass
           AND conrelid IN ('chart_of_accounts'::regclass, 'account_roles'::regclass) LOOP
    EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', r.t, r.conname); END LOOP; END $$;
INSERT INTO chart_of_accounts(tenant_id, account_code, name, account_type, normal_balance, level, is_header, is_active) VALUES
 ('tA','1-10000','Aset Lancar','ASSET','DEBIT',1,true,true), ('tA','2-10000','Liabilitas Jangka Pendek','LIABILITY','CREDIT',1,true,true),
 ('tB','1-10000','Aset Lancar','ASSET','DEBIT',1,true,true), ('tB','2-10000','Liabilitas Jangka Pendek','LIABILITY','CREDIT',1,true,true),
 ('tB','1-10480','Akun Lain Milik Pengguna','ASSET','DEBIT',2,false,true);
S
SEBELUM=$(Q -c "select md5(string_agg(tenant_id||account_code||name,'|' order by tenant_id,account_code)) from chart_of_accounts")
Q < "$W/backend/migrations/V522__akun_peran_giro.sql"
echo "apply V522: OK"
[ "$(Q -c "select count(*) from account_roles where role_key like 'CHEQUE_%'")" = 0 ] || { echo "GAGAL: V522 menulis peran"; exit 1; }
[ "$(Q -c "select md5(string_agg(tenant_id||account_code||name,'|' order by tenant_id,account_code)) from chart_of_accounts")" = "$SEBELUM" ] \
  || { echo "GAGAL: V522 mengubah akun tenant"; exit 1; }
A1=$(Q -c "select pastikan_akun_giro('tA','CHEQUE_RECEIVABLE')"); A2=$(Q -c "select pastikan_akun_giro('tA','CHEQUE_RECEIVABLE')")
[ -n "$A1" ] && [ "$A1" = "$A2" ] || { echo "GAGAL: tidak idempoten ($A1 / $A2)"; exit 1; }
[ "$(Q -c "select account_code||'|'||name||'|'||account_type||'|'||parent_code from chart_of_accounts where id='$A1'")" = "1-10480|Giro Diterima|ASSET|1-10000" ] \
  || { echo "GAGAL: akun tA salah"; exit 1; }
B1=$(Q -c "select pastikan_akun_giro('tB','CHEQUE_RECEIVABLE')")
[ "$(Q -c "select account_code from chart_of_accounts where id='$B1'")" = "1-10481" ] \
  || { echo "GAGAL: tabrakan tB tidak bergeser ke 1-10481"; exit 1; }
[ "$(Q -c "select name from chart_of_accounts where tenant_id='tB' and account_code='1-10480'")" = "Akun Lain Milik Pengguna" ] || { echo "GAGAL: akun pengguna tertimpa"; exit 1; }
P1=$(Q -c "select pastikan_akun_giro('tA','CHEQUE_PAYABLE')")
[ "$(Q -c "select account_code||'|'||account_type from chart_of_accounts where id='$P1'")" = "2-10160|LIABILITY" ] \
  || { echo "GAGAL: Giro Diberikan tA"; exit 1; }
[ "$(Q -c "select count(*) from account_roles where tenant_id in ('tA','tB') and role_key like 'CHEQUE_%'")" = 3 ] || { echo "GAGAL: jumlah peran"; exit 1; }
Q -c "select pastikan_akun_giro('tZ','CHEQUE_RECEIVABLE')" | grep -q . && { echo "GAGAL: tenant tanpa induk diberi akun"; exit 1; }
Q -c "select 1 where pg_get_functiondef('seed_default_coa(text)'::regprocedure) like '%''1-10480'', ''Giro Diterima''%'" | grep -q 1 || { echo "GAGAL: semai coa"; exit 1; }
Q -c "select 1 where pg_get_constraintdef((select oid from pg_constraint where conname='chk_rcv_payment_method')) like '%giro%'" | grep -q 1 || { echo "GAGAL: CHECK giro"; exit 1; }
Q < "$W/backend/migrations/V522__akun_peran_giro.sql"; echo "apply V522 ulang (idempoten): OK"
Q < "$W/backend/migrations/V522__akun_peran_giro_ROLLBACK.sql"
[ "$(Q -c "select count(*) from account_roles where role_key like 'CHEQUE_%'")" = 0 ] && [ "$(Q -c "select count(*) from pg_proc where proname='pastikan_akun_giro'")" = 0 ] \
  && [ "$(Q -c "select name from chart_of_accounts where tenant_id='tB' and account_code='1-10480'")" = "Akun Lain Milik Pengguna" ] || { echo "GAGAL: rollback"; exit 1; }
echo "V522 UJI: LULUS"

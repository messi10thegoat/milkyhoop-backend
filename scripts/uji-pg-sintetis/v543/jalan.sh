#!/bin/bash
# V543 di PG14 KOSONG sekali-pakai (skema minimal + 300 baris sintetis). Pakai: jalan.sh <pohon-berisi-V543> <folder-ini> [tanpa-default|tanpa-check|tanpa-guard]
W=$1; D=$2; SAB=${3:-}; M=$W/backend/migrations; N=be4v543-$$
up=$M/V543__journal_entries_journal_type.sql; down=$M/V543__journal_entries_journal_type_ROLLBACK.sql
docker run -d --rm --name $N --network none --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=x -e POSTGRES_DB=uji postgres:14 >/dev/null
trap 'docker rm -f $N >/dev/null 2>&1' EXIT
for i in $(seq 40); do docker exec $N pg_isready -U postgres -d uji >/dev/null 2>&1 && break; sleep 1; done; sleep 2
q() { docker exec -i $N psql -v ON_ERROR_STOP=1 -q -At -U postgres -d uji "$@"; }
U=$(cat $up); R=$(cat $down)
case "$SAB" in tanpa-default) U=$(echo "$U" | sed "s/ NOT NULL DEFAULT 'manual'//");; tanpa-check) U=$(echo "$U" | grep -v "ADD CONSTRAINT");; tanpa-guard) R=$(echo "$R" | sed '/^DO \$\$/,/^END \$\$;/d');; esac
H=0; T=0; ok() { T=$((T+1)); if [ "$2" = "$3" ]; then H=$((H+1)); echo "PASS $1"; else echo "FAIL $1 (harap $3, dapat $2)"; fi; }
if [ "${SKEMA:-minimal}" = "salin" ]; then bash $D/../salin-skema.sh $N uji || exit 2; q < $D/seed-salin.sql || exit 2; else q < $D/skema.sql || exit 2; fi
echo "$U" | q -1 >/dev/null 2>/tmp/e1 ; ok "K1 naik pada 300 baris lama: rc=0" "$?" "0"
ok "K2 semua baris lama = 'manual'" "$(q -c "select count(*) from journal_entries where journal_type='manual'" 2>/dev/null)" "300"
echo "$U" | q -1 >/dev/null 2>&1; ok "K3 naik ulang idempoten (rc=0)" "$?" "0"
ins() { q -c "insert into journal_entries (tenant_id,journal_number,journal_date,description,source_type,status,journal_type) values ('ta','$1','2026-12-01','x','MANUAL','DRAFT','$2')" >/dev/null 2>/tmp/ins_err; }
ins ADJ-1 adjustment; r4=$?; [ $r4 -ne 0 ] && head -2 /tmp/ins_err | sed "s/^/   k4: /"; ok "K4 'adjustment' diterima" "$r4" "0"
ins X-1 closing; r=$?; ok "K5 tipe di luar daftar DITOLAK oleh CHECK" "$([ $r -ne 0 ] && grep -q chk_journal_entries_journal_type /tmp/ins_err && echo 1 || echo 0)" "1"
echo "$R" | q -1 >/dev/null 2>&1; ok "K6 rollback DITOLAK saat ada 'adjustment' (rc!=0)" "$([ $? -ne 0 ] && echo 1 || echo 0)" "1"
ok "K7 kolom masih ada & 301 baris utuh sesudah rollback ditolak" "$(q -c "select count(*) from journal_entries where journal_type is not null" 2>/dev/null)" "301"
q -c "update journal_entries set journal_type='manual' where journal_type<>'manual'" >/dev/null 2>&1
echo "$R" | q -1 >/dev/null 2>/tmp/rb_err; rc8=$?; [ $rc8 -ne 0 ] && head -2 /tmp/rb_err | sed "s/^/   rb: /"; ok "K8 rollback LOLOS bila semua 'manual' (rc=0)" "$rc8" "0"
ok "K9 sesudah rollback kolom hilang, 301 baris tetap" "$(q -c "select (select count(*) from information_schema.columns where table_name='journal_entries' and column_name='journal_type')||'/'||count(*) from journal_entries" 2>/dev/null)" "0/301"
echo "$U" | q -1 >/dev/null 2>&1; ok "K10 naik lagi sesudah rollback (rc=0)" "$?" "0"
echo "HASIL $H / $T"; [ $H = $T ]

#!/bin/bash
# uji MERAH pagar salin-skema.sh (tanpa DB): 3 kasus harus ditolak/lulus sesuai harapan. Pakai: uji-pagar.sh <folder-ini>
D=$1; H=0; T=0; ok() { T=$((T+1)); [ "$2" = "$3" ] && { H=$((H+1)); echo "PASS $1"; } || echo "FAIL $1 (harap $3, dapat $2)"; }
DUMPCMD="docker exec x pg_dump -d milkydb" bash $D/salin-skema.sh be4x db >/dev/null 2>&1; ok "P1 tanpa --schema-only -> exit 3" "$?" "3"
DUMPCMD="printf 'CREATE TABLE a(i int);\nINSERT INTO a VALUES (1);\n' # --schema-only" bash $D/salin-skema.sh be4x db >/dev/null 2>&1; ok "P2 dump memuat INSERT -> exit 4" "$?" "4"
ok "P3 berkas dump tak tersisa" "$(ls /root/logs/be4/tmp/skema-*.sql 2>/dev/null | wc -l)" "0"
DUMPCMD="printf 'COPY a (i) FROM stdin;\n1\n\\\\.\n' # -s" bash $D/salin-skema.sh be4x db >/dev/null 2>&1; ok "P4 dump memuat COPY -> exit 4" "$?" "4"
bash $D/salin-skema.sh milkydb-prod db >/dev/null 2>&1; ok "P5 sasaran bukan be4* -> exit 2" "$?" "2"
echo "HASIL $H / $T"; [ $H = $T ]

#!/bin/bash
# salin-skema.sh <kontainer-sasaran-be4*> <db-sasaran>  — muat SKEMA SAJA milkydb (nol baris data) ke PG sekali-pakai.
# Pagar (putusan MASTER 11 Des 2026): (a) perintah dump WAJIB --schema-only/-s, jika tidak exit 3; (b) sesudah dump grep '^COPY |^INSERT ' harus 0, jika tidak hapus berkas + exit 4;
# (c) berkas dump dihapus sesudah dimuat (juga saat gagal; trap); (d) berkas dump TIDAK pernah di repo (hanya /root/logs/be4/tmp, mode 600).
# DUMPCMD untuk uji pagar (bawaan = pg_dump milkydb di kontainer dev). Hanya BACA metadata skema; tak menyentuh data tenant.
C=$1; DB=$2; P=${PGDEV:-milkyhoop-dev-postgres-1}
[[ "$C" == be4* ]] || { echo "PAGAR: sasaran bukan kontainer be4*"; exit 2; }
DUMPCMD=${DUMPCMD:-"docker exec $P pg_dump -U postgres -d milkydb --schema-only --no-owner --no-acl"}
echo "$DUMPCMD" | grep -qE -- "--schema-only|(^| )-s( |$)" || { echo "PAGAR: perintah dump tanpa --schema-only -> DITOLAK"; exit 3; }
mkdir -p /root/logs/be4/tmp; chmod 700 /root/logs/be4/tmp; F=/root/logs/be4/tmp/skema-$$.sql
trap 'rm -f "$F"' EXIT
( umask 077; bash -c "$DUMPCMD" > "$F" ) || { echo "dump gagal"; exit 5; }
n=$(grep -cE '^(COPY |INSERT )' "$F"); if [ "$n" != "0" ]; then rm -f "$F"; echo "PAGAR: dump memuat $n baris data (COPY/INSERT) -> berkas DIHAPUS, DITOLAK"; exit 4; fi
docker exec -i $C psql -q -U postgres -d $DB -v ON_ERROR_STOP=0 < "$F" >/dev/null 2>/tmp/salin_err; echo "skema dimuat: tabel=$(docker exec $C psql -U postgres -d $DB -Atc "select count(*) from information_schema.tables where table_schema='public'") galat-muat=$(grep -c ERROR /tmp/salin_err) baris-data-dump=0"
rm -f "$F"; echo "berkas dump dihapus: $([ -e "$F" ] && echo ADA || echo ya)"

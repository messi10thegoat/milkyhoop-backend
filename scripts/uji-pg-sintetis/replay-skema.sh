#!/bin/bash
# replay-skema.sh <pohon-repo> <container-pg-kosong> <db>  — terapkan SEMUA backend/migrations/V*.sql (urut versi, tanpa _ROLLBACK) ke PG KOSONG sekali-pakai.
# Toleran galat (baseline di luar repo): hitung & catat tabel kunci. Tanpa data produksi. BUKAN milkydb (pagar nama).
W=$1; C=$2; DB=$3
[[ "$C" == be4sk-* ]] || { echo "PAGAR: kontainer bukan be4sk-*"; exit 2; }
ok=0; gagal=0
for f in $(ls $W/backend/migrations/V*.sql | grep -v _ROLLBACK | sort -t V -k2 -n); do
  if docker exec -i $C psql -q -U postgres -d $DB -v ON_ERROR_STOP=1 -1 < $f >/dev/null 2>/tmp/replay_err; then ok=$((ok+1)); else gagal=$((gagal+1)); echo "GALAT $(basename $f): $(head -1 /tmp/replay_err | cut -c1-110)"; fi
done
echo "replay: ok=$ok gagal=$gagal"

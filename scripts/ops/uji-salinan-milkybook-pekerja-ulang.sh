#!/usr/bin/env bash
# Harness BUG-505 (2 Des): (1) nol migrasi; (2) NOL perubahan app/ (pekerja ops saja); (3) berkas pekerja repo = yang akan disalin.
POHON=${POHON:-/root/mb505}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ || true); [ -z "$a" ] && echo "ok (2) nol perubahan app/" || { echo "GAGAL (2) $a"; g=1; }
grep -q "def kirim_hasil_ulang" backend/api_gateway/ops/milkybook_pekerja/pekerja.py && echo "ok (3) pekerja memuat kirim_hasil_ulang" || { echo "GAGAL (3)"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

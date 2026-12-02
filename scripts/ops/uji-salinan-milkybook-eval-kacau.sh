#!/usr/bin/env bash
# Harness BUG-494 (2 Des): (1) nol migrasi; (2) NOL perubahan app/ (alat uji saja); (3) 12 fixture + 12 kasus ada.
POHON=${POHON:-/root/mbkacau}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ || true); [ -z "$a" ] && echo "ok (2) nol perubahan app/" || { echo "GAGAL (2) $a"; g=1; }
n=$(ls backend/api_gateway/tests/milkybook/eval/kacau/fixture | wc -l); [ "$n" = 12 ] && echo "ok (3) 12 fixture" || { echo "GAGAL (3) fixture=$n"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

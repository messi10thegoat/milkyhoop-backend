#!/usr/bin/env bash
# Harness BUG-501 (2 Des): (1) nol migrasi; (2) app/ HANYA milkybook/pengetahuan/pembelian.md (Tahap 1 = pengetahuan saja).
POHON=${POHON:-/root/mb501}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/milkybook/pengetahuan/pembelian\.md$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya pengetahuan/pembelian.md" || { echo "GAGAL (2) $a"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

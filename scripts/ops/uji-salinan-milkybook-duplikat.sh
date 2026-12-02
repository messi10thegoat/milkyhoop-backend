#!/usr/bin/env bash
# Harness BUG-492/493 duplikat (2 Des): (1) nol migrasi; (2) app/ HANYA milkybook/{inti/putaran.py,inti/registri.py,paket/pembelian.py,pasang.py,pengetahuan/pembelian.md};
# (3) tak menyentuh routers/bills*.py & services/bills* (pagar HANYA jalur MilkyBook; aturan /api/bills = putusan pemilik).
POHON=${POHON:-/root/mbdup}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/milkybook/(inti/putaran\.py|inti/registri\.py|paket/pembelian\.py|pasang\.py|pengetahuan/pembelian\.md)$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya berkas milkybook yang disepakati" || { echo "GAGAL (2) $a"; g=1; }
b=$(git diff --name-only "$D" HEAD | grep -E "routers/bills|services/bills" || true); [ -z "$b" ] && echo "ok (3) /api/bills tak disentuh" || { echo "GAGAL (3) $b"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

#!/usr/bin/env bash
# Harness BUG-506 (2 Des): (1) nol migrasi; (2) app/ HANYA milkybook/inti/{langganan.py,router.py} + middleware/{auth,permission}_middleware.py (pola rute mesin);
# (3) pola rute mesin = persis "(ambil|detak|hasil/[^/]+|ack/[^/]+)" di auth+permission (SKIP+EXEMPT); (4) pekerja memuat ack.
POHON=${POHON:-/root/mb506}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/(milkybook/inti/(langganan|router)\.py|middleware/(auth|permission)_middleware\.py)$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya berkas disepakati" || { echo "GAGAL (2) $a"; g=1; }
P='(ambil|detak|hasil/[^/]+|ack/[^/]+)'
n=$(grep -cF "$P" backend/api_gateway/app/middleware/permission_middleware.py); na=$(grep -cF "$P" backend/api_gateway/app/middleware/auth_middleware.py)
[ "$n" = 2 ] && [ "$na" = 1 ] && echo "ok (3) pola rute mesin persis (perm $n, auth $na)" || { echo "GAGAL (3) perm=$n auth=$na"; g=1; }
grep -q '"ack/" + t\["id"\]' backend/api_gateway/ops/milkybook_pekerja/pekerja.py && echo "ok (4) pekerja ack" || { echo "GAGAL (4)"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

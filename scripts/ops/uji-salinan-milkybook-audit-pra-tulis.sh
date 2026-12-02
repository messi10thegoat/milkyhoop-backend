#!/usr/bin/env bash
# Harness audit pra-tulis (1 Des): (1) nol migrasi; (2) app/ hanya inti/audit.py + inti/putaran.py; (3) tak ada string peristiwa kartu_disetujui di app/.
POHON=${POHON:-/root/mbaudit}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/milkybook/inti/(audit|putaran)\.py$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya audit.py+putaran.py" || { echo "GAGAL (2) $a"; g=1; }
grep -rn "\"kartu_disetujui\"" backend/api_gateway/app && { echo "GAGAL (3)"; g=1; } || echo "ok (3) tanpa kartu_disetujui"
[ $g = 0 ] && echo rc=0 || echo rc=1

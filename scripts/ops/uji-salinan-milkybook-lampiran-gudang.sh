#!/usr/bin/env bash
# Harness BUG-498 (2 Des): (1) nol migrasi; (2) app/ hanya milkybook/pasang.py + inti/putaran.py; (3) pasang._putaran memasang gudang.
POHON=${POHON:-/root/mblamp}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/milkybook/(pasang|inti/putaran)\.py$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya pasang.py+putaran.py" || { echo "GAGAL (2) $a"; g=1; }
grep -q "p.gudang = _gudang()" backend/api_gateway/app/milkybook/pasang.py && echo "ok (3) gudang dipasang di _putaran" || { echo "GAGAL (3)"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

#!/bin/bash
# sabotase merah di DUA lapis (unit tiruan + PG sintetis). Pakai: sabotase.sh <worktree-sekali-pakai> <folder-skrip>
W=$1; D=$2; F=$W/backend/api_gateway/app/routers/payroll_runs.py; cd $W
run() { echo "-- unit:"; (cd /root/milkyhoop-dev && timeout 600 scripts/jalankan_unit.sh "$W" -q -p no:cacheprovider tests/unit/test_payroll_summary_be4.py tests/unit/test_payroll_list_summary_kontrak.py 2>&1 | tail -2); echo "-- PG:"; bash $D/jalan.sh $W $D | grep -E "^HASIL|rc-uji"; }
git checkout -q -- $F; echo "== BASELINE"; run
sed -i "s/ WHERE {where} AND status <> 'voided'\"/ WHERE {where}\"/" $F; echo "== SABOTASE a (hapus filter voided)"; run; git checkout -q -- $F
sed -i "s/ WHERE {where} AND status <> 'voided'\", \*params/ WHERE tenant_id = \$1 AND status <> 'voided'\", ctx[\"tenant_id\"]/" $F; echo "== SABOTASE b (hapus filter daftar)"; run; git checkout -q -- $F

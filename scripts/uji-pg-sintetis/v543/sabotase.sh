#!/bin/bash
# sabotase V543: tiap mutasi HARUS merah. Pakai: sabotase.sh <pohon> <folder-ini>
for s in "" tanpa-default tanpa-check tanpa-guard; do echo "== ${s:-BASELINE}"; bash $2/jalan.sh $1 $2 $s 2>&1 | grep -E "^FAIL|^HASIL"; done

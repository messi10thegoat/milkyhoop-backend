#!/bin/bash
# baseline + 2 sabotase; pakai: sabotase.sh <pohon-V542> <folder-v542>
for s in "" tanpa-tanggal tanpa-heal; do echo "== ${s:-BASELINE}"; bash $2/jalan.sh $1 $2/.. $s 2>&1 | grep -E "^FAIL|^HASIL"; done

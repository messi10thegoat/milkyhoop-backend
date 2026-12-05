#!/usr/bin/env bash
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_jurnal_riwayat_dokumen.py; S=app/services/jurnal_riwayat.py; P=app/middleware/permission_middleware.py; J=app/routers/journals.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-24s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-tenant $S 'WHERE je.id = $1 AND je.tenant_id = $2' 'WHERE je.id = $1 AND $2::text IS NOT NULL'
sab s2-pembalik-hilang $S '    if j["reversed_by_id"] and j["pembalik_nomor"]:' '    if False:'
sab s3-alasan-riwayat $S 'alasan = f": {j['"'"'pembalik_alasan'"'"']}" if j["pembalik_alasan"] else ""' 'alasan = ""'
sab s4-izin $P '(history|documents)$", ["GET"], "journal", "R")' '(history|documents)$", ["GET"], "journal", "C")'
sab s5-detail-alasan $J 'reversal_reason=je_row.get("alasan_pembalik") or je_row.get("reversal_reason"),' 'reversal_reason=None,'
echo "pulih: $(run)"

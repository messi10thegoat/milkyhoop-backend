#!/usr/bin/env bash
# Sabotase posting jurnal timpang: tiap sabotase WAJIB merah; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_jurnal_posting_timpang.py; S=app/services/jurnal_daftar.py; RT=app/routers/journals.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-22s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-tanpa-panggilan $RT '                await JD.tolak_timpang(conn, ctx["tenant_id"], journal_id)
' ''
sab s2-tak-menolak $S 'if r is not None and selisih(dict(r)) >= SEN:' 'if False:'
sab s3-tanpa-tenant $S 'WHERE je.id = $1 AND je.tenant_id = $2
GROUP BY' 'WHERE je.id = $1 AND $2::text IS NOT NULL
GROUP BY'
sab s4-status-500 $S 'raise GalatBerkode(422, "JURNAL_TIDAK_SEIMBANG"' 'raise GalatBerkode(500, "JURNAL_TIDAK_SEIMBANG"'
echo "pulih: $(run)"

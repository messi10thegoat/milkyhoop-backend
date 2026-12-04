#!/usr/bin/env bash
# Sabotase summary GET /bank-deposits: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_setor_ringkasan.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
S=app/services/kasbank_setor.py; D=app/routers/bank_deposits.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-void-batch-ikut $S "WHERE b.tenant_id = \$1 AND b.status <> 'void' AND bt.status <> 'VOIDED'\")" "WHERE b.tenant_id = \$1 AND bt.status <> 'VOIDED'\")"
sab s2-transaksi-voided-ikut $S "AND b.status <> 'void' AND bt.status <> 'VOIDED'\")" "AND b.status <> 'void'\")"
sab s3-tenant-dicabut $S "WHERE b.tenant_id = \$1 AND b.status <> 'void'" "WHERE b.status <> 'void'"
sab s4-hanya-satu-halaman $S "AND b.status <> 'void' AND bt.status <> 'VOIDED'\")" "AND b.status <> 'void' AND bt.status <> 'VOIDED' LIMIT 50\")"
sab s5-total-nol-jadi-null $S 'COALESCE(SUM(b.total), 0)' 'SUM(b.total)'
sab s6-summary-tak-dikirim $D '"offset": offset, "summary": summary}' '"offset": offset}'
sab s7-total-text-salah $D '"total_disetor_text": uang_text(int(rg["total"]))' '"total_disetor_text": str(int(rg["total"]))'
sab s8-jumlah-memakai-total $D '"jumlah_setoran_aktif": int(rg["jumlah"])' '"jumlah_setoran_aktif": int(rg["total"])'
printf "%-44s %s\n" "pulih:" "$(run)"

#!/usr/bin/env bash
# Sabotase BG-16 status bayar run gaji: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_status_bayar_bg16.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
S=app/services/payroll_status_bayar.py; RR=app/routers/payroll_runs.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-run-tak-terbit-berstatus $S 'if status_run != "posted":' 'if False:'
sab s2-lunas-tanpa-bandingkan-neto $S 'return "terbayar" if d + 0.005 >= n else "sebagian"' 'return "terbayar"'
sab s3-sebagian-jadi-terbayar $S 'd + 0.005 >= n' 'd > 0'
sab s4-nol-jadi-terbayar $S 'if d <= 0:' 'if d < 0:'
sab s5-pembayaran-draf-ikut $S "pp.status = 'posted' AND pp.payment_type = 'salary'), 0) AS dibayar" "pp.payment_type = 'salary'), 0) AS dibayar"
sab s6-jenis-pph-ikut $S "pp.status = 'posted' AND pp.payment_type = 'salary'), 0) AS dibayar" "pp.status = 'posted'), 0) AS dibayar"
sab s7-deduksi-tak-dikurangi $S "WHEN s.component_type = 'deduction' THEN -s.amount ELSE 0 END)" "ELSE 0 END)"
sab s8-tenant-pembayaran-dicabut $S "WHERE pp.payroll_id = pr.id AND pp.tenant_id = pr.tenant_id AND pp.status = 'posted' AND pp.payment_type = 'salary'), 0) AS dibayar" "WHERE pp.payroll_id = pr.id AND pp.status = 'posted' AND pp.payment_type = 'salary'), 0) AS dibayar"
sab s9-kueri-per-baris $S '    ids = [str(i) for i, st in runs if st == "posted"]' '    ids = [str(i) for i, st in runs]'
sab s10-detail-tanpa-status $RR '                **(await peta_status_bayar(conn, ctx["tenant_id"], [(row["id"], row["status"])]))[str(row["id"])],   # BG-16
' ''
sab s11-daftar-tanpa-status $RR '"data": [{**dict(r), **sb[str(r["id"])]} for r in rows],' '"data": [dict(r) for r in rows],'
printf "%-44s %s\n" "pulih:" "$(run)"

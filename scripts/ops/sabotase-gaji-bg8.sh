#!/usr/bin/env bash
# Sabotase BG-8 laporan penggajian: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_laporan_bg8.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
L=app/services/payroll_laporan_tahunan.py; CF=app/routers/payroll_config.py; PM=app/middleware/permission_middleware.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-run-void-ikut $L "pr.status = 'posted'
     AND EXTRACT" "pr.status <> 'xx'
     AND EXTRACT"
sab s2-tahun-diabaikan $L '
     AND EXTRACT(YEAR FROM pr.period_start) = $2' ''
sab s3-tanpa-tenant-run $L 'JOIN payroll_runs pr ON pr.id = psl.payroll_id AND pr.tenant_id = $1 AND' 'JOIN payroll_runs pr ON pr.id = psl.payroll_id AND'
sab s4-bpjs-karyawan-tak-ikut $L "psl.component_type = 'deduction' AND psl.component_category LIKE" "psl.component_type = 'deduction' AND psl.component_category NOT LIKE"
sab s5-bersih-salah $L 'o["bersih"] = o["pendapatan"] - o["potongan"]' 'o["bersih"] = o["pendapatan"]'
sab s6-total-tak-dijumlah $L '        for k in t:
            t[k] += o[k]' '        for k in t:
            pass'
sab s7-pembayaran-tak-terbit $L "WHERE pp.tenant_id = \$1 AND pp.status = 'posted'
  AND (\$2::date IS NULL OR pp.payment_date >= \$2::date) AND (\$3::date IS NULL OR pp.payment_date <= \$3::date)
  {saring}
ORDER BY" "WHERE pp.tenant_id = \$1
  AND (\$2::date IS NULL OR pp.payment_date >= \$2::date) AND (\$3::date IS NULL OR pp.payment_date <= \$3::date)
  {saring}
ORDER BY"
sab s8-run-kosong-boleh $L ' AND EXISTS (SELECT 1 FROM payroll_run_employees x WHERE x.payroll_id = pp.payroll_id)' ''
sab s9-karyawan-tanpa-grup-boleh $L '(ee.pay_group_id IS NULL OR NOT' '(NOT'
sab s10-pagar-by-id-dicabut $CF '            if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):' '            if False:'
sab s11-total-tanpa-pagar-grup $CF 'saring_t = LT.SARING_RUN.replace("$6", "$4")' 'saring_t = ""'
sab s12-izin-rekap-hilang $PM '    (r"^/api/payroll\-config/reports/rekap\-tahunan$", ["GET"], "payroll", "R"),  # BG-8: salinan izin monthly-recap' ''
printf "%-44s %s\n" "pulih:" "$(run)"

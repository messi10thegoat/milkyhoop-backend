#!/usr/bin/env bash
# Sabotase PPh21 PMK168: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = assertion keras (grep AssertionError).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_pph168.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=/tmp/stubw:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
V=app/services/payroll_pph168.py; RN=app/routers/payroll_runs.py; CA=app/services/payroll_calc.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-premi-tak-masuk-bruto $V 'PREMI_BRUTO = ("bpjs_kes_er", "bpjs_jkk", "bpjs_jkm")' 'PREMI_BRUTO = ()'
sab s2-k0-kembali-b $V '"K0": "A"' '"K0": "B"'
sab s3-ki-tak-dipetakan $V 'return "K" + s[2:] if s.startswith("KI") else s' 'return s'
sab s4-batas-ter-lama $V 'income_from < $3 AND (income_to IS NULL OR income_to >= $3)' 'income_from <= $3 AND (income_to IS NULL OR income_to > $3)'
sab s5-resign-diabaikan $V 'return period_start.month == 12 or bool(resign_date and period_start <= resign_date <= period_end)' 'return period_start.month == 12'
sab s6-jabatan-plafon-tetap $V 'Decimal("500000") * bulan_bekerja' 'Decimal("6000000")'
sab s7-pkp-tak-bulat $V 'return (max(neto - ptkp, Decimal("0")) / 1000).to_integral_value(rounding=ROUND_FLOOR) * 1000' 'return max(neto - ptkp, Decimal("0"))'
sab s8-lebih-potong-dinolkan $V 'return terutang - Decimal(str(r["pph21"]))' 'return max(terutang - Decimal(str(r["pph21"])), Decimal("0"))'
sab s9-jht-tak-mengurangi $CA 'bruto_pajak, bpjs_jp_ee + bpjs_jht_ee)' 'bruto_pajak, bpjs_jp_ee)'
sab s10-negatif-dibuang $CA 'if pph21_deduction != 0:' 'if pph21_deduction > 0:'
sab s11-nett-negatif-dibuang $CA 'if employer_pph21 != 0:' 'if employer_pph21 > 0:'
sab s12-header-tanpa-lebih-potong $RN 'total_pph21_balik = max(-(total_pph21_ee + total_pph21_er), 0)
' 'total_pph21_balik = 0
'
sab s13-catatan-potong-negatif-hilang $RN "component_category = 'pph21' AND amount <> 0" "component_category = 'pph21' AND amount > 0"
sab s14-flag-tak-diteruskan $RN 'pmk168=pmk168,' 'pmk168=False,'
sab s15-ytd-draf-ikut $V "pr.status = 'posted'" "pr.status <> 'voided'"
printf "%-44s %s\n" "pulih:" "$(run)"

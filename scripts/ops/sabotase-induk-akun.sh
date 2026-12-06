#!/usr/bin/env bash
# Sabotase induk akun per jenis: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = assertion keras (grep AssertionError).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_induk_akun_per_jenis.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=$(ls -d /tmp/stubbc 2>/dev/null):/tmp/stubw:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_rekening.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-kas-ke-bank $K '"cash": ("1-10100", "kas", "1-101", "Kas")' '"cash": ("1-10200", "bank", "1-102", "Bank")'
sab s2-kecil-ke-bank $K '"petty_cash": ("1-10300", "kas kecil", "1-103", "Kas Kecil")' '"petty_cash": ("1-10200", "bank", "1-102", "Bank")'
sab s3-nama-tak-dicek $K 'if r and (r["name"] or "").strip().lower() == nama:' 'if r:'
sab s4-kartu-ke-induk-lain $K 'KARTU: ("2-10600", "hutang kartu kredit", "2-106", "Hutang Kartu Kredit")' 'KARTU: ("2-10600", "ppn keluaran", "2-106", "Hutang Kartu Kredit")'
sab s5-tanpa-fallback-kas $K 'if jenis in ("cash", "petty_cash") else ())' 'if False else ())'
sab s6-awalan-salah $K '"bank": ("1-10200", "bank", "1-102", "Bank")' '"bank": ("1-10200", "bank", "1-101", "Bank")'
sab s7-blok-tak-berkode $K 'bl.galat("COA_INDUK_TIDAK_SESUAI", 400,' 'bl.galat("X", 400,'
sab s8-jenis-tak-dikenal-diabaikan $K 'INDUK_JENIS.get(jenis, INDUK_JENIS["bank"])' 'INDUK_JENIS["bank"]'
printf "%-44s %s\n" "pulih:" "$(run)"

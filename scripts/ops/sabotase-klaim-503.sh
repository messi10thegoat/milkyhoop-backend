#!/usr/bin/env bash
# Sabotase pagar klaim biaya 503: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_klaim_biaya_503.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/klaim_biaya_siap.py; X=app/routers/expense_extended.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-tabel-tak-dicek $K '        if (await conn.fetchval(SQL_TABEL)) is not True:' '        if False:'
sab s2-kode-bukan-503 $K 'GalatBerkode(503, "FITUR_BELUM_TERSEDIA", PESAN)' 'GalatBerkode(500, "FITUR_BELUM_TERSEDIA", PESAN)'
sab s3-kode-salah $K 'GalatBerkode(503, "FITUR_BELUM_TERSEDIA", PESAN)' 'GalatBerkode(503, "GAGAL", PESAN)'
sab s4-tak-ada-ikut-di-cache $K '            raise GalatBerkode(503, "FITUR_BELUM_TERSEDIA", PESAN)
    _ada = True' '            _ada = True
            raise GalatBerkode(503, "FITUR_BELUM_TERSEDIA", PESAN)
    _ada = True'
sab s5-ada-tak-di-cache $K '    _ada = True
' '    pass
'
sab s6-hanya-satu-tabel $K "AND to_regclass('public.expense_claim_lines') IS NOT NULL" ""
sab s7-satu-rute-tak-dipagari $X '@router.post("/expense-claims/{claim_id}/reimburse", dependencies=[Depends(_pagar_tabel_klaim)])' '@router.post("/expense-claims/{claim_id}/reimburse")'
sab s8-rute-policy-ikut-dipagari $X '@router.get("/expense-policy")' '@router.get("/expense-policy", dependencies=[Depends(_pagar_tabel_klaim)])'
printf "%-44s %s\n" "pulih:" "$(run)"

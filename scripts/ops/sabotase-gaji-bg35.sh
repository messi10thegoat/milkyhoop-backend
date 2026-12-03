#!/usr/bin/env bash
# Sabotase BG-3/BG-5 validasi gaji: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = assertion keras (grep AssertionError).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_validasi_bg35.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
V=app/services/payroll_validasi.py; RN=app/routers/payroll_runs.py; CF=app/routers/payroll_config.py; CA=app/services/payroll_calc.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-flag-selalu-nyala $V 'return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True' 'return True'
sab s2-kode-pph-tak-ditolak $V '    if not await conn.fetchrow(SQL_KODE_PPH, tid):' '    if False:'
sab s3-void-catatan-tak-ikut $RN '                await conn.execute(VAL.SQL_VOID_CATATAN, ctx["tenant_id"], run_id)' '                pass'
sab s4-void-catatan-tanpa-tenant $V "WHERE tenant_id = \$1 AND document_type = 'PAYROLL'" "WHERE document_type = 'PAYROLL'"
sab s5-void-ulang-semua-status $V "AND status <> 'void'\"" "\""
sab s6-tarif-negatif-lolos $V 'if n is None or n < 0 or n > 100:' 'if n is None:'
sab s7-tarif-lebih-100-lolos $V 'if n is None or n < 0 or n > 100:' 'if n is None or n < 0:'
sab s8-komponen-bebas $V 'if str(c.get("component", "")).lower() not in KOMPONEN:' 'if False:'
sab s9-plafon-negatif-lolos $V '            if n is None or n < 0:
                out.append(f"{k}: plafon tidak boleh negatif.")' '            pass'
sab s10-efektif-mundur-lolos $V '        mundur = sorted({tanggal_efektif(c) for c in configs if tanggal_efektif(c) <= terakhir})' '        mundur = []'
sab s11-efektif-sama-akhir-lolos $V 'if tanggal_efektif(c) <= terakhir})' 'if tanggal_efektif(c) < terakhir})'
sab s12-skema-tak-dicek $V '    if salah:
        raise GalatBerkode(422, "BPJS_TIDAK_VALID"' '    if False:
        raise GalatBerkode(422, "BPJS_TIDAK_VALID"'
sab s13-ter-kosong-lolos $V '    if (await conn.fetchval(SQL_TER_ADA, tahun)) is not True:' '    if False:'
sab s14-ter-tahun-tetap $CA '**({"year": ter_year} if ter_year is not None else {})' ''
sab s15-ter-tak-dicek-di-calc $CA '            await tolak_bila_ter_kosong(conn, ter_year)' '            pass'
sab s16-tahun-ter-tak-diteruskan $RN 'ter_year=period_start.year if bg35 else None,' 'ter_year=None,'
sab s17-bpjs-tak-divalidasi-di-router $CF '            await VAL.validasi_bpjs(conn, ctx["tenant_id"], body.configs)' '            pass'
sab s18-kode-pph-dicek-sesudah-catatan $RN '            if pph_slips and await VAL.aktif(conn, ctx["tenant_id"]):
                await VAL.tolak_bila_tanpa_kode_pph(conn, ctx["tenant_id"])' '            if False:
                pass'
printf "%-44s %s\n" "pulih:" "$(run)"

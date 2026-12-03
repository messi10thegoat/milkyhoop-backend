#!/usr/bin/env bash
# Sabotase BG-1 pagar pembayaran gaji: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_bayar_pagar_bg1.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-52s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
G=app/services/payroll_bayar_pagar.py; P=app/routers/payroll_payments.py; U=app/routers/payroll_runs.py
printf "%-52s %s\n" "kontrol:" "$(run)"
sab s1-create-tak-cek-ganda $P 'await BG.tolak_bila_ganda(conn, ctx["tenant_id"], body.payroll_id, body.payment_type)' 'pass'
sab s2-ganda-hanya-posted-bukan-draft $G 'status_aktif=("draft", "posted")' 'status_aktif=("posted",)'
sab s3-ganda-lintas-jenis $G 'AND payment_type = $3 AND' 'AND $3::text IS NOT NULL AND'
sab s4-ganda-lintas-run $G 'AND payroll_id = $2 AND payment_type = $3 AND' 'AND $2::uuid IS NOT NULL AND payment_type = $3 AND'
sab s5-terbit-tak-cek-status-run $P 'await BG.tolak_bila_run_tak_terbit(conn, ctx["tenant_id"], payment["payroll_id"])' 'pass'
sab s6-status-run-selain-posted-lolos $G 'if st != "posted":' 'if st is None:'
sab s7-terbit-tak-cek-ganda $P 'await BG.tolak_bila_ganda(conn, ctx["tenant_id"], payment["payroll_id"], payment["payment_type"], ("posted",), payment_id)' 'pass'
sab s8-terbit-ganda-termasuk-diri-sendiri $P '("posted",), payment_id)' '("posted",), None)'
sab s9-void-run-tak-tutup-draf $U 'await BG.tutup_draf_run(conn, ctx["tenant_id"], run_id)' 'pass'
sab s10-tutup-draf-semua-status $G "AND status = 'draft'" "AND status <> 'zzz'"
sab s11-tanpa-kunci-per-run-jenis $G 'await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PAYROLL_BAYAR:{run_id}:{tipe}")' 'pass'
sab s12-kode-galat-berubah $G '"code": "PEMBAYARAN_GAJI_GANDA"' '"code": "X"'
printf "%-52s %s\n" "pulih:" "$(run)"

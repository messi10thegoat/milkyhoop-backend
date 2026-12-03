#!/usr/bin/env bash
# Sabotase BG-2 pagar run & pembayaran gaji: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_payroll_pagar_periode_bg2.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-42s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
S=app/services/payroll_pagar_periode.py; RN=app/routers/payroll_runs.py; PM=app/routers/payroll_payments.py
printf "%-42s %s\n" "kontrol:" "$(run)"
sab s1-flag-post-diabaikan $RN '            if await BG2.aktif(conn, ctx["tenant_id"]):
                await BG2.periode_terbuka(conn, ctx["tenant_id"], run["period_end"])' '            if True:
                await BG2.periode_terbuka(conn, ctx["tenant_id"], run["period_end"])'
sab s2-periode-terbit-run-hilang $RN '                await BG2.periode_terbuka(conn, ctx["tenant_id"], run["period_end"])
' ''
sab s3-tumpang-tindih-tak-dicek $RN '                await BG2.tolak_bila_tumpang_tindih(conn, ctx["tenant_id"], run)
' ''
sab s4-hitung-tak-tolak-negatif $RN '            if bg2:
                BG2.tolak_bila_bersih_negatif(negatif)   # di dalam transaksi: seluruh Hitung dibatalkan
' ''
sab s5-negatif-tak-dikumpulkan $RN '                if Decimal(str(slip["net"])) < 0:
                    negatif.append((employee["name"], slip["net"]))
' ''
sab s6-nomor-tanpa-kunci $RN '            await BG2.kunci_nomor(conn, ctx["tenant_id"], year)
' ''
sab s7-nomor-naif $RN 'payroll_number = await BG2.nomor_run(conn, ctx["tenant_id"], year, month, count)' 'payroll_number = f"PAY-{year}-{month:02d}-{count + 1:03d}"'
sab s8-periode-bayar-hilang $PM 'await BG2.periode_terbuka(conn, ctx["tenant_id"], payment["payment_date"])' 'pass'
sab s9-locked-lolos $S 'if p and p["status"] in ("CLOSED", "LOCKED"):' 'if p and p["status"] in ("CLOSED",):'
sab s10-tumpang-run-draft-ikut $S "r.status = 'posted'" "r.status <> 'voided'"
sab s11-irisan-terbalik $S 'r.period_start <= $4 AND r.period_end >= $3' 'r.period_start <= $3 AND r.period_end >= $4'
sab s12-karyawan-beda-ikut $S ' AND y.tenant_id = r.tenant_id' ''
sab s13-negatif-lolos $S '    if negatif:' '    if False:'
sab s14-flag-selalu-nyala $S 'return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True' 'return True'
sab s15-nomor-tak-cek-dipakai $S 'while await conn.fetchval(SQL_NOMOR_ADA' 'while False and await conn.fetchval(SQL_NOMOR_ADA'
printf "%-42s %s\n" "pulih:" "$(run)"

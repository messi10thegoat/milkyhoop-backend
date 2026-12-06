#!/usr/bin/env bash
# Sabotase penyesuaian rekon: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = assertion keras (grep AssertionError).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_rekon_penyesuaian.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=/tmp/stubw:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
V=app/services/rekon_penyesuaian.py; RN=app/routers/bank_reconciliation.py; RS=app/services/rekon_selisih.py; JD=app/services/jurnal_daftar.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-total-tak-dicek $V '    if jumlah != selisih:' '    if False:'
sab s2-arah-bank-terbalik $V 'baris = [(rek["coa_id"], max(selisih, nol), max(-selisih, nol)' 'baris = [(rek["coa_id"], max(-selisih, nol), max(selisih, nol)'
sab s3-akun-bebas $V 'or a["account_type"] not in TIPE_AKUN:' ':'
sab s4-akun-induk-lolos $V 'or not a["is_active"] or a["is_header"] or' 'or not a["is_active"] or'
sab s5-nol-lolos $V '        if b["amount"] == 0:' '        if False:'
sab s6-periode-tutup-lolos $V 'if per and per["status"] in ("CLOSED", "LOCKED"):' 'if False:'
sab s7-selisih-nol-diterima $V 'if selisih is None or selisih == 0:' 'if selisih is None:'
sab s8-flag-diabaikan $RN 'boleh = bool(body.adjustments) and await RP.aktif(conn, ctx["tenant_id"])' 'boleh = bool(body.adjustments)'
sab s9-tanpa-penyesuaian-lolos $V '        if not st["can_complete"]:' '        if False:'
sab s10-selisih-lupa-penyesuaian $RS "je.journal_number LIKE 'REK-%'" "false"
sab s11-pembalik-umum-lolos $JD 'startswith("REK-"):' 'startswith("XXX"):'
sab s12-kunci-hilang $RN 'FROM reconciliation_sessions WHERE id = $1 AND tenant_id = $2 FOR UPDATE"""' 'FROM reconciliation_sessions WHERE id = $1 AND tenant_id = $2"""'
printf "%-44s %s\n" "pulih:" "$(run)"

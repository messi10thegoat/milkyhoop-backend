#!/usr/bin/env bash
# Sabotase proyeksi rinci (#21) + .qfx sesi rekon: tiap sabotase WAJIB merah; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_proyeksi_rinci.py tests/unit/test_dashboard_widget_izin.py tests/unit/test_rekon_format_berkas.py"
S=app/services/kasbank_proyeksi.py; D=app/routers/dashboard.py; I=app/services/dashboard_izin.py; F=app/services/rekon_format_berkas.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-24s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-jendela-lebih $S 'akhir = hari_ini + timedelta(days=hari - 1)
    saldo, total_masuk' 'akhir = hari_ini + timedelta(days=hari)
    saldo, total_masuk'
sab s2-telat-masuk-saldo $S 'saldo, total_masuk, total_keluar, minus = saldo_awal,' 'saldo, total_masuk, total_keluar, minus = saldo_awal + _jumlah([r for r in piutang if r["due_date"] < hari_ini]),'
sab s3-giro-dijumlah $S '**_uang("saldo_akhir", saldo),' '**_uang("saldo_akhir", saldo + _jumlah(giro, "amount")),'
sab s4-tanpa-efektif $S '    efektif = "AND is_effective_journal(je.id)" if await proyeksi_efektif_aktif(conn, tid) else ""' '    efektif = ""'
sab s5-tanpa-flag $D '        if not await PR.rinci_aktif(conn, tenant_id):' '        if False:'
sab s6-izin-sempit $I '    "/cash-flow-projection/rinci": ("kas_bank", "sales_invoice", "purchase_invoice"),' '    "/cash-flow-projection/rinci": ("kas_bank",),'
sab s7-qfx-ditolak $F '".ofx", ".qfx")' '".ofx")'
echo "pulih: $(run)"

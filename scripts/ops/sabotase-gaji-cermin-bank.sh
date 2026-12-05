#!/usr/bin/env bash
# Sabotase cermin mutasi bank pembayaran gaji: tiap sabotase WAJIB merah; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_payroll_cermin_bank.py; S=app/services/payroll_cermin_bank.py; RT=app/routers/payroll_payments.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-22s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-flag-diabaikan $S '    if not await aktif(conn, tid):
        return 0' '    pass'
sab s2-tanda-positif $S 'amount=-Decimal(str(jumlah)),' 'amount=Decimal(str(jumlah)),'
sab s3-tanpa-buat $RT '            await CB.buat(' '            0 and await CB.buat('
sab s4-tanpa-balik $RT '                    await CB.balik(' '                    0 and await CB.balik('
sab s5-tanpa-jaga $RT '            await tolak_void_bila_terekonsiliasi(conn, ctx["tenant_id"], payment_id)' '            pass'
sab s6-bukan-rekening-ikut $S 'if ba is None or not jumlah:' 'if not jumlah:'
sab s7-akun-sama-dicermin $S 'if coa.count(str(coa_id)) > 1:' 'if False:'
sab s8-register-ganda app/routers/bank_accounts.py '"NOT EXISTS (SELECT 1 FROM bank_transactions bx WHERE bx.journal_id = je.id AND bx.bank_account_id = $1)"' '"TRUE"'
echo "pulih: $(run)"

#!/usr/bin/env bash
# Sabotase C3 kunci rekon: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_kunci_rekon.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-52s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_kunci_rekon.py; X=app/services/kasbank_tulis.py
printf "%-52s %s\n" "kontrol:" "$(run)"
sab s1-batas-sama-lolos $K 'tgl <= kunci' 'tgl < kunci'
sab s2-batas-bawah-diblok-semua $K 'tgl <= kunci' 'tgl >= kunci'
sab s3-flag-diabaikan $K 'if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:' 'if False:'
sab s4-flag-truthy-cukup $K 'is not True:' 'is None:'
sab s5-sesi-belum-selesai-ikut $K "AND status = 'completed'" "AND status <> 'cancelled'"
sab s6-rekening-lain-ikut-terkunci $K 'await conn.fetchval(SQL_KUNCI, tid, rekening["id"])' 'await conn.fetchval(SQL_KUNCI, tid, next(iter(getattr(conn, "sesi", {"x": 0}))))'
sab s7-tx-manual-tak-diperiksa $X 'await KK.tolak_bila_terkunci(conn, tid, a, body.transaction_date, bl)' 'pass'
sab s8-posting-transfer-hanya-asal $X '(t["to_bank_id"], t["to_name"])):' '(t["from_bank_id"], t["from_name"])):'
sab s9-posting-transfer-tak-diperiksa $X 'await KK.tolak_bila_terkunci(conn, tid, {"id": _id, "account_name": _nm}, t["transfer_date"], bl)' 'pass'
sab s10-kode-galat-berubah $K 'KODE = "REKON_TERKUNCI"' 'KODE = "PERIODE_TERKUNCI"'
sab s11-multibaris-tak-diperiksa app/services/kasbank_multibaris.py "await KK.tolak_bila_terkunci(conn, tid, a, body.transaction_date, bl)" "pass"
printf "%-52s %s\n" "pulih:" "$(run)"

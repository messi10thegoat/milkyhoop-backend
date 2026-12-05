#!/usr/bin/env bash
# Sabotase BUG-526 ubah jurnal draf: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_jurnal_draf_ubah.py; S=app/services/jurnal_draf.py; P=app/middleware/permission_middleware.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=${STUB:-/tmp/stubw}:.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-26s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-posted-boleh $S 'if b.get("status") != "DRAFT":' 'if False:'
sab s2-modul-lain $S 'if (b.get("source_type") or "MANUAL") != "MANUAL" or b.get("reversal_of_id"):' 'if False:'
sab s3-periode-lama $S '    await _periode(conn, tid, j["journal_date"])
' ''
sab s4-akun-asing $S 'if await conn.fetchval(SQL_AKUN_SAH, tid, list(set(akun))) != len(set(akun)):' 'if await conn.fetchval(SQL_AKUN_SAH, tid, list(set(akun))) is None:'
sab s5-pagar-akun-modul $S '    await pagar_akun_modul(conn, tid, akun)' '    pass'
sab s6-persetujuan $S 'if ap and ap["status"] == "pending":' 'if False:'
sab s7-tanpa-audit $S '    await catat_riwayat(conn, tid, ENTITAS' '    0 and await catat_riwayat(conn, tid, ENTITAS'
sab s8-izin-put $P '(r"^/api/journals/[^/]+$", ["PUT"], "journal", "C"),' '(r"^/api/journals/[^/]+$", ["PUT"], "journal", "R"),'
echo "pulih: $(run)"

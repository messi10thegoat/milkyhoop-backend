#!/usr/bin/env bash
# Sabotase BUG-508 draf: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_kasbank_draf.py; S=app/services/kasbank_draf.py; P=app/services/kasbank_persetujuan.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { cp "$2" "$2.bak"; python3 - "$2" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1,(a,s.count(a)); open(f,"w").write(s.replace(a,b,1))
PY
printf "%-30s %s\n" "$1:" "$(run)"; mv "$2.bak" "$2"; }
echo "kontrol: $(run)"
sab s1-flag $S 'is not True:
        _tolak("DRAF_NONAKTIF")' 'is None:
        _tolak("DRAF_NONAKTIF")'
sab s2-akses $S '    await AR.wajib(conn, tid, [ba_id])' '    pass'
sab s3-penanda $S 'payload = {**body.model_dump(mode="json"), PENANDA: True}' 'payload = {**body.model_dump(mode="json")}'
sab s4-lewat-pagar $S 't = await KT.tulis_tx_manual(conn, ctx, ba_id, body, r)' 't = await KT.tulis_tx_manual(conn, ctx, ba_id, body, r, lewat_persetujuan=True)'
sab s5-ambang $S '    if wf is not None:                       #' '    if False:                       #'
sab s6-tak-ditandai $S '    await conn.execute(KP.SQL_TUNDA_POSTED, pid, t["bank_txn_id"])' '    pass'
sab s7-status $S '    if row["status"] != "menunggu":' '    if False:'
sab s8-daftar-campur $P " AND NOT (p.payload ? '_draf')" ''
sab s9-penyetuju $S '        if not await conn.fetchval(KP.SQL_LEVEL, wf["id"]):' '        if False:'
echo "pulih: $(run)"

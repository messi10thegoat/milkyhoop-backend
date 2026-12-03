#!/usr/bin/env bash
# Sabotase C6a persetujuan transfer: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_persetujuan_c6a.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-54s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_persetujuan.py; B=app/routers/bank_transfers.py; A=app/routers/approvals.py; X=app/services/kasbank_tulis.py
printf "%-54s %s\n" "kontrol:" "$(run)"
sab s1-flag-diabaikan $K 'return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True' 'return True'
sab s2-tanpa-workflow-tetap-butuh $K 'return await conn.fetchrow(SQL_WORKFLOW, tid, TIPE, Decimal(str(nilai)))' 'return await conn.fetchrow(SQL_WORKFLOW, tid, TIPE, Decimal(str(nilai))) or {"id": None, "name": "x"}'
sab s3-pending-boleh-posting $K 'if r["status"] == "pending":' 'if False:'
sab s4-ditolak-boleh-posting $K 'if r["status"] == "rejected":' 'if False:'
sab s5-belum-diajukan-lolos $K 'if r is None or r["status"] == "cancelled":' 'if False:'
sab s6-nilai-berubah-tetap-sah $K 'if Decimal(str(r["document_amount"])) != Decimal(str(nilai)):' 'if False:'
sab s7-pratinjau-menulis $K 'if bl is None:
            await conn.execute(SQL_GUGUR' 'if True:
            await conn.execute(SQL_GUGUR'
sab s8-setuju-sendiri-lolos $K 'ar["requested_by"] == ctx["user_id"]:' 'ar["requested_by"] != ctx["user_id"]:'
sab s9-setuju-sendiri-semua-tipe $K 'if ar["document_type"] == TIPE and ar["requested_by"]' 'if ar["requested_by"]'
sab s10-ajukan-ganda-lolos $K 'if terakhir and terakhir["status"] == "pending":' 'if False:'
sab s11-workflow-tanpa-level-lolos $K 'if not await conn.fetchval(SQL_LEVEL, wf["id"]):' 'if False:'
sab s12-tanpa-savepoint $K 'async with conn.transaction():  # savepoint' 'if True:  # savepoint'
sab s13-auto-post-nonaktif $K 'AUTO_POST_SETELAH_SETUJU = True' 'AUTO_POST_SETELAH_SETUJU = False'
sab s14-kegagalan-tak-dicatat $K 'await conn.execute(SQL_CATAT, ar["id"], f"AUTO_POST_GAGAL:{kode}: {msg}")' 'pass'
sab s15-pagar-hilang-di-pintu-posting $B 'await KP.pagar_posting(conn, ctx["tenant_id"], transfer_id, await conn.fetchval(' 'await (lambda *a: None)(conn, ctx["tenant_id"], transfer_id, await conn.fetchval('
sab s16-pratinjau-tanpa-blok $X 'await KP.pagar_posting(conn, tid, transfer_id, t["amount"], bl)' 'pass'
sab s17-create-tetap-auto-post $B 'body.model_copy(update={"auto_post": False}) if _wf else body' 'body'
sab s18-approve-tak-tolak-sendiri $A 'KP.tolak_setuju_sendiri(ar, ctx)' 'pass'
sab s19-approve-tak-posting $A 'posting = await KP.proses_setelah_setuju(conn, ctx, ar)' 'posting = None'
printf "%-54s %s\n" "pulih:" "$(run)"

#!/usr/bin/env bash
# Sabotase C4 setoran bank: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_setor.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_setor.py; B=app/routers/bank_deposits.py; P=app/middleware/permission_middleware.py; M=app/main.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-flag-diabaikan $K 'if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:' 'if False:'
sab s2-tabel-tak-dicek $K 'if (await conn.fetchval(SQL_TABEL)) is not True:' 'if False:'
sab s3-penampung-bukan-aset-lolos $K 'elif a["account_type"] != "ASSET":' 'elif False:'
sab s4-penampung-rekening-bank-lolos $K 'elif await conn.fetchrow(KT.SQL_REKENING_DARI_COA, uid, tid):' 'elif False:'
sab s5-tanpa-kunci-penasihat $K '        await conn.execute(SQL_KUNCI, f"BANK_DEPOSIT:{clearing_id}")' '        pass'
sab s6-item-aktif-diabaikan-di-sql $K 'i.tenant_id = $1 AND i.aktif)' 'i.tenant_id = $1)'
sab s7-jurnal-tak-efektif-ikut $K ' AND is_effective_journal(je.id)' ''
sab s8-pecahan-lolos $K 'if Decimal(r["jumlah"]) != Decimal(r["jumlah"]).to_integral_value():' 'if False:'
sab s9-total-salah $K 'total = sum((int(r["jumlah"]) for r in ada), 0)' 'total = sum((int(r["jumlah"]) for r in ada), 0) + 1'
sab s10-void-tak-melepas-item $K '    await conn.execute(SQL_ITEM_LEPAS, batch_id, tid)' '    pass'
sab s11-lepas-malas-hilang $K '    await conn.execute(SQL_LEPAS_MALAS, tid)
    return list(' '    return list('
sab s12-void-ganda-lolos $K 'if b["status"] == "void" or b["bt_status"] == "VOIDED":' 'if False:'
sab s13-item-tak-ditulis $K 'for x in r["items"]:
        await conn.execute(SQL_ITEM_INS' 'for x in []:
        await conn.execute(SQL_ITEM_INS'
sab s14-item-ganda-dibolehkan $K 'elif len({str(i) for i in item_ids}) != len(item_ids):' 'elif False:'
sab s15-hanya-debit-diabaikan $K 'jl.account_id = $2 AND jl.debit > 0' 'jl.account_id = $2'
sab s16-buat-tanpa-pagar-flag $B '            await KS.siap(conn, ctx["tenant_id"])
            r = await _rencana' '            r = await _rencana'
sab s17-izin-void-hilang $P '    (r"^/api/bank-deposits/[^/]+/void$", ["POST"], "kas_bank", "V"),' ''
sab s18-router-tak-terpasang $M '    bank_deposits.router, prefix="/api/bank-deposits", tags=["bank-deposits"]' '    bank_transfers.router, prefix="/api/bank-deposits-x", tags=["bank-deposits"]'
printf "%-44s %s\n" "pulih:" "$(run)"

#!/usr/bin/env bash
# Sabotase C6b (persetujuan Uang Masuk/Keluar): tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_persetujuan_c6b.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; [ -f "$f" ] || { echo "BERKAS TAK ADA: $f"; return; }; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-46s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
P=app/services/kasbank_persetujuan.py; K=app/services/kasbank_tulis.py; B=app/routers/bank_accounts.py
printf "%-46s %s\n" "kontrol:" "$(run)"
sab s1-pagar-satu-pintu-dicabut $K '        await KP.pagar_langsung(conn, ctx["tenant_id"], amount)' '        pass'
sab s2-pagar-sesudah-penulisan $K '        from . import kasbank_persetujuan as KP
        await KP.pagar_langsung(conn, ctx["tenant_id"], amount)' '        from . import kasbank_persetujuan as KP'
sab s3-posting-tanpa-tanda-lewat $P 'body, r, lewat_persetujuan=True)' 'body, r)'
sab s4-pagar-langsung-selalu-lolos $P '    wf = await butuh(conn, tid, jumlah, TIPE_TX)
    if wf is not None:' '    wf = None
    if wf is not None:'
sab s5-butuh-abaikan-tipe $P 'return await conn.fetchrow(SQL_WORKFLOW, tid, tipe, Decimal(str(nilai)))' 'return await conn.fetchrow(SQL_WORKFLOW, tid, TIPE, Decimal(str(nilai)))'
sab s6-setuju-sendiri-hanya-transfer $P 'if ar["document_type"] in TIPE_SEMUA and' 'if ar["document_type"] == TIPE and'
sab s7-posting-tanpa-savepoint $P '    try:
        async with conn.transaction():
            t = await _posting_tx(conn, ctx, ar["document_id"])' '    try:
        if True:
            t = await _posting_tx(conn, ctx, ar["document_id"])'
sab s8-buang-boleh-saat-menunggu $P '    if r is not None and r["status"] == "pending":
        _tolak("TX_MASIH_MENUNGGU")' '    if False:
        _tolak("TX_MASIH_MENUNGGU")'
sab s9-posting-ulang-terima-pending $P '    if r["status"] == "pending":
        _tolak("MENUNGGU_PERSETUJUAN", lv=r["current_level"])
    if r["status"] == "rejected":
        _tolak("PERSETUJUAN_DITOLAK")
    if r["status"] != "approved":' '    if r["status"] == "rejected":
        _tolak("PERSETUJUAN_DITOLAK")
    if r["status"] not in ("approved", "pending"):'
sab s10-endpoint-tak-menahan $B '                if _wf is not None:
                    _ap = await KP.ajukan_tx' '                if False:
                    _ap = await KP.ajukan_tx'
sab s11-ambil-tanpa-kunci-baris $P 'WHERE id = $1 AND tenant_id = $2 FOR UPDATE"""' 'WHERE id = $1 AND tenant_id = $2"""'
sab s12-pembalik-tanpa-pagar-berisi ../migrations/V526__bank_transaction_pending_ROLLBACK.sql "    RAISE EXCEPTION 'V526 rollback: bank_transaction_pending sudah berisi data -- hentikan';" '    NULL;'
sab s13-migrasi-tanpa-rls ../migrations/V526__bank_transaction_pending.sql 'ALTER TABLE bank_transaction_pending FORCE ROW LEVEL SECURITY;' '-- (tanpa RLS)'
sab s14-kode-galatberkode-hilang-lagi $P '    kode = getattr(e, "code", None) or (d.get("code") if isinstance(d, dict) else None)' '    kode = d.get("code") if isinstance(d, dict) else None'
printf "%-46s %s\n" "pulih:" "$(run)"

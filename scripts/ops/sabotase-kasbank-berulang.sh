#!/usr/bin/env bash
# Sabotase C5 transaksi berulang: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_berulang.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-46s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_berulang.py; B=app/routers/bank_recurring.py; P=app/middleware/permission_middleware.py; M=app/main.py
printf "%-46s %s\n" "kontrol:" "$(run)"
sab s1-flag-diabaikan $K 'if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:' 'if False:'
sab s2-tabel-tak-dicek $K 'if (await conn.fetchval(SQL_TABEL)) is not True:' 'if False:'
sab s3-tanpa-kunci-penasihat $K '    await conn.execute(SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
    t = await conn.fetchrow(SQL_BACA_KUNCI' '    t = await conn.fetchrow(SQL_BACA_KUNCI'
sab s4-klik-ganda-lolos $K 'if t["next_date"] != tanggal_jadwal:' 'if False:'
sab s5-pagar-penulis-dilewati $K 'r = await KT.rencana_tx_manual(conn, tid, t["bank_account_id"], body, pratinjau=False)' 'r = await KT.rencana_tx_manual(conn, tid, t["bank_account_id"], body, pratinjau=True)'
sab s6-tanggal-hari-ini $K 'body = badan(payload, t["next_date"], model)' 'body = badan(payload, __import__("datetime").date.today(), model)'
sab s7-status-tak-diperiksa $K 'if t["status"] != "active":' 'if False:'
sab s8-tanpa-filter-tenant $K 'WHERE id = $1 AND tenant_id = $2 FOR UPDATE"' 'WHERE id = $1 FOR UPDATE"'
sab s9-jadwal-melayang $K 'berikut = tanggal_ke(t["start_date"], t["frequency"], t["interval_count"], n)' 'berikut = tanggal_ke(t["next_date"], t["frequency"], t["interval_count"], 1)'
sab s10-end-date-tak-menutup $K 'status = "ended" if t["end_date"] is not None and berikut > t["end_date"] else "active"' 'status = "active"'
sab s11-templat-struktural-lolos $K '    if struktural:' '    if False:'
sab s12-skema-tak-divalidasi $K '        raise galat("BERULANG_TEMPLAT_TIDAK_SAH", 422, rinci=str(e)[:300])' '        return'
sab s13-generate-tanpa-pagar-flag $B '            await KB.siap(conn, ctx["tenant_id"])
            h = await KB.eksekusi' '            h = await KB.eksekusi'
sab s14-izin-generate-hilang $P '    (r"^/api/bank-recurring/[^/]+/generate$", ["POST"], "kas_bank", "C"),' ''
sab s15-router-tak-terpasang $M '    bank_recurring.router, prefix="/api/bank-recurring", tags=["bank-recurring"]' '    bank_transfers.router, prefix="/api/bank-recurring-x", tags=["bank-recurring"]'
sab s16-interval-diabaikan-di-teks $K 'return f"Setiap {u}" if int(interval) == 1 else' 'return f"Setiap {u}" if True else'
sab s17-pajak-multibaris-diabaikan $K '        if tc:
            tot += hitung_pajak(int(b["amount"]), tc)' '        if False:
            tot += hitung_pajak(int(b["amount"]), tc)'
sab s18-due-tanpa-ringkasan $B '"data": data, **KB.ringkas_jatuh_tempo(data)}' '"data": data}'
sab s19-nama-bank-tanpa-tenant $K 'FROM bank_accounts WHERE tenant_id = $1 AND id = ANY' 'FROM bank_accounts WHERE id = ANY'
sab s20-masuk-keluar-tertukar $K 'masuk = sum(b["amount"] for b in baris if b["payload"].get("direction") == "in")' 'masuk = sum(b["amount"] for b in baris if b["payload"].get("direction") == "out")'
sab s21-tanggal-teks-hilang $K '"next_date_text": tanggal_pendek(b["next_date"]) if b.get("next_date") else None' '"next_date_text": None'
sab s22-kueri-per-baris-bukan-per-halaman $K 'bank = {str(r["id"]): r["account_name"] for r in await conn.fetch(SQL_NAMA_BANK, tid, bank_ids)}' 'bank = {}'
printf "%-46s %s\n" "pulih:" "$(run)"

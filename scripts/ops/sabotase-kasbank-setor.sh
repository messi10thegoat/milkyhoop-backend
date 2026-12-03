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
sab s1-flag-diabaikan $K 'if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        raise galat("SETORAN_NONAKTIF", 403)' 'if False:
        raise galat("SETORAN_NONAKTIF", 403)'
sab s2-tabel-tak-dicek $K 'if (await conn.fetchval(SQL_TABEL)) is not True:' 'if False:'
sab s3-penampung-bukan-aset-lolos $K 'if a["account_type"] != "ASSET":' 'if False:'
sab s4-penampung-rekening-bank-lolos $K '    if is_bank:
        return "PENAMPUNG_AKUN_BANK"' '    if False:
        return "PENAMPUNG_AKUN_BANK"'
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
sab s19-header-lolos $K 'if a["is_header"]:' 'if False:'
sab s20-nonaktif-lolos $K 'if not a["is_active"]:' 'if False:'
sab s21-daftar-tak-pakai-aturan $K 'if alasan_penampung(r, r["is_bank"]) is None]' 'if True]'
sab s22-daftar-uang-muka-ikut $K 'kand = [r for r in kand if r["account_code"] not in um]' 'kand = kand'
sab s23-total-tertahan-nol $K 'tot = int(x["total"]) if x else 0' 'tot = 0'
sab s24-daftar-tanpa-paginasi $K 'LIMIT $2 OFFSET $3")' '")'
sab s25-rute-clearing-hilang $B '@router.get("/clearing-accounts")' '@router.get("/clearing-accounts-x")'
sab s26-validasi-uang-muka-hilang $K 'elif await uang_muka_kode(conn, tid, [uid]):' 'elif False:'
RP=app/routers/receive_payments.py
sab s27-terima-flag-diabaikan $K '    if (await conn.fetchval(SQL_FLAG, tid, FLAG)) is not True:
        return False' '    if False:
        return False'
sab s28-terima-rekening-ikut-diperiksa $K '    if await conn.fetchval(SQL_ADALAH_REKENING, tid, akun["id"]):
        return' '    if False:
        return'
sab s29-terima-uang-muka-lolos $K '    if await uang_muka_kode(conn, tid, [akun["id"]]):
        raise galat' '    if False:
        raise galat'
sab s30-terima-giro-ikut-diperiksa $RP 'if dari_coa and giro is None:' 'if dari_coa:'
sab s31-terima-tak-dipanggil $RP '        penampung = await pagar_terima_ke_penampung(conn, str(ctx["tenant_id"]), bank_account)' '        pass'
sab s32-terima-semua-id-diperiksa $RP 'if dari_coa and giro is None:' 'if giro is None:'
sab s33-metode-penampung-tak-cash $RP '        metode = "cash"   # penampung' '        pass   # penampung'
sab s34-override-klien-ditimpa $RP '    if penampung and not metode_klien_sah(body.payment_method):' '    if penampung:'
sab s35-penampung-selalu-false $RP '    penampung = False
    if dari_coa and giro is None:' '    penampung = False
    if False:'
sab s36-pagar-tak-mengembalikan-true $K '    return True


async def uang_muka_kode' '    return False


async def uang_muka_kode'
printf "%-44s %s\n" "pulih:" "$(run)"

#!/usr/bin/env bash
# Sabotase E1-E3 ekspor Kas&Bank: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau. Pola basi = AssertionError (grep).
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T="tests/unit/test_kasbank_ekspor_daftar_e123.py"
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) OPENAI_API_KEY=dummy PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert s.count(a)==1, "pola harus unik (%d): %s"%(s.count(a),a); open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-44s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"; }
K=app/services/kasbank_ekspor_daftar.py; D=app/routers/bank_deposits.py; B=app/routers/bank_recurring.py; X=app/routers/bank_reconciliation.py
printf "%-44s %s\n" "kontrol:" "$(run)"
sab s1-rekon-bagian-tercocok-hilang $K '("Tercocok", "tercocok"), ' ''
sab s2-rekon-selisih-salah $K '["Selisih", u(r["selisih"])]' '["Selisih", u(r["saldo_buku"])]'
sab s3-rekon-angka-teks-bukan-angka $K 'baris.append([judul, b["tanggal"], b["keterangan"], b["referensi"] or "", A(u(b["jumlah"]), b["jumlah"])])' 'baris.append([judul, b["tanggal"], b["keterangan"], b["referensi"] or "", u(b["jumlah"])])'
sab s4-setoran-void-ikut-total $K 'aktif = [d for d in data if d["status"] == "posted"]' 'aktif = list(data)'
sab s5-setoran-label-status $K '{"posted": "Disetor", "void": "Dibatalkan"}' '{"posted": "posted", "void": "void"}'
sab s6-berulang-arah-terbalik $K '"Masuk" if d["payload"].get("direction") == "in" else "Keluar"' '"Keluar" if d["payload"].get("direction") == "in" else "Masuk"'
sab s7-berulang-total-keluar-hanya-out $K 'keluar = sum(d["amount"] for d in data if d["payload"].get("direction") != "in")' 'keluar = 0'
sab s8-berulang-judul-jatuh-tempo $K '" (jatuh tempo)" if jatuh_tempo else ""' '""'
sab s9-setoran-export-setelah-id $D '@router.get("/export")' '@router.get("/export-x")'
sab s10-berulang-export-setelah-id $B '@router.get("/export")' '@router.get("/export-x")'
sab s11-setoran-tanpa-siap $D '        await KS.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(KS.SQL_DAFTAR, ctx["tenant_id"], EK.MAKS_BARIS + 1, 0)' '        rows = await conn.fetch(KS.SQL_DAFTAR, ctx["tenant_id"], EK.MAKS_BARIS + 1, 0)'
sab s12-berulang-jatuh-tempo-diabaikan $B "AND status = 'active' AND next_date <= \$2 ORDER BY next_date, nama LIMIT \$3" "AND next_date <= \$2 ORDER BY next_date, nama LIMIT \$3"
sab s13-rekon-xlsx-dicabut $X 'Literal["json", "csv", "xlsx"] = Query("json")):
    """C3-laporan' 'Literal["json", "csv"] = Query("json")):
    """C3-laporan'
sab s14-format-tak-sah-lolos $D '    if format not in ("xlsx", "csv"):' '    if False:'
printf "%-44s %s\n" "pulih:" "$(run)"

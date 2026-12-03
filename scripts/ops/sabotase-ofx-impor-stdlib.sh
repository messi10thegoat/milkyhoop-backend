#!/bin/bash
# Sabotase perbaikan impor OFX sesi (tanpa ofxparse): tiap sabotase WAJIB membuat >=1 tes merah; kontrol & pulih hijau.
cd "$(dirname "$0")/../../backend/api_gateway" || exit 2
T="tests/unit/test_rekon_impor_ofx_http.py tests/unit/test_rekon_impor_ofx_stdlib.py tests/unit/test_bankfeed_parser_ofx.py"
R=app/routers/bank_reconciliation.py; P=app/services/bankfeed_parser.py
# cache bytecode BARU tiap putaran (edit berukuran sama -> .pyc basi)
run(){ PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. /tmp/vt/bin/python -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab(){ # berkas, lama, baru, nama
  cp "$1" /tmp/sabofx.bak
  python3 - "$1" "$2" "$3" <<'PY'
import sys
p,a,b=sys.argv[1:4]; s=open(p).read()
assert a in s, "pola sabotase tak ditemukan: "+a
open(p,"w").write(s.replace(a,b,1))
PY
  echo "$4:"; run; cp /tmp/sabofx.bak "$1"
}
echo kontrol:; run
sab $R '                from ..services.bankfeed_parser import ofx_baris_sesi
' '                from ofxparse import OfxParser  # SABOTASE: jalur lama
                from ..services.bankfeed_parser import ofx_baris_sesi
' "s1-router-kembali-ke-ofxparse"
sab $P '        elif t.jumlah == 0:
            r["jenis"] = "nol"' '        elif False:
            r["jenis"] = "nol"' "s2-nominal-nol-bukan-benign"
sab $P '            r.update(jenis="galat", pesan=t.galat, alasan=' '            raise ValueError(t.galat)
            r.update(jenis="galat", pesan=t.galat, alasan=' "s3-satu-baris-rusak-menggagalkan-berkas"
sab $P 't.memo or t.nama or "No description"' 't.nama or t.memo or "No description"' "s4-deskripsi-NAME-didahulukan"
sab $P 'kredit=t.jumlah > 0)' 'kredit=t.jumlah < 0)' "s5-arah-kredit-terbalik"
sab $P '"referensi": t.fitid,' '"referensi": None,' "s6-FITID-tak-disimpan"
sab $P 'alasan="unparseable_date" if t.galat_jenis == "tanggal" else "unparseable_amount")' 'alasan="row_exception")' "s7-galat-parse-salah-kelas-jadi-500"
sab $R '                    raise HTTPException(
                        status_code=400, detail=f"Failed to parse OFX: {str(e)}"
                    )' '                    raise HTTPException(
                        status_code=500, detail=f"Failed to parse OFX: {str(e)}"
                    )' "s8-bukan-OFX-jadi-500"
sab $P '    for n, b in enumerate(_OFX_BLOK.findall(teks), 1):' '    for n, b in enumerate(_OFX_BLOK.findall(teks)[:1], 1):' "s9-hanya-transaksi-pertama"
sab $R '                begin_bal = first_marker.get("running_balance")
                if begin_bal is not None:' '                begin_bal = first_marker.get("running_balance") or 0
                if True:' "s10-marker-tanpa-saldo-menimpa-saldo-awal-dengan-0"
sab $R '                    end_bal = last_marker.get("running_balance")
                    if end_bal is not None:' '                    end_bal = last_marker.get("running_balance") or 0
                    if True:' "s11-marker-tanpa-saldo-menimpa-saldo-akhir-dengan-0"
sab $R '                if begin_bal is not None:' '                if begin_bal:' "s12-saldo-nol-sah-ikut-dilewati"
echo pulih:; run
git diff --stat -- app | tail -1

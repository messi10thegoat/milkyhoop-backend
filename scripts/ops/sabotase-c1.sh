#!/bin/bash
# Sabotase C1 (uang): tiap mutasi pada kasbank_multibaris.py HARUS membuat tes merah; kontrol (tanpa mutasi) hijau. Jalankan dari backend/api_gateway.
# Pemakaian: PY=/tmp/vt/bin/python bash ../../scripts/ops/sabotase-c1.sh   (rc 0 = semua mutasi terbukti merah)
PY=${PY:-python3}; F=app/services/kasbank_multibaris.py; cp $F /tmp/kmb.sab.orig; rc=0
run(){ PYTHONPATH=. $PY -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" tests/unit/test_kasbank_multibaris.py 2>&1 | tail -1; }
echo "kontrol: $(run)"; run | grep -q "failed" && { echo "KONTROL MERAH"; exit 2; }
mut(){ cp /tmp/kmb.sab.orig $F; python3 - "$1" "$2" <<'P'
import sys
p="app/services/kasbank_multibaris.py"; s=open(p).read(); a,b=sys.argv[1],sys.argv[2]
assert s.count(a)==1,a; open(p,"w").write(s.replace(a,b))
P
  r=$(run); echo "$3: $r"; echo "$r" | grep -q failed || { echo "  ^ TIDAK MERAH!"; rc=1; }; }
mut 'sisi_bank = (bank_coa, Decimal(total), Decimal(0), memo_umum)' 'sisi_bank = (bank_coa, Decimal(sub), Decimal(0), memo_umum)' "a1 jurnal tak seimbang (sisi bank tanpa pajak)"
mut 'for (coa, kode), n in per_akun.items():' 'for (coa, kode), n in list(per_akun.items())[:0]:' "a2 baris pajak hilang dari jurnal"
mut 'rounding=ROUND_HALF_UP' 'rounding="ROUND_DOWN"' "b1 pembulatan PPN turun"
mut 'return int((Decimal(jumlah) * num / den *' 'return int((Decimal(jumlah) * 1 *' "b2 faktor DPP diabaikan"
mut 'total = sub + pajak_total' 'total = sub' "c total header = Σ baris tanpa pajak"
cp /tmp/kmb.sab.orig $F; exit $rc

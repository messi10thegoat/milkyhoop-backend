#!/usr/bin/env bash
# Harness Tahap 2 BUG-492/501 (2 Des): (1) nol migrasi; (2) app/ HANYA milkybook/{inti/putaran.py,inti/registri.py,inti/penyimpanan.py,paket/pembelian.py,pengetahuan/pembelian.md};
# (3) /api/bills tak disentuh; (4) pengetahuan memuat jenis_dokumen + paket pembelian berjenis_berkas.
POHON=${POHON:-/root/mbt2}; cd "$POHON" || { echo rc=1; exit 1; }
D=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$D" HEAD | grep -Ei "(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$" || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$D" HEAD -- backend/api_gateway/app/ | grep -vE "^backend/api_gateway/app/milkybook/(inti/putaran\.py|inti/registri\.py|inti/penyimpanan\.py|paket/pembelian\.py|pengetahuan/pembelian\.md)$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya berkas milkybook yang disepakati" || { echo "GAGAL (2) $a"; g=1; }
b=$(git diff --name-only "$D" HEAD | grep -E "routers/bills|services/bills" || true); [ -z "$b" ] && echo "ok (3) /api/bills tak disentuh" || { echo "GAGAL (3) $b"; g=1; }
grep -q "jenis_dokumen" backend/api_gateway/app/milkybook/pengetahuan/pembelian.md && grep -q 'jenis_berkas=frozenset({"nota_pembelian_barang"})' backend/api_gateway/app/milkybook/paket/pembelian.py && echo "ok (4) pengetahuan + jenis_berkas" || { echo "GAGAL (4)"; g=1; }
[ $g = 0 ] && echo rc=0 || echo rc=1

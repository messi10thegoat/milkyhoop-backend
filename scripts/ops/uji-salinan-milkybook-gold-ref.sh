#!/usr/bin/env bash
# Harness MilkyBook gold reference langkah 2 (1 Des 2026). Tanpa migrasi DB -> salinan DB tak relevan; yang diperiksa = PAGAR perubahan:
#  (1) nol berkas migrasi/sql di diff; (2) inti/ MilkyBook tak mengimpor paket modul (metrik plug-in);
#  (3) setiap baris pola izin (ROUTE_PERMISSIONS / _ATAU) yang DITAMBAH/DIHAPUS hanya untuk /api/milkybook/ (perubahan peran = tabel F/F2 saja);
#  (4) jumlah baris ROUTE_PERMISSIONS non-milkybook TETAP. Cetak "rc=0" HANYA bila semua lulus.
POHON=${POHON:-/root/milkyhoop-dev-mbgold}; cd "$POHON" || { echo "rc=1"; exit 1; }
DASAR=$(git merge-base HEAD deploy/master); gagal=0
m=$(git diff --name-only "$DASAR" HEAD | grep -Ei '(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$' || true)
[ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) ada migrasi/sql: $m"; gagal=1; }
i=$(grep -rnE 'paket(\.| import )(pembelian|penawaran|penjualan_baca)' backend/api_gateway/app/milkybook/inti || true)
[ -z "$i" ] && echo "ok (2) inti tanpa impor paket modul" || { echo "GAGAL (2) inti mengimpor paket: $i"; gagal=1; }
P=backend/api_gateway/app/middleware/permission_middleware.py
b=$(git diff "$DASAR" HEAD -- "$P" | grep -E '^[+-] +\(r"\^' | grep -v '/api/milkybook/' || true)
[ -z "$b" ] && echo "ok (3) pola izin berubah hanya /api/milkybook/" || { echo "GAGAL (3) pola izin non-milkybook berubah:"; echo "$b"; gagal=1; }
n0=$(git show "$DASAR:$P" | grep -cE '^ +\(r"\^' ); n1=$(grep -cE '^ +\(r"\^' "$P"); m0=$(git show "$DASAR:$P" | grep -E '^ +\(r"\^' | grep -c '/api/milkybook/'); m1=$(grep -E '^ +\(r"\^' "$P" | grep -c '/api/milkybook/')
[ $((n0 - m0)) -eq $((n1 - m1)) ] && echo "ok (4) pola non-milkybook tetap $((n1 - m1))" || { echo "GAGAL (4) pola non-milkybook $((n0 - m0)) -> $((n1 - m1))"; gagal=1; }
echo "pola milkybook: $m0 -> $m1"
[ $gagal = 0 ] && echo "rc=0" || echo "rc=1"

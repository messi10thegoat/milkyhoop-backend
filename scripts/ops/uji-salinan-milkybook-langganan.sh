#!/usr/bin/env bash
# Harness MilkyBook MODE LANGGANAN (1 Des 2026). Tanpa migrasi DB -> yang diperiksa = PAGAR perubahan izin/otentikasi:
#  (1) nol migrasi/sql; (2) pola izin (ROUTE_PERMISSIONS/SKIP/WRITE_EXEMPT) yang ditambah/dihapus HANYA /api/milkybook/pekerja/;
#  (3) auth_middleware: nol baris dihapus, baris ditambah <= 12 dan memuat _is_milkybook_pekerja; (4) MILKYBOOK_MODE bawaan = api.
POHON=${POHON:-/root/milkyhoop-dev-mbgold}; cd "$POHON" || { echo "rc=1"; exit 1; }
DASAR=$(git merge-base HEAD deploy/master); gagal=0
m=$(git diff --name-only "$DASAR" HEAD | grep -Ei '(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$' || true)
[ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; gagal=1; }
PM=backend/api_gateway/app/middleware/permission_middleware.py
b=$(git diff "$DASAR" HEAD -- "$PM" | grep -E '^[+-] +\(?r"\^' | grep -v '/api/milkybook/pekerja/' || true)
[ -z "$b" ] && echo "ok (2) pola izin berubah hanya /api/milkybook/pekerja/" || { echo "GAGAL (2):"; echo "$b"; gagal=1; }
AM=backend/api_gateway/app/middleware/auth_middleware.py
hapus=$(git diff "$DASAR" HEAD -- "$AM" | grep -cE '^-[^-]' || true); tambah=$(git diff "$DASAR" HEAD -- "$AM" | grep -cE '^\+[^+]' || true)
if [ "$hapus" = 0 ] && [ "$tambah" -le 12 ] && git diff "$DASAR" HEAD -- "$AM" | grep -q '_is_milkybook_pekerja'; then echo "ok (3) auth: +$tambah/-0, hanya bypass pekerja"; else echo "GAGAL (3) auth +$tambah/-$hapus"; gagal=1; fi
grep -q '(env.get("MILKYBOOK_MODE") or "api")' backend/api_gateway/app/milkybook/inti/konfigurasi.py && echo "ok (4) bawaan api" || { echo "GAGAL (4) bawaan mode"; gagal=1; }
[ $gagal = 0 ] && echo "rc=0" || echo "rc=1"

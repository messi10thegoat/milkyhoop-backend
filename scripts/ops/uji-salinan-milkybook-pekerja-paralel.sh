#!/usr/bin/env bash
# Harness pekerja PARALEL (1 Des 2026): (1) nol migrasi; (2) di backend/api_gateway/app/ HANYA pengetahuan/pembelian.md (prompt; tanpa kode);
# (3) unit systemd: MemoryMax=1536M, NoNewPrivileges/ProtectSystem/PrivateTmp tetap; (4) skrip token tanpa set -x aktif.
POHON=${POHON:-/root/mbpar}; cd "$POHON" || { echo "rc=1"; exit 1; }
DASAR=$(git merge-base HEAD deploy/master); g=0
m=$(git diff --name-only "$DASAR" HEAD | grep -Ei '(^|/)(migrations?|V[0-9]+)[^/]*|\.sql$' || true); [ -z "$m" ] && echo "ok (1) nol migrasi" || { echo "GAGAL (1) $m"; g=1; }
a=$(git diff --name-only "$DASAR" HEAD -- backend/api_gateway/app/ | grep -v "^backend/api_gateway/app/milkybook/pengetahuan/pembelian.md$" || true); [ -z "$a" ] && echo "ok (2) app/ hanya pengetahuan/pembelian.md" || { echo "GAGAL (2) $a"; g=1; }
S=scripts/ops/milkybook-pekerja-pasang-server.sh
for x in "MemoryMax=1536M" "NoNewPrivileges=yes" "ProtectSystem=strict" "PrivateTmp=yes" "User=\$U"; do grep -qF "$x" "$S" || { echo "GAGAL (3) $x"; g=1; }; done; [ $g = 0 ] && echo "ok (3) unit ter-hardening + MemoryMax 1536M"
grep -qE '^[[:space:]]*set -x' scripts/ops/milkybook-pekerja-token.sh && { echo "GAGAL (4) set -x"; g=1; } || echo "ok (4) token tanpa set -x"
[ $g = 0 ] && echo "rc=0" || echo "rc=1"

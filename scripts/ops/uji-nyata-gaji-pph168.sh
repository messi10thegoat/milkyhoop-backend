#!/usr/bin/env bash
# Uji nyata PPh21 PMK168 di kaos (SELALU ROLLBACK). KODE = pohon $KODE (bawaan server utama; untuk calon: worktree cabang). Jalankan di SERVER.
set -uo pipefail
KODE=${KODE:-/root/milkyhoop-dev}; G=milkyhoop-dev-api_gateway; AKAR="$(cd "$(dirname "$0")/../.." && pwd)"
E=$(mktemp /root/.pph168-env-XXXX); chmod 600 "$E"; trap 'rm -f "$E"' EXIT
docker exec "$G" printenv DATABASE_URL | sed 's/^/DATABASE_URL=/' > "$E"
IMG=$(docker inspect "$G" --format '{{.Config.Image}}')
docker run --rm --network milkyhoop_dev_network --env-file "$E" -v "$KODE/backend:/app/backend:ro" -v "$AKAR/scripts/ops/uji-nyata-gaji-pph168.py:/h.py:ro" \
  -w /app/backend/api_gateway --entrypoint python "$IMG" -I /h.py 2>&1 | grep -v -E "^(INFO|DEBUG|WARNING)"; exit "${PIPESTATUS[0]}"

#!/usr/bin/env bash
# Uji nyata rute penuh rekon impor fix di kaos (SELALU ROLLBACK). Kode LIVE = pohon server utama. Jalankan di SERVER.
set -uo pipefail
UTAMA=/root/milkyhoop-dev; G=milkyhoop-dev-api_gateway; AKAR="$(cd "$(dirname "$0")/../.." && pwd)"
E=$(mktemp /root/.rekon-env-XXXX); chmod 600 "$E"; trap 'rm -f "$E"' EXIT
docker exec "$G" printenv DATABASE_URL | sed 's/^/DATABASE_URL=/' > "$E"
IMG=$(docker inspect "$G" --format '{{.Config.Image}}')
docker run --rm -e PYTHONPATH=/app:/app/backend/api_gateway --network milkyhoop_dev_network --env-file "$E" -v "$UTAMA/backend:/app/backend:ro" -v "$AKAR/scripts/ops/uji-nyata-bankfeed-berkas.py:/h.py:ro" \
  -w /app/backend/api_gateway --entrypoint python "$IMG" -I /h.py 2>&1 | grep -v -E "^(INFO|DEBUG|WARNING)"; exit "${PIPESTATUS[0]}"

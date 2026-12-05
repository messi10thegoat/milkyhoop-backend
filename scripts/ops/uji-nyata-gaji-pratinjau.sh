#!/usr/bin/env bash
# Dari Mac: skrip dikirim lewat stdin; tak ada berkas ditulis di server.
D="$(cd "$(dirname "$0")" && pwd)"
ssh root@159.89.202.160 'G=milkyhoop-dev-api_gateway; IMG=$(docker inspect $G --format "{{.Config.Image}}"); docker run --rm -i --network milkyhoop_dev_network --env-file <(docker exec $G printenv DATABASE_URL | sed "s/^/DATABASE_URL=/") -v /root/milkyhoop-dev/backend:/app/backend:ro -w /app/backend/api_gateway --entrypoint python $IMG -I - 2>&1' < "$D/uji-nyata-gaji-pratinjau.py" | grep -v -E "^(INFO|DEBUG|WARNING)"
exit "${PIPESTATUS[0]}"

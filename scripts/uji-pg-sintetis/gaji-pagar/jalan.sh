#!/bin/bash
# G1-G3 (run ganda 409 / periode tertutup 403) lewat HTTP di PG14 sekali-pakai: SKEMA-SAJA milkydb (salin-skema.sh) + seed sintetis. Pakai: jalan.sh <pohon-kode-LIVE> <folder sintetis>
W=$1; D=$2; N=be4gp-$$; ENVF=/root/milkyhoop-dev/.env; TANDA=/root/milkyhoop-dev/scripts/ops/uji_c3_tanda.py
docker run -d --rm --name $N --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=x -e POSTGRES_DB=uji postgres:14 >/dev/null
trap 'docker rm -f $N >/dev/null 2>&1' EXIT
for i in $(seq 40); do docker exec $N pg_isready -U postgres -d uji >/dev/null 2>&1 && break; sleep 1; done; sleep 2
bash $D/salin-skema.sh $N uji || exit 2
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $N)
docker run --rm -e DB_HOST=$IP -e DB_NAME=uji -e DB_USER=postgres -e DB_PASSWORD=x -e OPENAI_API_KEY=dummy -v "$W/backend:/app/backend:ro" -v "$TANDA:/tanda/uji_c3_tanda.py:ro" -v "$D/gaji-pagar/uji.py:/uji.py:ro" -v "$D/../httpuji.py:/tanda/httpuji.py:ro" -w /app/backend/api_gateway --entrypoint python milkyhoop-dev-api_gateway:latest /uji.py 2>&1 | grep -E "^(PASS|FAIL|HASIL|JAWABAN|catatan|kolom|Traceback|  File)|Error" | cut -c1-420
echo "rc-uji=${PIPESTATUS[0]}"

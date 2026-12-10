#!/bin/bash
# GET /api/payroll summary di Postgres KOSONG sekali-pakai (tanpa data produksi). Pakai: jalan.sh <worktree> <folder-skrip>
W=$1; D=$2; N=be4sumj-$$; docker run -d --rm --name $N --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=x -e POSTGRES_DB=uji postgres:14 >/dev/null
trap 'docker rm -f $N >/dev/null 2>&1' EXIT
for i in $(seq 30); do docker exec $N pg_isready -U postgres -d uji >/dev/null 2>&1 && break; sleep 1; done; sleep 2
docker exec -i $N psql -v ON_ERROR_STOP=1 -q -U postgres -d uji < $D/skema.sql || exit 2
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $N)
docker run --rm -e PGH=$IP -v "$W/backend:/app/backend:ro" -v $D/uji.py:/uji.py:ro -w /app/backend/api_gateway --entrypoint python milkyhoop-dev-api_gateway:latest /uji.py 2>&1 | grep -E "^(PASS|FAIL|HASIL|Traceback|  File)|Error" | cut -c1-200
echo "rc-uji=${PIPESTATUS[0]}"

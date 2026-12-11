#!/bin/bash
# jalan.sh <worktree> [sabotase]  -- PG KOSONG sekali-pakai (tmpfs), skema sintetis minimal (skema.sql), TANPA data produksi.
W=$1; SAB=${2:-}; D=/root/a8-sint; N=a8sint-$$
docker run -d --rm --name $N --tmpfs /var/lib/postgresql/data -e POSTGRES_PASSWORD=x -e POSTGRES_DB=uji postgres:14 -c max_connections=400 >/dev/null
trap 'docker rm -f '"$N"' >/dev/null 2>&1' EXIT
for i in $(seq 30); do docker exec $N pg_isready -U postgres -d uji >/dev/null 2>&1 && break; sleep 1; done; sleep 2
docker exec -i $N psql -v ON_ERROR_STOP=1 -q -U postgres -d uji < $D/skema.sql || exit 2
if [ "$SAB" = "sabotase" ]; then docker exec -i $N psql -v ON_ERROR_STOP=1 -q -U postgres -d uji < $D/sabotase.sql || exit 3; echo "SABOTASE-DIPASANG"; fi
IP=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}' $N)
docker run --rm -e PGH=$IP -e N=${N_TULIS:-8} -v "$W/backend:/app/backend:ro" -v $D/uji.py:/uji.py:ro -w /app/backend/api_gateway --entrypoint python milkyhoop-dev-api_gateway:latest /uji.py 2>&1 | grep -E "^(PASS|FAIL|HASIL|CONTOH|LUBANG|Traceback|  File|[A-Za-z]*Error)"

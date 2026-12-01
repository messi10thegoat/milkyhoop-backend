#!/usr/bin/env bash
# Token mesin pekerja MilkyBook (kontrak pekerja server syarat 3): dibuat DI SERVER, ditulis ke .env + env pekerja dalam SATU langkah.
# TIDAK PERNAH dicetak (tanpa set -x, tanpa echo nilai). root.
set -euo pipefail
set +x
ENV=${ENV_BE:-/root/milkyhoop-dev/.env}; U=mbpekerja; K=/home/$U/.config/milkybook-pekerja/env
[ "$(id -u)" = 0 ] || { echo "harus root"; exit 1; }
id "$U" >/dev/null 2>&1 || { echo "user $U belum ada (jalankan pasang-server dulu)"; exit 1; }
umask 077
T=$(openssl rand -hex 32)
cp -p "$ENV" "$ENV.bak-$(date +%Y%m%dT%H%M%S)"
chmod 600 "$ENV".bak-*
grep -v '^MILKYBOOK_PEKERJA_TOKEN=' "$ENV" > "$ENV.baru" || true
printf 'MILKYBOOK_PEKERJA_TOKEN=%s\n' "$T" >> "$ENV.baru"
chmod --reference="$ENV" "$ENV.baru"; chown --reference="$ENV" "$ENV.baru"; mv -f "$ENV.baru" "$ENV"
printf 'MILKYBOOK_URL=http://127.0.0.1:8001\nMILKYBOOK_PEKERJA_TOKEN=%s\n' "$T" > "$K.baru"
chown "$U:$U" "$K.baru"; chmod 600 "$K.baru"; mv -f "$K.baru" "$K"
n=${#T}; unset T
echo "token dipasang (panjang $n) di .env + $K; nilai tak dicetak. Restart BE (window_item) agar terbaca."

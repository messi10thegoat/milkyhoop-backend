#!/usr/bin/env bash
# Pasang pekerja MilkyBook DI SERVER (putusan pemilik LANGSUNG 1 Des; kontrak rantai/KONTRAK-milkybook-pekerja-server-20261201.md, GO MASTER).
# root. Idempoten. Membuat user mbpekerja (nologin, tanpa sudo/docker, home 700), menyalin pekerja.py (tmp + mv + cmp), menulis unit systemd,
# daemon-reload. Unit TIDAK dinyalakan (urutan: pemilik login langganan -> skrip token -> MODE=langganan + restart -> enable --now).
set -euo pipefail
SUMBER=${SUMBER:-/root/milkyhoop-dev/backend/api_gateway/ops/milkybook_pekerja/pekerja.py}
U=mbpekerja; H=/home/$U; UNIT=/etc/systemd/system/milkybook-pekerja.service
[ "$(id -u)" = 0 ] || { echo "harus root"; exit 1; }
[ -f "$SUMBER" ] || { echo "sumber tak ada: $SUMBER"; exit 1; }
if ! id "$U" >/dev/null 2>&1; then
  useradd --system --create-home --home-dir "$H" --shell /usr/sbin/nologin "$U"
  echo "user $U dibuat"
fi
for g in sudo docker; do id -nG "$U" | tr ' ' '\n' | grep -qx "$g" && { echo "TOLAK: $U anggota grup $g"; exit 1; }; done
chmod 700 "$H"
install -d -o "$U" -g "$U" -m 700 "$H/app" "$H/.config" "$H/.config/milkybook-pekerja"
T=$(mktemp "$H/app/.pekerja.XXXX"); cp "$SUMBER" "$T"; chown "$U:$U" "$T"; chmod 755 "$T"; mv -f "$T" "$H/app/pekerja.py"
cmp -s "$SUMBER" "$H/app/pekerja.py" && echo "pekerja.py tersalin (cmp sama)" || { echo "GAGAL cmp"; exit 1; }
cat > "$UNIT.tmp" <<UNITEOF
[Unit]
Description=Pekerja MilkyBook (langganan Claude; kontrak 1 Des 2026)
After=network-online.target
Wants=network-online.target

[Service]
User=$U
Group=$U
WorkingDirectory=$H
ExecStart=/usr/bin/python3 $H/app/pekerja.py
Environment=HOME=$H
Environment=PATH=$H/.local/bin:/usr/bin:/bin
NoNewPrivileges=yes
ProtectSystem=strict
ReadWritePaths=$H
PrivateTmp=yes
ProtectKernelTunables=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX
MemoryMax=1536M
CPUQuota=100%
TasksMax=64
Restart=on-failure
RestartSec=10

[Install]
WantedBy=multi-user.target
UNITEOF
mv -f "$UNIT.tmp" "$UNIT"; systemctl daemon-reload
echo "unit ditulis: $UNIT (BELUM dinyalakan)"
[ -x "$H/.local/bin/claude" ] && echo "claude: ada ($(sudo -u $U -H $H/.local/bin/claude --version 2>&1 | head -1))" || echo "claude BELUM terpasang untuk $U: pasang sbg $U (installer resmi) lalu pemilik login: sudo -u $U -H $H/.local/bin/claude"

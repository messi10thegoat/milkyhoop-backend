#!/usr/bin/env bash
# Pasang pekerja Mac MilkyBook (mode langganan; putusan pemilik LANGSUNG 1 Des 2026). Jalankan DI MAC pemilik.
# Menyalin pekerja.py ke ~/.milkybook-pekerja (BUKAN ~/Downloads: TCC memblokir launchd), memasang LaunchAgent, TIDAK menulis token:
# token mesin diisi pemilik/MASTER di ~/.config/milkybook-pekerja/env (chmod 600) — skrip hanya membuat templat bila belum ada.
set -euo pipefail
D="$(cd "$(dirname "$0")" && pwd)"; APP=~/.milkybook-pekerja; KONF=~/.config/milkybook-pekerja; PL=~/Library/LaunchAgents/com.milkyhoop.milkybook-pekerja.plist
mkdir -p "$APP" "$KONF" ~/Library/Logs
install -m 755 "$D/pekerja.py" "$APP/pekerja.py"
if [ ! -f "$KONF/env" ]; then
  umask 077; printf 'MILKYBOOK_URL=https://milkyhoop.com\nMILKYBOOK_PEKERJA_TOKEN=\n# CLAUDE_BIN=%s/.local/bin/claude\n' "$HOME" > "$KONF/env"
  echo "Templat $KONF/env dibuat (isi MILKYBOOK_PEKERJA_TOKEN dulu)."
fi
chmod 600 "$KONF/env"
cat > "$PL" <<P
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.milkyhoop.milkybook-pekerja</string>
  <key>ProgramArguments</key><array><string>/usr/bin/python3</string><string>$APP/pekerja.py</string></array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>EnvironmentVariables</key><dict><key>PATH</key><string>$HOME/.local/bin:/usr/local/bin:/usr/bin:/bin</string></dict>
  <key>StandardOutPath</key><string>$HOME/Library/Logs/milkybook-pekerja.log</string>
  <key>StandardErrorPath</key><string>$HOME/Library/Logs/milkybook-pekerja.log</string>
</dict></plist>
P
launchctl bootout "gui/$(id -u)/com.milkyhoop.milkybook-pekerja" 2>/dev/null || true
if grep -q '^MILKYBOOK_PEKERJA_TOKEN=.\+' "$KONF/env"; then
  launchctl bootstrap "gui/$(id -u)" "$PL" && echo "Pekerja jalan. Log: ~/Library/Logs/milkybook-pekerja.log"
else
  echo "Token belum diisi -> LaunchAgent TIDAK dinyalakan."
fi

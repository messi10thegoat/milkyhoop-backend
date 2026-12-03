#!/usr/bin/env bash
# Sabotase unit HEIC-415: tiap sabotase WAJIB merahkan >=1 tes; kontrol & pulih hijau.
set -u
R="$(cd "$(dirname "$0")/../.." && pwd)/backend/api_gateway"; cd "$R"
T=tests/unit/test_heic_tolak_415.py
run() { PYTHONPYCACHEPREFIX=$(mktemp -d) PYTHONPATH=.:../.. ${PY:-/tmp/vt/bin/python} -m pytest -q --noconftest -p no:cacheprovider --no-cov -o addopts="" $T 2>&1 | tail -1; }
sab() { # nama berkas lama baru
  local n="$1" f="$2"; cp "$f" "$f.bak"
  python3 - "$f" "$3" "$4" <<'PY'
import sys
f,a,b=sys.argv[1:]; s=open(f).read(); assert a in s, "pola hilang: "+a; open(f,"w").write(s.replace(a,b,1))
PY
  printf "%-52s %s\n" "$n:" "$(run)"; mv "$f.bak" "$f"
}
printf "%-52s %s\n" "kontrol:" "$(run)"
sab s1-chat-tak-menolak-heic app/routers/unified_chat.py 'if adalah_heic(f.filename, f.content_type):' 'if False:'
sab s2-chat-heic-kembali-diterima app/routers/unified_chat.py '    ".webp",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}' '    ".webp", ".heic",
}
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp", ".heic"}'
sab s3-intake-heic-diterima-lagi app/services/document_intake.py '    "image/webp": ".webp",
' '    "image/webp": ".webp",
    "image/heic": ".heic",
'
sab s4-intake-tak-menolak-awal app/services/document_intake.py 'if adalah_heic(f.filename, mime):' 'if False:'
sab s5-rute-heic-jadi-400 app/routers/document_intake.py 'status_code=415' 'status_code=400'
sab s6-ekstensi-disamarkan-lolos app/attachment_limits.py 'return (nama or "").lower().endswith(_HEIC_EKSTENSI) or (' 'return False or ('
sab s7-pesan-lampiran-iklankan-HEIC app/attachment_limits.py '"Jenis berkas tidak didukung. Gunakan gambar (JPG/PNG/WebP/GIF), "' '"Jenis berkas tidak didukung. Gunakan gambar (JPG/PNG/WebP/GIF/HEIC), "'
sab s8-jembatan-heic-kembali app/services/chat_document_bridge.py '"image/jpeg", "image/png", "image/webp",' '"image/jpeg", "image/png", "image/webp", "image/heic",'
printf "%-52s %s\n" "pulih:" "$(run)"

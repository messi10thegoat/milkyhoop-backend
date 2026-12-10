#!/usr/bin/env bash
# BACKEND: cek "server sibuk" yang MEMBLOKIR (exit 1), bukan dicetak lalu diabaikan (pelanggaran 23 Okt: harness jalan saat jendela BACKEND2).
# Pemakaian: ssh root@... '/root/milkyhoop-dev/scripts/ops/cek-sibuk.sh (atau /root/.backend-cek-sibuk.sh = symlink ke berkas ini) && <perintah berat>'
# B0f-ops (BE5, 10 Des; MASTER): "proses jendela" = HANYA proses yang menjalankan skripnya (`bash <jalur>/window_item.sh|mh-gerbang-merge.sh|apply_mig.sh`).
# Dulu: grep teks "window_item" pada SELURUH baris perintah -> baris ssh/`bash -c "..."` yang sekadar MEMUAT teks itu dihitung jendela kedua (SIBUK palsu, rc=6).
# Kini: argumen ke-2 harus jalur skrip (bukan -c), dan leluhur skrip ini (jendela pemanggil, shell ssh) dikecualikan otomatis.
# CEK_SIBUK_ABAIKAN tetap diterima tetapi TAK dipakai (leluhur sudah dikecualikan; mengurangi lagi bisa menutupi jendela nyata).
# CEK_SIBUK_HANYA_PROSES=1 = hanya periksa proses (untuk uji-cek-sibuk.sh).
RE='^(/usr/bin/|/bin/)?bash +[^ -][^ ]*(window_item|mh-gerbang-merge|apply_mig)\.sh( |$)'
anc=" $$ "; q=$$
while [ "${q:-0}" -gt 1 ] 2>/dev/null; do q=$(ps -o ppid= -p "$q" 2>/dev/null | tr -d ' '); [ -n "$q" ] || break; anc="$anc$q "; done
p=0
while read -r pid _; do
  case "$anc" in *" $pid "*) continue;; esac
  p=$((p + 1))
done < <(ps -eo pid=,args= | grep -E "^ *[0-9]+ +${RE#^}" | grep -v -e grep)
if [ "${CEK_SIBUK_HANYA_PROSES:-0}" = 1 ]; then
  if [ "$p" -gt 0 ]; then echo "SIBUK: proses jendela=$p"; exit 1; fi
  echo "BEBAS: proses=0"; exit 0
fi
c=$(docker ps --format "{{.Names}}" | grep -v "^milkyhoop-dev-" | grep -v pgjourney | wc -l)
l=$(cut -d" " -f1 /proc/loadavg)
if [ "$p" -gt 0 ] || [ "$c" -gt 0 ] || awk "BEGIN{exit !($l >= 2)}"; then
  echo "SIBUK: proses jendela=$p kontainer sekali-pakai=$c load=$l -- BATAL"; exit 1
fi
echo "BEBAS: proses=0 kontainer=0 load=$l"

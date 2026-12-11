#!/usr/bin/env bash
# Uji DUA ARAH cek-sibuk.sh (B0f-ops, 10 Des). Tak menyentuh jendela nyata: skrip tiruan bernama window_item.sh di direktori sementara.
# 1) tanpa jendela, dengan baris yang hanya MEMUAT teks (ssh/bash -c/sh -c/grep) -> BEBAS
# 2) satu jendela tiruan -> SIBUK proses=1 (kontrol merah: alat BISA menyala)
# 3) dua jendela tiruan -> SIBUK proses=2
# 4) jendela yang memanggil cek-sibuk dirinya tak dihitung (leluhur dikecualikan)
# Pakai: scripts/ops/uji-cek-sibuk.sh   (butuh server tanpa jendela nyata: cek-sibuk penuh dulu)
D=$(cd "$(dirname "$0")" && pwd); T=$(mktemp -d); gagal=0
trap 'kill $(jobs -p) 2>/dev/null; rm -rf "$T"' EXIT
printf '#!/bin/bash\nsleep 60\n' > "$T/window_item.sh"; chmod +x "$T/window_item.sh"
cek() { CEK_SIBUK_HANYA_PROSES=1 bash "$D/cek-sibuk.sh"; }
ok() { if [ "$1" = "$2" ]; then echo "LULUS  $3"; else echo "GAGAL  $3 (rc=$2, harap $1)"; gagal=1; fi; }
bash -c ': window_item.sh mh-gerbang-merge.sh apply_mig.sh; sleep 60' & bash -c "sleep 60 # /root/window_item.sh B0" & sh -c 'sleep 60; echo window_item.sh' &
sleep 1; r=$(cek); ok 0 $? "baris yang hanya memuat teks bukan jendela: $r"
bash "$T/window_item.sh" & sleep 1; r=$(cek); ok 1 $? "satu jendela tiruan -> SIBUK: $r"
bash "$T/window_item.sh" & sleep 1; r=$(cek); ok 1 $? "dua jendela tiruan -> SIBUK: $r"; echo "$r" | grep -q "proses jendela=2" && echo "LULUS  hitung=2" || { echo "GAGAL  hitung bukan 2"; gagal=1; }
# 4) jendela yang MEMANGGIL cek-sibuk (seperti window_item.sh nyata) tak menghitung dirinya
mkdir "$T/d"; printf '#!/bin/bash\nCEK_SIBUK_ABAIKAN=1 CEK_SIBUK_HANYA_PROSES=1 bash %s/cek-sibuk.sh\n' "$D" > "$T/d/window_item.sh"; kill $(jobs -p) 2>/dev/null; sleep 1
r=$(bash "$T/d/window_item.sh"); ok 0 $? "pemanggil (jendela) tak menghitung dirinya: $r"
[ $gagal = 0 ] && echo "UJI CEK-SIBUK LULUS" || { echo "UJI CEK-SIBUK GAGAL"; exit 1; }

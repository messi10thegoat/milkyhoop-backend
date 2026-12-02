# Gerbang BUG-505 (GO MASTER 2 Des): pekerja ulang kirim hasil 4x (2/4/8 dtk) — hasil tak hilang saat restart BE/SWAP FE. Ops saja, NOL app/.
W=/root/mb505-gerbang; CABANG=fix/milkybook-pekerja-hasil-ulang-gerbang; NAMA_JENDELA=milkybook-pekerja-ulang
POLA_UNIT="pekerja_mac|langganan"
HARNESS=scripts/ops/uji-salinan-milkybook-pekerja-ulang.sh
PENANDA_BERKAS=milkybook/paket/pembelian.py; PENANDA="TERIMA_BERKAS = {"
P=backend/api_gateway/ops/milkybook_pekerja/pekerja.py
K="tests/milkybook/test_pekerja_mac.py"
SAB=(
 "S1 tanpa ulang (satu percobaan)|$P|s@^UNDUR_HASIL = (2, 4, 8)@UNDUR_HASIL = ()@|$K"
 "S2 loop kembali kirim sekali|$P|s@        kirim_hasil_ulang(kirim_fn, url, token, t\[\"id\"\], hasil, slot, tidur=lambda d: berhenti.wait(d))@        kirim_fn(url, token, \"hasil/\" + t[\"id\"], hasil, batas=20)@|$K"
)

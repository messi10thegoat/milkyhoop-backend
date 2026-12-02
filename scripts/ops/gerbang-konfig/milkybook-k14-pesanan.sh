# Gerbang tiket K14 (MASTER 2 Des): pengetahuan penawaran — jadikan pesanan LANGSUNG (tanpa terima dulu). Pengetahuan saja; tanpa migrasi/uang/izin.
W=/root/mbk14-gerbang; CABANG=fix/milkybook-k14-pesanan-gerbang-r2; NAMA_JENDELA=milkybook-k14-pesanan
POLA_UNIT="paket_penawaran|eval_kacau|test_putaran"
HARNESS=scripts/ops/uji-salinan-milkybook-k14-pesanan.sh
PENANDA_BERKAS=milkybook/pengetahuan/penawaran.md; PENANDA="LANGSUNG jadikan_pesanan"
P=backend/api_gateway/app/milkybook/pengetahuan/penawaran.md
K="tests/milkybook/test_paket_penawaran.py"
SAB=(
 "S1 aturan K14 dihapus|$P|s@ Pengguna minta dijadikan pesanan (walau menyebut \"sudah disetujui pelanggan\"): LANGSUNG jadikan_pesanan.*\$@@|$K"
)

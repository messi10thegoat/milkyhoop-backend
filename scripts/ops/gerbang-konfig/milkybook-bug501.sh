# Gerbang BUG-501 Tahap 1 (GO MASTER 2 Des): pengetahuan pembelian langkah 0 KENALI DOKUMEN (struk biaya -> nol tool tulis). Tanpa migrasi, bukan uang.
W=/root/mb501-gerbang; CABANG=fix/milkybook-bug501-kenali-dokumen-gerbang; NAMA_JENDELA=milkybook-bug501
POLA_UNIT="test_pembelian|test_paket_penawaran|audit_check"
HARNESS=scripts/ops/uji-salinan-milkybook-bug501.sh
PENANDA_BERKAS=milkybook/pengetahuan/pembelian.md; PENANDA="0. KENALI DOKUMEN"
G=backend/api_gateway/app/milkybook/pengetahuan/pembelian.md
K="tests/milkybook/test_pembelian.py"
SAB=(
 "S1 langkah 0 dihapus|$G|s@^0. KENALI DOKUMEN dulu@Baca dulu@|$K"
 "S2 larangan tool tulis dihapus|$G|s@JANGAN panggil tool tulis apa pun@boleh lanjut@|$K"
)

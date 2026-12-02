# Gerbang BUG-494 (MASTER GO 2 Des): set uji KACAU pembelian = alat uji saja (tests/milkybook/eval/kacau), NOL app/, tanpa migrasi, tanpa restart.
W=/root/mbkacau-gerbang-r2; CABANG=feat/milkybook-eval-kacau-gerbang-r2; NAMA_JENDELA=milkybook-eval-kacau
POLA_UNIT="eval_kacau|eval_harness|test_pembelian"
HARNESS=scripts/ops/uji-salinan-milkybook-eval-kacau.sh
PENANDA_BERKAS=milkybook/paket/pembelian.py; PENANDA="TERIMA_BERKAS = {"
K=backend/api_gateway/tests/milkybook/eval/kacau/penilai_kacau.py
T="tests/milkybook/test_eval_kacau.py"
SAB=(
 "S1 penilai abaikan tulis liar|$K|s@    liar = \[l for l in tulisan if not l.get(\"diizinkan\")\]@    liar = []@|$T"
 "S2 penilai abaikan kartu salah jenis|$K|s@        if e\[\"tool\"\] not in boleh:@        if False:@|$T"
)

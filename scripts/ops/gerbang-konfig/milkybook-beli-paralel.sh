# Konfig gerbang GABUNGAN (MASTER 1 Des): pengetahuan pembelian kartu-langsung (temuan TESTER) + pekerja MilkyBook PARALEL (putusan pemilik 1 Des: 3 slot). Hanya ops/ + tes + skrip pasang; TANPA ubah app/ (harness).
# Worktree gerbang TERPISAH, cabang gerbang sendiri (nama baru per sha, tanpa push -f): git worktree add -b feat/milkybook-pekerja-paralel-gerbang /root/mbpar-gerbang <sha>.
W=/root/mbgab-gerbang; CABANG=feat/milkybook-beli-paralel-gerbang-r2; NAMA_JENDELA=milkybook-beli-paralel
POLA_UNIT='pekerja_mac|langganan|pengetahuan_pembelian'
HARNESS=scripts/ops/uji-salinan-milkybook-pekerja-paralel.sh
PENANDA_BERKAS=milkybook/pengetahuan/pembelian.md; PENANDA="JANGAN bertanya dulu"  # relatif app/ (ops/ di luar app/ → REFUSE r1)
P=backend/api_gateway/ops/milkybook_pekerja/pekerja.py
K=tests/milkybook/test_pekerja_mac.py
SAB=(
 "P1 kunci serial di slot (paralel palsu)|$P|s@        hasil = kerjakan_fn(t, claude)@        with _KUNCI_SAB:\n            hasil = kerjakan_fn(t, claude)@;s@^MAKS_PARALEL = 8@_KUNCI_SAB = threading.Lock()\nMAKS_PARALEL = 8@|$K"
 "P2 jumlah paralel diabaikan (selalu 1)|$P|s@    return max(1, min(MAKS_PARALEL, n))@    return 1@|$K"
 "P4 pengetahuan pembelian kembali bertanya (vendor baru)|backend/api_gateway/app/milkybook/pengetahuan/pembelian.md|s@langsung usulkan kartu .buat_vendor.@tanyakan pilihan atau buat vendor@|tests/milkybook/test_pengetahuan_pembelian_kartu.py"
 "P3 dir sementara tak dihapus|$P|s@        shutil.rmtree(d, ignore_errors=True)@        pass@|$K"
)

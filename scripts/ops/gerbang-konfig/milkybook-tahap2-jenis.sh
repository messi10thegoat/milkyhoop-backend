# Gerbang Tahap 2 BUG-492/501 (GO MASTER 2 Des): penjaga KODE jenis_dokumen (fail-closed WRITE paket penerima berkas selama berkas staging)
# + nit BUG-492/493 'dan N lainnya'. Tanpa migrasi, tanpa uang, tanpa izin peran. URUTAN-RILIS BE 3.
W=/root/mbt2-gerbang; CABANG=fix/milkybook-tahap2-jenis-gerbang-r2; NAMA_JENDELA=milkybook-tahap2-jenis
POLA_UNIT="test_pembelian|eval_kacau|audit_check|test_putaran|langganan|test_registri"
HARNESS=scripts/ops/uji-salinan-milkybook-tahap2-jenis.sh
PENANDA_BERKAS=milkybook/inti/putaran.py; PENANDA="def _penjaga_jenis"
P=backend/api_gateway/app/milkybook/inti/putaran.py
B=backend/api_gateway/app/milkybook/paket/pembelian.py
K="tests/milkybook/test_pembelian.py tests/milkybook/test_eval_kacau.py"
SAB=(
 "S1 penjaga jenis dihapus|$P|s@        tolak_jenis = self._penjaga_jenis(sesi, t)@        tolak_jenis = None@|$K"
 "S2 fail-open tanpa jenis_dokumen|$P|s@        if not sesi.jenis_dokumen:@        if not sesi.jenis_dokumen:\n            return None\n        if False:@|$K"
 "S3 reset jenis saat unggahan baru dihapus|$P|s@            sesi.jenis_dokumen = None  # unggahan baru = pilah ulang (Tahap 2 BUG-492)@            pass@|$K"
 "S4 nit dan-N-lainnya dihapus|$B|s@    return f\"{teks} dan {len(nomor) - batas} lainnya\" if len(nomor) > batas else teks@    return teks@|$K"
)

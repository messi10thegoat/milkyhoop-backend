# Gerbang BUG-492/493 nota ganda (pemilik LANGSUNG 2 Des: TOLAK, NOL tulis): cek ulang di Setuju di bawah kunci tulis (advisory lock PG). Tanpa migrasi.
W=/root/mbdup-gerbang; CABANG=fix/milkybook-duplikat-server-gerbang; NAMA_JENDELA=milkybook-duplikat
POLA_UNIT="test_pembelian|eval_kacau|audit_check|test_putaran|langganan"
HARNESS=scripts/ops/uji-salinan-milkybook-duplikat.sh
PENANDA_BERKAS=milkybook/paket/pembelian.py; PENANDA="def cek_tulis_faktur"
P=backend/api_gateway/app/milkybook/inti/putaran.py
B=backend/api_gateway/app/milkybook/paket/pembelian.py
K="tests/milkybook/test_pembelian.py tests/milkybook/test_eval_kacau.py"
SAB=(
 "S1 cek Setuju dihapus|$P|s@                    blok = await t_kartu.cek_tulis(k.payload, pelaksana)@                    blok = None@|$K"
 "S2 kunci tulis dihapus (balapan)|$P|s@async with (self.kunci_tulis(sesi.tenant_id, kunci_t) if kunci_t else _tanpa_kunci()):@async with _tanpa_kunci():@|$K"
 "S3 normalisasi ref dihapus|$B|s@    return \" \".join(str(x or \"\").split()).casefold()@    return str(x or \"\")@|$K"
)

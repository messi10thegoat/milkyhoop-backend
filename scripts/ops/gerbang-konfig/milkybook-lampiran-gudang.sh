# Gerbang BUG-498 (MASTER 2 Des): gudang lampiran dipasang sejak putaran dibangun (gateway --workers 2) + sebab gagal ke log. Tanpa migrasi, bukan uang.
W=/root/mblamp-gerbang; CABANG=fix/milkybook-lampiran-gudang-gerbang-r2; NAMA_JENDELA=milkybook-lampiran-gudang
POLA_UNIT="audit_check|test_pembelian|test_putaran|langganan"
HARNESS=scripts/ops/uji-salinan-milkybook-lampiran-gudang.sh
PENANDA_BERKAS=milkybook/pasang.py; PENANDA="p.gudang = _gudang()"
P=backend/api_gateway/app/milkybook/inti/putaran.py
G=backend/api_gateway/app/milkybook/pasang.py
K="tests/milkybook/test_pembelian.py"
SAB=(
 "S1 gudang tak dipasang di _putaran|$G|s@    p.gudang = _gudang()\$@    pass@|$K"
 "S2 sebab gagal tak dicatat|$P|s@                logger.warning(\"milkybook lampiran gagal@                (lambda *a: None)(\"milkybook lampiran gagal@|$K"
)

# Gerbang BLOCKER LIVE (MASTER 1 Des): audit pra-tulis Setuju sah CHECK V465 + lampiran -> tool; penulis palsu menegakkan CHECK. Tanpa migrasi.
W=/root/mbaudit-gerbang; CABANG=fix/milkybook-audit-pra-tulis-gerbang; NAMA_JENDELA=milkybook-audit-pra-tulis
POLA_UNIT="audit_check|test_pembelian|test_putaran|langganan"
HARNESS=scripts/ops/uji-salinan-milkybook-audit-pra-tulis.sh
PENANDA_BERKAS=milkybook/inti/audit.py; PENANDA="PERISTIWA_SAH = frozenset"
P=backend/api_gateway/app/milkybook/inti/putaran.py
A=backend/api_gateway/app/milkybook/inti/audit.py
K="tests/milkybook/test_audit_check.py tests/milkybook/test_pembelian.py"
SAB=(
 "S1 pra-tulis kembali kartu_disetujui|$P|s@tulis_wajib(BarisAudit(sesi.tenant_id, sesi.user_id, sesi.sesi_id, \"kartu_setuju\"@tulis_wajib(BarisAudit(sesi.tenant_id, sesi.user_id, sesi.sesi_id, \"kartu_disetujui\"@|$K"
 "S2 penulis palsu tak menegakkan CHECK|$A|s@        periksa_check(baris)\$@        pass@|$K"
 "S3 lampiran kembali peristiwa lampiran|$P|s@\"tool\", tool=k.tool, kartu_id=k.kartu_id,\$@\"lampiran\", tool=k.tool, kartu_id=k.kartu_id,@|$K"
)

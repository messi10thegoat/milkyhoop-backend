# Konfig gerbang MilkyBook MODE LANGGANAN pekerja Mac (1 Des 2026; kontrak rantai/KONTRAK-milkybook-langganan-mac-20261201.md; GO MASTER;
# pengecualian izin rute mesin = PEMILIK LANGSUNG via MASTER). Worktree gerbang TERPISAH di cabang sendiri (pelajaran gold-ref).
# git -C /root/mblg-gerbang checkout -B feat/milkybook-langganan-gerbang <sha calon>. Pemisah "|", sed "@".
W=/root/mblg-gerbang; CABANG=feat/milkybook-langganan-gerbang; NAMA_JENDELA=milkybook-langganan
POLA_UNIT='milkybook|izin_rute|izin_rute_pratinjau|pagar_rute|t50_rbac|auth_middleware'
HARNESS=scripts/ops/uji-salinan-milkybook-langganan.sh
PENANDA_BERKAS=app/milkybook/inti/langganan.py; PENANDA='class PemanggilLangganan'
A=backend/api_gateway/app/milkybook
P=backend/api_gateway/ops/milkybook_pekerja/pekerja.py
L=tests/milkybook/test_langganan.py
K=tests/milkybook/test_pekerja_mac.py
SAB=(
 "L1 token tak dicek|$A/inti/router.py|s@        if not hmac.compare_digest(diberi.encode(), token.encode()):@        if False:@|$L"
 "L2 banding token non-waktu-konstan|$A/inti/router.py|s@        if not hmac.compare_digest(diberi.encode(), token.encode()):@        if diberi != token:@|$L"
 "L3 detak diabaikan|$A/inti/langganan.py|s@        return bool(d and self._jam() - float(d.get(\"t\", 0)) <= self.batas_detak), d@        return True, d@|$L"
 "L4 dir sementara tak dihapus|$P|s@        shutil.rmtree(d, ignore_errors=True)@        pass@|$K"
 "L5 log memuat isi pengguna|$P|s@    aman = {k: v for k, v in medan.items() if k in (@    aman = {k: v for k, v in medan.items() if True or k in (@|$K"
)

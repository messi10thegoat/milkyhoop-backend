# Gerbang BUG-506 (GO MASTER 2 Des): reliable queue pekerja (BLMOVE + sewa 15 dtk + ack + penuai ulang SATU kali; hasil sudah masuk = tak diulang)
# + kasus eval kacau K13/K13b (AMBANG 14). Rute mesin baru /pekerja/ack = pola izin rute mesin sejenis (butir 6). Tanpa migrasi/uang. URUTAN-RILIS BE 6.
W=/root/mb506-gerbang; CABANG=fix/milkybook-bug506-sewa-gerbang-r2; NAMA_JENDELA=milkybook-bug506-sewa
POLA_UNIT="bug506|pekerja_mac|langganan|test_aktivasi|router_penyimpanan|eval_kacau"
HARNESS=scripts/ops/uji-salinan-milkybook-bug506-sewa.sh
PENANDA_BERKAS=milkybook/inti/langganan.py; PENANDA="async def tuai"
L=backend/api_gateway/app/milkybook/inti/langganan.py
PK=backend/api_gateway/ops/milkybook_pekerja/pekerja.py
K="tests/milkybook/test_bug506_sewa.py tests/milkybook/test_pekerja_mac.py"
SAB=(
 "S1 penuai dihapus|$L|s@^        await self.tuai()\$@        pass@|$K"
 "S2 batas ulang dihapus|$L|s@            if int(t.get(\"ulang\", 0)) >= MAKS_ULANG:@            if False:@|$K"
 "S3 penanda selesai dihapus|$L|s@        await self.r.set(KUNCI_SELESAI.format(id=id_), \"1\", ex=300)@        pass@|$K"
 "S4 ack pekerja dihapus|$PK|s@            kirim_fn(url, token, \"ack/\" + t\[\"id\"\], {}, batas=10)@            pass@|$K"
)

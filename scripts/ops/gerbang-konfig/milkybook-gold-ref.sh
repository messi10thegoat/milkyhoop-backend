# Konfig gerbang MilkyBook gold reference LANGKAH 2 (1 Des 2026; kontrak rantai/KONTRAK-BE-milkybook-gold-ref-langkah2-20261201.md; MASTER GO A–E,G; F+F2 PEMILIK LANGSUNG).
# WORKTREE GERBANG TERPISAH (MASTER 1 Des): W = /root/mbgold-gerbang (dibuat per sha, TAK disentuh selama gerbang); kerja di /root/milkyhoop-dev-mbgold.
# CABANG gerbang sendiri (window_item mensyaratkan HEAD di cabang; cabang kerja tak bisa di-checkout di 2 worktree): git -C /root/mbgold-gerbang checkout -B feat/milkybook-gold-ref-gerbang <sha calon>.
# A BUG-489 lampiran_ids · B R3 plug-in · C R1 dokumen-kartu/1 · D BUG-491 · E BUG-490 + PROBE-MODEL · F/F2 izin. Tanpa migrasi. Pemisah "|", sed "@".
W=/root/mbgold-gerbang; CABANG=feat/milkybook-gold-ref-gerbang; NAMA_JENDELA=milkybook-gold-ref
POLA_UNIT='milkybook|izin_rute|izin_rute_pratinjau|pagar_rute|t50_rbac'
HARNESS=scripts/ops/uji-salinan-milkybook-gold-ref.sh
PENANDA_BERKAS=app/milkybook/inti/putaran.py; PENANDA='def pilih_lampiran('
A=backend/api_gateway/app/milkybook
M=backend/api_gateway/app/middleware/permission_middleware.py
T=tests/milkybook/test_pembelian.py
K=tests/milkybook/test_aktivasi.py
SAB=(
 "s1 lampiran_ids diabaikan: serap semua staging|$A/inti/putaran.py|s@    bebas = \[x\[\"id\"\] for x in sesi.lampiran if x.get(\"status\") == \"staging\" and x\[\"id\"\] not in klaim\]@    bebas = [x[\"id\"] for x in sesi.lampiran if x.get(\"status\") == \"staging\"]@|$T"
 "s2 flag paket mati tapi pengetahuan tetap dimuat|$A/inti/registri.py|s@for p in self.aktif(fitur) if p.pengetahuan@for p in self.paket if p.pengetahuan@|$T"
 "s3 izin modul tujuan diabaikan (pesan-dokumen kembali quote R)|$M|s@pesan-dokumen\$\", \[\"POST\"\], \"purchase_invoice\", \"C\")@pesan-dokumen$\", [\"POST\"], \"quote\", \"R\")@|$K"
 "s4 teks uang amplop dari FE/kosong|$A/paket/pembelian.py|s@\"total\": F.nilai_teks(dok.get(\"total\"), \"uang\"),@\"total\": {\"nilai\": dok.get(\"total\"), \"teks\": None},@|$T"
 "s5 audit fail-open kembali (tulis_wajib = tulis biasa)|$A/inti/putaran.py|s@        tulis_wajib = getattr(self.audit, \"tulis_wajib\", None) or self.audit.tulis@        tulis_wajib = self.audit.tulis@|$T"
 "s6 duplikat tak diperingatkan|$A/paket/pembelian.py|s@    if jb.status >= 400 or not sama:@    if True:@|$T"
 "s7 F2 ATAU jadi quote R saja|$M|s@MILKYBOOK_ATAU: Tuple\[Tuple\[str, str\], ...\] = ((\"quote\", \"R\"), (\"purchase_invoice\", \"C\"))@MILKYBOOK_ATAU: Tuple[Tuple[str, str], ...] = ((\"quote\", \"R\"),)@|$K"
 "s8 inti kembali mengimpor paket pembelian|$A/inti/router.py|s@^_REGISTRI_RUTE = None@from ..paket import pembelian as _PB  # noqa\n_REGISTRI_RUTE = None@|$T"
 "s9 galat model tak dilog|$A/inti/putaran.py|s@                logger.warning(\"\[MILKYBOOK\] galat model sesi=@                logger.debug(\"[MILKYBOOK] galat model sesi=@|$T"
)

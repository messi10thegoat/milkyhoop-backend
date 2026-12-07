"""Cabang aktivasi Milkybook: rute terdaftar di main.py, setiap rute terpetakan izin (first-match), inventaris rute tulis
memuatnya. Pin SDK ada di cabang feat/milkybook-image (langkah 6, bersama build image: test_requirements_kunci). Tes teks-sumber (main.py menarik DB/Redis bila diimpor)."""
import ast
import os
import re

from app.milkybook.pasang import milkybook_router

AKAR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


def _src(rel):
    return open(os.path.join(AKAR, rel), encoding="utf-8").read()


def _rute():
    return [("/api/milkybook" + r.path, sorted(r.methods)[0]) for r in milkybook_router().routes]


def test_main_memasang_router_milkybook():
    assert re.search(r'app\.include_router\(milkybook_router\(\), prefix="/api/milkybook"', _src("app/main.py"))


IZIN_V2 = {"/api/milkybook/kesehatan-model": ("tenant_settings", "U"),  # PROBE-MODEL admin = PATCH /api/settings
           "/api/milkybook/sesi/{sesi_id}/pesan-dokumen": ("purchase_invoice", "C"),  # F pemilik LANGSUNG 1 Des: izin modul tujuan
           "/api/milkybook/v2/pelanggan": ("customer", "R"),  # data master: izin modulnya sendiri
           "/api/milkybook/v2/barang": ("item", "R"),
           "/api/milkybook/v2/penawaran": ("quote", "C"),
           "/api/milkybook/v2/biaya/pratinjau": ("expense", "R"),  # catat biaya: izin modul pengeluaran
           "/api/milkybook/v2/biaya": ("expense", "C"),
           "/api/milkybook/v2/pengingat": ("purchase_invoice", "R"),  # v5 t3: salin izin baca FPB (butir 6)
           "/api/milkybook/v2/pengingat/{pid}/baca": ("purchase_invoice", "R"),
           ("/api/milkybook/antrean", "POST"): ("purchase_invoice", "C")}  # MB-U7 = salinan pesan-dokumen (butir 6); GET = quote R (salinan GET /sesi)  # buat penawaran; master baru dicek di handler


def test_setiap_rute_terpetakan_izin_quote_r_pola_pertama():
    pohon = ast.parse(_src("app/middleware/permission_middleware.py"))
    tabel = next(ast.literal_eval(n.value) for n in pohon.body
                 if isinstance(n, ast.AnnAssign) and getattr(n.target, "id", "") == "ROUTE_PERMISSIONS")
    for jalur, metode in _rute():
        if jalur.startswith("/api/milkybook/pekerja/"):
            continue  # rute MESIN (tanpa pengguna): dijaga SKIP + WRITE_EXEMPT + token di rute -> test_rute_mesin_pekerja
        konkret = re.sub(r"\{[a-z_]+\}", "00000000-0000-4000-8000-000000000000", jalur)
        pertama = next(((m, a) for p, ms, m, a in tabel if metode in ms and re.match(p, konkret)), None)
        assert pertama == IZIN_V2.get((jalur, metode), IZIN_V2.get(jalur, ("quote", "R"))), (jalur, metode, pertama)


def test_inventaris_rute_tulis_memuat_rute_milkybook():
    inv = set(_src("tests/unit/inventaris_rute_tulis.txt").splitlines())
    for jalur, metode in _rute():
        if metode == "GET":  # inventaris = rute TULIS saja; GET dijaga tabel izin (READ-authz STEP 2)
            continue
        assert f"{metode} {jalur}" in inv


def test_sdk_anthropic_dipin_sama_dengan_eval():
    """Langkah 6 (bersama build image): pin SDK + transitif; test_requirements_kunci menuntut requirements == image."""
    s = _src("requirements.txt")
    for baris in ("anthropic==2.3.0", "httpx2==2.16.0", "httpcore2==2.16.0", "docstring_parser==0.18.0",
                  "opentelemetry-api==1.45.1", "truststore==0.10.5"):
        assert re.search(rf"^{re.escape(baris)}$", s, re.M), baris
    assert re.search(r"^idna==3\.20\b", s, re.M)



# ---------------------------------------------------------------- F2 (pemilik LANGSUNG 1 Des): rute bersama = quote R ATAU purchase_invoice C
class _Ctx:
    business_role_code = "X"


class _PE:
    def __init__(self, izin):
        self.izin = izin

    async def can(self, ctx, aksi, modul):
        return (modul, aksi) in self.izin


def test_f2_rute_bersama_atau_dan_pesan_dokumen_modul_tujuan():
    import asyncio
    from app.middleware import permission_middleware as PM
    alt = PM.izin_atau_untuk_jalur("/api/milkybook/sesi", "POST")
    assert alt == (("quote", "R"), ("purchase_invoice", "C"))
    for j, m in [("/api/milkybook/sesi", "GET"), ("/api/milkybook/manifest", "GET"), ("/api/milkybook/sesi/abc", "GET"),
                 ("/api/milkybook/sesi/abc", "PATCH"), ("/api/milkybook/sesi/abc/pesan", "POST"), ("/api/milkybook/kartu/k1/setuju", "POST"),
                 ("/api/milkybook/sesi/abc/berhenti", "POST"), ("/api/milkybook/sesi/abc/antre/x", "DELETE")]:
        assert PM.izin_atau_untuk_jalur(j, m) == alt, (j, m)
    assert PM.izin_atau_untuk_jalur("/api/milkybook/sesi/abc/pesan-dokumen", "POST") is None
    assert PM.izin_untuk_jalur("/api/milkybook/sesi/abc/pesan-dokumen", "POST") == ("purchase_invoice", "C")
    assert PM.izin_atau_untuk_jalur("/api/milkybook/v2/penawaran", "POST") is None

    def jalan(izin):
        return asyncio.run(PM.boleh_salah_satu(_PE(izin), _Ctx(), alt))
    assert jalan({("quote", "R")}) and jalan({("purchase_invoice", "C")})
    assert not jalan({("purchase_invoice", "R")}) and not jalan(set())



# ---------------------------------------------------------------- rute MESIN pekerja Mac (mode langganan; PEMILIK LANGSUNG 1 Des)
def test_rute_mesin_pekerja_hanya_pola_persis_di_skip_dan_exempt():
    from app.middleware import permission_middleware as PM
    pola = r"^/api/milkybook/pekerja/(ambil|detak|hasil/[^/]+|ack/[^/]+)$"
    assert pola in PM.SKIP_PATTERNS and pola in [p for p, _ in PM.WRITE_EXEMPT]
    lain = [p for p in PM.SKIP_PATTERNS + [p for p, _ in PM.WRITE_EXEMPT] if "milkybook" in p and p != pola]
    assert lain == []                                                                   # HANYA pola pekerja yang dikecualikan
    for j in ("/api/milkybook/pekerja/ambil", "/api/milkybook/pekerja/detak", "/api/milkybook/pekerja/hasil/" + "a" * 32, "/api/milkybook/pekerja/ack/" + "a" * 32):
        assert re.match(pola, j)
    # pola = bentuk jalur (alat gerbang mengisi parameter dgn "XX"); id 32-hex ditegakkan DI RUTE (422) -> test_langganan
    assert re.match(pola, "/api/milkybook/pekerja/hasil/XX")
    for j in ("/api/milkybook/pekerja/ack/a/b", "/api/milkybook/pekerja/hasil/a/b", "/api/milkybook/pekerja/lain", "/api/milkybook/sesi", "/api/milkybook/pekerja/ambil/x"):
        assert not re.match(pola, j)
    am = _src("app/middleware/auth_middleware.py")
    assert 'method == "POST" and bool(re.match(r"' + pola + '", path))' in am

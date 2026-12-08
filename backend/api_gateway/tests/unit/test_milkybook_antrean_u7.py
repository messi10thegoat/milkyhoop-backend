"""MB-U7 antrean dokumen latar (V535; flag milkybook_antrean_v1; putusan MASTER 7 Des A+C).
kartu menunggu -> 'siap' · tanpa kartu / galat -> 'gagal' (pesan server) · galat non-dokumen (sesi sibuk/token) -> 'menunggu'
· batas waktu -> 'gagal' · lanjutkan: pulihkan yatim dulu, klaim satu-satu, berhenti saat None · isi berkas dilepas dari memori
· migrasi: tabel baru + RLS + pembalik gagal-keras + status 'menunggu' · rute di balik flag."""
import asyncio
import os
import pathlib
from contextlib import asynccontextmanager
from types import SimpleNamespace

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

from app.milkybook.inti import antrean_latar as AL
from app.services import milkybook_antrean as MA

APP = pathlib.Path(__file__).resolve().parents[2] / "app"
MIG = APP.parents[1] / "migrations"


def run(c): return asyncio.run(c)


class _Catat:
    def __init__(self): self.panggil = []


def _pasang_ma(monkeypatch, catat):
    async def selesai(c, t, jid, *, kartu_id=None, galat=None, perlu_jawaban=False):
        catat.panggil.append(("selesai", jid, kartu_id, galat) if not perlu_jawaban else ("perlu_jawaban", jid))
    async def tertunda(c, t, jid, alasan="token"): catat.panggil.append(("tertunda", jid))
    async def perpanjang(c, t, jid): catat.panggil.append(("perpanjang", jid))
    monkeypatch.setattr(MA, "selesai", selesai)
    monkeypatch.setattr(MA, "tertunda", tertunda)
    monkeypatch.setattr(MA, "perpanjang", perpanjang)


@asynccontextmanager
async def _koneksi():
    yield object()


class _Penyimpanan:
    def __init__(self, sesi=True, sibuk=False):
        self.s = SimpleNamespace(tampilan=[], kartu={}) if sesi else None
        self.sibuk = sibuk
        self.disimpan = 0

    @asynccontextmanager
    async def _k(self):
        if self.sibuk:
            raise RuntimeError("SesiSibuk")
        yield

    def kunci(self, t, u, s): return self._k()
    async def ambil(self, t, u, s): return self.s
    async def simpan(self, s): self.disimpan += 1


class _Gudang:
    async def ambil(self, path): return b"%PDF-1.4 uji"


class _Putaran:
    def __init__(self, peristiwa=None, tidur=0.0):
        self.peristiwa = peristiwa or []
        self.tidur = tidur
        self.blok = None

    async def giliran(self, s, teks, pel, izin, blok_berkas=None, penanda_berkas=""):
        self.blok = blok_berkas
        if self.tidur:
            await asyncio.sleep(self.tidur)
        return self.peristiwa


JOB = {"id": "j1", "tenant_id": "kaos-biru-konveksi", "user_id": "u1", "sesi_id": "s1",
       "berkas": {"id": "l1", "nama": "nota.pdf", "jenis": "application/pdf", "ukuran": 12, "path": "milkybook-staging/x/s1/l1"}}
ALAT = (lambda: object(), object())


def _jalan(pen, put, batas=5):
    return run(AL.jalankan_satu(dict(JOB), koneksi_fn=_koneksi, penyimpanan=pen, gudang=_Gudang(), putaran=put, alat=ALAT, batas_detik=batas))


def test_kartu_menunggu_jadi_siap(monkeypatch):
    c = _Catat(); _pasang_ma(monkeypatch, c)
    pen = _Penyimpanan()
    put = _Putaran([{"jenis": "kartu", "kartu_id": "k9", "status": "menunggu"}, {"jenis": "selesai"}])
    assert _jalan(pen, put) == "siap"
    assert ("selesai", "j1", "k9", None) in c.panggil
    assert pen.disimpan == 1 and pen.s.tampilan[0]["jenis"] == "pengguna" and pen.s.tampilan[0]["berkas"] == ["nota.pdf"]
    assert put.blok[0]["type"] == "text" and "lampiran_id: l1" in put.blok[0]["text"] and put.blok[1]["type"] == "document"


def test_kartu_yang_sudah_diputus_tak_dihitung():
    ps = [{"jenis": "kartu", "kartu_id": "k1", "status": "menunggu"}, {"jenis": "kartu_status", "kartu_id": "k1", "status": "basi"}]
    assert AL.kartu_menunggu_terakhir(ps) is None
    ps.append({"jenis": "kartu", "kartu_id": "k2", "status": "menunggu"})
    assert AL.kartu_menunggu_terakhir(ps) == "k2"


def test_tanpa_kartu_gagal_dengan_pesan_server(monkeypatch):
    c = _Catat(); _pasang_ma(monkeypatch, c)
    assert _jalan(_Penyimpanan(), _Putaran([{"jenis": "galat", "pesan": "Nota ini bukan faktur."}])) == "gagal"
    assert ("selesai", "j1", None, "Nota ini bukan faktur.") in c.panggil
    c2 = _Catat(); _pasang_ma(monkeypatch, c2)
    assert _jalan(_Penyimpanan(), _Putaran([{"jenis": "selesai"}])) == "gagal"
    assert c2.panggil[-1][3] == AL.PESAN_GAGAL


def test_agen_bertanya_tanpa_kartu_perlu_jawaban_bukan_gagal(monkeypatch):
    """Uji nyata kaos 8 Des: agen membaca nota lalu bertanya jatuh tempo -> dulu 'gagal' 'tidak bisa dibaca' (menyesatkan)."""
    c = _Catat(); _pasang_ma(monkeypatch, c)
    assert _jalan(_Penyimpanan(), _Putaran([{"jenis": "teks", "teks": "Kapan jatuh temponya?"}, {"jenis": "selesai"}])) == "siap"
    assert ("perlu_jawaban", "j1") in c.panggil and not any(p[0] == "selesai" for p in c.panggil)
    t = MA.tampil({"id": "j", "berkas": {}, "status": "siap", "sesi_id": "s", "kartu_id": None, "galat": None})
    assert t["status_teks"] == "Perlu jawaban Anda"
    assert MA.tampil({"id": "j", "berkas": {}, "status": "siap", "sesi_id": "s", "kartu_id": "k", "galat": None})["status_teks"] == "Siap ditinjau"


def test_sesi_sibuk_atau_token_menunggu_bukan_gagal(monkeypatch):
    c = _Catat(); _pasang_ma(monkeypatch, c)
    assert _jalan(_Penyimpanan(sibuk=True), _Putaran()) == "menunggu"
    assert ("tertunda", "j1") in c.panggil and not any(p[0] == "selesai" for p in c.panggil)


def test_batas_waktu_gagal_jujur(monkeypatch):
    c = _Catat(); _pasang_ma(monkeypatch, c)
    assert _jalan(_Penyimpanan(), _Putaran(tidur=1.0), batas=0.05) == "gagal"
    assert "batas waktu" in c.panggil[-1][3]


def test_sesi_anak_hilang_gagal(monkeypatch):
    c = _Catat(); _pasang_ma(monkeypatch, c)
    assert _jalan(_Penyimpanan(sesi=False), _Putaran()) == "gagal"


def test_lanjutkan_pulihkan_dulu_lalu_klaim_sampai_habis(monkeypatch):
    urut = []
    antre = [{"id": "a", "sesi_id": "s", "berkas": {}}, {"id": "b", "sesi_id": "s", "berkas": {}}]

    async def pulihkan(c, t): urut.append("pulihkan"); return 0
    async def klaim(c, t, u, job_id=None): return antre.pop(0) if antre else None
    monkeypatch.setattr(MA, "pulihkan_yatim", pulihkan)
    monkeypatch.setattr(MA, "klaim", klaim)

    async def jalankan(job):
        urut.append(job["id"]); assert job["tenant_id"] == "t" and job["user_id"] == "u"; return "siap"
    assert run(AL.lanjutkan("t", "u", koneksi_fn=_koneksi, jalankan=jalankan)) == 2
    assert urut == ["pulihkan", "a", "b"]


def test_kunci_idempoten_per_pengguna_dan_isi():
    assert MA.kunci_idempoten("u1", b"x") == MA.kunci_idempoten("u1", b"x")
    assert MA.kunci_idempoten("u1", b"x") != MA.kunci_idempoten("u2", b"x")
    assert MA.kunci_idempoten("u1", b"x") != MA.kunci_idempoten("u1", b"y")


def test_tampil_teks_status_server():
    t = MA.tampil({"id": "j", "berkas": {"nama": "n.pdf"}, "status": "menunggu", "sesi_id": "s", "kartu_id": None, "galat": None})
    assert t["status_teks"] == "Menunggu Anda kembali online" and t["nama"] == "n.pdf"


def test_migrasi_v535_tabel_baru_rls_pembalik():
    sql = (MIG / "V535__milkybook_antrean.sql").read_text()
    assert "CREATE TABLE milkybook_antrean" in sql and "FORCE ROW LEVEL SECURITY" in sql and "'menunggu'" in sql
    assert "UNIQUE (tenant_id, kunci_idempoten)" in sql and "sewa_sampai" in sql
    for kata in ("journal", "bills", "UPDATE ", "DELETE "):
        assert kata not in sql.split("CREATE TABLE")[1]
    rb = (MIG / "V535__milkybook_antrean_ROLLBACK.sql").read_text()
    assert "RAISE EXCEPTION" in rb and "DROP TABLE IF EXISTS milkybook_antrean" in rb


def test_rute_di_balik_flag():
    src = (APP / "milkybook" / "inti" / "router.py").read_text()
    assert '@r.post("/antrean")' in src and '@r.get("/antrean")' in src
    assert "MA.FLAG not in request.state.mb_fitur" in src


def test_pengetahuan_jatuh_tempo_bawaan_tanpa_bertanya():
    """Keluhan pemilik 8 Des: agen bertanya jatuh tempo lalu nota tak terbaca lagi -> unggah ulang. Bawaan ala Accurate + kartu di giliran unggah."""
    md = (APP / "milkybook" / "pengetahuan" / "pembelian.md").read_text()
    assert "Jatuh tempo tidak tertulis: JANGAN bertanya" in md and "payment_terms_days" in md
    assert "HANYA terbaca di giliran ia diunggah" in md
    assert "tanyakan, atau pakai tanggal faktur" not in md

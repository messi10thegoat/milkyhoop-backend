"""Registri tool Milkybook: Tool, Paket, dan filter per giliran.

Inti tidak mengenal modul. Modul = Paket (daftar Tool + kartu pengetahuan).
Kelas tool (rancangan §0.3, §11):
  READ    GET bebas
  PREVIEW POST .../preview atau .../calculate, nol tulis, bebas
  WRITE   hanya lewat kartu Tinjau -> Setuju; payload identik pratinjau + X-Idempotency-Key
  NAV     tidak menyentuh buku; mengembalikan halaman FE untuk dibuka pengguna

Aturan turun-kelas: WRITE yang `butuh` tiket belum mendarat (mis. AS-G1 idempotency
Penawaran) diturunkan otomatis jadi NAV. Aksi tanpa pratinjau/idempotency tidak ditulis
oleh Milkybook (rancangan §2.3).
"""
from __future__ import annotations

import re
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# Flag tenant giliran/permintaan berjalan (diisi tools_untuk; dibaca paket lewat fitur_aktif()). None = tak diketahui -> flag MATI.
_FITUR: ContextVar = ContextVar("milkybook_fitur", default=None)


def fitur_aktif() -> frozenset:
    return frozenset(_FITUR.get() or ())


class Kelas(str, Enum):
    READ = "READ"
    PREVIEW = "PREVIEW"
    WRITE = "WRITE"
    NAV = "NAV"


# Pengganti parameter jalur saat menanyakan izin (pola izin = regex atas jalur konkret).
_ID_CONTOH = "00000000-0000-4000-8000-000000000000"
_PARAM_JALUR = re.compile(r"\{([a-z_]+)\}")


@dataclass(frozen=True)
class Tool:
    nama: str
    kelas: Kelas
    deskripsi: str
    skema: dict
    metode: str = "GET"
    jalur: str = ""
    # WRITE: nama tool PREVIEW yang dijalankan inti dengan payload yang sama sebelum kartu lahir.
    pratinjau: Optional[str] = None
    # WRITE: tiket yang harus mendarat di BE sebelum tool ini aktif (selain itu -> NAV).
    butuh: Tuple[str, ...] = ()
    # NAV (dan WRITE yang diturunkan): rute FE, boleh memuat {param}.
    halaman: Optional[str] = None
    # Tool search: True = dimuat lewat pencarian, bukan dikirim tiap giliran.
    tunda: bool = False
    # Judul kartu Tinjau di FE.
    judul_kartu: Optional[str] = None
    # WRITE PATCH: tool READ untuk membaca keadaan sekarang; medan yang nilainya sama dibuang sebelum pratinjau
    # (temuan eval 24 Okt PNW-015: PATCH ikut mengirim `items` yang tidak berubah).
    pembanding: Optional[str] = None
    # False = hanya dipakai inti (mis. pratinjau pasangan WRITE yang skemanya identik), tidak dikirim ke model:
    # prefiks lebih kecil (diukur 24 Okt: pasangan pratinjau ~21% karakter prefiks). Izinnya tetap diperiksa.
    tampil_ke_model: bool = True
    # WRITE: (pola regex atas ucapan pengguna, catatan). Bila cocok, kartu + tool_result membawa catatan "TIDAK dicatat"
    # (mis. saldo awal / stok awal yang tak bisa dibawa tool ini). Jaring pengaman: model sempat diam soal ini
    # (eval 24 Okt PNW-059, 1 dari 2 run walau aturan prompt ada). Bukan penentu maksud; hanya menambah peringatan.
    tak_didukung: Tuple[Tuple[str, str], ...] = ()
    # WRITE atas dokumen yang sudah ada: tool READ (GET) yang dibaca inti saat kartu lahir + pemeta isinya ke ringkasan
    # dokumen di kartu (tiket MASTER 25 Okt: pelanggan, total, jumlah baris, berlaku sampai dari server). Baca gagal =
    # `dokumen` null; kartu tetap lahir. Tidak dikirim ke model.
    ringkasan_dari: Optional[str] = None
    ringkas_dokumen: Optional[Callable[[dict], dict]] = None
    # Objek langkah di transkrip ("Membaca penawaran · QUO-2610-0040"): fn(masukan, jejak) -> teks pendek atau None.
    # jejak None saat mulai; sesudah tool = {"isi": respons BE, "dokumen": ringkasan kartu}. Nomor dokumen HANYA dari
    # jejak (data server), bukan dari masukan model. Hanya dipancarkan hidup; tidak masuk audit/tampilan.
    objek: Optional[Callable[[dict, Optional[dict]], Optional[str]]] = None
    # WRITE (paket pembelian, 30 Nov): penjaga paket atas masukan SEBELUM pratinjau -> None = sah, teks = tolak ke model.
    periksa: Optional[Callable[[dict], Optional[str]]] = None
    # BUG-492/493 (pemilik LANGSUNG 2 Des): pagar SEBELUM tulis, di bawah KUNCI yang sama dgn tulis (balapan dua Setuju).
    # kunci_tulis(payload) -> kunci teks (None = tanpa kunci); cek_tulis(payload, pelaksana) -> None (boleh) | {kode, pesan} (NOL tulis).
    kunci_tulis: Optional[Callable[[dict], Optional[str]]] = None
    cek_tulis: Optional[Callable] = None
    # WRITE dokumen BARU (tanpa GET): async fn(payload, isi_pratinjau, pelaksana) -> (dokumen ringkas | None, masalah | None).
    # masalah != None = kartu TIDAK lahir (mis. vendor/barang tak terbaca di tenant ini). Angka hanya dari pratinjau server.
    dokumen_pratinjau: Optional[Callable] = None
    # R1: dokumen (hasil dokumen_pratinjau) -> amplop "dokumen-kartu/1" (paket mengisi; inti hanya meneruskan). None = tanpa amplop.
    amplop: Optional[Callable] = None
    # WRITE: lampiran sesi (berkas yang diunggah pengguna) dipasang sesudah Setuju sukses: fn(hasil_server) -> jalur POST
    # multipart (mis. /api/bills/{id}/attachments) atau None. Gagal pasang = dokumen TETAP tersimpan + pesan jujur.
    lampiran_ke: Optional[Callable[[Any], Optional[str]]] = None
    # Flag tenant PER TOOL (v5, 4 Des): tool hanya ditawarkan bila `flag` ada di fitur tenant; `kecuali_flag` = tool DISEMBUNYIKAN bila
    # flag itu ada (tool lama digantikan tool berflag). fitur None (tes/alat) = flag dianggap MATI (perilaku lama persis).
    flag: Optional[str] = None
    kecuali_flag: Optional[str] = None
    # WRITE: payload kartu -> badan pratinjau (bentuk berbeda dari payload, mis. draf v5 -> /bills/calculate). None = payload apa adanya.
    badan_pratinjau: Optional[Callable[[dict], dict]] = None
    # v5 langkah 3 (ubah draf terstruktur): fn(payload_kartu, dokumen_kartu, badan{versi, ubah[], sumber}) -> (payload_baru, warisan);
    # galat = exception ber-atribut status/kode/pesan/path (draf_v5.GalatUbah). warisi_draf(dokumen_baru, warisan) menempel versi/tanda
    # diubah ke dokumen hasil pratinjau ulang. Panel (POST /kartu/{id}/ubah) DAN obrolan (tool inti ubah_draf) memakai jalur yang SAMA.
    ubah_draf: Optional[Callable] = None
    warisi_draf: Optional[Callable] = None
    # v5 langkah 4 (Setuju berlangkah): async fn(kartu, pelaksana, kirim_idem) -> ("faktur", payload_tulis) | ("sebagian", {selesai, gagal})
    # | ("blok", {kode, pesan}). Paket membuat master baru (pemasok/barang) lewat kirim_idem(metode, jalur, badan, kunci) dengan kunci per
    # KUNCI DRAF, mencatat id di kartu.langkah_selesai, lalu mengembalikan payload tulis final (id master terisi). Tulis dokumen + pagar
    # (kunci_tulis/cek_tulis atas payload final) + lampiran tetap di inti.
    siapkan_setuju: Optional[Callable] = None
    # kunci idempotensi tulis DOKUMEN dari kartu (v5: per kunci draf, stabil lintas versi). None = Kartu.kunci.
    kunci_dokumen: Optional[Callable] = None
    # v5 langkah 5: async fn(kartu, pelaksana, kirim_idem) -> None (berhasil) | {kode, pesan, status}. Hanya dalam urungkan_detik sesudah
    # Setuju sukses; paket WAJIB memeriksa status dokumen di server (DRAF tanpa jurnal) sebelum menghapus lewat rute hapus yang sama.
    urungkan: Optional[Callable] = None
    urungkan_detik: int = 8
    # BUG-499 di agen (MASTER 6 Des, teks tanpa dokumen -> agen): kartu tulis WAJIB membawa lampiran sesi (nota); tanpa = tanpa kartu
    wajib_lampiran: bool = False
    # medan OPSIONAL yang tak pernah memblok: bentuk salah = medan DIBUANG (bukan "Masukan tidak sah"); mis. nota_terbaca v5 §13.
    medan_lunak: tuple = ()
    # (flag, skema_sempit): flag MATI -> model & validasi giliran memakai skema_sempit (perilaku lama persis); `skema` = bentuk lengkap
    # (dipakai juga memvalidasi ulang kartu yang sudah lahir).
    skema_bila_mati: Optional[tuple] = None
    # 3b (kartu biaya): fn(payload, isi_pratinjau) -> payload kartu; mengisi pilihan yang TAMPIL di kartu (mis. Dari/Akun hasil pratinjau
    # server) agar yang disetujui = yang dilihat pengguna. None = payload apa adanya.
    lengkapi_payload: Optional[Callable[[dict, Any], dict]] = None

    def berlaku(self, fitur: Optional[Iterable[str]]) -> bool:
        f = set(fitur or ())
        return (self.flag is None or self.flag in f) and (self.kecuali_flag is None or self.kecuali_flag not in f)

    def param_jalur(self) -> List[str]:
        return _PARAM_JALUR.findall(self.jalur)

    def param_dari_jalur(self, jalur: str) -> Optional[dict]:
        """Kebalikan jalur_konkret: {param: nilai} dari jalur terisi (kartu lama); None bila tak cocok templat."""
        pola = re.escape(self.jalur)
        for p in self.param_jalur():
            pola = pola.replace(re.escape("{" + p + "}"), f"(?P<{p}>[A-Za-z0-9_-]+)")
        m = re.fullmatch(pola, jalur)
        return m.groupdict() if m else None

    def jalur_contoh(self) -> str:
        return _PARAM_JALUR.sub(_ID_CONTOH, self.jalur)

    def jalur_konkret(self, masukan: dict) -> Tuple[str, dict]:
        """(jalur terisi, sisa masukan). Parameter jalur WAJIB ada; nilai di-escape."""
        sisa = dict(masukan)
        def _isi(m):
            kunci = m.group(1)
            if kunci not in sisa or sisa[kunci] in (None, ""):
                raise ValueError(f"parameter jalur '{kunci}' wajib")
            nilai = str(sisa.pop(kunci))
            if not re.fullmatch(r"[A-Za-z0-9_-]+", nilai):
                raise ValueError(f"parameter jalur '{kunci}' tidak sah")
            return nilai
        return _PARAM_JALUR.sub(_isi, self.jalur), sisa

    def untuk_api(self) -> dict:
        """Definisi tool untuk Messages API (additionalProperties false; tanpa strict, lihat di bawah)."""
        d = {
            "name": self.nama,
            "description": self.deskripsi,
            "input_schema": self.skema,
        }
        # TANPA `strict` (24 Okt): batas API untuk strict = 20 tool, 24 parameter opsional, 16 parameter union
        # per permintaan (400 req_011CgLP3Q8..., req_011CgLP5zz..., req_011CgLP91m...). Skema transaksi tidak muat.
        # Pengganti: putaran._validasi (wajib, tipe, enum, kunci asing ditolak) sebelum tool dijalankan; galat
        # dikembalikan ke model sebagai tool_result is_error. Payload tulis tetap lewat pratinjau BE + Setuju.
        if self.tunda:
            d["defer_loading"] = True
        return d


@dataclass
class Paket:
    """Paket modul = PLUG-IN (gold reference 1 Des): inti tak tahu nama modul. Modul baru = paket/<modul>.py + pengetahuan + 1 baris
    paket/__init__.py; berkas inti/ tersentuh = 0."""
    modul: str
    tools: List[Tool]
    pengetahuan: str = ""  # isi kartu pengetahuan (markdown), dimuat di system HANYA bila paket aktif
    # flag tenant (tenant_features); None = selalu aktif. Paket mati: tool, pengetahuan, rute_flag, dan terima_berkas tak berlaku.
    flag: Optional[str] = None
    # (metode, jalur) rute TULIS milik paket yang ditolak bila flag paket absen (izin_berfitur).
    rute_flag: frozenset = frozenset()
    # Paket menerima lampiran berkas (pesan-dokumen): {"teks_bawaan", "aksi": {"id","judul"}, "rute_izin": (metode, jalur)}.
    terima_berkas: Optional[dict] = None
    # Modul izin tujuan (putusan pemilik LANGSUNG 1 Des: izin MilkyBook = izin modul tujuan per paket), mis. ("purchase_invoice", "C").
    izin_modul: Optional[Tuple[str, str]] = None
    # Tahap 2 BUG-492/501 (GO MASTER 2 Des): jenis dokumen yang SAH untuk tool WRITE paket ini selama sesi memegang berkas staging.
    # Paket penerima berkas WAJIB mengisi; penjaga inti menolak WRITE bila jenis_dokumen belum dipanggil / jenis di luar himpunan ini.
    jenis_berkas: frozenset = frozenset()
    # Varian per flag tenant (pembelian generik 6 Des, flag gelap): tuple dict {"flag", "jenis_berkas" (frozenset tambahan),
    # "pengetahuan" (teks tambahan), "petunjuk_jenis" (pengganti uraian tool jenis_dokumen)}. Flag absen = paket persis lama.
    varian: tuple = ()

    def varian_aktif(self, fitur: Optional[Iterable[str]]) -> list:
        f = set(fitur or ())
        return [v for v in self.varian if v.get("flag") in f]

    def jenis_untuk(self, fitur: Optional[Iterable[str]]) -> frozenset:
        """jenis_berkas paket + tambahan varian yang flag-nya nyala."""
        return self.jenis_berkas.union(*[frozenset(v.get("jenis_berkas") or ()) for v in self.varian_aktif(fitur)])

    def __post_init__(self):
        nama = [t.nama for t in self.tools]
        if self.terima_berkas and not self.jenis_berkas:
            raise ValueError(f"paket {self.modul}: terima_berkas wajib jenis_berkas (penjaga jenis_dokumen)")
        if len(nama) != len(set(nama)):
            raise ValueError(f"paket {self.modul}: nama tool kembar")
        for t in self.tools:
            periksa_skema_strict(t.skema, t.nama)
            if t.kelas == Kelas.WRITE and not t.pratinjau:
                raise ValueError(f"{t.nama}: WRITE wajib punya pratinjau (rancangan §2.3)")
            if t.kelas in (Kelas.WRITE, Kelas.NAV) and not t.halaman:
                raise ValueError(f"{t.nama}: WRITE/NAV wajib punya halaman (jalur turun-kelas)")
            if t.ringkasan_dari or t.ringkas_dokumen:
                rd = next((x for x in self.tools if x.nama == t.ringkasan_dari), None)
                if t.kelas != Kelas.WRITE or t.ringkas_dokumen is None or rd is None:
                    raise ValueError(f"{t.nama}: ringkasan dokumen = WRITE + ringkas_dokumen + tool READ sepaket")
                if rd.kelas != Kelas.READ or rd.metode != "GET" or not set(rd.param_jalur()) <= set(t.param_jalur()):
                    raise ValueError(f"{t.nama}: ringkasan_dari '{rd.nama}' harus READ GET dengan parameter jalur dari WRITE")


def periksa_skema_strict(skema: dict, nama: str) -> None:
    """Setiap object: additionalProperties false; tanpa batas numerik/panjang (tak didukung strict)."""
    if not isinstance(skema, dict):
        return
    if skema.get("type") == "object":
        if skema.get("additionalProperties") is not False:
            raise ValueError(f"{nama}: object tanpa additionalProperties:false")
        for k in skema.get("required", []):
            if k not in skema.get("properties", {}):
                raise ValueError(f"{nama}: required '{k}' tak ada di properties")
    for terlarang in ("minimum", "maximum", "minLength", "maxLength", "multipleOf"):
        if terlarang in skema:
            raise ValueError(f"{nama}: '{terlarang}' tidak didukung strict")
    for v in skema.get("properties", {}).values():
        periksa_skema_strict(v, nama)
    if "items" in skema:
        periksa_skema_strict(skema["items"], nama)
    for k in ("anyOf", "allOf"):
        for v in skema.get(k, []):
            periksa_skema_strict(v, nama)


def buang_null(nilai):
    """Hapus kunci bernilai None secara rekursif: null dari model = medan tidak diisi."""
    if isinstance(nilai, dict):
        return {k: buang_null(v) for k, v in nilai.items() if v is not None}
    if isinstance(nilai, list):
        return [buang_null(v) for v in nilai]
    return nilai


def turunkan_ke_nav(t: Tool, alasan: str) -> Tool:
    return replace(
        t,
        kelas=Kelas.NAV,
        deskripsi=f"{t.deskripsi} (Saat ini hanya membuka halaman; {alasan}.)",
        pratinjau=None,
    )


# izin_fn(jalur_list, metode) -> {jalur: bool}; produksi = izin_rute_pengguna (permission_middleware).
IzinFn = Callable[[List[str], str], Awaitable[Dict[str, bool]]]


class Registri:
    def __init__(self, paket: Iterable[Paket]):
        self.paket: List[Paket] = list(paket)
        semua = [t.nama for p in self.paket for t in p.tools]
        if len(semua) != len(set(semua)):
            raise ValueError("nama tool kembar lintas paket")
        self._indeks: Dict[str, Tool] = {t.nama: t for p in self.paket for t in p.tools}

    def ambil(self, nama: str) -> Optional[Tool]:
        return self._indeks.get(nama)

    def aktif(self, fitur: Optional[Iterable[str]] = None) -> List[Paket]:
        """Paket aktif untuk himpunan flag tenant. fitur None = tak diketahui (tes/alat) -> semua paket (perilaku lama)."""
        if fitur is None:
            return list(self.paket)
        f = set(fitur)
        return [p for p in self.paket if p.flag is None or p.flag in f]

    def pengetahuan(self, fitur: Optional[Iterable[str]] = None) -> str:
        bagian = []
        for p in self.aktif(fitur):
            bagian += [p.pengetahuan] if p.pengetahuan else []
            bagian += [v["pengetahuan"] for v in p.varian_aktif(fitur) if v.get("pengetahuan")]
        return "\n\n".join(bagian)

    def rute_mati(self, fitur: Iterable[str]) -> set:
        """Rute tulis paket yang flag-nya absen."""
        hidup = {p.modul for p in self.aktif(fitur)}
        return {r for p in self.paket if p.modul not in hidup for r in p.rute_flag}

    def paket_tool(self, nama: str) -> Optional[Paket]:
        """Paket pemilik tool (None = tool inti / tak dikenal)."""
        return next((p for p in self.paket if any(t.nama == nama for t in p.tools)), None)

    def jenis_berkas_semua(self, fitur: Optional[Iterable[str]] = None) -> List[str]:
        """Gabungan jenis_berkas semua paket (+ varian yang flag-nya nyala) (urut, tanpa ganda) — enum tool jenis_dokumen."""
        return sorted({j for p in self.paket for j in p.jenis_untuk(fitur)})

    def petunjuk_jenis(self, fitur: Optional[Iterable[str]] = None) -> Optional[str]:
        """Uraian tool jenis_dokumen dari varian aktif (pertama); None = uraian bawaan inti."""
        return next((v["petunjuk_jenis"] for p in self.aktif(fitur) for v in p.varian_aktif(fitur) if v.get("petunjuk_jenis")), None)

    def penerima_berkas(self, fitur: Iterable[str]) -> Optional[Paket]:
        """Paket aktif pertama yang menerima lampiran berkas (urutan paket tetap); None = pesan-dokumen mati."""
        return next((p for p in self.aktif(fitur) if p.terima_berkas), None)

    async def tools_untuk(self, izin_fn: IzinFn, gap_mendarat: Sequence[str] = ()) -> List[Tool]:
        """Daftar tool efektif untuk satu pengguna pada satu giliran.

        1) WRITE dengan `butuh` belum mendarat -> NAV.
        2) Tool yang rute BE-nya tidak diizinkan -> dibuang (model tidak melihatnya).
           WRITE juga butuh izin rute pratinjaunya. NAV tanpa jalur BE selalu ada.
        Urutan stabil (urutan paket, lalu urutan tool) supaya cache prompt tidak pecah.
        """
        mendarat = set(gap_mendarat)
        kandidat: List[Tool] = []
        fitur = getattr(izin_fn, "fitur", None)
        _FITUR.set(frozenset(fitur or ()))
        for p in self.aktif(fitur):
            for t in p.tools:
                if not t.berlaku(fitur):
                    continue
                if t.skema_bila_mati and t.skema_bila_mati[0] not in set(fitur or ()):
                    t = replace(t, skema=t.skema_bila_mati[1])
                belum = [g for g in t.butuh if g not in mendarat]
                if belum and t.kelas == Kelas.WRITE:
                    t = turunkan_ke_nav(t, f"menunggu {', '.join(belum)}")
                elif belum:
                    # READ/PREVIEW yang rute BE-nya belum ada (kontrak T0) tidak ditawarkan sama sekali.
                    continue
                kandidat.append(t)

        per_metode: Dict[str, List[str]] = {}
        for t in kandidat:
            for metode, jalur in self._rute_wajib(t):
                per_metode.setdefault(metode, []).append(jalur)
        boleh: Dict[Tuple[str, str], bool] = {}
        for metode, daftar in per_metode.items():
            hasil = await izin_fn(sorted(set(daftar)), metode)
            for j in daftar:
                boleh[(metode, j)] = bool(hasil.get(j, False))

        return [t for t in kandidat if all(boleh[r] for r in self._rute_wajib(t))]

    def _rute_wajib(self, t: Tool) -> List[Tuple[str, str]]:
        if t.kelas == Kelas.NAV:
            # NAV (asli atau turunan WRITE) butuh izin rute aksinya bila ada: aksi yang tak boleh
            # dilakukan tidak ditawarkan. Rute itu TIDAK pernah dipanggil oleh NAV.
            return [(t.metode, t.jalur_contoh())] if t.jalur else []
        rute = [(t.metode, t.jalur_contoh())]
        if t.kelas == Kelas.WRITE and t.pratinjau:
            pr = self._indeks.get(t.pratinjau)
            if pr is None:
                raise ValueError(f"{t.nama}: pratinjau '{t.pratinjau}' tak terdaftar")
            if pr.butuh and not set(pr.butuh) <= set(t.butuh):
                raise ValueError(f"{t.nama}: pratinjau butuh {pr.butuh} di luar butuh WRITE")
            rute.append((pr.metode, pr.jalur_contoh()))
        return rute

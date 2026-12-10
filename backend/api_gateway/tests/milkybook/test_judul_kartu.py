"""AUDIT-UX-MB-R2 #3 (MILKYBOOK 10 Des): judul percakapan dari kartu pertama; ucapan bila tanpa kartu; ditulis sekali."""
import asyncio

from app.milkybook.inti.penyimpanan import PenyimpananSesiMemori, judul_otomatis
from app.milkybook.inti.putaran import Sesi


def _sesi(*tampilan):
    s = Sesi(sesi_id="s1", tenant_id="t", user_id="u")
    s.tampilan = list(tampilan)
    return s


UCAP = {"jenis": "pengguna", "teks": "catat faktur pembelian ini"}
FAKTUR = {"jenis": "kartu", "judul": "Faktur pembelian", "payload": {},
          "dokumen_kartu": {"jenis": "faktur_pembelian", "dokumen": {"no_nota": {"teks": "UJI-BS-0013"},
                                                                    "pemasok": {"teks": "UJI Toko Benang Sejahtera"}}}}
VENDOR = {"jenis": "kartu", "judul": "Vendor baru", "payload": {"nama": "UJI Toko Resleting Jaya"}}


def test_faktur_v5_jadi_judul():
    assert judul_otomatis(_sesi(UCAP, FAKTUR)) == "Faktur UJI-BS-0013 · UJI Toko Benang Sejahtera"


def test_kartu_vendor_jadi_judul():
    assert judul_otomatis(_sesi({"jenis": "pengguna", "teks": "buat vendor"}, VENDOR)) == "Vendor baru · UJI Toko Resleting Jaya"


def test_tanpa_kartu_tetap_ucapan_dan_kosong_none():
    assert judul_otomatis(_sesi(UCAP)) == "catat faktur pembelian ini"
    assert judul_otomatis(_sesi()) is None


def test_kartu_tanpa_isi_berarti_jatuh_ke_ucapan_dan_dipangkas():
    kosong = {"jenis": "kartu", "judul": "Faktur pembelian", "dokumen_kartu": {"jenis": "faktur_pembelian", "dokumen": {"no_nota": {"teks": "—"}}}}
    assert judul_otomatis(_sesi(UCAP, kosong)) == "catat faktur pembelian ini"
    panjang = {**FAKTUR, "dokumen_kartu": {"jenis": "faktur_pembelian", "dokumen": {"no_nota": {"teks": "X" * 80}}}}
    j = judul_otomatis(_sesi(UCAP, panjang))
    assert len(j) == 60 and j.endswith("…")


def test_percakapan_berjudul_tak_berubah_sesudah_kartu_muncul():
    """Penjaga syarat FRONTEND: percakapan lama/berjudul tak pernah ditimpa judul kartu."""
    async def jalan():
        p = PenyimpananSesiMemori()
        s = _sesi(UCAP)
        await p.simpan(s)
        s.tampilan.append(FAKTUR)
        await p.simpan(s)
        return await p.daftar("t", "u")
    d = asyncio.run(jalan())
    assert d[0]["judul"] == "catat faktur pembelian ini"

"""TIKET-MILKYBOOK (1) latensi (MASTER 9 Des): agen memanggil cari_vendor + cari_barang SEMUA baris dalam SATU langkah model
(ukur kaos: 4-5 putaran = 47-84 dtk). Penjaga teks pengetahuan agen; bukti efek = uji nyata mode latensi."""
import os

_BERKAS = os.path.join(os.path.dirname(__file__), "..", "..", "app", "milkybook", "pengetahuan", "pembelian.md")


def _teks():
    with open(_BERKAS, encoding="utf-8") as f:
        return f.read()


def test_cari_sekaligus_satu_langkah():
    t = _teks()
    assert "CARI SEKALIGUS" in t
    assert "`cari_vendor` DAN `cari_barang` untuk SEMUA baris dalam SATU langkah" in t


def test_cari_sekaligus_sebelum_langkah_vendor():
    t = _teks()
    assert t.index("CARI SEKALIGUS") < t.index("2. `cari_vendor`")

"""TIKET-MILKYBOOK (1) latensi (MASTER 9 Des, usul ke-2): jenis_dokumen + cari_vendor + cari_barang dalam SATU langkah model untuk
dokumen yang jelas nota pembelian (hemat 1 putaran ±11 dtk; uji nyata kaos 11 nota). Penjaga teks pengetahuan agen."""
import os

_BERKAS = os.path.join(os.path.dirname(__file__), "..", "..", "app", "milkybook", "pengetahuan", "pembelian.md")


def _teks():
    with open(_BERKAS, encoding="utf-8") as f:
        return f.read()


def test_jenis_dan_cari_satu_langkah():
    t = _teks()
    assert "SATU LANGKAH: dokumen JELAS nota/faktur/kwitansi/resi pembelian" in t
    assert "panggil `jenis_dokumen` + `cari_vendor` +" in t


def test_ragu_jenis_tetap_jenis_dulu():
    assert "Ragu jenisnya → `jenis_dokumen` saja dulu." in _teks()

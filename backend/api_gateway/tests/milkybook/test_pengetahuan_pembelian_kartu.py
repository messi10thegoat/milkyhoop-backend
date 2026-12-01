"""Penjaga putusan pemilik 30 Nov (MASTER 1 Des, temuan TESTER): vendor/barang BARU = langsung kartu buat_*, bukan pertanyaan bebas;
jenis barang bawaan ikut Accurate (goods bila qty/satuan). Isi prompt = HIPOTESIS perilaku; bukti perilaku = eval/e2e TESTER."""
from pathlib import Path

MD = (Path(__file__).resolve().parents[2] / "app/milkybook/pengetahuan/pembelian.md").read_text()


def test_vendor_dan_barang_baru_langsung_kartu():
    assert MD.count("JANGAN bertanya dulu") == 2
    assert "langsung usulkan kartu `buat_vendor`" in MD and "langsung usulkan kartu `buat_barang`" in MD


def test_jenis_bawaan_ikut_accurate_tanpa_tanya_jenis():
    assert "\"goods\" (barang persediaan" in MD
    assert "tanyakan jenis barang" not in MD.lower()
    assert "Tidak ada = tanyakan" not in MD

"""BUG-488a: pesan blok OPNAME_TANPA_BARANG (kode tetap, teks saja)."""
import pathlib

SRC = (pathlib.Path(__file__).resolve().parents[2] / "app/routers/stock_opnames.py").read_text()


def test_pesan_opname_tanpa_barang():
    assert '"OPNAME_TANPA_BARANG", 422, "Tak ada barang ber-stok yang cocok. Longgarkan saringan kategori/merek/pemasok atau pilih gudang lain."' in SRC
    assert "Pilih barang secara manual" not in SRC

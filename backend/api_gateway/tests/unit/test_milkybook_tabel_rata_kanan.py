"""NIT MASTER 10 Des (r296 tabel agen): FE menghormati perataan markdown (align=right); agen wajib menulis `---:` utk kolom angka/uang."""
from app.milkybook.inti.putaran import ATURAN_SISTEM


def test_aturan_tabel_kolom_angka_rata_kanan():
    assert "TABEL markdown: kolom angka/uang/jumlah rata kanan (`---:`" in ATURAN_SISTEM

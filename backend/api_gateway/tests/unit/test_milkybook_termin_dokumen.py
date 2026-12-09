"""TIKET-MILKYBOOK (3): syarat bayar yang TERTULIS di dokumen ("7 hari", "Net 30") wajib jadi jatuh tempo
(tanggal nota + N hari), menang atas syarat bayar master vendor (pola Accurate). Penjaga teks pengetahuan agen."""
import os

_BERKAS = os.path.join(os.path.dirname(__file__), "..", "..", "app", "milkybook", "pengetahuan", "pembelian.md")


def _teks():
    with open(_BERKAS, encoding="utf-8") as f:
        return f.read()


def test_termin_tertulis_menang_atas_master_vendor():
    t = _teks()
    assert "Syarat bayar TERTULIS di dokumen" in t
    assert "MENANG atas syarat bayar vendor" in t
    assert "jatuh_tempo = tanggal nota + N hari" in t


def test_termin_tertulis_mengisi_vendor_baru():
    assert "syarat bayar tertulis itu juga diisi ke payment_terms_days" in _teks()


def test_aturan_tak_tertulis_tetap_ada():
    assert "Jatuh tempo tidak tertulis: JANGAN bertanya" in _teks()

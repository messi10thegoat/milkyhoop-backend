"""11 Des (MASTER, ikut Accurate): draf yang punya due_date menampilkan jatuh tempo -> jatuh_tempo_keadaan 'draf' + teks tanggal; '—' hanya bila kosong."""
from datetime import date

from app.services import faktur_daftar as FD, proforma_daftar as PD, tagihan_daftar as TD

H = date(2026, 12, 11)
JT = date(2026, 12, 14)


def test_tagihan_draf_bertanggal_dan_tanpa_tanggal():
    f = TD.jatuh_tempo_fakta("draft", JT, H, 7)
    assert (f["jatuh_tempo_keadaan"], f["jatuh_tempo_teks"], f["jatuh_tempo_terbuka"], f["jatuh_tempo_hari"]) == ("draf", "14 Des", False, None)
    assert TD.jatuh_tempo_fakta("draft", None, H, 7)["jatuh_tempo_keadaan"] == "tanpa"
    assert TD.jatuh_tempo_fakta("void", JT, H, 7)["jatuh_tempo_teks"] == "—"


def test_proforma_draf_bertanggal_dan_batal_tetap_tanpa():
    f = PD.jatuh_tempo_fakta("draft", None, False, JT, H)
    assert (f["jatuh_tempo_keadaan"], f["jatuh_tempo_teks"], f["jatuh_tempo_terbuka"]) == ("draf", "14 Des", False)
    assert PD.jatuh_tempo_fakta("draft", None, False, None, H)["jatuh_tempo_keadaan"] == "tanpa"
    assert PD.jatuh_tempo_fakta("cancelled", None, False, JT, H)["jatuh_tempo_keadaan"] == "tanpa"


def test_faktur_draf_bertanggal_void_tetap_tanpa():
    assert FD.jatuh_tempo_keadaan("draft", False, JT, H) == "draf"
    assert FD.jatuh_tempo_keadaan("draft", False, None, H) == "tanpa"
    assert FD.jatuh_tempo_keadaan("void", False, JT, H) == "tanpa"

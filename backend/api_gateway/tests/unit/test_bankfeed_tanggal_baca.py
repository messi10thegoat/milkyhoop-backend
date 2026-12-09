"""Kalimat Tinjau mutasi bank memuat tanggal terbaca ('4 Mar 2030'), bukan (4/3) yang ambigu."""
import inspect
import re

from app.services import bankfeed_aksi as BA


def test_tanpa_pola_tgl_per_bln_dan_pakai_tanggal_pendek():
    src = inspect.getsource(BA)
    assert not re.search(r"\.day\}/\{", src) and "tg.tanggal_pendek(" in src
    from app.services import teks_galat as tg
    import datetime
    assert tg.tanggal_pendek(datetime.date(2030, 3, 4)) == "4 Mar 2030"

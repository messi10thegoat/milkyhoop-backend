"""AUDIT-UX-MB-R2 #4 (MILKYBOOK 10 Des): peringatan JATUH_TEMPO_LEWAT di amplop faktur pembelian v5 (info, tak memblok)."""
from datetime import date

from app.milkybook.paket.draf_v5 import tambah_peringatan_jatuh_tempo


def _amplop(jt, jenis="faktur_pembelian"):
    return {"jenis": jenis, "dokumen": {"jatuh_tempo": {"nilai": jt}}, "peringatan": [], "siap_simpan": True, "blok": []}


def test_lewat_diberi_peringatan_tanpa_memblok():
    a = _amplop("2026-12-08")
    tambah_peringatan_jatuh_tempo(a, date(2026, 12, 10))
    assert [p["kode"] for p in a["peringatan"]] == ["JATUH_TEMPO_LEWAT"]
    assert a["peringatan"][0]["tingkat"] == "sedang" and "lewat 2 hari" in a["peringatan"][0]["pesan"]
    assert a["siap_simpan"] is True and a["blok"] == []


def test_idempoten():
    a = _amplop("2026-12-01")
    tambah_peringatan_jatuh_tempo(a, date(2026, 12, 10))
    tambah_peringatan_jatuh_tempo(a, date(2026, 12, 10))
    assert len(a["peringatan"]) == 1


def test_hari_ini_belum_lewat_kosong_atau_tak_terbaca_tanpa_peringatan():
    for jt in ("2026-12-10", "2026-12-31", None, "—"):
        a = _amplop(jt)
        tambah_peringatan_jatuh_tempo(a, date(2026, 12, 10))
        assert a["peringatan"] == [], jt


def test_amplop_lain_atau_tanpa_hari_ini_tak_disentuh():
    a = _amplop("2026-12-01", jenis="biaya")
    tambah_peringatan_jatuh_tempo(a, date(2026, 12, 10))
    assert a["peringatan"] == []
    b = _amplop("2026-12-01")
    tambah_peringatan_jatuh_tempo(b, None)
    assert b["peringatan"] == []

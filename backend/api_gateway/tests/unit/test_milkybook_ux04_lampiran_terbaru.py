"""UX-04 (TESTER 9 Des): lampiran lama yang tak terpakai tak boleh memblok lampiran kiriman terbaru."""
from types import SimpleNamespace

from app.milkybook.inti.putaran import pilih_lampiran


def _sesi(lampiran, kartu=None):
    return SimpleNamespace(lampiran=lampiran, kartu=kartu or {})


def _l(i, unggah):
    return {"id": i, "status": "staging", "unggah": unggah}


def test_dokumen_lama_tak_terpakai_tak_memblok_kiriman_baru():
    ids, alasan = pilih_lampiran(_sesi([_l("lama", "b1"), _l("baru", "b2")]), None)
    assert (ids, alasan) == (["baru"], None)


def test_kiriman_terbaru_banyak_berkas_tetap_minta_id():
    ids, alasan = pilih_lampiran(_sesi([_l("lama", "b1"), _l("x", "b2"), _l("y", "b2")]), None)
    assert ids == [] and "beberapa dokumen" in alasan


def test_tanpa_batch_lama_perilaku_tetap():
    ids, alasan = pilih_lampiran(_sesi([{"id": "a", "status": "staging"}, {"id": "b", "status": "staging"}]), None)
    assert ids == [] and "beberapa dokumen" in alasan


def test_id_eksplisit_tetap_dihormati():
    ids, alasan = pilih_lampiran(_sesi([_l("lama", "b1"), _l("baru", "b2")]), ["lama"])
    assert (ids, alasan) == (["lama"], None)

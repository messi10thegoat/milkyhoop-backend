"""Mengunci BENTUK respons endpoint baru 9 Des terhadap stub resmi FE: kunci/tipe berubah tanpa memperbarui stub = MERAH."""
import json
from pathlib import Path

import pytest

from tests.unit.kontrak_fe import semua

STUB = json.loads((Path(__file__).parent / "kontrak_fe_20261209.json").read_text(encoding="utf-8"))
KINI = semua()


def bentuk(x):
    if isinstance(x, dict):
        return {k: bentuk(v) for k, v in x.items()}
    if isinstance(x, list):
        return [bentuk(v) for v in x]
    return type(x).__name__


def test_daftar_endpoint_sama():
    assert sorted(STUB) == sorted(KINI)


@pytest.mark.parametrize("nama", sorted(KINI))
def test_bentuk(nama):
    assert bentuk(KINI[nama]) == bentuk(STUB[nama])


def test_judul_kolom_dan_kode_persis():
    assert KINI["berkas_kolom"] == STUB["berkas_kolom"] and KINI["kode_galat"] == STUB["kode_galat"]

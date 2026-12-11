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


def test_transfer_detail_teks_tidak_dibuang_response_model():
    """A12: 8 medan *_text detail transfer (A11) harus lolos response_model & ada di stub FE (FE6 tanpa PAKSA_MEDAN)."""
    d = KINI["transfer_detail"]["data"]
    assert (d["amount_text"], d["fee_amount_text"], d["total_amount_text"]) == ("Rp 1.000.000", "Rp 6.500", "Rp 1.006.500")
    assert d["status_text"] != "posted" and d["dibebankan_teks"] == "Pengirim" and d["rute_text"] == "BCA → Kas Toko"
    assert d["from_bank"]["current_balance_text"] == "Rp 1.500.000" and d["to_bank"]["current_balance_text"] == "Rp 250.000"
    assert STUB["transfer_detail"]["data"]["amount_text"] == "Rp 1.000.000"

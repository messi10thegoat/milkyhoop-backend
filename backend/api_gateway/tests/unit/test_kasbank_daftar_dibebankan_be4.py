"""Unit 1 BE4 (10 Des): daftar GET /api/bank-transfers memuat dibebankan_ke + dibebankan_teks HANYA bila flag kasbank_biaya_transfer_v1 nyala.
Pelajaran 9 Des: response_model membuang medan yang tak ada di skema -> uji skema + uji HTTP (salinan DB) wajib."""
import inspect

from app.routers import bank_transfers as R
from app.schemas.bank_transfers import BankTransferListItem, BankTransferListResponse
from app.services import kasbank_daftar as KD


def test_skema_item_daftar_memuat_dibebankan():
    for k in ("dibebankan_ke", "dibebankan_teks"):
        assert k in BankTransferListItem.model_fields
        assert BankTransferListItem.model_fields[k].default is None


def test_respons_daftar_memakai_item_yang_sama():
    assert "BankTransferListItem" in str(BankTransferListResponse.model_fields["items"].annotation)


def test_teks_dibebankan_tiga_kasus():
    assert KD.teks_dibebankan("pengirim") == {"dibebankan_ke": "pengirim", "dibebankan_teks": "Pengirim"}
    assert KD.teks_dibebankan("tujuan") == {"dibebankan_ke": "tujuan", "dibebankan_teks": "Tujuan"}
    assert KD.teks_dibebankan(None) == {"dibebankan_ke": "pengirim", "dibebankan_teks": "Pengirim"}
    assert KD.teks_dibebankan("aneh") == {"dibebankan_ke": "pengirim", "dibebankan_teks": "Pengirim"}


def test_rute_daftar_menyentuh_kolom_hanya_bila_flag_nyala():
    src = inspect.getsource(R.list_bank_transfers) if hasattr(R, "list_bank_transfers") else inspect.getsource(R)
    assert "_flag_biaya = await KT.biaya_transfer_aktif(" in src
    assert "{'bt.dibebankan_ke, ' if _flag_biaya else ''}" in src
    assert "KD.teks_dibebankan(row[\"dibebankan_ke\"]) if _flag_biaya else {}" in src

"""Unit 1 BE4: GET /api/bank-transfers/{id} memakai response_model -> medan yang tak ada di skema DIBUANG diam-diam (celah ditemukan 9 Des setelah LIVE)."""
from app.schemas.bank_transfers import BankTransferDetail, BankTransferDetailResponse


def test_detail_memuat_dibebankan_ke():
    assert "dibebankan_ke" in BankTransferDetail.model_fields
    assert BankTransferDetail.model_fields["dibebankan_ke"].default is None


def test_respons_detail_membungkus_skema_yang_sama():
    assert BankTransferDetailResponse.model_fields["data"].annotation is BankTransferDetail

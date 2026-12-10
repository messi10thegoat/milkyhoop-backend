"""A11 BE4 (10 Des): GET /api/bank-transfers/{id} memuat teks uang/label dari server. response_model membuang medan yang tak ada di skema -> uji skema + sumber rute (HTTP nyata: salinan DB)."""
import inspect

from app.routers import bank_transfers as R
from app.schemas.bank_transfers import BankInfo, BankTransferDetail
from app.services import kasbank_daftar as KD

CONTOH = ("amount_text", "fee_amount_text", "total_amount_text", "status_text", "dibebankan_teks", "rute_text")


def test_skema_detail_memuat_medan_teks():
    for k in CONTOH:
        assert k in BankTransferDetail.model_fields and BankTransferDetail.model_fields[k].default is None
    assert "current_balance_text" in BankInfo.model_fields


def test_rute_detail_mengisi_semua_medan_teks():
    src = inspect.getsource(R.get_bank_transfer)
    for k in CONTOH + ("current_balance_text",):
        assert f'"{k}"' in src, k
    assert 'tg.rp(row["fee_amount"] or 0)' in src          # biaya 0/null = "Rp 0"
    assert 'KD.STATUS_TEKS_TRANSFER.get(row["status"], row["status"])' in src
    assert 'KD.teks_dibebankan(row.get("dibebankan_ke"))["dibebankan_teks"]' in src


def test_label_status_tiga_nilai():
    assert [KD.STATUS_TEKS_TRANSFER[k] for k in ("draft", "posted", "void")] == ["Draf", "Diposting", "Dibatalkan"]

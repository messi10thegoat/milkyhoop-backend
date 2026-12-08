"""Mutasi dari Biaya: label "Biaya" dan keterangan "Biaya EXP-…" (tampilan; data tak diubah)."""
import pytest

from app.routers import bank_accounts as BA
from app.services import kasbank_ringkas as KR


@pytest.mark.parametrize("masuk,keluar", [("Expense: EXP-1", "Biaya EXP-1"), ("[VOID] Expense: EXP-1", "[VOID] Biaya EXP-1"),
                                          ("Bayar Expense: x", "Bayar Expense: x"), (None, None), ("", "")])
def test_teks_keterangan(masuk, keluar):
    assert KR.teks_keterangan(masuk) == keluar


def _row(**k):
    return {"reference_number": None, "description": "Expense: EXP-1", "reference_type": "expense", "transaction_type": "withdrawal", "journal_id": None, **k}


def test_label_biaya_dan_pembalik_tetap_terdeteksi():
    assert BA._penanda_mutasi(_row())["label_sumber"] == "Biaya"
    assert BA._penanda_mutasi(_row(description="[VOID] Expense: EXP-1"))["label_sumber"] == "Pembalik batal"
    assert BA._penanda_mutasi(_row(reference_type=None))["label_sumber"] == "Penarikan"


@pytest.mark.parametrize("ubah,hasil", [
    ({"payee_payer": "PLN"}, "Biaya EXP-1 · PLN"),
    ({"payee_payer": "Expense"}, "Biaya EXP-1"),
    ({"payee_payer": None}, "Biaya EXP-1"),
    ({"payee_payer": "Budi", "reference_type": None, "description": "setor"}, "setor"),
])
def test_keterangan_biaya_dengan_vendor(ubah, hasil):
    assert BA._keterangan_mutasi(_row(reference_type=ubah.pop("reference_type", "EXPENSE"), **ubah)) == hasil

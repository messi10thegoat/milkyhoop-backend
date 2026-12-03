"""Tiket MASTER 3 Des: GET /bills/v2 memotong sen (int()). Kini nilai PERSIS 2 desimal (ikut Accurate); hanya bentuk respons."""
from datetime import date
from decimal import Decimal

import pytest

from app.schemas.bill_payments import CreateBillPaymentRequest
from app.services import uang_presisi as UP
from app.services.bills_service import BillsService
from app.utils.money import cents_to_decimal_string


@pytest.mark.parametrize("masuk,keluar", [(Decimal("112613.21"), "112613.21"), (Decimal("1501358.52"), "1501358.52"),
                                          (Decimal("55000.00"), "55000.00"), (416250, "416250.00"), (0, "0.00"),
                                          (Decimal("0.005"), "0.01"), (Decimal("10.5"), "10.50"), (None, None)])
def test_dua_desimal_persis(masuk, keluar):
    assert cents_to_decimal_string(masuk) == keluar


def test_semua_medan_bills_lewat_money_str_bersen():
    # pemanggil satu-satunya: amount, amount_paid, amount_due, subtotal, diskon, dpp, pajak, harga/total baris
    assert BillsService._money_str(None, Decimal("112613.21")) == "112613.21"
    assert BillsService._money_str(None, Decimal("1501358.52")) == "1501358.52"
    assert BillsService._money_str(None, None) == "0.00"


def test_pelunasan_penuh_amount_due_bersen_sisa_nol():
    due = cents_to_decimal_string(Decimal("1501358.52"))  # prefill FE dari amount_due
    p = CreateBillPaymentRequest(vendor_id="v", payment_date=date(2026, 12, 3), bank_account_id="b", total_amount=due,
                                 allocations=[{"bill_id": "11111111-1111-1111-1111-111111111111", "amount_applied": due}])
    dibayar = p.allocations[0].amount_applied
    sisa_sebelum = Decimal("1501358.52")
    assert dibayar == sisa_sebelum and sisa_sebelum - dibayar == 0          # tak tersisa 0,52 (dulu '1501358.00')
    assert UP.tolak_bersen(0, [p.total_amount, dibayar], [(dibayar, sisa_sebelum)]) is None  # pelunasan persis boleh di presisi 0
    lama = Decimal("1501358.00")
    assert sisa_sebelum - lama == Decimal("0.52")  # bukti cacat lama: prefill terpotong menyisakan 0,52

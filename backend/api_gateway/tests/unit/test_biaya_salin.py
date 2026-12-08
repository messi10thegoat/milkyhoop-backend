"""Salin biaya: selalu DRAF; neto/bruto benar menurut mode pajak; nomor bukti & lampiran tak ikut; izin = buat."""
import inspect
import uuid
from datetime import date
from decimal import Decimal as D

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import expenses as R
from app.schemas.expenses import CreateExpenseRequest as M
from app.services import biaya_salin as BS
from app.services import biaya_ppn_baris as BP

U = uuid.uuid4()


def _e(**o):
    e = {"paid_through_id": U, "vendor_id": None, "vendor_name": "PLN", "tax_id": None, "tax_name": None, "tax_rate": D("0"), "harga_termasuk_pajak": False,
         "pph_type": None, "pph_rate": D("0"), "currency": "IDR", "is_billable": False, "billed_to_customer_id": None, "notes": "Listrik", "is_itemized": False,
         "account_id": U, "account_name": "Listrik", "subtotal": D("100000"), "tax_amount": D("0"), "reference": "NOTA-1", "status": "void"}
    e.update(o)
    return e


def test_tunggal_selalu_draf_tanpa_nomor_bukti():
    m = BS.permintaan(_e(), [], date(2026, 12, 9), M)
    assert (m.status, m.amount, m.expense_date, m.reference, m.attachment_ids, m.has_receipt) == ("draft", 100000, date(2026, 12, 9), None, None, False)


def test_inklusif_dikirim_bruto_dan_dihitung_ulang_sama():
    m = BS.permintaan(_e(harga_termasuk_pajak=True, subtotal=D("90090"), tax_amount=D("9910"), tax_rate=D("11")), [], date(2026, 12, 9), M)
    assert m.amount == 100000 and BP.hitung_baris([m.amount], [m.tax_rate], [(1, 1)], True) == [(90090, 9910)]


def test_itemized_neto_atau_bruto_per_baris():
    baris = [{"account_id": U, "account_name": "A", "amount": D("1000"), "notes": None, "tax_id": None, "tax_rate": D("11"), "tax_amount": D("110")}]
    for inklusif, jumlah in ((False, 1000), (True, 1110)):
        m = BS.permintaan(_e(is_itemized=True, harga_termasuk_pajak=inklusif, account_id=None), baris, date(2026, 12, 9), M)
        assert m.is_itemized and [i.amount for i in m.line_items] == [jumlah] and m.amount is None


def test_izin_flag_dan_satu_penulis():
    assert izin_untuk_jalur(f"/api/expenses/{U}/salin", "POST") == izin_untuk_jalur("/api/expenses", "POST") == ("expense", "C")
    s = inspect.getsource(R.salin_expense)
    assert "create_expense(request, baru, response)" in s and "INSERT" not in s and s.index("BS.FLAG") < s.index("BS.SQL_BIAYA")

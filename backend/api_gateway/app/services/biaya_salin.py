"""Salin biaya -> DRAF baru (flag gelap biaya_salin_v1). Hanya MENYUSUN permintaan Buat dari biaya lama; penulisnya tetap create_expense
(status draft = tanpa jurnal, tanpa efek saldo). Yang tersimpan = NETO; sumber ber-"harga termasuk pajak" dikirim ulang sebagai bruto (neto + pajak).
Tidak ikut: nomor bukti (reference), lampiran, penanda sudah ditagihkan."""
from datetime import date
from decimal import Decimal

FLAG = "biaya_salin_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_BIAYA = "SELECT * FROM expenses WHERE id = $1 AND tenant_id = $2"
SQL_BARIS = "SELECT account_id, account_name, amount, notes, tax_id, tax_rate, tax_amount FROM expense_items WHERE expense_id = $1 AND tenant_id = $2 ORDER BY line_number"


def _bulat(x) -> int:
    return int(Decimal(str(x or 0)).to_integral_value())


def permintaan(e, baris, tanggal: date, model):
    inklusif = bool(e.get("harga_termasuk_pajak"))
    data = {"expense_date": tanggal, "paid_through_id": e["paid_through_id"], "status": "draft",
            "vendor_id": e["vendor_id"], "vendor_name": e["vendor_name"], "tax_id": e["tax_id"], "tax_name": e["tax_name"], "tax_rate": e["tax_rate"] or 0,
            "harga_termasuk_pajak": inklusif, "pph_type": e["pph_type"], "pph_rate": e["pph_rate"] or 0, "currency": e["currency"] or "IDR",
            "is_billable": bool(e["is_billable"]), "billed_to_customer_id": e["billed_to_customer_id"], "notes": e["notes"]}
    if e["is_itemized"] and baris:
        data["is_itemized"] = True
        data["line_items"] = [{"account_id": b["account_id"], "account_name": b["account_name"], "notes": b["notes"], "tax_id": b["tax_id"],
                               "tax_rate": b["tax_rate"] or 0, "amount": _bulat(b["amount"]) + (_bulat(b["tax_amount"]) if inklusif else 0)} for b in baris]
    else:
        data["account_id"], data["account_name"] = e["account_id"], e["account_name"]
        data["amount"] = _bulat(e["subtotal"]) + (_bulat(e["tax_amount"]) if inklusif else 0)
    return model(**data)

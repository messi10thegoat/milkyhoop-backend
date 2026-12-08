"""Ekspor daftar biaya (xlsx|csv; flag gelap biaya_ekspor_v1). BACA saja: baris = hasil GET /api/expenses dengan saringan yang SAMA."""
from . import teks_galat as tg
from .ekspor_laporan_persediaan import A

FLAG = "biaya_ekspor_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
KOLOM = ["Nomor", "Tanggal", "Vendor", "Akun beban", "Dibayar dari", "Subtotal", "PPN", "Total", "Status", "Referensi", "Catatan"]


def _uang(x):
    n = int(x or 0)
    return A(tg.angka_laporan(n, 0), n)


def tabel(items: list) -> tuple:
    """-> (kolom, baris, bawah). Total bawah tanpa yang void (sama dengan sum_total daftar)."""
    baris, total = [], 0
    for x in items:
        vendor = (x.get("vendor") or {}).get("name")
        akun = x.get("account_name") or ("Beberapa akun" if x.get("is_itemized") else None)
        baris.append([x["expense_number"], str(x["expense_date"]), vendor, akun, x.get("paid_through_name"), _uang(x["subtotal"]), _uang(x["tax_amount"]),
                      _uang(x["total_amount"]), x.get("status_text") or x["status"], x.get("reference"), x.get("notes")])
        if x["status"] != "void":
            total += int(x["total_amount"] or 0)
    bawah = [[], ["Jumlah biaya", len(baris)], ["Total (tanpa yang dibatalkan)", tg.angka_laporan(total, 0)]]
    return KOLOM, baris, bawah

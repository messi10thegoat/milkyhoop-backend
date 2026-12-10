"""T12/P2 penomoran seragam (A8): peta pemanggil generate_*_number / get_next_journal_number DIBEKUKAN.
Tujuan: titik pemanggil baru (atau yang hilang) tidak lolos diam-diam saat A8 mengubah ~25 titik ke p_tanggal. Tanpa DB.
Bila gagal: pemanggil baru/dihapus -> perbarui PETA ini SADAR (dan pastikan titik baru ikut p_tanggal di balik flag penomoran_tanggal_dokumen_v1).
Snapshot dasar: deploy/master saat 10 Des 2026 (TESTER 2)."""
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"
RX = re.compile(r"\b(generate_[a-z_]+_number|get_next_journal_number)\s*\(")
DEF = re.compile(r"^(async\s+)?def\s")
PETA = {
    "app/routers/bank_transfers.py": 1,
    "app/routers/bill_payments.py": 1,
    "app/routers/branches.py": 1,
    "app/routers/credit_notes.py": 6,
    "app/routers/customer_deposits.py": 7,
    "app/routers/customers.py": 2,
    "app/routers/employee_advances.py": 1,
    "app/routers/expenses.py": 1,
    "app/routers/fixed_assets.py": 1,
    "app/routers/intercompany.py": 1,
    "app/routers/journals.py": 5,
    "app/routers/kds.py": 1,
    "app/routers/nsfp.py": 1,
    "app/routers/production.py": 6,
    "app/routers/proformas.py": 1,
    "app/routers/purchase_orders.py": 1,
    "app/routers/quotes.py": 3,
    "app/routers/receive_payments.py": 7,
    "app/routers/recurring_bills.py": 2,
    "app/routers/sales_invoices.py": 12,
    "app/routers/sales_orders.py": 1,
    "app/routers/sales_receipts.py": 1,
    "app/routers/stock_adjustments.py": 2,
    "app/routers/stock_opnames.py": 1,
    "app/routers/tables.py": 1,
    "app/routers/tax_invoices.py": 2,
    "app/routers/vendor_credits.py": 3,
    "app/routers/vendor_deposits.py": 6,
    "app/routers/vendors.py": 2,
    "app/services/bills_service.py": 3,
    "app/services/grn_rencana.py": 1,
    "app/services/kernel_document_executor.py": 2,
    "app/services/nomor_dokumen.py": 6,
    "app/services/nomor_jurnal.py": 1,
    "app/services/nota_debit.py": 1,
    "app/services/nota_debit_rencana.py": 1,
    "app/services/nota_kredit_rencana.py": 1,
    "app/services/payment_request_service.py": 1,
    "app/services/pemindahan_barang.py": 1,
    "app/services/produksi_terap_standar.py": 2,
    "app/services/reklas_kelas_beban.py": 2,
    "app/services/sj_so.py": 2,
    "app/services/uang_muka_vendor_lepas.py": 1,
    "app/services/unified_agent/tool_executor.py": 1
}


def _hitung() -> dict:
    hasil = {}
    for p in APP.rglob("*.py"):
        n = 0
        for baris in p.read_text(errors="ignore").splitlines():
            s = baris.strip()
            if s.startswith("#") or DEF.match(s):
                continue
            n += len(RX.findall(baris))
        if n:
            hasil[p.relative_to(APP.parent).as_posix()] = n
    return hasil


def test_peta_pemanggil_penomoran_tak_bergeser():
    nyata = _hitung()
    baru = {k: v for k, v in nyata.items() if k not in PETA}
    hilang = {k: v for k, v in PETA.items() if k not in nyata}
    beda = {k: (PETA[k], nyata[k]) for k in nyata if k in PETA and PETA[k] != nyata[k]}
    assert not (baru or hilang or beda), f"pemanggil penomoran bergeser: baru={baru} hilang={hilang} beda(lama,baru)={beda}"

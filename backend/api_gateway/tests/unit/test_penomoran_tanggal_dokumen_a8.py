"""A8 tahap 2 (flag gelap penomoran_tanggal_dokumen_v1): nomor otomatis ikut TANGGAL DOKUMEN (INV/SO/QUO/PB/PO/BILL); tanpa flag/tanggal = perilaku lama."""
import asyncio
import inspect
from datetime import date, datetime

from app.routers import bills, purchase_orders, quotes, sales_invoices, sales_orders
from app.services import bills_service, nomor_dokumen as ND


class _K:
    def __init__(self, flag):
        self.flag, self.panggilan = flag, []

    async def fetchval(self, sql, *a):
        self.panggilan.append((sql, a))
        if "tenant_features" in sql:
            return self.flag
        if "_sequences" in sql:
            return None
        return "NOMOR"

    async def fetchrow(self, sql, *a):
        self.panggilan.append((sql, a))
        return {"ym": "2025-04", "yymm": "2504"}

    async def fetch(self, sql, *a):
        return []


def _gen(k):
    return [(s, a) for s, a in k.panggilan if "generate_" in s]


def test_ke_tanggal_menerima_date_datetime_teks_dan_menolak_sampah():
    assert ND.ke_tanggal(date(2025, 4, 2)) == ND.ke_tanggal(datetime(2025, 4, 2, 9)) == ND.ke_tanggal("2025-04-02") == ND.ke_tanggal("2025-04-02T10:00:00") == date(2025, 4, 2)
    assert ND.ke_tanggal(None) is None and ND.ke_tanggal("") is None and ND.ke_tanggal("bukan-tanggal") is None


def test_flag_nyala_generator_menerima_p_tanggal():
    k = _K(True)
    assert asyncio.run(ND.tetapkan_nomor(k, "t1", "sales_invoice", None, tanggal="2025-04-02")) == "NOMOR"
    (sql, a), = _gen(k)
    assert "p_tanggal => $2::date" in sql and a == ("t1", date(2025, 4, 2))


def test_flag_mati_atau_tanpa_tanggal_perilaku_lama():
    k = _K(False)
    asyncio.run(ND.tetapkan_nomor(k, "t1", "sales_invoice", None, tanggal="2025-04-02"))
    (sql, a), = _gen(k)
    assert "p_tanggal" not in sql and a == ("t1",)
    k2 = _K(True)
    asyncio.run(ND.tetapkan_nomor(k2, "t1", "quote", None))
    (sql, a), = _gen(k2)
    assert "p_tanggal" not in sql and a == ("t1",) and not any("tenant_features" in s for s, _ in k2.panggilan)   # tanpa tanggal: tak ada kueri flag


def test_nomor_manual_tak_menyentuh_generator_atau_flag():
    k = _K(True)
    try:
        asyncio.run(ND.tetapkan_nomor(k, "t1", "bill", "MANUAL-1", tanggal="2025-04-02"))
    except Exception:
        pass
    assert not _gen(k)


def test_dengan_tanggal_semua_bentuk_generator_dan_generator_bill_v1():
    assert ND.dengan_tanggal("SELECT generate_purchase_bill_number($1)") == "SELECT generate_purchase_bill_number($1, p_tanggal => $2::date)"
    assert ND.dengan_tanggal(ND.GENERATOR_TAGIHAN_V1).endswith("'BILL', p_tanggal => $2::date)")
    for j in ND.JENIS.values():
        assert ND.dengan_tanggal(j.generator).count("p_tanggal") == 1


def test_pratinjau_memakai_tanggal_form_bila_flag_nyala_dan_hari_ini_bila_tidak():
    k = _K(True)
    asyncio.run(ND.pratinjau(k, "t1", "sales_invoice", "2025-04-02"))
    sql, a = [(s, a) for s, a in k.panggilan if "TO_CHAR" in s][0]
    assert "COALESCE($2::date, tanggal_bisnis($1))" in sql and a == ("t1", date(2025, 4, 2))
    k2 = _K(False)
    asyncio.run(ND.pratinjau(k2, "t1", "sales_invoice", "2025-04-02"))
    assert [a for s, a in k2.panggilan if "TO_CHAR" in s][0] == ("t1", None)


def test_pemanggil_create_meneruskan_tanggal_dokumen_dan_next_number_menerima_date():
    for mod, medan in ((sales_invoices, "invoice_date"), (sales_orders, "order_date"), (purchase_orders, "po_date"), (quotes, "quote_date")):
        assert f'tanggal=getattr(body, "{medan}", None)' in inspect.getsource(mod), mod.__name__
    assert 'tanggal=request.get("issue_date")' in inspect.getsource(bills_service)
    for fn in (sales_invoices.nomor_faktur_berikut, bills.pratinjau_nomor_tagihan):
        p = inspect.signature(fn).parameters["tanggal"]
        assert p.default.alias == "date"
    for mod in (sales_orders, purchase_orders, quotes):
        src = inspect.getsource(mod)
        i = src.index('@router.get("/next-number")')
        assert 'alias="date"' in src[i:i + 400] and 'NOMOR.pratinjau(conn, ctx["tenant_id"]' in src[i:i + 900] and ", tanggal)" in src[i:i + 900], mod.__name__


# ---- A8 tahap 2b: generator di luar JENIS (V542 p_tanggal) ----
def test_medan_model_dan_dict():
    class M:
        transfer_date = date(2025, 4, 2)
    assert ND.medan(M(), "transfer_date") == ND.medan({"transfer_date": date(2025, 4, 2)}, "transfer_date") == date(2025, 4, 2)
    assert ND.medan({}, "transfer_date") is None and ND.medan(object(), "transfer_date") is None


def test_nomor_otomatis_flag_nyala_dan_mati():
    k = _K(True)
    asyncio.run(ND.nomor_otomatis(k, "t1", "SELECT generate_vendor_deposit_number($1)", "2025-04-02"))
    (sql, a), = _gen(k)
    assert sql == "SELECT generate_vendor_deposit_number($1, p_tanggal => $2::date)" and a == ("t1", date(2025, 4, 2))
    k2 = _K(False)
    asyncio.run(ND.nomor_otomatis(k2, "t1", "SELECT generate_bank_transfer_number($1, 'TRF')", "2025-04-02"))
    (sql, a), = _gen(k2)
    assert "p_tanggal" not in sql and a == ("t1",)


def test_tahap_2b_pemanggil_memakai_tanggal_dokumen():
    from app.routers import bank_transfers, credit_notes, customer_deposits, employee_advances, proformas, vendor_credits, vendor_deposits
    harap = {bank_transfers: ("generate_bank_transfer_number", 'NOMOR.medan(body, "transfer_date")'),
             credit_notes: ("generate_credit_note_number($1, 'CN')", 'NOMOR.medan(body, "credit_note_date")'),
             customer_deposits: ("generate_customer_deposit_number($1, 'DEP')", 'NOMOR.medan(body, "deposit_date")'),
             proformas: ("generate_proforma_number", 'NOMOR.medan(body, "proforma_date")'),
             vendor_credits: ("generate_vendor_credit_number", 'NOMOR.medan(body, "vendor_credit_date")'),
             vendor_deposits: ("generate_vendor_deposit_number", 'NOMOR.medan(data, "deposit_date")'),
             employee_advances: ("generate_employee_advance_number", 'NOMOR.medan(body, "granted_date")')}
    for mod, (gen, arg) in harap.items():
        src = inspect.getsource(mod)
        i = src.index('"SELECT ' + gen)
        assert "NOMOR.nomor_otomatis(" in src[i - 200:i] and arg in src[i:i + 200], mod.__name__

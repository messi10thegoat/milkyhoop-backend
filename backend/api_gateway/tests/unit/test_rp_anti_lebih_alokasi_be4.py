"""BE4 (10 Des): UJI-MERAH anti-lebih-alokasi jalur AR (komentar receive_payments 'jalur AR belum diuji-merah setara AP').
_periksa_penerimaan = SATU penentu buat + pratinjau. Dua penjaga uang: (1) amount_applied > sisa-JURNAL faktur -> 400;
(2) total alokasi > bayar + diskon -> 400. Sisa memakai get_invoice_remaining_from_journal (Law 16), BUKAN amount_paid.
Sabotase be4/sabotase-rp-alokasi.sh membuktikan tiap penjaga memerahkan >=1 tes."""
import asyncio
import uuid
from datetime import date
from decimal import Decimal

import pytest
from fastapi import HTTPException

from app.routers import receive_payments as RP
from app.schemas.receive_payments import AllocationInput, CreateReceivePaymentRequest

TID = "t-uji"
CUST = str(uuid.uuid4())
INV1, INV2 = uuid.uuid4(), uuid.uuid4()
BANK = uuid.uuid4()


class _Kon:
    """Konektor palsu: tiap SELECT dijawab menurut tabelnya; sisa jurnal diberikan lewat monkeypatch."""
    def __init__(self):
        self.sql = []

    async def fetchrow(self, q, *a):
        self.sql.append(q)
        if "FROM chart_of_accounts" in q:
            return {"id": BANK, "account_code": "1-1100", "name": "Bank", "account_type": "ASSET", "is_active": True, "is_header": False}
        if "FROM customers" in q:
            return {"id": CUST, "nama": "Pelanggan Uji"}
        if "FROM sales_invoices" in q:
            iid = a[0]
            return {"id": iid, "invoice_number": "INV-1" if iid == INV1 else "INV-2", "total_amount": Decimal("1000000"), "status": "posted", "customer_id": uuid.UUID(CUST)}
        return None

    async def fetchval(self, q, *a):
        self.sql.append(q)
        return None

    async def fetch(self, q, *a):
        self.sql.append(q)
        return []


@pytest.fixture
def sisa(monkeypatch):
    """peta invoice_id -> sisa menurut JURNAL (Law 16); amount_paid sengaja tak dipakai."""
    peta = {INV1: Decimal("300000"), INV2: Decimal("200000")}

    async def dari_jurnal(conn, tid, inv):
        return peta[inv]

    async def tak_ada(*a, **k):
        return None

    async def metode(*a, **k):
        return "bank_transfer"

    async def bukan_penampung(*a, **k):
        return False

    async def presisi(conn, tid):
        return 2

    monkeypatch.setattr(RP, "get_invoice_remaining_from_journal", dari_jurnal)
    monkeypatch.setattr(RP, "check_period_is_open", tak_ada)
    monkeypatch.setattr(RP, "tentukan_metode", metode)
    import app.services.kasbank_setor as KS
    import app.services.uang_presisi as UP
    monkeypatch.setattr(KS, "pagar_terima_ke_penampung", bukan_penampung)
    monkeypatch.setattr(UP, "presisi_tenant", presisi)
    return peta


def _body(total, alokasi, diskon="0"):
    return CreateReceivePaymentRequest(
        customer_id=CUST, payment_date=date(2026, 12, 10), bank_account_id=str(BANK), total_amount=Decimal(total),
        discount_amount=Decimal(diskon), allocations=[AllocationInput(invoice_id=str(i), amount_applied=Decimal(a)) for i, a in alokasi])


def _jalan(body):
    return asyncio.run(RP._periksa_penerimaan(_Kon(), {"tenant_id": TID}, body, kunci=False))


def test_alokasi_sama_dengan_sisa_jurnal_lolos(sisa):
    h = _jalan(_body("300000", [(INV1, "300000")]))
    assert h["allocated_amount"] == Decimal("300000") and h["unapplied_amount"] == 0


def test_alokasi_lebih_dari_sisa_jurnal_400(sisa):
    with pytest.raises(HTTPException) as e:
        _jalan(_body("999999", [(INV1, "300001")]))
    assert e.value.status_code == 400
    assert "melebihi sisa tagihan faktur" in e.value.detail and "300.001" in e.value.detail and "300.000" in e.value.detail


def test_sisa_berasal_dari_jurnal_bukan_total_faktur(sisa):
    """total_amount faktur 1.000.000, sisa jurnal 300.000: alokasi 500.000 (< total faktur) tetap ditolak."""
    with pytest.raises(HTTPException) as e:
        _jalan(_body("500000", [(INV1, "500000")]))
    assert e.value.status_code == 400 and "melebihi sisa tagihan faktur" in e.value.detail


def test_alokasi_kedua_melebihi_ditolak_walau_pertama_sah(sisa):
    with pytest.raises(HTTPException) as e:
        _jalan(_body("900000", [(INV1, "300000"), (INV2, "200001")]))
    assert e.value.status_code == 400 and "melebihi sisa tagihan faktur" in e.value.detail


def test_total_alokasi_melebihi_bayar_ditolak(sisa):
    with pytest.raises(HTTPException) as e:
        _jalan(_body("400000", [(INV1, "300000"), (INV2, "200000")]))   # 500.000 > 400.000
    assert e.value.status_code == 400 and "melebihi jumlah bayar" in e.value.detail


def test_diskon_dihitung_sebagai_kapasitas_bayar(sisa):
    h = _jalan(_body("400000", [(INV1, "300000"), (INV2, "200000")], diskon="100000"))   # 500.000 = 400.000 + 100.000
    assert h["allocated_amount"] == Decimal("500000") and h["unapplied_amount"] == 0
    with pytest.raises(HTTPException) as e:
        _jalan(_body("400000", [(INV1, "300000"), (INV2, "200001")], diskon="100000"))   # satu rupiah lewat
    assert e.value.status_code == 400


def test_total_alokasi_lebih_satu_rupiah_ditolak(sisa):
    """tiap alokasi <= sisa faktur (lolos penjaga 1), tapi Σ 500.000 > bayar 499.999: penjaga 2 menolak selisih 1 rupiah."""
    with pytest.raises(HTTPException) as e:
        _jalan(_body("499999", [(INV1, "300000"), (INV2, "200000")]))
    assert e.value.status_code == 400 and "melebihi jumlah bayar" in e.value.detail

"""
Pydantic schemas for Bill Payments module (Pembayaran Keluar / Payment Out).

Bill Payments handle vendor payments for purchase invoices (bills):
- Can allocate to one or more bills
- Overpayment creates vendor deposit automatically
- Can pay using existing vendor deposit

Flow: draft -> posted -> voided (optional)

Journal Entry on POST (Cash/Bank):
    Dr. Hutang Usaha (A/P)              allocated_amount
    Dr. Uang Muka Vendor (if deposit)   unapplied_amount
    Dr. Biaya Bank (if any)             bank_fee_amount
        Cr. Kas/Bank                        total_amount + bank_fee_amount
        Cr. Potongan Pembelian (if any)     discount_amount

This mirrors ReceivePayments for the payable side.
"""

from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Any, Dict, Optional, List, Literal

from .aksi_tersedia import AksiTersediaPeta
from .uang_json import UangJson, UangMasuk  # item 7: bulat -> int (JSON sama), ber-sen -> float; U-AP-SEN: masukan sen
from datetime import date


# =============================================================================
# TYPES
# =============================================================================

PaymentMethod = Literal[
    "cash",
    "bank_transfer",
    "check",
    "giro",
    "credit_card",
    "debit_card",
    "e_wallet",
    "other",
]

PaymentStatus = Literal["draft", "posted", "voided"]


# =============================================================================
# REQUEST MODELS - Allocation
# =============================================================================


class BillAllocationInput(BaseModel):
    """Single bill allocation in create/update request."""

    bill_id: str = Field(..., description="Bill UUID to allocate payment to")
    amount_applied: UangMasuk = Field(..., gt=0, description="Amount to apply in IDR (sen boleh, U-AP-SEN)")


# =============================================================================
# REQUEST MODELS - Bill Payment
# =============================================================================


class GiroKeluarInput(BaseModel):
    """B1c (flag aksipage_giro_v1, GO B1 pemilik 2 Des): lembar giro mundur yang DIBERIKAN ke pemasok."""

    model_config = {"extra": "forbid"}
    nomor: str = Field(..., min_length=1, max_length=50)
    tanggal_jatuh_tempo: date
    bank: Optional[str] = Field(None, max_length=100)


class CreateBillPaymentRequest(BaseModel):
    """Request body for creating a bill payment."""

    vendor_id: str = Field(..., description="Vendor UUID")
    vendor_name: Optional[str] = Field(
        None,
        max_length=255,
        description="Auto-looked up from vendor_id if not provided",
    )
    payment_date: date
    payment_method: PaymentMethod = "bank_transfer"
    bank_account_id: str = Field("", description="Kas/Bank account UUID; kosong bila membayar dengan giro (B1c)")
    # B1c: data giro -> Cr Giro Diberikan (peran CHEQUE_PAYABLE, diselesaikan SERVER), bank baru berkurang saat CAIR
    giro: Optional[GiroKeluarInput] = None
    bank_account_name: Optional[str] = Field(
        None,
        max_length=255,
        description="Auto-looked up from bank_account_id if not provided",
    )
    total_amount: UangMasuk = Field(..., gt=0, description="Total payment amount in IDR (sen boleh, U-AP-SEN)")

    # Optional discount and fees
    discount_amount: UangMasuk = Field(0, ge=0, description="Early payment discount in IDR")
    discount_account_id: Optional[str] = Field(
        None, description="Discount account UUID (CoA)"
    )
    bank_fee_amount: UangMasuk = Field(0, ge=0, description="Bank fee in IDR")
    bank_fee_account_id: Optional[str] = Field(
        None, description="Bank fee account UUID (CoA)"
    )

    # Check/Giro details
    check_number: Optional[str] = Field(None, max_length=50)
    check_due_date: Optional[date] = None
    check_bank_name: Optional[str] = Field(None, max_length=100)

    # Multi-currency support
    currency_code: str = Field("IDR", max_length=3)
    exchange_rate: float = Field(1.0, gt=0)

    # Source (from deposit or new payment)
    source_type: Literal["cash", "deposit"] = "cash"
    source_deposit_id: Optional[str] = Field(
        None, description="Vendor deposit UUID if using deposit"
    )

    reference_number: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    pph_tax_code_id: Optional[str] = None
    pph_amount: Optional[UangJson] = 0  # item 7
    tags: List[str] = Field(default_factory=list)
    allocations: List[BillAllocationInput] = Field(default_factory=list)
    save_as_draft: bool = Field(
        False, description="If true, save as draft without posting"
    )
    idempotency_key: Optional[str] = Field(None, max_length=255, description="Unique key to prevent duplicate payments")

    @field_validator("source_deposit_id")
    @classmethod
    def validate_source_deposit(cls, v, info):
        source_type = info.data.get("source_type", "cash")
        if source_type == "deposit" and not v:
            raise ValueError(
                "source_deposit_id is required when source_type is deposit"
            )
        if source_type == "cash" and v:
            raise ValueError("source_deposit_id must be null when source_type is cash")
        return v


    @model_validator(mode="after")
    def _rekening_atau_giro(self):
        # B1c: data giro hanya dengan metode giro; tanpa data giro rekening Kas/Bank tetap wajib (perilaku lama, termasuk
        # metode 'giro' lama tanpa data = langsung kredit bank)
        if self.giro is not None:
            if self.payment_method != "giro":
                raise ValueError("Data giro hanya untuk metode giro.")
        elif not (self.bank_account_id or "").strip():
            raise ValueError("bank_account_id wajib diisi.")
        return self


class BillPaymentPreviewRequest(CreateBillPaymentRequest):
    """PRATINJAU saja (bayar banyak faktur, 4 Nov 2026): bill_ids = kolam tagihan tanpa nominal, dialokasi tertua-dulu dari
    sisa (total + potongan - allocations manual). Payload balasan = alokasi TERSELESAIKAN untuk POST /bill-payments."""

    bill_ids: List[str] = Field(default_factory=list)
    # kolam tanpa total = "bayar semua" (total diselesaikan server = sisa kolam + manual - potongan); tanpa kolam tetap wajib
    total_amount: Optional[UangMasuk] = Field(None, gt=0)

    @model_validator(mode="after")
    def _total_wajib_tanpa_kolam(self):
        if self.total_amount is None and not self.bill_ids:
            raise ValueError("total_amount wajib bila tanpa bill_ids")
        return self


class UpdateBillPaymentRequest(BaseModel):
    """Request body for updating a draft bill payment."""

    vendor_id: Optional[str] = None
    vendor_name: Optional[str] = Field(None, max_length=255)
    payment_date: Optional[date] = None
    payment_method: Optional[PaymentMethod] = None
    bank_account_id: Optional[str] = None
    bank_account_name: Optional[str] = None
    total_amount: Optional[UangMasuk] = Field(None, gt=0)
    discount_amount: Optional[UangMasuk] = Field(None, ge=0)
    discount_account_id: Optional[str] = None
    bank_fee_amount: Optional[UangMasuk] = Field(None, ge=0)
    bank_fee_account_id: Optional[str] = None
    check_number: Optional[str] = None
    check_due_date: Optional[date] = None
    check_bank_name: Optional[str] = None
    currency_code: Optional[str] = None
    exchange_rate: Optional[float] = None
    source_type: Optional[Literal["cash", "deposit"]] = None
    source_deposit_id: Optional[str] = None
    reference_number: Optional[str] = None
    notes: Optional[str] = None
    tags: Optional[List[str]] = None
    allocations: Optional[List[BillAllocationInput]] = None


class VoidBillPaymentRequest(BaseModel):
    """Request body for voiding a posted payment."""

    void_reason: str = Field(..., min_length=1, max_length=500)


# =============================================================================
# RESPONSE MODELS - Allocation
# =============================================================================


class BillAllocationResponse(BaseModel):
    """Bill allocation in response."""

    id: str
    bill_id: str
    bill_number: str
    bill_amount: UangJson  # U-AP-SEN: bulat -> int (JSON sama), ber-sen -> float
    remaining_before: UangJson
    amount_applied: UangJson
    remaining_after: UangJson


# =============================================================================
# RESPONSE MODELS - Bill Payment
# =============================================================================


class BillPaymentListItem(BaseModel):
    """Bill payment item for list responses."""

    id: str
    payment_number: str
    reference_number: Optional[str] = None  # no. referensi (sub-baris daftar, 28 Okt 2026)
    vendor_id: Optional[str] = None
    vendor_name: str
    payment_date: str
    payment_method: str
    total_amount: UangJson  # U-AP-SEN
    allocated_amount: UangJson
    unapplied_amount: UangJson
    status: str
    bill_count: int = 0
    created_at: str
    # PEMBELIAN-SERAGAM (2), 22 Okt 2026: turunan alokasi (services/pembayaran_keluar_daftar)
    dialokasikan: float = 0
    belum_dialokasikan: float = 0
    aksi: Optional[str] = None
    alokasi_keadaan: str = "tanpa"
    alokasi_teks: str = "—"
    # Kontrak seragam (22 Okt 2026): posisi + bundel (services/pembayaran_keluar_daftar, fungsi SAMA daftar/detail/bundel)
    position_text: Optional[str] = None
    documents: List[Dict[str, Any]] = []
    doc_count: int = 0


class BillPaymentDetail(BaseModel):
    """Full bill payment detail."""
    # gelombang 3 BELI (10 Nov 2026): kelayakan aksi tulis detail = penentu tulisnya (schemas/aksi_tersedia)
    aksi_tersedia: AksiTersediaPeta = {}

    # PEMBELIAN-SERAGAM (2), 22 Okt 2026: turunan alokasi (services/pembayaran_keluar_daftar)
    dialokasikan: float = 0
    belum_dialokasikan: float = 0
    aksi: Optional[str] = None
    alokasi_keadaan: str = "tanpa"
    alokasi_teks: str = "—"
    # Kontrak seragam (22 Okt 2026): posisi + bundel (services/pembayaran_keluar_daftar, fungsi SAMA daftar/detail/bundel)
    position_text: Optional[str] = None
    documents: List[Dict[str, Any]] = []
    doc_count: int = 0

    id: str
    payment_number: str
    vendor_id: Optional[str] = None
    vendor_name: str

    # Payment details
    payment_date: str
    payment_method: str
    bank_account_id: str
    bank_account_name: str

    # Source
    source_type: str
    source_deposit_id: Optional[str] = None
    source_deposit_number: Optional[str] = None

    # Amounts (U-AP-SEN: UangJson)
    total_amount: UangJson
    allocated_amount: UangJson
    unapplied_amount: UangJson
    discount_amount: UangJson
    discount_account_id: Optional[str] = None
    bank_fee_amount: UangJson
    bank_fee_account_id: Optional[str] = None

    # Multi-currency
    currency_code: str = "IDR"
    exchange_rate: float = 1.0
    amount_in_base_currency: UangJson = 0  # U-AP-SEN

    # Check/Giro details
    check_number: Optional[str] = None
    check_due_date: Optional[str] = None
    check_bank_name: Optional[str] = None

    # Status
    status: str

    # Reference
    reference_number: Optional[str] = None
    notes: Optional[str] = None
    tags: List[str] = []

    # Accounting links
    journal_id: Optional[str] = None
    journal_number: Optional[str] = None
    void_journal_id: Optional[str] = None

    # Overpayment deposit link
    created_deposit_id: Optional[str] = None
    created_deposit_number: Optional[str] = None

    # Allocations
    allocations: List[BillAllocationResponse] = []

    # Audit
    posted_at: Optional[str] = None
    posted_by: Optional[str] = None
    voided_at: Optional[str] = None
    voided_by: Optional[str] = None
    void_reason: Optional[str] = None
    created_at: str
    updated_at: str
    created_by: Optional[str] = None

    # Journal-only flag (Law 29)
    pph_tax_code_id: Optional[str] = None
    pph_amount: Optional[UangJson] = 0  # item 7
    is_journal_only: Optional[bool] = None


# =============================================================================
# RESPONSE MODELS - Generic
# =============================================================================


class BillPaymentResponse(BaseModel):
    """Generic bill payment operation response."""

    # Law 14: true bila request ini di-REPLAY dari idempotency_keys
    # (bukan transaksi baru). FE memakainya untuk menawarkan
    # "Catat Sebagai Transaksi Terpisah".
    was_cached: bool = False

    success: bool
    message: str
    data: Optional[dict] = None


class BillPaymentDetailResponse(BaseModel):
    """Response for get bill payment detail."""

    success: bool = True
    data: BillPaymentDetail


class BillPaymentListResponse(BaseModel):
    """Response for list bill payments."""

    items: List[BillPaymentListItem]
    total: int
    has_more: bool = False
    sum_total: Optional[float] = None  # ?with_totals=true
    sum_sisa: Optional[float] = None


class BillPaymentSummaryResponse(BaseModel):
    """Response for bill payments summary."""

    success: bool = True
    data: dict


# =============================================================================
# RESPONSE MODELS - Supporting endpoints
# =============================================================================


class OpenBillItem(BaseModel):
    """Open bill item for vendor."""

    id: str
    bill_number: str
    bill_date: str
    due_date: str
    total_amount: UangJson  # item 7
    paid_amount: UangJson  # item 7
    remaining_amount: UangJson  # item 7
    is_overdue: bool = False
    overdue_days: int = 0


class OpenBillsResponse(BaseModel):
    """Response for vendor open bills."""

    bills: List[OpenBillItem]
    summary: dict


class AvailableVendorDepositItem(BaseModel):
    """Available deposit item for vendor."""

    id: str
    deposit_number: str
    deposit_date: str
    amount: UangJson  # U-AP-SEN (uang muka vendor boleh bersen)
    amount_applied: UangJson
    amount_refunded: UangJson
    remaining_amount: UangJson


class AvailableVendorDepositsResponse(BaseModel):
    """Response for vendor available deposits."""

    deposits: List[AvailableVendorDepositItem]
    total_available: UangJson

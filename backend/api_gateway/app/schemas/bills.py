"""
Pydantic schemas for Bills (Faktur Pembelian) module.

This module defines request and response models for the /api/bills endpoints.
"""

from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Literal, Dict, Any
from .uang_json import UangJson, UangMasuk  # item 7: bulat -> int (JSON sama), ber-sen -> float; U-AP-SEN: masukan sen
from uuid import UUID
from datetime import date, datetime
from decimal import Decimal


# =============================================================================
# REQUEST MODELS
# =============================================================================


from .aksi_tersedia import AksiTersediaPeta  # noqa: E402

class BillItemRequest(BaseModel):
    """Single line item in a bill."""

    product_id: Optional[UUID] = None
    description: Optional[str] = None
    quantity: Decimal = Field(..., gt=0)
    unit: Optional[str] = None
    unit_price: float = Field(..., gt=0)

    @field_validator("quantity")
    @classmethod
    def validate_quantity(cls, v):
        if v <= 0:
            raise ValueError("Quantity must be greater than 0")
        return v


class CreateBillRequest(BaseModel):
    """Request body for creating a new bill."""

    invoice_number: Optional[str] = None  # Auto-generate if empty
    vendor_id: Optional[UUID] = None
    vendor_name: Optional[str] = None  # Required if vendor_id not provided
    issue_date: Optional[date] = None  # Default: today
    due_date: date
    notes: Optional[str] = None
    items: List[BillItemRequest] = Field(..., min_length=1)

    @field_validator("items")
    @classmethod
    def validate_items(cls, v):
        if not v or len(v) == 0:
            raise ValueError("At least one item is required")
        return v


class UpdateBillRequest(BaseModel):
    """Request body for updating a bill (only allowed if unpaid)."""

    invoice_number: Optional[str] = None
    vendor_name: Optional[str] = None
    due_date: Optional[date] = None
    notes: Optional[str] = None
    items: Optional[List[BillItemRequest]] = None


class RecordPaymentRequest(BaseModel):
    """Request body for recording a payment.

    Account handling:
    - bank_account_id (preferred): Links to bank_accounts table, creates bank transaction
    - account_id (legacy): Direct CoA UUID, no bank transaction created

    At least one must be provided. bank_account_id takes precedence if both are provided.
    """

    amount: UangMasuk = Field(..., gt=0)  # U-AP-SEN (putusan pemilik 2 Nov): sen boleh, pola SI 6b
    payment_date: Optional[date] = None  # Default: today
    payment_method: Literal["cash", "transfer", "check", "other"]
    bank_account_id: Optional[UUID] = Field(
        None, description="Bank account UUID (preferred)"
    )
    account_id: Optional[UUID] = Field(
        None, description="CoA UUID (legacy, backward compat)"
    )
    reference: Optional[str] = None
    notes: Optional[str] = None
    pph_tax_code_id: Optional[str] = None
    pph_amount: Optional[UangMasuk] = 0  # U-AP-SEN

    @model_validator(mode="after")
    def validate_account(self):
        if not self.bank_account_id and not self.account_id:
            raise ValueError("Either bank_account_id or account_id is required")
        return self


class MarkPaidRequest(BaseModel):
    """Request body for marking a bill as fully paid.

    Account handling same as RecordPaymentRequest.
    """

    payment_method: Literal["cash", "transfer", "check", "other"]
    bank_account_id: Optional[UUID] = Field(
        None, description="Bank account UUID (preferred)"
    )
    account_id: Optional[UUID] = Field(
        None, description="CoA UUID (legacy, backward compat)"
    )
    reference: Optional[str] = None
    notes: Optional[str] = None

    @model_validator(mode="after")
    def validate_account(self):
        if not self.bank_account_id and not self.account_id:
            raise ValueError("Either bank_account_id or account_id is required")
        return self


class VoidBillRequest(BaseModel):
    """Request body for voiding a bill."""

    reason: str = Field(..., min_length=1)


# =============================================================================
# RESPONSE MODELS - Nested Objects
# =============================================================================


class VendorInfo(BaseModel):
    """Vendor information for bill responses."""

    id: Optional[UUID] = None
    name: str
    initials: Optional[str] = None

    @field_validator("initials", mode="before")
    @classmethod
    def generate_initials(cls, v, info):
        if v:
            return v
        # Generate initials from name if not provided
        name = info.data.get("name", "")
        if name:
            words = name.split()
            if len(words) >= 2:
                return (words[0][0] + words[1][0]).upper()
            elif len(words) == 1 and len(words[0]) >= 2:
                return words[0][:2].upper()
        return None


class BillItemResponse(BaseModel):
    """Single line item in bill response."""

    id: UUID
    product_id: Optional[UUID] = None
    product_name: Optional[str] = None
    description: Optional[str] = None
    quantity: float
    unit: Optional[str] = None
    unit_price: float
    subtotal: float


class BillPaymentResponse(BaseModel):
    """Payment record in bill response."""

    id: UUID
    payment_number: Optional[str] = None
    amount: str
    total_amount: Optional[str] = None
    payment_date: date
    payment_method: str
    status: Optional[str] = None
    reference: Optional[str] = None
    notes: Optional[str] = None
    created_at: datetime


class BillAttachmentResponse(BaseModel):
    """Attachment in bill response."""

    id: UUID
    filename: str
    url: str
    uploaded_at: datetime


# =============================================================================
# RESPONSE MODELS - Main
# =============================================================================


class BillListItem(BaseModel):
    """Bill item for list responses."""

    id: UUID
    invoice_number: str
    ref_no: Optional[str] = None  # no. faktur vendor (sub-baris daftar, 28 Okt 2026)
    vendor: VendorInfo
    amount: UangJson  # item 7
    amount_paid: UangJson  # item 7
    amount_due: UangJson  # item 7
    status: str
    issue_date: date
    due_date: date
    created_at: datetime
    updated_at: datetime
    operational_status: Optional[str] = None
    doc_status: Optional[str] = None
    accounting_status: Optional[str] = None
    # Kontrak seragam (22 Okt 2026; services/tagihan_daftar.fakta_baris -- SAMA dengan detail & bundel)
    aksi: Optional[str] = None
    aksi_semua: List[str] = []
    position_text: Optional[str] = None
    outstanding_amount: Optional[str] = None
    jatuh_tempo_terbuka: bool = False
    jatuh_tempo_hari: Optional[int] = None
    jatuh_tempo_keadaan: Optional[str] = None
    jatuh_tempo_teks: Optional[str] = None
    jatuh_tempo_minggu_ini: bool = False
    documents: List[Dict[str, Any]] = []
    doc_count: int = 0


class BillListResponse(BaseModel):
    """Response for list bills endpoint."""

    items: List[BillListItem]
    total: int
    has_more: bool
    sum_total: Optional[float] = None  # ?with_totals=true (float == sales_invoices)
    sum_sisa: Optional[float] = None


class BillDetailResponse(BaseModel):
    """Response for get bill detail endpoint."""

    success: bool = True
    data: Dict[str, Any]
    # BUG-069 REOPEN (ROW p): SATU bentuk aksi_tersedia (schemas/aksi_tersedia), sejajar `data` (pola Biaya t2); kini nota_debit
    aksi_tersedia: Optional[AksiTersediaPeta] = None


class CreateBillResponse(BaseModel):
    """Response for create bill endpoint."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class UpdateBillResponse(BaseModel):
    """Response for update bill endpoint."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class DeleteBillResponse(BaseModel):
    """Response for delete bill endpoint."""

    success: bool
    message: str


class RecordPaymentResponse(BaseModel):
    """Response for record payment endpoint."""

    success: bool
    message: str
    created_payment_id: Optional[str] = None
    data: Optional[Dict[str, Any]] = None


class MarkPaidResponse(BaseModel):
    """Response for mark paid endpoint."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class VoidBillResponse(BaseModel):
    """Response for void bill endpoint."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


# =============================================================================
# SUMMARY RESPONSE
# =============================================================================


class StatusBreakdown(BaseModel):
    """Breakdown by status for summary."""

    count: int
    amount: int
    percentage: float


class BillSummaryResponse(BaseModel):
    """Response for bills summary endpoint."""

    success: bool = True
    data: Dict[str, Any]


class BillSummaryData(BaseModel):
    """Summary data structure."""

    period: str
    period_label: str
    total_amount: int
    total_count: int
    vendor_count: int
    breakdown: Dict[str, StatusBreakdown]


# =============================================================================
# ATTACHMENT RESPONSE
# =============================================================================


class UploadAttachmentResponse(BaseModel):
    """Response for upload attachment endpoint."""

    success: bool
    data: Optional[Dict[str, Any]] = None


# =============================================================================
# V2 REQUEST MODELS - Extended for Pharmacy
# =============================================================================


class BillItemRequestV2(BaseModel):
    """Extended line item for pharmacy bills (V2)."""

    product_id: Optional[UUID] = None
    product_code: Optional[str] = Field(
        None, max_length=100, description="Product code from supplier"
    )
    product_name: str = Field(..., min_length=1, description="Product name for display")
    qty: Decimal = Field(..., gt=0, description="Quantity (must be > 0)")
    unit: Optional[str] = Field(None, max_length=20, description="Unit of measure")
    price: float = Field(..., gt=0, description="Unit price in Rupiah (2 decimal)")
    discount_percent: Decimal = Field(
        Decimal("0"), ge=0, le=100, description="Item discount %"
    )
    serials: Optional[List[str]] = Field(None, max_length=10000, description="BUG-449 (V519, flag serial_v1): nomor seri barang track_serial; jumlah = qty satuan dasar; dinilai saat posting")
    batch_no: Optional[str] = Field(
        None, max_length=100, description="Batch/lot number"
    )
    exp_date: Optional[str] = Field(
        None, pattern=r"^\d{4}-\d{2}$", description="Expiry date (YYYY-MM)"
    )
    bonus_qty: Decimal = Field(
        Decimal("0"), ge=0, description="Free/bonus quantity (not in calculation)"
    )
    tax_code_id: Optional[UUID] = Field(None, description="Per-item tax code UUID")
    tax_rate: Optional[float] = Field(
        None, ge=0, le=100, description="Per-item tax rate %"
    )
    # BUG-036: tautan baris pesanan pembelian (absen = dicocokkan server dari baris lama; services/tagihan_rencana.tautan_po)
    purchase_order_item_id: Optional[UUID] = None

    @field_validator("discount_percent", "bonus_qty", mode="before")
    @classmethod
    def _coerce_optional_decimal_none(cls, v):
        # FIX_BILL_DECIMAL_NONE (2026-06-15): these are optional-with-default
        # Decimal fields. An explicit None (chat Stage-2 LLM emits null for
        # per-line fields the user did not specify) bypasses the Field default
        # and 422s against the Decimal type. Treat None as "use default 0"
        # (no discount / no bonus == 0). Real values pass through untouched.
        if v is None:
            return Decimal("0")
        return v

    @field_validator("exp_date")
    @classmethod
    def validate_exp_date(cls, v):
        if v:
            try:
                year, month = map(int, v.split("-"))
                if not (2020 <= year <= 2050):
                    raise ValueError("Year must be between 2020 and 2050")
                if not (1 <= month <= 12):
                    raise ValueError("Month must be between 01 and 12")
            except ValueError as e:
                raise ValueError(f"exp_date must be YYYY-MM format: {e}")
        return v


class CreateBillRequestV2(BaseModel):
    """
    Extended request for creating pharmacy bills (V2).

    **Discount Rules:**
    - invoice_discount: use percent OR amount (percent takes precedence)
    - cash_discount: use percent OR amount (percent takes precedence)
    """

    vendor_id: Optional[UUID] = Field(None, description="Existing vendor ID")
    vendor_name: Optional[str] = Field(
        None, description="Vendor name (required if vendor_id not provided)"
    )
    invoice_number: Optional[str] = Field(
        None, description="Auto-generate if empty (format: PB-YYMM-0001)"
    )
    ref_no: Optional[str] = Field(
        None, max_length=100, description="Reference number from vendor"
    )
    issue_date: Optional[date] = Field(None, description="Bill date (default: today)")
    due_date: date = Field(..., description="Payment due date")
    tax_rate: float = Field(0, ge=0, le=100, description="Tax rate percentage")
    tax_code_id: Optional[UUID] = Field(
        None, description="Tax code UUID from tax_codes table"
    )
    tax_inclusive: bool = Field(False, description="True if prices include tax")
    invoice_discount_percent: Decimal = Field(Decimal("0"), ge=0, le=100)
    invoice_discount_amount: float = Field(0, ge=0)
    cash_discount_percent: Decimal = Field(Decimal("0"), ge=0, le=100)
    cash_discount_amount: float = Field(0, ge=0)
    dpp_manual: Optional[float] = Field(
        None, ge=0, description="Manual DPP override (null = auto)"
    )
    notes: Optional[str] = None
    items: List[BillItemRequestV2] = Field(
        ..., min_length=1, description="Line items (min 1)"
    )
    status: Literal["draft", "posted"] = Field("draft", description="Initial status")

    @field_validator(
        "invoice_discount_percent", "cash_discount_percent", mode="before"
    )
    @classmethod
    def _coerce_header_discount_none(cls, v):
        # FIX_BILL_DECIMAL_NONE (2026-06-15): same None->default(0) coercion for
        # the header discount Decimals (chat Stage-2 may send null).
        if v is None:
            return Decimal("0")
        return v

    @field_validator("items")
    @classmethod
    def validate_items(cls, v):
        if not v or len(v) == 0:
            raise ValueError("At least one item is required")
        return v


class UpdateBillRequestV2(BaseModel):
    """
    Extended request for updating a draft bill (V2).

    **Important:** Only draft bills can be updated.
    """

    vendor_id: Optional[UUID] = None
    vendor_name: Optional[str] = None
    ref_no: Optional[str] = None
    due_date: Optional[date] = None
    tax_rate: Optional[float] = None
    tax_code_id: Optional[UUID] = None
    tax_inclusive: Optional[bool] = None
    invoice_discount_percent: Optional[Decimal] = None
    invoice_discount_amount: Optional[int] = None
    cash_discount_percent: Optional[Decimal] = None
    cash_discount_amount: Optional[int] = None
    dpp_manual: Optional[int] = None
    notes: Optional[str] = None
    items: Optional[List[BillItemRequestV2]] = None


# =============================================================================
# V2 RESPONSE MODELS
# =============================================================================


class CalculateBillRequestV2(CreateBillRequestV2):
    """Badan POST /bills/calculate (pratinjau form, 22 Okt 2026): bentuk SAMA dengan POST /bills/v2, tetapi due_date & items boleh kosong
    supaya kekurangan form dijawab sebagai BLOK (200), bukan 422 (tagihan_rencana.blok_buat)."""

    due_date: Optional[date] = Field(None, description="Payment due date (wajib saat simpan; kosong = blok)")
    items: List[BillItemRequestV2] = Field(default_factory=list, description="Line items (kosong = blok)")

    @field_validator("items")
    @classmethod
    def validate_items(cls, v):
        return v


class BillCalculationResult(BaseModel):
    """Calculated totals for a bill."""

    subtotal: float = Field(..., description="Sum of (qty * price) for all items")
    item_discount_total: float = Field(..., description="Sum of item-level discounts")
    invoice_discount_total: float = Field(
        ..., description="Invoice-level discount amount"
    )
    cash_discount_total: float = Field(..., description="Cash/early payment discount")
    dpp: float = Field(..., description="Dasar Pengenaan Pajak (tax base)")
    tax_amount: float = Field(..., description="Calculated tax (dpp * tax_rate / 100)")
    grand_total: float = Field(..., description="Final total (dpp + tax_amount)")


class BillItemResponseV2(BaseModel):
    """Extended line item response (V2)."""

    id: UUID
    product_id: Optional[UUID] = None
    product_code: Optional[str] = None
    product_name: Optional[str] = None
    qty: float
    unit: Optional[str] = None
    price: float
    discount_percent: float
    discount_amount: float
    total: float
    batch_no: Optional[str] = None
    exp_date: Optional[str] = None
    bonus_qty: float


class CreateBillResponseV2(BaseModel):
    """Response for create bill V2 endpoint."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class OutstandingSummaryResponse(BaseModel):
    """Response for outstanding bills summary."""

    success: bool = True
    data: Optional[Dict[str, Any]] = None


class CalculateBillResponse(BaseModel):
    """Response for bill calculation preview. `calculation` = bentuk lama (kepala); `data` = kontrak pratinjau (ok, blocks, kepala, items, payload)."""

    success: bool = True
    calculation: BillCalculationResult
    data: Optional[Dict[str, Any]] = None


# =============================================================================
# ACTIVITY RESPONSE MODELS
# =============================================================================


class BillActivity(BaseModel):
    """Single activity entry for a bill."""

    id: str
    type: str  # created, updated, payment, voided, status_changed
    description: str
    actor_name: Optional[str] = None
    timestamp: str
    field_name: Optional[str] = None
    old_value: Optional[str] = None
    new_value: Optional[str] = None
    amount: Optional[UangJson] = None  # U-AP-SEN
    payment_method: Optional[str] = None
    bank_account_name: Optional[str] = None
    details: Optional[str] = None


class BillActivityResponse(BaseModel):
    """Response for bill activity endpoint."""

    activities: List[BillActivity]

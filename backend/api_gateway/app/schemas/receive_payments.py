"""
Pydantic schemas for Receive Payments module (Penerimaan Pembayaran).

Receive Payments handle customer payments for invoices:
- Can allocate to one or more invoices
- Overpayment creates customer deposit automatically
- Can pay from existing customer deposit

Flow: draft -> posted -> voided (optional)

Journal Entry on POST (Cash/Bank):
    Dr. Kas/Bank                        total_amount
    Dr. Potongan Penjualan (if any)     discount_amount
        Cr. Piutang Usaha                   allocated_amount
        Cr. Uang Muka Pelanggan (if any)    unapplied_amount

Journal Entry on POST (From Deposit):
    Dr. Uang Muka Pelanggan             total_amount
        Cr. Piutang Usaha                   allocated_amount
"""

from decimal import Decimal
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from .posisi import PosisiTerima  # position_text Pembayaran Masuk (standar SO v3)
from typing import Optional, List, Literal, Dict

from .aksi_tersedia import AksiTersediaPeta
from datetime import date


# =============================================================================
# REQUEST MODELS - Allocation
# =============================================================================


class AllocationInput(BaseModel):
    """Single invoice allocation in create/update request."""

    invoice_id: str = Field(..., description="Invoice UUID to allocate payment to")
    amount_applied: Decimal = Field(..., gt=0, description="Amount to apply in IDR")


# =============================================================================
# REQUEST MODELS - Receive Payment
# =============================================================================


class GiroPenerimaanInput(BaseModel):
    """B1a (V522, flag aksipage_giro_v1): data lembar giro mundur yang diterima dari pelanggan."""

    model_config = ConfigDict(extra="forbid")
    nomor: str = Field(..., min_length=1, max_length=100)
    tanggal_jatuh_tempo: date
    bank: Optional[str] = Field(None, max_length=100)


class CreateReceivePaymentRequest(BaseModel):
    """Request body for creating a receive payment."""

    customer_id: str = Field(..., description="Customer UUID")
    customer_name: Optional[str] = Field(None, max_length=255, description="Auto-looked up if not provided")
    payment_date: date
    # #29: opsional; kosong -> diturunkan dari jenis akun Kas/Bank (utils/metode_pembayaran)
    payment_method: Optional[Literal["cash", "bank_transfer", "e_wallet", "giro"]] = None
    # B1a (V522): giro -> akun peran CHEQUE_RECEIVABLE diselesaikan SERVER; bank_account_id boleh kosong
    bank_account_id: str = Field("", description="Kas/Bank account UUID (CoA); kosong bila metode giro")
    giro: Optional[GiroPenerimaanInput] = None
    bank_account_name: Optional[str] = Field(None, max_length=255, description="Auto-looked up if not provided")
    total_amount: Decimal = Field(..., gt=0, description="Total payment amount in IDR")
    discount_amount: Decimal = Field(Decimal("0"), ge=0, description="Early payment discount in IDR")
    discount_account_id: Optional[str] = Field(
        None, description="Discount account UUID (CoA)"
    )
    source_type: Literal["cash", "deposit"] = "cash"
    source_deposit_id: Optional[str] = Field(
        None, description="Deposit UUID if source_type='deposit'"
    )
    reference_number: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    allocations: List[AllocationInput] = Field(default_factory=list)
    save_as_draft: bool = Field(
        False, description="If true, save as draft without posting"
    )
    idempotency_key: Optional[str] = Field(None, max_length=255, description="Metadata saja (disimpan di kolom), TIDAK dipakai dedup. Dedup memakai header X-Idempotency-Key; tanpa header = kunci default dari isi.")

    @field_validator("customer_name")
    @classmethod
    def validate_customer_name(cls, v):
        if v is not None:
            return v.strip() or None
        return v

    @field_validator("source_deposit_id")
    @classmethod
    def validate_source_deposit(cls, v, info):
        source_type = info.data.get("source_type", "cash")
        if source_type == "deposit" and not v:
            raise ValueError(
                "source_deposit_id wajib diisi bila source_type = deposit."
            )
        if source_type == "cash" and v:
            raise ValueError("source_deposit_id harus kosong bila source_type = cash.")
        return v

    @model_validator(mode="after")
    def _akun_atau_giro(self):
        # B1a: giro <-> data giro wajib berpasangan; selain giro rekening Kas/Bank tetap wajib (perilaku lama)
        if self.payment_method == "giro":
            if self.giro is None:
                raise ValueError("Data giro (nomor, tanggal jatuh tempo) wajib diisi untuk metode giro.")
        elif self.giro is not None:
            raise ValueError("Data giro hanya untuk metode giro.")
        elif not (self.bank_account_id or "").strip():
            raise ValueError("bank_account_id wajib diisi.")
        return self



class ReceivePaymentPreviewRequest(CreateReceivePaymentRequest):
    """PRATINJAU saja (bayar banyak faktur, 4 Nov 2026): invoice_ids = kolam faktur tanpa nominal, dialokasi tertua-dulu dari
    sisa (total + potongan - allocations manual). Payload balasan = alokasi TERSELESAIKAN untuk POST /receive-payments."""

    invoice_ids: List[str] = Field(default_factory=list)
    # kolam tanpa total = "bayar semua" (total diselesaikan server = sisa kolam + manual - potongan); tanpa kolam tetap wajib
    total_amount: Optional[Decimal] = Field(None, gt=0)

    @model_validator(mode="after")
    def _total_wajib_tanpa_kolam(self):
        if self.total_amount is None and not self.invoice_ids:
            raise ValueError("total_amount wajib bila tanpa invoice_ids")
        return self

class UpdateReceivePaymentRequest(BaseModel):
    """Request body for updating a draft receive payment."""

    customer_id: Optional[str] = None
    customer_name: Optional[str] = Field(None, max_length=255)
    payment_date: Optional[date] = None
    payment_method: Optional[Literal["cash", "bank_transfer", "e_wallet"]] = None
    bank_account_id: Optional[str] = None
    bank_account_name: Optional[str] = None
    total_amount: Optional[Decimal] = Field(None, gt=0)
    discount_amount: Optional[Decimal] = Field(None, ge=0)
    discount_account_id: Optional[str] = None
    source_type: Optional[Literal["cash", "deposit"]] = None
    source_deposit_id: Optional[str] = None
    reference_number: Optional[str] = None
    notes: Optional[str] = None
    allocations: Optional[List[AllocationInput]] = None


class VoidPaymentRequest(BaseModel):
    """Request body for voiding a posted payment."""

    void_reason: str = Field(..., min_length=1, max_length=500)


# =============================================================================
# RESPONSE MODELS - Allocation
# =============================================================================


class AllocationResponse(BaseModel):
    """Invoice allocation in response."""

    id: str
    # L3: alokasi yang dilepas (Lepas Pembayaran) = 'reversed'; riwayat, bukan pelunasan berlaku
    status: str = "active"
    status_detail: Optional[str] = None  # active | reversed (dilepas) | voided (penerimaan dibatalkan), 5 Okt
    reversed_at: Optional[str] = None
    unapply_journal_number: Optional[str] = None
    invoice_id: str
    invoice_number: str
    invoice_amount: float
    remaining_before: float
    amount_applied: float
    remaining_after: float


# =============================================================================
# RESPONSE MODELS - Receive Payment
# =============================================================================


class ReceivePaymentListItem(PosisiTerima):
    """Receive payment item for list responses."""
    order_codes: List[Dict[str, Optional[str]]] = []  # kode order SO induk, bisa >1 SO (3 Okt)
    sales_orders: List[Dict[str, Optional[str]]] = []  # SEMUA SO yang dibayar {id, number, order_code, order_title} (5 Okt)
    order_code_label: Optional[str] = None
    order_title_label: Optional[str] = None  # V390: label judul setelan tenant (mis. "Judul SPK")

    id: str
    payment_number: str
    customer_id: Optional[str] = None
    # NULL kalau tak diketahui -- dulu diisi karangan 'Settlement'.
    customer_name: Optional[str] = None
    payment_date: str
    # NULL untuk baris yang BUKAN receive_payments. Dulu dikarang lewat
    # COALESCE(..., 'bank_transfer') / COALESCE(..., 'cash'), sehingga pemakaian
    # uang muka dan nota kredit tampil sebagai penerimaan transfer bank.
    payment_method: Optional[str] = None
    method_label: Optional[str] = None  # label layar (faktur_cetak.label_metode), 5 Okt
    source_type: Optional[str] = None
    total_amount: float
    allocated_amount: float
    unapplied_amount: float
    status: str
    invoice_count: int = 0
    created_at: str
    # 20 Okt 2026 (PENJUALAN-SERAGAM, services/penerimaan_daftar): TURUNAN alokasi aktif (bukan cache wrapper allocated_amount/unapplied_amount)
    dialokasikan: float = 0.0  # Σ alokasi AKTIF ("Ke faktur"; bukan cache allocated_amount)
    belum_dialokasikan: float = 0.0
    aksi: Optional[str] = None
    alokasi_keadaan: Literal["belum", "sebagian", "penuh", "tanpa"] = "tanpa"
    alokasi_teks: Optional[str] = None
    doc_count: int = 0
    documents: List[Dict[str, str]] = []
    # JENIS PELUNASAN yang sahih, dari `journal_entries.source_type`:
    # RECEIVE_PAYMENT / DEPOSIT_APPLICATION / CREDIT_NOTE hari ini. Law 29
    # sengaja membuat daftar ini proyeksi SETIAP kredit Piutang; yang salah
    # dulu bukan isinya, melainkan bahwa semuanya berpura-pura penerimaan kas.
    settlement_type: str = "RECEIVE_PAYMENT"
    # Dokumen asal untuk baris non-kas. `payment_number` tetap nomor JURNAL
    # supaya perutean yang ada tak patah; nomor DOKUMEN ada di sini (jurnal
    # CN-2609-0001 milik nota kredit CN-2609-0006 -- keduanya berbeda).
    source_document_type: Optional[str] = None
    source_document_id: Optional[str] = None
    source_document_number: Optional[str] = None


class ReceivePaymentDetail(PosisiTerima):
    """Full receive payment detail."""
    # gelombang 3 J1b (10 Nov 2026): kelayakan aksi tulis detail = penentu tulisnya (schemas/aksi_tersedia)
    aksi_tersedia: AksiTersediaPeta = {}
    order_codes: List[Dict[str, Optional[str]]] = []  # kode order SO induk, bisa >1 SO (3 Okt)
    sales_orders: List[Dict[str, Optional[str]]] = []  # SEMUA SO yang dibayar {id, number, order_code, order_title} (5 Okt)
    order_code_label: Optional[str] = None
    order_title_label: Optional[str] = None  # V390: label judul setelan tenant (mis. "Judul SPK")

    id: str
    payment_number: str
    customer_id: Optional[str] = None
    customer_name: str

    # Payment details
    payment_date: str
    # Opsional: jalur cadangan id-jurnal (bukan receive_payments) dulu
    # MENGARANG "bank_transfer" / "cash" / "" karena medan ini wajib.
    payment_method: Optional[str] = None
    method_label: Optional[str] = None  # label layar (faktur_cetak.label_metode), 5 Okt
    bank_account_id: Optional[str] = None
    bank_account_name: Optional[str] = None

    # Source
    source_type: Optional[str] = None
    source_deposit_id: Optional[str] = None
    source_deposit_number: Optional[str] = None

    # Amounts
    total_amount: float
    allocated_amount: float
    unapplied_amount: float
    discount_amount: float
    discount_account_id: Optional[str] = None

    # Status
    status: str
    # 21 Okt 2026 (paritas detail == baris daftar; services/penerimaan_daftar, fungsi YANG SAMA)
    dialokasikan: float = 0.0  # Σ alokasi AKTIF ("Ke faktur"; bukan cache allocated_amount)
    belum_dialokasikan: float = 0.0
    aksi: Optional[str] = None
    alokasi_keadaan: Literal["belum", "sebagian", "penuh", "tanpa"] = "tanpa"
    alokasi_teks: Optional[str] = None
    invoice_count: int = 0
    doc_count: int = 0
    documents: List[Dict[str, str]] = []

    # Reference
    reference_number: Optional[str] = None
    notes: Optional[str] = None

    # Accounting links
    journal_id: Optional[str] = None
    journal_number: Optional[str] = None
    void_journal_id: Optional[str] = None

    # Overpayment deposit link
    created_deposit_id: Optional[str] = None
    created_deposit_number: Optional[str] = None

    # Allocations
    allocations: List[AllocationResponse] = []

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
    is_journal_only: Optional[bool] = None

    # Sama dengan medan di baris daftar -- lihat ReceivePaymentListItem.
    settlement_type: Optional[str] = None
    source_document_type: Optional[str] = None
    source_document_id: Optional[str] = None
    source_document_number: Optional[str] = None


# =============================================================================
# RESPONSE MODELS - Generic
# =============================================================================


class UnapplyAllocationRequest(BaseModel):
    """Lepas Pembayaran: alasan (opsional) melepas alokasi pelunasan dari faktur."""
    reason: Optional[str] = Field(None, max_length=500)


class ReceivePaymentResponse(BaseModel):
    """Generic receive payment operation response."""

    # Law 14: true bila request ini di-REPLAY dari idempotency_keys
    # (bukan transaksi baru). FE memakainya untuk menawarkan
    # "Catat Sebagai Transaksi Terpisah".
    was_cached: bool = False

    success: bool
    message: str
    data: Optional[dict] = None


class ReceivePaymentDetailResponse(BaseModel):
    """Response for get receive payment detail."""

    success: bool = True
    data: ReceivePaymentDetail


class ReceivePaymentListResponse(BaseModel):
    """Response for list receive payments."""

    items: List[ReceivePaymentListItem]
    total: int
    has_more: bool = False
    sum_total: Optional[float] = None  # 20 Okt 2026: Σ total_amount hasil filter (tanpa voided), with_totals=true
    sum_sisa: Optional[float] = None   # Σ belum_dialokasikan hasil filter


class ReceivePaymentSummaryResponse(BaseModel):
    """Response for receive payments summary."""

    success: bool = True
    data: dict


# =============================================================================
# RESPONSE MODELS - Supporting endpoints
# =============================================================================


class OpenInvoiceItem(BaseModel):
    """Open invoice item for customer."""

    id: str
    invoice_number: str
    invoice_date: str
    due_date: str
    total_amount: float
    paid_amount: float
    remaining_amount: float
    is_overdue: bool = False
    overdue_days: int = 0


class OpenInvoicesResponse(BaseModel):
    """Response for customer open invoices."""

    invoices: List[OpenInvoiceItem]
    summary: dict


class AvailableDepositItem(BaseModel):
    """Available deposit item for customer."""

    id: str
    deposit_number: str
    deposit_date: str
    amount: float
    amount_applied: float
    amount_refunded: float
    remaining_amount: float


class AvailableDepositsResponse(BaseModel):
    """Response for customer available deposits."""

    deposits: List[AvailableDepositItem]
    total_available: int

"""
Pydantic schemas for Journal Entry module.

Request and response models for /api/journals endpoints.
"""

from pydantic import BaseModel, Field, field_validator
from typing import Optional, List, Literal

from .aksi_tersedia import AksiTersediaPeta
from datetime import date, datetime
from decimal import Decimal


# =============================================================================
# CONSTANTS
# =============================================================================

JOURNAL_STATUSES = ["draft", "posted", "reversed"]
SOURCE_TYPES = [
    "manual",
    "sales_invoice",
    "purchase_invoice",
    "payment_received",
    "payment_made",
    "expense",
    "adjustment",
    "opening",
    "closing",
]


# =============================================================================
# REQUEST MODELS
# =============================================================================


class JournalLineInput(BaseModel):
    """Single line item for journal entry."""

    account_id: str = Field(..., description="Account UUID")
    description: Optional[str] = Field(None, max_length=500)
    debit: Decimal = Field(default=Decimal("0"), ge=0)
    credit: Decimal = Field(default=Decimal("0"), ge=0)

    @field_validator("debit", "credit", mode="before")
    @classmethod
    def coerce_decimal(cls, v):
        if v is None:
            return Decimal("0")
        return Decimal(str(v))


class CreateJournalRequest(BaseModel):
    """Request body for creating a manual journal entry."""

    entry_date: date = Field(..., description="Journal date")
    description: str = Field(..., min_length=1, max_length=500)
    lines: List[JournalLineInput] = Field(..., min_length=2)
    save_as_draft: bool = Field(
        default=False, description="If true, save as draft instead of posting"
    )
    # PONTE-013 (V543): tipe jurnal manual; source_type tetap 'MANUAL'. None/kosong = 'manual'.
    journal_type: Optional[Literal["manual", "adjustment"]] = Field(default=None, description="manual | adjustment (label saja)")

    @field_validator("lines")
    @classmethod
    def validate_lines(cls, v):
        if len(v) < 2:
            raise ValueError("Journal must have at least 2 lines")

        total_debit = sum(line.debit for line in v)
        total_credit = sum(line.credit for line in v)

        if total_debit != total_credit:
            raise ValueError(
                f"Journal not balanced: debit={total_debit}, credit={total_credit}"
            )

        if total_debit == 0:
            raise ValueError("Journal cannot have zero total")

        # Each line must have either debit or credit (not both, not neither)
        for i, line in enumerate(v):
            if line.debit > 0 and line.credit > 0:
                raise ValueError(f"Line {i+1}: cannot have both debit and credit")
            if line.debit == 0 and line.credit == 0:
                raise ValueError(f"Line {i+1}: must have either debit or credit")

        return v


class ReverseJournalRequest(BaseModel):
    """Request body for reversing a journal entry."""

    reversal_date: Optional[date] = Field(
        None, description="Date for the reversal entry; kosong = tanggal jurnal asli (pola Accurate, BUG-354)"
    )
    reason: str = Field(
        ..., min_length=1, max_length=500, description="Reason for reversal"
    )


# =============================================================================
# RESPONSE MODELS
# =============================================================================


class JournalLineResponse(BaseModel):
    """Single line in journal response."""

    id: str
    line_number: int
    account_id: str
    account_code: str
    account_name: str
    description: Optional[str] = None
    debit: Decimal
    credit: Decimal


class DokumenAsal(BaseModel):
    """Dokumen pemilik jurnal (penggajian/faktur/biaya) untuk ditautkan FE."""
    jenis: str
    id: str
    nomor: str
    url: str


class JournalResponse(BaseModel):
    """Response for single journal entry."""

    id: str
    journal_number: str
    entry_date: date
    period_id: Optional[str] = None
    period_name: Optional[str] = None

    source_type: str
    journal_type: str = "manual"   # V543: 'manual' | 'adjustment' (label; source_type tetap MANUAL)
    source_id: Optional[str] = None
    source_number: Optional[str] = None

    description: str
    lines: List[JournalLineResponse]

    total_debit: Decimal
    total_credit: Decimal
    is_balanced: bool

    status: str
    reversal_of_id: Optional[str] = None
    reversed_by_id: Optional[str] = None

    created_by: Optional[str] = None
    created_at: datetime
    posted_at: Optional[datetime] = None
    posted_by: Optional[str] = None
    reversed_at: Optional[datetime] = None          # jurnal ini sudah dibalik: kapan
    reversal_reason: Optional[str] = None           # alasan pembalikan (milik pembaliknya, atau milik jurnal ini bila ia pembalik)
    # Standar SO (7 Nov 2026): teks posisi + kunci aksi + aksi tersedia dari server (services/jurnal_daftar)
    position_text: Optional[str] = None
    aksi_semua: List[str] = []
    aksi_tersedia: Optional[AksiTersediaPeta] = None
    dokumen_asal: Optional[DokumenAsal] = None


class JournalListItem(BaseModel):
    """Simplified journal for list view."""

    id: str
    journal_number: str
    entry_date: date
    description: str
    source_type: str
    journal_type: str = "manual"   # V543
    source_number: Optional[str] = None
    total_debit: Decimal
    total_credit: Decimal
    status: str
    created_at: datetime
    aksi_semua: List[str] = []
    position_text: Optional[str] = None


class JournalSummary(BaseModel):
    """Ringkasan SELURUH data yang cocok filter -- BUKAN halaman ini.

    Semua angka di sini dihitung server-side atas seluruh himpunan terfilter,
    jadi kartu ringkasan tidak boleh dihitung ulang dari array halaman: itu
    membuat angkanya berubah saat digulir, yang mudah dibaca sebagai "sedang
    memuat" alih-alih "tadi salah".

    PARTISI (saling lepas, jumlahnya = total_count):
        draft_count + posted_count + void_count == total_count

    BUKAN bagian partisi:
        reversed_count -- jurnal yang SUDAH DIBALIK (`reversed_by_id` terisi).
        Ia SUBSET dari posted_count, jadi TIDAK boleh dijumlahkan bersama
        ketiganya.

    ⚠️ `reversed_count` DIPERBAIKI 3 Sep 2026. Sebelumnya ia dihitung
    `status='VOID' OR reversal_of_id IS NOT NULL`, dan itu salah dua kali:
      1. `reversal_of_id` berarti "jurnal ini ADALAH jurnal pembalik", bukan
         "jurnal ini sudah dibalik" -- dua hal yang berbeda;
      2. jurnal pembalik itu sendiri ber-status POSTED, jadi ia terhitung DI
         KEDUA ember.
    Terukur di kaos-biru: 0 draft + 295 posted + 121 "reversed" = 416, padahal
    totalnya 299. Ringkasan yang tak pernah berjumlah benar.
    """

    total_count: int
    draft_count: int
    posted_count: int
    void_count: int
    reversed_count: int
    total_amount: Decimal


class JournalListResponse(BaseModel):
    """Response for list journals endpoint."""

    success: bool = True
    data: List[JournalListItem]
    summary: JournalSummary
    pagination: dict
    sum_debit: Optional[Decimal] = None   # with_totals=true: Σ debit BARIS jurnal tersaring (Law 1)
    sum_kredit: Optional[Decimal] = None


class JournalDetailResponse(BaseModel):
    """Detail/buat/posting/balik/by-source: dulu response_model=dict (tanpa kontrak tipe)."""
    success: bool = True
    data: Optional[JournalResponse] = None


class JournalKunciSummary(BaseModel):
    """GET /api/journals/summary: {k}_count/_value per kunci services/jurnal_daftar.SEMUA_KUNCI (_value = Σ debit baris)."""
    total: int
    tidak_seimbang_count: int
    tidak_seimbang_value: Decimal
    draf_count: int
    draf_value: Decimal
    manual_count: int
    manual_value: Decimal
    dibalik_count: int
    dibalik_value: Decimal
    pembalik_count: int
    pembalik_value: Decimal
    dibatalkan_count: int
    dibatalkan_value: Decimal
    bulan_ini_count: int
    bulan_ini_value: Decimal
    pill_tampil: List[str]


class JournalKunciSummaryResponse(BaseModel):
    success: bool = True
    data: JournalKunciSummary

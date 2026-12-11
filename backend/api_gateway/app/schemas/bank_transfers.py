"""
Pydantic schemas for Bank Transfers module.

Bank Transfers handle inter-bank transfers with optional transfer fees.

Flow:
1. Create draft transfer
2. Post to accounting (creates journal entry + bank transactions)
3. Void if needed (creates reversal journal)

Journal Entry on POST:
    Dr. Bank Tujuan (to_bank coa)         amount
    Dr. Biaya Transfer (fee_account)      fee_amount (if any)
        Cr. Bank Asal (from_bank coa)         amount + fee_amount
"""

from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Dict, Any, Literal
from datetime import date

from .aksi_tersedia import AksiTersediaPeta


# =============================================================================
# REQUEST MODELS
# =============================================================================

class CreateBankTransferRequest(BaseModel):
    """Request body for creating a bank transfer."""
    from_bank_id: str = Field(..., description="Source bank account UUID")
    to_bank_id: str = Field(..., description="Destination bank account UUID")
    amount: int = Field(..., gt=0, description="Transfer amount in IDR")
    fee_amount: int = Field(0, ge=0, description="Bank transfer fee in IDR")
    transfer_date: date = Field(..., description="Date of transfer")
    ref_no: Optional[str] = Field(None, max_length=100, description="External reference number")
    notes: Optional[str] = None
    auto_post: bool = Field(False, description="Automatically post after creation")
    # Unit 1 BE4 (flag kasbank_biaya_transfer_v1, gelap): pola Accurate. Tanpa flag -> 400 FITUR_BIAYA_TRANSFER_MATI bila diisi.
    dibebankan_ke: Optional[Literal["pengirim", "tujuan"]] = Field(None, description="Siapa menanggung biaya: pengirim (bawaan) | tujuan (tujuan menerima amount-biaya)")
    fee_account_id: Optional[str] = Field(None, description="Akun beban untuk biaya transfer (bawaan: peran BANK_FEE)")

    @model_validator(mode='after')
    def validate_different_banks(self):
        if self.from_bank_id == self.to_bank_id:
            raise ValueError('Source and destination bank accounts must be different')
        return self


class UpdateBankTransferRequest(BaseModel):
    """Request body for updating a draft bank transfer."""
    from_bank_id: Optional[str] = None
    to_bank_id: Optional[str] = None
    amount: Optional[int] = Field(None, gt=0)
    fee_amount: Optional[int] = Field(None, ge=0)
    transfer_date: Optional[date] = None
    ref_no: Optional[str] = None
    notes: Optional[str] = None

    @model_validator(mode='after')
    def validate_different_banks(self):
        if self.from_bank_id and self.to_bank_id and self.from_bank_id == self.to_bank_id:
            raise ValueError('Source and destination bank accounts must be different')
        return self


class VoidBankTransferRequest(BaseModel):
    """Request body for voiding a bank transfer."""
    reason: str = Field(..., min_length=1, max_length=500)


# =============================================================================
# RESPONSE MODELS
# =============================================================================

class BankInfo(BaseModel):
    """Bank account info in transfer responses."""
    id: str
    account_name: str
    account_number: Optional[str] = None
    bank_name: Optional[str] = None
    current_balance: int
    current_balance_text: Optional[str] = None  # A11 BE4: teks uang dari server (detail transfer)


class BankTransferListItem(BaseModel):
    """Bank transfer item for list responses."""
    id: str
    transfer_number: str
    from_bank_id: str
    from_bank_name: str
    to_bank_id: str
    to_bank_name: str
    amount: int
    fee_amount: int
    total_amount: int
    transfer_date: str
    transfer_date_text: Optional[str] = None  # #7 (12 Des): "12 Des 2026"
    status: str
    ref_no: Optional[str] = None
    created_at: str
    # Kas&Bank standar SO (9 Nov 2026): services/kasbank_daftar
    position_text: Optional[str] = None
    aksi: Optional[str] = None
    aksi_semua: List[str] = []
    documents: List[Dict[str, Any]] = []
    doc_count: int = 0
    # Daftar Transfer (4 Des 2026): teks tampil server (services/kasbank_daftar.teks_baris_transfer)
    status_text: Optional[str] = None
    amount_text: Optional[str] = None
    fee_amount_text: Optional[str] = None
    total_amount_text: Optional[str] = None
    rute_text: Optional[str] = None
    # Unit 1 BE4 (10 Des): HANYA bila flag kasbank_biaya_transfer_v1 nyala (flag mati = null). Tanpa medan ini response_model membuangnya.
    dibebankan_ke: Optional[str] = None
    dibebankan_teks: Optional[str] = None


class BankTransferDetail(BaseModel):
    """Full bank transfer detail."""
    id: str
    transfer_number: str

    # Banks
    from_bank: BankInfo
    to_bank: BankInfo

    # Amounts
    amount: int
    fee_amount: int
    total_amount: int

    # Unit 1 BE4: tanpa medan ini response_model MEMBUANG dibebankan_ke dari GET detail (uji salinan DB memanggil fungsi rute langsung, tak melewati response_model)
    dibebankan_ke: Optional[str] = None

    # Fee account
    fee_account_id: Optional[str] = None
    fee_account_code: Optional[str] = None
    fee_account_name: Optional[str] = None

    # Status
    status: str
    transfer_date: str
    transfer_date_text: Optional[str] = None  # #7 (12 Des): "12 Des 2026"

    # Reference
    ref_no: Optional[str] = None
    notes: Optional[str] = None

    # Accounting
    journal_id: Optional[str] = None
    journal_number: Optional[str] = None
    from_transaction_id: Optional[str] = None
    to_transaction_id: Optional[str] = None

    # Status tracking
    posted_at: Optional[str] = None
    posted_by: Optional[str] = None
    voided_at: Optional[str] = None
    voided_reason: Optional[str] = None

    # Audit
    created_at: str
    updated_at: str
    created_by: Optional[str] = None

    # Kas&Bank standar SO (9 Nov 2026): teks + aksi dari penentu tulis (services/kasbank_daftar)
    position_text: Optional[str] = None
    aksi_tersedia: Optional[AksiTersediaPeta] = None

    # A11 BE4 (10 Des; kontrak FE6 KONTRAK-transfer-detail-20261210): teks uang/label dari SERVER — tanpa medan ini response_model MEMBUANGnya
    amount_text: Optional[str] = None
    fee_amount_text: Optional[str] = None
    total_amount_text: Optional[str] = None
    status_text: Optional[str] = None
    dibebankan_teks: Optional[str] = None
    rute_text: Optional[str] = None


# =============================================================================
# RESPONSE MODELS - Generic
# =============================================================================

class BankTransferResponse(BaseModel):
    """Generic bank transfer operation response."""
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class BankTransferDetailResponse(BaseModel):
    """Response for get bank transfer detail."""
    success: bool = True
    data: BankTransferDetail


class BankTransferListResponse(BaseModel):
    """Response for list bank transfers."""
    items: List[BankTransferListItem]
    total: int
    has_more: bool = False
    sum_total: Optional[str] = None   # with_totals: Σ amount tanpa void
    sum_biaya: Optional[str] = None   # with_totals: Σ fee_amount tanpa void
    sum_total_text: Optional[str] = None
    sum_biaya_text: Optional[str] = None


class BankTransferSummaryResponse(BaseModel):
    """Response for bank transfers summary."""
    success: bool = True
    data: Dict[str, Any]

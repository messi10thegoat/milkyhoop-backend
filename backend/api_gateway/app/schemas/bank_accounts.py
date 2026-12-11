"""
Pydantic schemas for Bank Accounts module.

Bank Accounts are linked to Chart of Accounts (CoA) for proper accounting integration.
Each bank account tracks its own balance and transaction history.

Flow:
- Create bank account (linked to CoA ASSET account)
- Record transactions (via payments, transfers, adjustments)
- Track running balance
"""

from pydantic import BaseModel, Field, field_validator, model_validator
from typing import Optional, List, Dict, Any, Literal
from datetime import date
from decimal import Decimal

from .aksi_tersedia import AksiTersediaPeta


# =============================================================================
# REQUEST MODELS - Bank Account
# =============================================================================


class CreateBankAccountRequest(BaseModel):
    """Request body for creating a bank account.

    CoA handling:
    - If coa_id is provided: Use existing CoA (must be ASSET or LIABILITY type)
    - If coa_id is NOT provided: Auto-create CoA under appropriate parent:
      - bank/cash/petty_cash/e_wallet → 1-10200 Bank (ASSET)
      - credit_card → 2-10600 Hutang Kartu Kredit (LIABILITY)
    """

    account_name: str = Field(
        ..., min_length=1, max_length=100, description="Display name e.g., 'BCA Utama'"
    )
    account_number: Optional[str] = Field(
        None, max_length=50, description="Bank account number"
    )
    bank_name: Optional[str] = Field(
        None, max_length=100, description="Bank name e.g., 'Bank BCA'"
    )
    bank_branch: Optional[str] = Field(None, max_length=100, description="Branch name")
    bank_address: Optional[str] = Field(None, max_length=255, description="Alamat kantor cabang, dicetak di faktur")
    account_holder_name: Optional[str] = Field(None, max_length=150, description="Nama pemilik rekening (dicetak a.n. di faktur)")
    swift_code: Optional[str] = Field(None, max_length=20, description="SWIFT/BIC code")
    coa_id: Optional[str] = Field(
        None,
        description="Chart of Accounts UUID. If not provided, CoA will be auto-created.",
    )
    opening_balance: int = Field(0, ge=0, description="Initial balance in IDR")
    opening_date: Optional[date] = Field(
        None, description="Opening balance date (default: today)"
    )
    account_type: Literal[
        "bank", "cash", "petty_cash", "e_wallet", "credit_card"
    ] = Field("bank")
    currency: str = Field("IDR", max_length=3)
    is_default: bool = Field(False, description="Set as default bank account")
    notes: Optional[str] = None

    @field_validator("account_name")
    @classmethod
    def validate_account_name(cls, v):
        if not v or not v.strip():
            raise ValueError("Account name is required")
        return v.strip()


class UpdateBankAccountRequest(BaseModel):
    """Request body for updating a bank account."""

    account_name: Optional[str] = Field(None, max_length=100)
    account_type: Optional[
        Literal["bank", "cash", "petty_cash", "e_wallet", "credit_card"]
    ] = None
    account_number: Optional[str] = Field(None, max_length=50)
    bank_name: Optional[str] = Field(None, max_length=100)
    bank_branch: Optional[str] = Field(None, max_length=100)
    bank_address: Optional[str] = Field(None, max_length=255)
    account_holder_name: Optional[str] = Field(None, max_length=150)
    swift_code: Optional[str] = Field(None, max_length=20)
    is_active: Optional[bool] = None
    is_default: Optional[bool] = None
    notes: Optional[str] = None
    # TIDAK PERNAH ditulis lewat ubah: dideklarasikan supaya angka yang BERBEDA ditolak 422 SALDO_AWAL_LEWAT_ALUR (dulu dibuang diam-diam)
    opening_balance: Optional[float] = Field(None, description="Hanya dibaca untuk menolak perubahan saldo awal; nilai 0/sama diabaikan")
    current_balance: Optional[float] = Field(None, description="Hanya dibaca untuk menolak perubahan saldo; nilai 0/sama diabaikan")


class AdjustBalanceRequest(BaseModel):
    """Request body for manual balance adjustment."""

    adjustment_date: date = Field(..., description="Date of adjustment")
    adjustment_amount: Optional[int] = Field(
        None, description="Selisih (+ tambah, - kurang); bentuk lama. Kirim ini ATAU jumlah_fisik."
    )
    jumlah_fisik: Optional[int] = Field(
        None, ge=0, description="Hitung fisik (B8, putusan pemilik 6 Nov): uang yang ada; server menghitung selisih thd saldo jurnal per tanggal."
    )
    reason: str = Field(
        ..., min_length=1, max_length=500, description="Reason for adjustment"
    )

    @model_validator(mode="after")
    def _satu_dari_dua(self):
        if (self.adjustment_amount is None) == (self.jumlah_fisik is None):
            raise ValueError("Kirim salah satu: jumlah_fisik (hitung fisik) atau adjustment_amount (selisih).")
        return self


class BarisTransaksiManual(BaseModel):
    """C1: satu baris akun lawan Uang Masuk/Keluar (jumlah rupiah bulat, sebelum pajak)."""

    account_id: str = Field(..., description="UUID akun CoA lawan")
    amount: int = Field(..., gt=0, description="Jumlah baris sebelum pajak (rupiah bulat)")
    memo: Optional[str] = Field(None, max_length=200)
    tax_code_id: Optional[str] = Field(None, description="tax_codes.id (PPN eksklusif; arah ikut Uang Masuk=output / Uang Keluar=input); kosong = tanpa pajak")


class CreateManualTransactionRequest(BaseModel):
    """Request body for creating a manual bank transaction (Uang Masuk / Uang Keluar)."""

    direction: str = Field(..., description="'in' (deposit) or 'out' (withdrawal)")
    amount: Optional[int] = Field(
        None, gt=0, description="Amount in Rupiah (integer, no decimals); wajib bila tanpa `baris`, diabaikan (dihitung server) bila `baris` diisi"
    )
    transaction_date: date = Field(..., description="Date of transaction")
    description: str = Field(
        ..., min_length=1, max_length=500, description="Transaction description"
    )
    contra_account_id: Optional[str] = Field(
        None, description="UUID of the contra CoA account selected by user; wajib bila tanpa `baris`"
    )
    baris: Optional[List["BarisTransaksiManual"]] = Field(
        None, description="C1 (flag kasbank_multibaris_v1): beberapa baris akun lawan + kode pajak per baris (pola Accurate 'Penerimaan/Pembayaran Lain'); menggantikan contra_account_id+amount"
    )
    contact_name: Optional[str] = Field(
        None, max_length=200, description="Nama pihak terkait (optional)"
    )

    @field_validator("direction")
    @classmethod
    def validate_direction(cls, v):
        if v not in ("in", "out"):
            raise ValueError("direction must be 'in' or 'out'")
        return v

    @model_validator(mode="after")
    def _baris_atau_tunggal(self):
        if self.baris:
            if len(self.baris) > 50:
                raise ValueError("Maksimal 50 baris.")
        elif not (self.contra_account_id and self.amount):
            raise ValueError("Isi contra_account_id dan amount, atau isi baris.")
        return self


# =============================================================================
# RESPONSE MODELS - Bank Account
# =============================================================================


class BankAccountListItem(BaseModel):
    """Bank account item for list responses."""

    id: str
    account_name: str
    account_number: Optional[str] = None
    bank_name: Optional[str] = None
    account_holder_name: Optional[str] = None  # V329
    account_type: str
    currency: Optional[str] = None  # BUG-015 (pola BankAccountDetail)
    coa_id: str
    coa_code: Optional[str] = None
    coa_name: Optional[str] = None
    current_balance: int
    ledger_balance: Optional[float] = None
    is_active: bool
    is_default: bool
    created_at: str
    # Kas&Bank standar SO (9 Nov 2026): saldo jurnal string + services/kasbank_daftar
    saldo: Optional[str] = None
    jumlah_text: Optional[str] = None       # KB-1 (25 Nov)
    saldo_text: Optional[str] = None        # #5 (12 Des): saldo bertanda "Rp -5.000", sama dgn jumlah_text
    account_type_text: Optional[str] = None
    position_text: Optional[str] = None
    aksi: Optional[str] = None
    aksi_semua: List[str] = []
    perlu_ditinjau: int = 0        # Bank Feed (BF-1e): baris mutasi untuk_ditinjau + mungkin_duplikat


class BankAccountDetail(BaseModel):
    """Full bank account detail."""

    id: str
    account_name: str
    account_number: Optional[str] = None
    bank_name: Optional[str] = None
    bank_branch: Optional[str] = None
    bank_address: Optional[str] = None
    account_holder_name: Optional[str] = None
    swift_code: Optional[str] = None
    account_type: str
    currency: str

    # CoA link
    coa_id: str
    coa_code: Optional[str] = None
    coa_name: Optional[str] = None

    # Balances
    opening_balance: int
    current_balance: int
    ledger_balance: Optional[float] = None
    last_reconciled_balance: int = 0
    last_reconciled_date: Optional[str] = None

    # Status
    is_active: bool
    is_default: bool

    # Metadata
    notes: Optional[str] = None

    # Audit
    created_at: str
    updated_at: str
    created_by: Optional[str] = None

    # Kas&Bank standar SO (9 Nov 2026): teks + aksi dari penentu tulis (services/kasbank_daftar)
    position_text: Optional[str] = None
    opening_balance_text: Optional[str] = None  # KB-1 (25 Nov)
    saldo_text: Optional[str] = None
    status_text: Optional[str] = None
    account_type_text: Optional[str] = None
    aksi_tersedia: Optional[AksiTersediaPeta] = None
    transaction_count: Optional[int] = None  # A2: sudah dikirim router (tanpa baris 'opening'); dulu dibuang response_model
    hitung_fisik_terakhir: Optional[Dict[str, str]] = None   # akun kas: {tanggal_text, selisih_text}


class BankTransactionListItem(BaseModel):
    """Bank transaction item for list responses."""

    id: str
    transaction_date: str
    transaction_type: str
    amount: int
    running_balance: int
    amount_text: Optional[str] = None            # A2: teks tampil dari server (ribuan titik, negatif dalam kurung)
    running_balance_text: Optional[str] = None
    transaction_date_text: Optional[str] = None  # #7 (12 Des): "12 Des 2026"
    description: Optional[str] = None
    payee_payer: Optional[str] = None
    reference_type: Optional[str] = None
    reference_number: Optional[str] = None
    is_reconciled: bool
    created_at: str
    status: Optional[str] = None
    source_module: Optional[str] = None
    customer_name: Optional[str] = None
    vendor_name: Optional[str] = None
    related_invoice_number: Optional[str] = None
    related_bill_number: Optional[str] = None
    journal_number: Optional[str] = None  # BUG-083: dihitung router tapi dulu dibuang response_model -> rincian "NO. JURNAL —"
    origin_type: Optional[str] = None
    # ROW (n) 8 Nov 2026: id dokumen asal (FE BUG-116: POST /bank-transfers/{reference_id}/void) + jejak batal baris (aktor, waktu, alasan)
    reference_id: Optional[str] = None
    voided_by: Optional[str] = None
    voided_at: Optional[str] = None
    void_reason: Optional[str] = None
    # void Mutasi: boleh dibatalkan? (penentu sama dgn POST /bank-transactions/{id}/void; FE tak perlu pratinjau per baris)
    can_void: bool = False
    void_blocked_code: Optional[str] = None
    void_blocked_message: Optional[str] = None
    # 23 Nov 2026 (kontrak mutasi lama): penanda tegas + label teks dari server; source 'bank_transaction' | 'jurnal_lawan'
    source: str = "bank_transaction"
    journal_id: Optional[str] = None
    is_void_reversal: bool = False
    label_sumber: Optional[str] = None
    dokumen_sumber: Optional[Dict[str, Optional[str]]] = None   # gaji/refund: {tipe, id, nomor} (reference_id = baris pembayaran)


class BankAccountBalanceInfo(BaseModel):
    """Balance information for a bank account."""

    id: str
    account_name: str
    opening_balance: int
    current_balance: int
    ledger_balance: Optional[float] = None
    total_deposits: int
    total_withdrawals: int
    transaction_count: int
    unreconciled_count: int
    last_transaction_date: Optional[str] = None
    as_of: Optional[str] = None  # G2: tanggal acuan bila ?as_of= dipakai; null = saldo kini


# =============================================================================
# RESPONSE MODELS - Generic
# =============================================================================


class BankAccountResponse(BaseModel):
    """Generic bank account operation response."""

    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class BankAccountDetailResponse(BaseModel):
    """Response for get bank account detail."""

    success: bool = True
    data: BankAccountDetail


class BankAccountListResponse(BaseModel):
    """Response for list bank accounts."""

    items: List[BankAccountListItem]
    total: int
    has_more: bool = False
    sum_saldo: Optional[str] = None             # with_totals: Σ saldo jurnal rekening non-kartu terfilter
    sum_kewajiban_kartu: Optional[str] = None   # with_totals: Σ terutang kartu kredit terfilter (positif)
    sum_saldo_text: Optional[str] = None        # #5: "Rp 1.250.000" / "Rp -5.000"
    sum_kewajiban_kartu_text: Optional[str] = None


class RingkasanMutasi(BaseModel):
    """A2: ringkasan periode Detail Rekening (journal-derived efektif; total_keluar = besaran positif)."""

    saldo_awal: Decimal
    total_masuk: Decimal
    total_keluar: Decimal
    saldo_akhir: Decimal
    saldo_awal_text: Optional[str] = None
    total_masuk_text: Optional[str] = None
    total_keluar_text: Optional[str] = None
    saldo_akhir_text: Optional[str] = None


class BankTransactionListResponse(BaseModel):
    """Response for list bank transactions."""

    items: List[BankTransactionListItem]
    total: int
    has_more: bool = False
    summary: Optional[RingkasanMutasi] = None
    transaction_count: Optional[int] = None  # mutasi TANPA baris saldo awal (ala Accurate); total = semua baris


class BankAccountBalanceResponse(BaseModel):
    """Response for bank account balance."""

    success: bool = True
    data: BankAccountBalanceInfo


# B2 / B2b: GET /api/bank-accounts/transactions/recent (services/kasbank_ringkas.mutasi). Dideklarasikan (pola BUG-097: medan tak
# dideklarasikan DIBUANG diam-diam oleh response_model); penjaga AST di tests/unit/test_kasbank_ringkas.py.
class PihakMutasi(BaseModel):
    jenis: Optional[Literal["pelanggan", "vendor"]] = None
    id: Optional[str] = None
    nama: str


class MutasiTerakhirItem(BaseModel):
    id: str
    journal_id: str
    nomor_jurnal: Optional[str] = None
    bank_account_id: str
    account_name: Optional[str] = None
    transaction_date: Optional[str] = None
    created_at: Optional[str] = None
    arah: Literal["masuk", "keluar"]
    amount: str
    description: Optional[str] = None
    sumber: str
    sumber_teks: str
    source_id: Optional[str] = None
    status: Literal["tercatat", "dibatalkan", "pembatalan"]
    nomor_dokumen: Optional[str] = None
    pihak: Optional[PihakMutasi] = None


class MutasiTerakhirData(BaseModel):
    items: List[MutasiTerakhirItem]


class MutasiTerakhirResponse(BaseModel):
    success: bool = True
    data: MutasiTerakhirData

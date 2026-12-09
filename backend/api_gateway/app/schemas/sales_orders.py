"""
Sales Orders Schemas
Order management with shipment tracking.
NO journal entries - accounting impact happens on Invoice creation.
"""
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List, Literal, Dict, Any, Union
from datetime import date
from decimal import Decimal
from uuid import UUID

from .aksi_tersedia import AksiTersediaPeta


# ============================================================================
# SALES ORDER ITEM SCHEMAS
# ============================================================================

class SalesOrderItemCreate(BaseModel):
    """Schema for creating a sales order line item."""
    item_id: Optional[str] = Field(None, description="Reference to items table (optional)")
    description: str = Field(..., min_length=1, max_length=500, description="Item description")
    quantity: Decimal = Field(1, gt=0, description="Quantity ordered")
    unit: Optional[str] = Field(None, max_length=50, description="Unit of measure")
    unit_price: Decimal = Field(..., ge=0, max_digits=18, decimal_places=2, description="Harga satuan (2 desimal; bulat tetap bulat)")
    # JUMLAH BARIS (V427): jumlah baris yang diketik; menggantikan qty x harga bila selisihnya <= qty x 0,005 (selainnya 422)
    line_amount: Optional[Decimal] = Field(None, ge=0, max_digits=18, decimal_places=2)
    discount_percent: float = Field(0, ge=0, le=100, description="Line discount percentage")
    tax_id: Optional[str] = Field(None, description="Tax code reference")
    tax_rate: float = Field(0, ge=0, le=100, description="Tax rate percentage")
    warehouse_id: Optional[str] = Field(None, description="Warehouse for inventory")
    sort_order: int = Field(0, ge=0, description="Display order")

    @field_validator('description')
    @classmethod
    def validate_description(cls, v):
        if not v or not v.strip():
            raise ValueError('Keterangan wajib diisi.')
        return v.strip()


class SalesOrderItemUpdate(BaseModel):
    """Schema for updating a sales order line item."""
    id: Optional[str] = Field(None, description="Item ID for existing items")
    item_id: Optional[str] = None
    description: Optional[str] = Field(None, max_length=500)
    quantity: Optional[Decimal] = Field(None, gt=0)
    unit: Optional[str] = Field(None, max_length=50)
    unit_price: Optional[Decimal] = Field(None, ge=0, max_digits=18, decimal_places=2)
    line_amount: Optional[Decimal] = Field(None, ge=0, max_digits=18, decimal_places=2)
    discount_percent: Optional[float] = Field(None, ge=0, le=100)
    tax_id: Optional[str] = None
    tax_rate: Optional[float] = Field(None, ge=0, le=100)
    warehouse_id: Optional[str] = None
    sort_order: Optional[int] = Field(None, ge=0)


class SalesOrderItemResponse(BaseModel):
    """Response schema for sales order line item."""
    id: str
    item_id: Optional[str] = None
    description: str
    product_name: Optional[str] = None  # nama master (katalog); description = teks dokumen
    quantity: float
    quantity_shipped: float = 0
    quantity_invoiced: float = 0
    quantity_remaining: float = 0  # quantity - shipped
    # quantity_shipped/quantity_remaining di atas MATI sejak V264 (selalu 0 / = quantity). Terkirim NYATA per baris
    # (Surat Jalan aktif, sumber = header shipped_qty) — services/so_kirim.py:
    fulfilled_qty: float = 0
    unfulfilled_qty: float = 0
    unfulfilled_value: float = 0  # (qty - terkirim) x line_net/qty; NETO sebelum pajak, tanpa diskon header/ongkir
    unit: Optional[str] = None
    qty_dasar: Optional[float] = None  # BUG-095: quantity dalam satuan dasar (server mengonversi); None = tak terkonversi
    satuan_dasar: Optional[str] = None
    unit_price: Union[int, float]  # bulat tetap int (JSON tanpa desimal), pecahan float 2dp
    line_amount: Optional[float] = None  # jumlah baris tersimpan (V427); NULL = qty x harga
    discount_percent: float = 0
    tax_id: Optional[str] = None
    tax_rate: float = 0
    tax_amount: float = 0
    line_total: float  # BRUTO: neto baris + PPN baris (diukur 30 Sep)
    line_net: float = 0  # neto baris = line_total - tax_amount (server; FE jangan menghitung sendiri)
    warehouse_id: Optional[str] = None
    sort_order: int = 0
    # Jenis baris (26 Sep 2026, CW): item_type dari master produk (null = baris teks bebas tanpa produk);
    # requires_fulfillment = produk dilacak stok (track_inventory). Non-stok/jasa/teks bebas -> false: tak ada
    # "Kirim barang" (dianggap terpenuhi saat difakturkan; pendapatannya lewat "akui pendapatan non-stok").
    item_type: Optional[str] = None
    requires_fulfillment: bool = False


# ============================================================================
# SHIPMENT SCHEMAS
# ============================================================================

class ShipmentItemCreate(BaseModel):
    """Schema for creating a shipment item."""
    sales_order_item_id: str = Field(..., description="Sales order item ID")
    quantity_shipped: float = Field(..., gt=0, description="Quantity to ship")


class CreateShipmentRequest(BaseModel):
    """Schema for creating a new shipment."""
    shipment_date: Optional[date] = Field(None, description="Shipment date (defaults to today)")
    carrier: Optional[str] = Field(None, max_length=100, description="Carrier name")
    tracking_number: Optional[str] = Field(None, max_length=100, description="Tracking number")
    items: List[ShipmentItemCreate] = Field(..., min_length=1, description="Items to ship")


class ShipmentItemResponse(BaseModel):
    """Response schema for shipment item."""
    id: str
    sales_order_item_id: str
    description: str
    quantity_shipped: float


class ShipmentDetail(BaseModel):
    """Full detail schema for shipment."""
    id: str
    shipment_number: str
    shipment_date: str
    carrier: Optional[str] = None
    tracking_number: Optional[str] = None
    status: str
    items: List[ShipmentItemResponse] = []
    created_at: str
    shipped_at: Optional[str] = None
    delivered_at: Optional[str] = None


# ============================================================================
# SALES ORDER REQUEST SCHEMAS
# ============================================================================

class CreateSalesOrderRequest(BaseModel):
    """Schema for creating a new sales order."""
    order_number: Optional[str] = None  # opsional; kosong -> auto-generate (unik/tenant)
    order_title: Optional[str] = None  # V359: judul order; server memangkas + HURUF BESAR, maks 60
    order_date: date = Field(..., description="Order date")
    expected_ship_date: Optional[date] = Field(None, description="Expected shipping date")
    customer_id: str = Field(..., description="Customer UUID")
    customer_name: str = Field(..., min_length=1, max_length=255, description="Customer name")
    quote_id: Optional[str] = Field(None, description="Reference to quote if converted")
    reference: Optional[str] = Field(None, max_length=100, description="External reference")
    shipping_address: Optional[str] = Field(None, description="Shipping address")
    shipping_method: Optional[str] = Field(None, max_length=100, description="Shipping method")
    shipping_amount: int = Field(0, ge=0, description="Shipping cost")
    # V290: kosong = ikut kode pajak barang; NONE = ongkir tanpa PPN.
    shipping_tax_code_id: Optional[str] = None
    discount_amount: int = Field(0, ge=0, description="Order discount")
    # Diskon dokumen dalam PERSEN dari neto baris (server menghitung nominalnya; pola Faktur/Penawaran). Persen + nominal sekaligus = 422 DISKON_GANDA.
    discount_percent: Optional[Decimal] = Field(None, ge=0, le=100)
    notes: Optional[str] = Field(None, description="Notes to customer")
    internal_notes: Optional[str] = Field(None, description="Internal notes")
    # Syarat DP boleh diisi SEJAK PEMBUATAN. Sebelum ini ketiganya hanya ada di
    # UpdateSalesOrderRequest, sehingga form "buat SO" yang mengetikkan DP
    # mengirimkannya, Pydantic MENGABAIKANNYA diam-diam (kunci tak dikenal),
    # server membalas 201, dan SO lahir dengan dp_percent/dp_amount NULL —
    # kegagalan yang menyamar jadi keberhasilan. Terukur: SO-2609-0023 dp NULL.
    #
    # Tipe dan semantiknya SENGAJA dicerminkan PERSIS dari PATCH (`Optional`,
    # tanpa batas tambahan): kalau create lebih ketat daripada update, nilai
    # yang sah lewat satu pintu jadi ditolak di pintu lain, dan itu kelas bug
    # baru. Validasi yang lebih keras (mis. percent 0-100, dp_amount <= total)
    # harus dipasang di KEDUA pintu sekaligus, sebagai tiket tersendiri.
    dp_percent: Optional[Decimal] = None
    dp_amount: Optional[Decimal] = None
    payment_terms: Optional[str] = None
    # Rekening tujuan cetak, boleh diisi SEJAK PEMBUATAN. Sebelumnya ketiganya
    # HANYA ada di UpdateSalesOrderRequest, jadi form "buat SO" yang mengisi
    # rekening mengirimkannya dan Pydantic MEMBUANGNYA diam-diam (kunci tak
    # dikenal, tanpa galat) -- pengguna dapat 201 lalu kolomnya NULL. Ini
    # pengulangan persis pola dp_* (85b50523).
    #
    # HANYA instruksi "bayar ke mana" untuk dokumen cetak: NOL dampak jurnal,
    # dan sengaja TEKS bukan FK ke bank_accounts (cermin quotes/faktur/proforma).
    # TANPA max_length: kolomnya `text` dan PATCH juga tak membatasi -- memberi
    # batas di sini akan membuat CREATE lebih ketat daripada UPDATE, sehingga
    # nilai yang diterima PATCH ditolak 422 saat create.
    payment_bank_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_account_holder: Optional[str] = None
    items: List[SalesOrderItemCreate] = Field(..., min_length=1, description="Order line items")

    @field_validator('customer_name')
    @classmethod
    def validate_customer_name(cls, v):
        if not v or not v.strip():
            raise ValueError('Nama pelanggan wajib diisi.')
        return v.strip()

    # Cermin f1ce3564: "" dari form dinormalisasi ke NULL, supaya create tidak
    # menanam string kosong yang persis baru dibersihkan di jalur PATCH.
    # String kosong lolos penjaga `{% if %}` di template PDF (mencetak blok
    # hampa) dan membuat "sudah diisi" tak bisa dibedakan dari "belum diisi".
    @field_validator(
        "reference",
        "payment_terms",
        "payment_bank_name",
        "payment_account_number",
        "payment_account_holder",
    )
    @classmethod
    def _kosongkan_teks_so_create(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v or None

class UpdateSalesOrderRequest(BaseModel):
    """Schema for updating an existing sales order (draft only)."""
    order_number: Optional[str] = None  # edit nomor hanya saat draft (unik/tenant)
    # V359: judul order -- boleh diubah di SEMUA status (label, bukan uang). Body HANYA {order_title} = jalur sendiri.
    order_title: Optional[str] = None
    order_date: Optional[date] = None
    expected_ship_date: Optional[date] = None
    customer_id: Optional[str] = None
    customer_name: Optional[str] = Field(None, max_length=255)
    reference: Optional[str] = Field(None, max_length=100)
    shipping_address: Optional[str] = None
    shipping_method: Optional[str] = Field(None, max_length=100)
    shipping_amount: Optional[int] = Field(None, ge=0)
    shipping_tax_code_id: Optional[str] = None
    discount_amount: Optional[int] = Field(None, ge=0)
    discount_percent: Optional[Decimal] = Field(None, ge=0, le=100)
    notes: Optional[str] = None
    internal_notes: Optional[str] = None
    # T199: syarat DP dapat diubah di SO draft (butir 2.3).
    dp_percent: Optional[Decimal] = None
    dp_amount: Optional[Decimal] = None
    payment_terms: Optional[str] = None
    payment_bank_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_account_holder: Optional[str] = None
    items: Optional[List[SalesOrderItemUpdate]] = None

    # SEMANTIK PENGOSONGAN (cermin faktur fd5a9dc5).
    # "" dari form dinormalisasi ke NULL supaya DB tidak menyimpan string
    # kosong: string kosong lolos penjaga `{% if %}` di template PDF dan
    # mencetak blok yang isinya hampa, dan ia juga membuat "sudah diisi" vs
    # "belum diisi" tak bisa dibedakan di layar.
    @field_validator(
        "reference",
        "payment_terms",
        "payment_bank_name",
        "payment_account_number",
        "payment_account_holder",
    )
    @classmethod
    def _kosongkan_teks_so(cls, v):
        if v is None:
            return None
        v = v.strip()
        return v or None

class CloseSalesOrderRequest(BaseModel):
    """Unit 7: menutup SO yang BELUM terfakturkan penuh (pelanggan membatalkan sisanya)
    WAJIB beralasan; alasan dicatat di audit_logs."""
    reason: Optional[str] = Field(None, max_length=500, description="Alasan menutup SO yang belum terfakturkan penuh")


class CancelSalesOrderRequest(BaseModel):
    """Schema for cancelling a sales order."""
    reason: Optional[str] = Field(None, max_length=500, description="Cancellation reason")


class ConvertToInvoiceRequest(BaseModel):
    """Schema for converting sales order to invoice."""
    invoice_date: Optional[date] = Field(None, description="Invoice date (defaults to today)")
    due_date: Optional[date] = Field(None, description="Invoice due date")
    items: Optional[List[Dict[str, Any]]] = Field(None, description="Specific items {so_item_id, quantity}")
    # B2 (2026-06-19): allow caller to reach canonical PSAK-72 defer path.
    # Null -> post-time fallback (tenant_config revenue_recognition_policy -> invoice).
    recognize_at: Optional[Literal['invoice', 'delivery']] = Field(
        None, description="Revenue recognition timing override; null=tenant default"
    )
    warehouse_id: Optional[str] = Field(
        None, description="Header warehouse for the created invoice (uuid)"
    )
    # Rekening tujuan cetak (tiket MASTER). Bila diisi, MENANG atas nilai
    # warisan dari dokumen sumber; bila absen/null, faktur mewarisi sumbernya.
    payment_bank_name: Optional[str] = Field(None, max_length=100)
    payment_account_number: Optional[str] = Field(None, max_length=50)
    payment_account_holder: Optional[str] = Field(None, max_length=100)
    # 27 Sep 2026 (CW "Buat faktur"): buat + TERBITKAN dalam SATU transaksi (gagal = tak ada yang tercipta,
    # tak ada draf yatim). Tanpa `post` = perilaku lama (draf). apply_deposits/skip_deposit_ids = arti yang
    # sama dengan POST /sales-invoices/{id}/post.
    post: bool = False
    apply_deposits: bool = True
    skip_deposit_ids: List[str] = Field(default_factory=list)
    # WORKSPACE 27 Sep: catatan faktur (dulu medan ekstra dibuang diam-diam) + kunci idempotensi per pembukaan
    # halaman (pola uang muka; header X-Idempotency-Key = cadangan). Pratinjau MENGABAIKAN kunci (nol tulisan).
    notes: Optional[str] = Field(None, max_length=2000)
    idempotency_key: Optional[str] = Field(None, max_length=200)



# ============================================================================
# SALES ORDER RESPONSE SCHEMAS
# ============================================================================

class SalesOrderListItem(BaseModel):
    """Summary schema for sales order list."""
    id: str
    order_number: str
    order_code: Optional[str] = None  # V359 kode order produksi (server menerbitkan)
    order_title: Optional[str] = None  # V359 judul order (HURUF BESAR)
    order_code_label: str = "Kode order"  # label tenant (sama untuk semua baris)
    order_title_label: str = "Judul order"  # V390: label judul setelan tenant (mis. "Judul SPK")
    order_date: str
    expected_ship_date: Optional[str] = None
    customer_id: str
    customer_name: str
    subtotal: float
    discount_amount: float
    tax_amount: float
    shipping_amount: float
    total_amount: float
    status: str
    shipped_qty: float = 0
    invoiced_qty: float = 0
    # Q-016 (a): penanda faktur DRAF (status SO tetap; sumber = tautan per baris seperti quantity_invoiced)
    has_draft_invoice: bool = False
    draft_invoice_count: int = 0
    posted_invoiced_qty: float = 0
    # P1 SO-dokumen (1 Okt 2026): dihitung server (services/so_posisi), zona tenant. Tak mengubah filter/urut/kartu.
    position_text: Optional[str] = None
    # 7 Okt 2026: "Sisa" = total - tertutup (journal-derived; null utk draf/batal) + fase lokasi (Tersedia / Dikirim ke)
    outstanding_amount: Optional[float] = None
    fase_lokasi: Optional[str] = None
    fase_gudang_id: Optional[str] = None
    fase_gudang_nama: Optional[str] = None
    position_muted: bool = False
    ship_text: Optional[str] = None
    ship_style: Optional[Literal["normal", "muted", "strong"]] = None
    doc_count: int = 0
    # 16 Okt 2026 (LISTPAGE-DATA): satu per dokumen, urut Penawaran·Proforma·Kwitansi·Surat jalan·Faktur
    # (so_posisi.dokumen_so; doc_count == len). type = kind panel /documents.
    documents: List[Dict[str, str]] = []
    # hari kalender ke tanggal kirim (zona tenant; <0 telat) dari fakta YANG SAMA dgn ship_text (so_posisi.kirim_hari);
    # null bila kirim tertutup atau tanpa tanggal. FE hanya memformat.
    kirim_hari: Optional[int] = None
    kirim_terbuka: bool = False
    # 16 Okt 2026 (KEADAAN-LIST, so_posisi.kirim_keadaan): telat | hari_ini | akan | selesai (tanggal redup) | tanpa ("—"); selalu terisi.
    kirim_keadaan: Literal["telat", "hari_ini", "akan", "selesai", "tanpa"] = "tanpa"
    # 14 Okt 2026 (AKSI-SO): aksi PALING MENDESAK (services/so_aksi.AKSI) atau null (arsip / tanpa aksi)
    aksi: Optional[str] = None
    # 21 Okt 2026 (MASTER, audit pill): SEMUA kunci aksi yang berlaku (urut so_aksi.AKSI; aksi = aksi_semua[0]).
    # ?aksi=<k> = KEANGGOTAAN k dalam daftar ini; FE: chip k aktif -> pill baris = k, tanpa filter -> aksi (utama).
    aksi_semua: List[str] = []
    # BELUM-DIFAKTUR (24 Okt 2026): so_aksi.angka_belum_difaktur (Q-011 turunan jurnal); BUKAN piutang. 0 untuk SO tak berjalan.
    nilai_belum_difaktur: float = 0
    dp_belum_dipakai: float = 0
    sisa_belum_difaktur: float = 0
    created_at: str


class SalesOrderDepositSummary(BaseModel):
    """Linked customer deposit summary for a sales order (G2). 28 Sep 2026: + tanggal/metode/rekening + atribusi
    proforma (services.proforma_atribusi — sumber yang sama dengan plafon tagihan)."""
    id: str
    deposit_number: str
    amount: Decimal
    status: str
    status_detail: Optional[str] = None  # turunan tampilan (services/status_uang_muka), 5 Okt: tanpa ini DIBUANG model
    deposit_date: Optional[str] = None
    payment_method: Optional[str] = None
    account_name: Optional[str] = None        # format blok bayar PDF: 'BCA 123 a.n. <pemilik>' / nama kas
    proforma_id: Optional[str] = None         # tautan LANGSUNG uang muka -> proforma
    attributed_proforma_id: Optional[str] = None      # tautan ATAU hasil pencocokan; null = di luar tagihan
    attributed_proforma_number: Optional[str] = None
    attribution: Optional[str] = None         # "tautan" | "cocok" | null


class SalesOrderDetail(BaseModel):
    """Full detail schema for single sales order."""
    id: str
    order_number: str
    # V359 kode order: kunci SELALU ada (null bila kosong) -- FE memakai keberadaan kunci sebagai tanda BE baru.
    order_code: Optional[str] = None
    order_title: Optional[str] = None
    order_code_source: Optional[str] = None
    order_code_can_override: bool = False  # keputusan SERVER: allow_override tenant DAN peran OWNER/ADMIN
    order_code_label: str = "Kode order"  # label tenant (setelan) -- "No. Job" / "Kode Proyek" / ...
    # 7 Okt 2026: fase lokasi (null = belum ada)
    fase_lokasi: Optional[str] = None
    fase_gudang_id: Optional[str] = None
    fase_gudang_nama: Optional[str] = None
    fase_at: Optional[str] = None
    order_title_label: str = "Judul order"  # V390: label judul setelan tenant (mis. "Judul SPK")
    # detailpage (17 Okt 2026): SAMA dengan baris daftar (so_posisi.fakta_daftar; zona tenant). FE hanya memformat.
    position_text: Optional[str] = None
    ship_text: Optional[str] = None
    kirim_hari: Optional[int] = None
    kirim_terbuka: bool = False
    kirim_keadaan: Literal["telat", "hari_ini", "akan", "selesai", "tanpa"] = "tanpa"
    # 21 Okt 2026 (paritas detail == baris): aksi utama + semua kunci, dari so_aksi.fakta YANG SAMA dgn daftar
    aksi: Optional[str] = None
    aksi_semua: List[str] = []
    # gelombang 3 J1a (9 Nov 2026): kelayakan aksi tulis detail = penentu tulisnya (routers/sales_orders.aksi_tersedia_so)
    aksi_tersedia: AksiTersediaPeta = {}
    # BELUM-DIFAKTUR (24 Okt 2026): so_aksi.angka_belum_difaktur (Q-011 turunan jurnal); BUKAN piutang. 0 untuk SO tak berjalan.
    nilai_belum_difaktur: float = 0
    dp_belum_dipakai: float = 0
    sisa_belum_difaktur: float = 0
    order_date: str
    expected_ship_date: Optional[str] = None
    customer_id: str
    customer_name: str
    quote_id: Optional[str] = None
    quote_number: Optional[str] = None  # G4: human-readable quote ref
    reference: Optional[str] = None
    shipping_address: Optional[str] = None
    shipping_method: Optional[str] = None
    subtotal: float  # NETO setelah diskon baris (beda dengan faktur: bruto)
    discount_amount: float  # 3e: float, bukan int -- int() menolak/memotong sen
    tax_amount: float
    line_tax_amount: float = 0  # 3e: tax_amount - shipping_tax_amount, sama dengan /calculate
    shipping_amount: float
    shipping_tax_code_id: Optional[str] = None  # pilihan EKSPLISIT (null = ikut kode barang)
    shipping_tax_code_id_effective: Optional[str] = None  # kode yang benar-benar dipakai
    shipping_tax_rate: float = 0
    shipping_dpp: float = 0
    shipping_tax_amount: float = 0
    total_amount: float
    status: str
    shipped_qty: float = 0
    fulfilled_qty_unlinked: float = 0  # terkirim dari baris faktur TANPA tautan baris SO
    invoiced_qty: float = 0
    # Q-016 (a): penanda faktur DRAF (status SO tetap; sumber = tautan per baris seperti quantity_invoiced)
    has_draft_invoice: bool = False
    draft_invoice_count: int = 0
    posted_invoiced_qty: float = 0
    notes: Optional[str] = None
    internal_notes: Optional[str] = None
    # T199: syarat DP dibawa dari Penawaran (V224). Aditif + opsional:
    # SO lama tanpa DP tetap valid dengan seluruh field ini None.
    # WAJIB float, BUKAN Decimal: pydantic v2 menyerialkan Decimal sebagai
    # STRING ("60.00", bahkan "3E+4") -> matematika di FE rusak.
    # Aturan repo: REQUEST boleh Decimal, RESPONSE tetap float.
    dp_percent: Optional[float] = None
    dp_amount: Optional[float] = None
    # V349: 'percent' = nominal dihitung server dari persen (ikut total), 'manual' = diketik (terkunci), None = lama
    dp_amount_source: Optional[str] = None
    payment_terms: Optional[str] = None
    payment_bank_name: Optional[str] = None
    payment_account_number: Optional[str] = None
    payment_account_holder: Optional[str] = None
    total_dasar: List[Dict[str, Any]] = []  # BUG-095: [{qty, satuan}] per satuan dasar
    items: List[SalesOrderItemResponse] = []
    shipments: List[ShipmentDetail] = []
    invoices: List[Dict[str, Any]] = []  # List of related invoices
    deposits: List[SalesOrderDepositSummary] = []  # G2: linked customer deposits
    # Q-011: ringkasan pembayaran TURUNAN JURNAL (services/proforma_terbayar.ringkasan_pembayaran_so)
    payment_summary: Optional[Dict[str, float]] = None
    created_at: str
    updated_at: str
    created_by: Optional[str] = None
    confirmed_at: Optional[str] = None
    confirmed_by: Optional[str] = None
    # F3: termin TERURAI (NET <n> SO -> termin pelanggan -> 0) = bawaan jatuh tempo faktur dari SO ini
    # V315: 'auto' (selesai otomatis: tertagih penuh + stok terkirim + pendapatan diakui; dibuka kembali bila
    # faktur/Surat Jalan dibatalkan) | 'manual' (/close, terminal) | null (belum selesai)
    completed_source: Optional[str] = None
    payment_terms_days: Optional[int] = None
    payment_terms_source: Optional[str] = None  # so_terms | customer_terms | default


class SalesOrderListResponse(BaseModel):
    """Response for sales order list endpoint."""
    items: List[SalesOrderListItem]
    total: int
    has_more: bool = False
    # 16 Okt 2026 (LISTPAGE-DATA): hanya bila ?with_totals=true; atas SEMUA hasil filter (so_posisi.jumlah_daftar)
    sum_total: Optional[float] = None
    sum_sisa: Optional[float] = None


class SalesOrderDetailResponse(BaseModel):
    """Response for sales order detail endpoint."""
    success: bool
    data: SalesOrderDetail


class SalesOrderResponse(BaseModel):
    """Generic sales order operation response."""
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class SalesOrderSummary(BaseModel):
    """Sales order statistics summary."""
    total_orders: int
    draft_count: int
    confirmed_count: int
    partial_shipped_count: int
    shipped_count: int
    partial_invoiced_count: int
    invoiced_count: int
    completed_count: int
    cancelled_count: int
    total_value: int
    # DEFINISI (Q-012, 25 Sep 2026) — pending_invoice_value BERBASIS STATUS SO, bukan keadaan nyata:
    # MENUNGGU KIRIM NYATA (27 Sep 2026): Σ nilai sisa (NETO) baris PERLU DIKIRIM
    # (COALESCE(perlu_kirim, track_inventory, false)) yang qty-nya belum habis dikirim Surat Jalan aktif,
    # SO selain draft/cancelled/completed. Bukan lagi status SO -> tenant serba non-stok = 0.
    pending_shipment_value: float
    pending_shipment_count: int = 0  # SO yang punya >=1 baris itu (pakai INI untuk "N pesanan", bukan confirmed+partial)
    pending_invoice_value: int  # Σ total SO berstatus shipped/partial_invoiced — BUKAN "belum ditagih"
    # Belum ditagih NYATA: Σ (total SO − tagihan berjurnal) SO selain draft/cancelled/completed;
    # faktur DRAF dihitung belum ditagih. = GET /api/sales-orders/aggregate?q=uninvoiced -> data.total
    uninvoiced_value: float
    uninvoiced_count: int  # jumlah SO dengan sisa belum ditagih > 0 (= aggregate?q=uninvoiced -> data.count)
    # Belum dikirim NYATA (26 Sep): Σ per baris (qty - terkirim Surat Jalan) x line_total/qty, SO selain
    # draft/cancelled/completed; NETO sebelum pajak, tanpa diskon header/ongkir. Definisi = detail unfulfilled_value.
    unshipped_value: float = 0
    unshipped_count: int = 0
    fulfillment_count: int = 0  # Surat Jalan aktif tenant; 0 = pengiriman tak dicatat -> unshipped_value tak bermakna
    tersedia_count: int = 0  # 7 Okt 2026: SO fase "Tersedia" yang berjalan (= ?tugas=tersedia, so_agregat.PREDIKAT_TERSEDIA)
    # 14 Okt 2026 (AKSI-SO): pill aksi = ?aksi=<kunci> (services/so_aksi, satu sumber); _value = Σ total_amount SO
    telat_kirim_count: int = 0
    telat_kirim_value: float = 0
    perlu_dikonfirmasi_count: int = 0
    perlu_dikonfirmasi_value: float = 0
    perlu_dikirim_count: int = 0
    perlu_dikirim_value: float = 0
    perlu_ditagih_count: int = 0
    perlu_ditagih_value: float = 0
    # AKSI-SO-2 (14 Okt 2026): menunggu_dp (Posisi Menunggu DP) + siap_diserahkan (fase tersedia, eksklusif dari perlu_dikirim)
    # MENUNGGU-PEMBAYARAN (23 Okt 2026): Σ sisa proforma terbit belum lunas apa pun jenisnya; menunggu_dp_* = ALIAS USANG (nilai sama)
    menunggu_pembayaran_count: int = 0
    menunggu_pembayaran_value: float = 0
    menunggu_dp_count: int = 0
    menunggu_dp_value: float = 0  # USANG: == menunggu_pembayaran_* sampai FE pindah
    perlu_minta_dp_count: int = 0
    perlu_minta_dp_value: float = 0  # Σ DP syarat SO (dp_amount, atau dp_percent x total)
    siap_diserahkan_count: int = 0
    siap_diserahkan_value: float = 0
    # BELUM-DIFAKTUR (24 Okt 2026, kartu pemilik "BELUM DIFAKTUR"): ?aksi=belum_difaktur; _value = Σ sisa SESUDAH DP belum dipakai;
    # total medan atas SO yang SAMA (detail/kontrak; dp tak tampil di kartu). Hormati ?search= seperti kunci pill lain.
    belum_difaktur_count: int = 0
    belum_difaktur_value: float = 0
    nilai_belum_difaktur: float = 0
    dp_belum_dipakai: float = 0
    sisa_belum_difaktur: float = 0


class SalesOrderSummaryResponse(BaseModel):
    """Response for sales order summary endpoint."""
    success: bool
    data: SalesOrderSummary


class PendingOrderItem(BaseModel):
    """Order pending action."""
    id: str
    order_number: str
    customer_name: str
    order_date: str
    total_amount: float
    status: str
    pending_qty: float  # quantity - shipped or quantity - invoiced
    pending_action: str  # 'shipment' or 'invoice'


class PendingOrdersResponse(BaseModel):
    """Response for pending orders endpoint."""
    success: bool
    data: List[PendingOrderItem]
    total: int

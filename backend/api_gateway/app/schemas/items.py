"""
Pydantic schemas for Items (Master Data) module.

This module defines request and response models for the /api/items endpoints.
Items are the master data for goods and services used in transactions.
"""

from decimal import Decimal
from pydantic import AliasChoices, BaseModel, BeforeValidator, Field, PrivateAttr, field_validator, model_validator
from typing import Annotated, Optional, List, Literal, Dict, Any

from ..services.satuan_dasar import faktor_sah as _faktor_sah
from uuid import UUID
from datetime import datetime


# =============================================================================
# CONSTANTS
# =============================================================================

DEFAULT_UNITS = [
    'Pcs', 'Box', 'Karton', 'Lusin', 'Pack', 'Strip', 'Tablet',
    'Kg', 'Gram', 'Liter', 'Ml', 'Dus', 'Unit', 'Set'
]

SALES_ACCOUNTS = [
    'Sales', 'General Income', 'Interest Income', 'Late Fee Income',
    'Other Charges', 'Discount', 'Shipping Charge'
]

PURCHASE_ACCOUNTS = [
    'Cost of Goods Sold', 'Advertising And Marketing', 'Automobile Expense',
    'Bank Fees and Charges', 'Consultant Expense', 'IT and Internet Expenses',
    'Office Supplies', 'Rent Expense', 'Salaries and Employee Wages',
    'Travel Expense'
]

TAX_CODES = ['', 'PPN_11', 'PPN_12', 'PPH_23_2', 'PPH_23_15']


# =============================================================================
# REQUEST MODELS - Unit Conversion
# =============================================================================

FaktorKonversi = Annotated[Decimal, BeforeValidator(_faktor_sah)]  # SATU validator dgn units.set_conversion (putusan pemilik 5 Nov)


class UnitConversionInput(BaseModel):
    """Input for a unit conversion entry."""
    conversion_unit: str = Field(..., min_length=1, max_length=50, description="Larger unit: dus, karton, pack")
    conversion_factor: FaktorKonversi = Field(..., description="How many base units per conversion unit (desimal, maks 6)")
    purchase_price: Optional[float] = Field(None, ge=0, description="Purchase price for this unit")
    sales_price: Optional[float] = Field(None, ge=0, description="Sales price for this unit")


class StokAwalBaris(BaseModel):
    """FORM BARANG CW (putusan pemilik 14 Nov; ikut Accurate 'Saldo Awal' per gudang): satu baris stok awal = gudang + jumlah + satuan + harga per satuan itu.
    Dikonversi ke satuan dasar oleh server (konversi yang dikirim bersama barang); tanggal = opening_stock_date (bawaan: tanggal mulai data)."""
    warehouse_id: str = Field(..., min_length=1, description="Gudang stok awal")
    quantity: Decimal = Field(..., gt=0, description="Jumlah dalam satuan `unit`")
    unit: Optional[str] = Field(None, max_length=50, description="Satuan jumlah (kosong = satuan dasar)")
    unit_cost: Optional[Decimal] = Field(None, ge=0, description="Harga pokok per satuan `unit` (kosong = opening_stock_rate / harga beli)")


class UnitConversionUpdate(BaseModel):
    """Input for updating a unit conversion entry."""
    id: Optional[UUID] = None  # If provided, update existing; otherwise create new
    conversion_unit: str = Field(..., min_length=1, max_length=50)
    conversion_factor: FaktorKonversi
    purchase_price: Optional[float] = Field(None, ge=0)
    sales_price: Optional[float] = Field(None, ge=0)
    is_active: bool = True


# =============================================================================
# REQUEST MODELS - Create/Update Item
# =============================================================================

# W-20261013-ITEMFIELD: field yang dikirim form klasik tetapi TAK diterapkan jalur jual/beli mana pun (nol pembaca BE).
# Diterima hanya bila kosong/false/null; berisi -> 422 FIELD_BELUM_DIDUKUNG di router (bukan disimpan = janji palsu).
FIELD_ITEM_BELUM_DIDUKUNG = ("price_levels", "quantity_pricing", "quantity_pricing_enabled", "default_bin_id", "is_matrix_parent")


class _BadanItem(BaseModel):
    """Bagian bersama POST/PUT /api/items: id pajak, field belum didukung, dan catatan kunci tak dikenal.

    Kunci tak dikenal TIDAK ditolak (pemanggil chat membangun badan dari LLM; daftar pemanggil tak terbukti lengkap) --
    dicatat di `kunci_asing` agar router menulis WARNING. 422 untuk kunci asing = unit tersendiri sesudah log bersih."""
    sales_tax_id: Optional[UUID] = Field(None, description="tax_codes.id pajak penjualan (otoritas; nama diisi server)")
    purchase_tax_id: Optional[UUID] = Field(None, description="tax_codes.id pajak pembelian (otoritas; nama diisi server)")
    price_levels: Optional[Any] = None
    quantity_pricing: Optional[Any] = None
    quantity_pricing_enabled: Optional[bool] = None
    default_bin_id: Optional[str] = None
    is_matrix_parent: Optional[bool] = None
    # V517 (flag gelap dimensi_barang_v1): dimensi/berat + minimal kuantitas jual/beli per transaksi (SATUAN DASAR; hanya peringatan)
    weight: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=3)
    weight_unit: Optional[Literal['g', 'kg']] = None
    length: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=3)
    width: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=3)
    height: Optional[Decimal] = Field(None, ge=0, max_digits=14, decimal_places=3)
    dimension_unit: Optional[Literal['cm', 'm']] = None
    min_qty_jual: Optional[Decimal] = Field(None, gt=0, max_digits=18, decimal_places=4)
    min_qty_beli: Optional[Decimal] = Field(None, gt=0, max_digits=18, decimal_places=4)
    _kunci_asing: List[str] = PrivateAttr(default_factory=list)

    @field_validator('merek', check_fields=False)
    @classmethod
    def _pangkas_merek(cls, v):
        """BUG-260/V502: merek dipangkas; kosong/spasi = tanpa merek (None). SATU penentu untuk POST dan ubah (field ada di keduanya)."""
        v = (v or "").strip()
        return v or None

    @model_validator(mode="wrap")
    @classmethod
    def _catat_kunci_asing(cls, data, handler):
        m = handler(data)
        if isinstance(data, dict):
            dikenal = set()
            for nama, f in cls.model_fields.items():
                dikenal.add(nama)
                if isinstance(f.validation_alias, AliasChoices):
                    dikenal.update(a for a in f.validation_alias.choices if isinstance(a, str))
                elif isinstance(f.validation_alias, str):
                    dikenal.add(f.validation_alias)
            m._kunci_asing = sorted(k for k in data if k not in dikenal)
        return m

    @property
    def kunci_asing(self) -> List[str]:
        return list(self._kunci_asing)

    def field_belum_didukung(self) -> Optional[str]:
        """Nama field belum didukung pertama yang BERISI, atau None."""
        for k in FIELD_ITEM_BELUM_DIDUKUNG:
            if getattr(self, k) not in (None, False, "", [], {}):
                return k
        return None


class CreateItemRequest(_BadanItem):
    """Request body for creating a new item."""
    name: str = Field(..., min_length=1, max_length=100, description="Item name")
    item_type: Literal['goods', 'service', 'non_inventory'] = Field('goods', description="Type of item")
    track_inventory: bool = Field(True, description="Whether to track stock levels (goods only)")
    # V318 (27 Sep 2026): barang NON-STOK yang tetap dikirim lewat Surat Jalan (pola NetSuite "Can be Fulfilled").
    # Jasa tak pernah bisa dikirim (422). Berlaku untuk dokumen BARU (snapshot per baris), bukan dokumen lama.
    bisa_dikirim: bool = Field(False, description="Barang non-stok yang dikirim lewat Surat Jalan (tanpa jurnal/stok)")
    base_unit: str = Field(..., min_length=1, max_length=50, description="Base unit of measure")
    barcode: Optional[str] = Field(None, max_length=100, description="Product barcode")
    kategori: Optional[str] = Field(None, max_length=100, description="Category")
    merek: Optional[str] = Field(None, max_length=100, description="Merek (teks bebas, dipangkas; kosong = tanpa merek)")
    # Chat create_item mengirim `description` (FieldSpec) -- dulu dibuang diam.
    deskripsi: Optional[str] = Field(None, validation_alias=AliasChoices("deskripsi", "description"), description="Description")
    is_returnable: bool = Field(True, description="Whether item can be returned (goods only)")

    # Accounts
    sales_account: str = Field('Sales', max_length=100, description="Default sales account")
    purchase_account: str = Field('Cost of Goods Sold', max_length=100, description="Default purchase account")
    sales_tax: Optional[str] = Field(None, max_length=50, description="Default sales tax code")
    purchase_tax: Optional[str] = Field(None, max_length=50, description="Default purchase tax code")

    # Base pricing
    sales_price: Optional[float] = Field(None, ge=0, description="Default sales price (base unit)")
    purchase_price: Optional[float] = Field(None, ge=0, description="Default purchase price (base unit)")

    # Image
    image_url: Optional[str] = Field(None, description="Primary product image URL")

    # Reorder & Vendor
    reorder_level: Optional[float] = Field(None, ge=0, description="Reorder point (stock level trigger)")
    preferred_vendor_id: Optional[str] = Field(None, description="Preferred vendor UUID")

    # Account IDs (CoA references)
    sales_account_id: Optional[str] = Field(None, description="Sales account UUID from CoA")
    purchase_account_id: Optional[str] = Field(None, description="Purchase/COGS account UUID from CoA")

    # Item Code/SKU (like QB Name/Number, Xero Code, Zoho SKU)
    item_code: Optional[str] = Field(None, max_length=50, description="Item code/SKU for inventory")
    sku: Optional[str] = Field(None, max_length=50, description="Stock Keeping Unit")

    # Additional Account IDs (CoA references for proper accounting)
    inventory_account_id: Optional[str] = Field(None, description="Inventory asset account UUID from CoA")
    cogs_account_id: Optional[str] = Field(None, description="Cost of Goods Sold account UUID from CoA")

    # Costing method
    costing_method: Literal["weighted_average", "fifo"] = Field("weighted_average", description="Metode biaya; fifo hanya bila flag fifo_v1 tenant nyala (services/barang_lacak)")

    # Opening Stock (for importing existing inventory)
    opening_stock: Optional[float] = Field(None, ge=0, description="Initial stock quantity")
    opening_stock_rate: Optional[float] = Field(None, ge=0, description="Cost per unit for opening stock")
    opening_stock_date: Optional[str] = Field(None, description="Date for opening stock (YYYY-MM-DD)")
    stok_awal: Optional[List[StokAwalBaris]] = Field(None, description="Form Barang CW: stok awal PER GUDANG (menggantikan opening_stock tunggal bila diisi)")

    # Usage flags
    for_sales: bool = Field(True, description="Whether item is available for sales")
    for_purchases: bool = Field(True, description="Whether item is available for purchases")

    # Warehouse
    warehouse_id: Optional[str] = Field(None, description="Default warehouse UUID")

    # Lot/Batch and Expiry tracking
    track_batches: bool = Field(False, description="Enable lot/batch tracking")
    track_serial: bool = Field(False, description="Lacak nomor seri (flag serial_v1, barang ber-stok)")
    track_expiry: bool = Field(False, description="Enable expiry date tracking")
    default_expiry_days: Optional[int] = Field(None, ge=1, description="Days before expiry to alert")

    # Unit conversions (goods only)
    conversions: List[UnitConversionInput] = Field(default_factory=list, description="Unit conversions")

    @field_validator('track_inventory')
    @classmethod
    def validate_track_inventory(cls, v, info):
        """Services cannot track inventory."""
        if info.data.get('item_type') == 'service' and v:
            return False
        return v

    @field_validator('bisa_dikirim')
    @classmethod
    def validate_bisa_dikirim(cls, v, info):
        """Jasa tak pernah dikirim (V318 CHECK chk_products_bisa_dikirim_bukan_jasa)."""
        if v and info.data.get('item_type') == 'service':
            raise ValueError("Jasa tidak bisa ditandai 'bisa dikirim'")
        return v

    @field_validator('is_returnable')
    @classmethod
    def validate_is_returnable(cls, v, info):
        """Services cannot be returned."""
        if info.data.get('item_type') == 'service' and v:
            return False
        return v

    @field_validator('conversions')
    @classmethod
    def validate_conversions(cls, v, info):
        """Services cannot have unit conversions."""
        if info.data.get('item_type') == 'service' and v:
            return []
        return v


class UpdateItemRequest(_BadanItem):
    """Request body for updating an existing item."""
    name: Optional[str] = Field(None, min_length=1, max_length=100)
    item_type: Optional[Literal['goods', 'service', 'non_inventory']] = None
    track_inventory: Optional[bool] = None
    bisa_dikirim: Optional[bool] = None
    base_unit: Optional[str] = Field(None, min_length=1, max_length=50)
    barcode: Optional[str] = Field(None, max_length=100)
    kategori: Optional[str] = Field(None, max_length=100)
    merek: Optional[str] = Field(None, max_length=100)  # BUG-260/V502; "" = hapus merek
    deskripsi: Optional[str] = Field(None, validation_alias=AliasChoices("deskripsi", "description"))
    is_returnable: Optional[bool] = None

    # Accounts (string names - legacy)
    sales_account: Optional[str] = Field(None, max_length=100)
    purchase_account: Optional[str] = Field(None, max_length=100)
    sales_tax: Optional[str] = Field(None, max_length=50)
    purchase_tax: Optional[str] = Field(None, max_length=50)

    # Account IDs (CoA references)
    sales_account_id: Optional[str] = None
    purchase_account_id: Optional[str] = None

    # Base pricing
    sales_price: Optional[float] = Field(None, ge=0)
    purchase_price: Optional[float] = Field(None, ge=0)

    # Image
    image_url: Optional[str] = None

    # Reorder & Vendor
    reorder_level: Optional[float] = Field(None, ge=0)
    preferred_vendor_id: Optional[str] = None

    # Item Code/SKU
    item_code: Optional[str] = Field(None, max_length=50)
    sku: Optional[str] = Field(None, max_length=50)

    # Additional Account IDs
    inventory_account_id: Optional[str] = None
    cogs_account_id: Optional[str] = None

    # Costing method
    costing_method: Optional[Literal["weighted_average", "fifo"]] = None   # dinilai services/barang_lacak (flag fifo_v1, terkunci sesudah ada riwayat stok)
    track_serial: Optional[bool] = None   # Lacak nomor seri (flag serial_v1); terkunci sesudah ada riwayat stok

    # Opening Stock
    opening_stock: Optional[float] = Field(None, ge=0)
    opening_stock_rate: Optional[float] = Field(None, ge=0)
    opening_stock_date: Optional[str] = None

    # Usage flags
    for_sales: Optional[bool] = None
    for_purchases: Optional[bool] = None

    # Warehouse
    warehouse_id: Optional[str] = None

    # Lot/Batch and Expiry tracking
    track_batches: Optional[bool] = None
    track_expiry: Optional[bool] = None
    default_expiry_days: Optional[int] = None

    # Unit conversions (replace all)
    conversions: Optional[List[UnitConversionUpdate]] = None


# =============================================================================
# REQUEST MODELS - Units
# =============================================================================

class CreateUnitRequest(BaseModel):
    """Request body for creating a custom unit."""
    name: str = Field(..., min_length=1, max_length=50, description="Unit name")
    abbreviation: Optional[str] = Field(None, max_length=20, description="Singkatan (bawaan = name)")


# =============================================================================
# RESPONSE MODELS - Unit Conversion
# =============================================================================

class UnitConversionResponse(BaseModel):
    """Unit conversion in item response."""
    id: UUID
    base_unit: str
    conversion_unit: str
    conversion_factor: float  # faktor desimal (5 Nov): bentuk baca tunggal satuan_dasar.faktor_json
    purchase_price: Optional[float] = None
    sales_price: Optional[float] = None
    is_active: bool = True
    terpakai: bool = False  # BUG-086: sudah dipakai transaksi -> faktor/satuan terkunci (409 KONVERSI_TERPAKAI); harga tetap boleh


# =============================================================================
# RESPONSE MODELS - Item
# =============================================================================

class ItemListConversion(BaseModel):
    """Unit conversion in list item response (simplified)."""
    conversion_unit: str
    conversion_factor: float
    purchase_price: Optional[float] = None
    sales_price: Optional[float] = None


class ItemListItem(BaseModel):
    """Item for list responses."""
    berat_text: Optional[str] = None   # V517 (flag dimensi_barang_v1)
    id: UUID
    name: str
    item_type: str
    track_inventory: bool
    bisa_dikirim: bool = False
    base_unit: str
    barcode: Optional[str] = None
    kategori: Optional[str] = None
    merek: Optional[str] = None  # BUG-260/V502
    deskripsi: Optional[str] = None
    is_returnable: bool
    track_batches: bool = False
    track_serial: bool = False   # lacak nomor seri (flag serial_v1)
    track_expiry: bool = False
    default_expiry_days: Optional[int] = None
    sales_price: Optional[float] = None
    purchase_price: Optional[float] = None
    image_url: Optional[str] = None
    reorder_level: Optional[float] = None
    reorder_point: Optional[int] = None
    vendor_name: Optional[str] = None
    sales_tax: Optional[str] = None
    purchase_tax: Optional[str] = None
    # Item Code/SKU
    item_code: Optional[str] = None
    sku: Optional[str] = None
    status: Optional[str] = "active"
    # Costing method
    costing_method: Optional[str] = None
    # Usage flags
    for_sales: bool = True
    for_purchases: bool = True
    # Stock info (only for track_inventory=true)
    current_stock: Optional[float] = None
    stock_value: Optional[float] = None
    low_stock: bool = False
    transaction_count: int = 0  # dulu dikirim router tapi tak dideklarasi -> dibuang diam (pola BUG-097)
    # Unit conversions
    conversions: List[ItemListConversion] = []
    satuan: List[dict] = []  # kamus satuan per barang untuk parser FE (satuan_dasar.satuan_barang); aditif
    created_at: datetime
    updated_at: datetime
    # Standar SO (7 Nov 2026): kunci aksi (urut desak), teks posisi server, bisa dijual (stok - dipesan SO terbuka)
    aksi_semua: List[str] = []
    keadaan: Optional[str] = None  # P3: aktif | nonaktif
    keadaan_text: Optional[str] = None
    position_text: Optional[str] = None
    position_text_ket: Optional[str] = None  # BUG-236: keterangan tanpa angka stok ("bisa dijual 160"); None bila tak ada
    bisa_dijual: Optional[Decimal] = None
    dipesan: Optional[Decimal] = None  # 1211j: Σ sisa qty SO terbuka (satuan dasar); bisa_dijual = stok - dipesan
    dipesan_text: Optional[str] = None  # "3 pcs"; None bila tak ada pesanan
    stok_fisik_text: Optional[str] = None  # BUG-260: "172 pcs"; None bila barang tak dilacak stoknya
    bisa_dijual_text: Optional[str] = None  # BUG-260: "160 pcs"; selalu terisi untuk barang ber-stok
    # U-V3 varian (DESAIN-varian, pola Accurate: daftar menampilkan varian, induk = pengelompok)
    is_matrix_parent: bool = False
    matrix_parent_id: Optional[str] = None
    nama_induk_text: Optional[str] = Field(None, description="nama barang induk bila baris ini varian")
    atribut_text: Optional[str] = Field(None, description="mis. 'M · Hitam' bila baris ini varian")


class ItemListResponse(BaseModel):
    """Response for list items endpoint."""
    success: bool = True
    items: List[ItemListItem]
    total: int
    has_more: bool
    sum_nilai_stok: Optional[Decimal] = None  # with_totals=true: Σ nilai stok (ledger) baris tersaring


class ItemDetailResponse(BaseModel):
    """Response for get item detail endpoint."""
    success: bool = True
    data: Dict[str, Any]


class CreateItemResponse(BaseModel):
    """Response for create item endpoint."""
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class UpdateItemResponse(BaseModel):
    """Response for update item endpoint."""
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


class DeleteItemResponse(BaseModel):
    """Response for delete item endpoint."""
    success: bool
    message: str


# =============================================================================
# RESPONSE MODELS - Units
# =============================================================================

class UnitListResponse(BaseModel):
    """Response for list units endpoint."""
    success: bool = True
    default_units: List[str] = Field(default_factory=lambda: DEFAULT_UNITS)
    custom_units: List[str] = Field(default_factory=list)


class CreateUnitResponse(BaseModel):
    """Response for create unit endpoint."""
    success: bool
    message: str
    unit: Optional[str] = None


# =============================================================================
# RESPONSE MODELS - Accounts & Tax
# =============================================================================

class AccountOption(BaseModel):
    """Account option for dropdowns."""
    value: str
    label: str
    type: str  # 'income', 'expense', 'cogs'


class TaxOption(BaseModel):
    """Tax option for dropdowns."""
    value: str
    label: str
    rate: float  # percentage


class AccountsResponse(BaseModel):
    """Response for list accounts endpoint."""
    success: bool = True
    sales_accounts: List[AccountOption]
    purchase_accounts: List[AccountOption]


class CoaAccountOption(BaseModel):
    """Account option from Chart of Accounts (CoA)."""
    id: str           # UUID as string
    code: str         # Account code (e.g., "4-10100")
    name: str         # Account name (e.g., "Penjualan")
    account_type: str # INCOME, EXPENSE, ASSET


class CoaAccountsResponse(BaseModel):
    """Response for CoA-based accounts endpoint."""
    success: bool = True
    accounts: List[CoaAccountOption]


class TaxOptionsResponse(BaseModel):
    """Response for list tax options endpoint."""
    success: bool = True
    goods_taxes: List[TaxOption]
    service_taxes: List[TaxOption]


# =============================================================================
# RESPONSE MODELS - Summary
# =============================================================================

class ItemsSummaryResponse(BaseModel):
    """Response for items summary endpoint."""
    success: bool = True
    data: Dict[str, Any]


class ItemsStatsStockResponse(BaseModel):
    """Stock breakdown in stats response."""
    inStock: int = 0
    lowStock: int = 0
    outOfStock: int = 0
    belowReorder: int = 0  # BUG-092: aktif, reorder_level > 0, stok <= reorder_level


class ItemsStatsResponse(BaseModel):
    """Response for items stats endpoint."""
    totalItems: int = 0
    totalGoods: int = 0
    totalServices: int = 0
    totalNonInventory: int = 0
    activeItems: int = 0
    inactiveItems: int = 0
    stock: ItemsStatsStockResponse = Field(default_factory=ItemsStatsStockResponse)
    inventoryValue: Decimal = Decimal("0.00")  # BUG-034: Σ nilai persediaan ledger (barang ber-stok)


# =============================================================================
# RESPONSE MODELS - Related Documents (Tab Terkait)
# =============================================================================

class RelatedDocument(BaseModel):
    """A document related to this item (invoice, bill, PO)."""
    id: str
    document_type: str  # 'invoice', 'bill', 'purchase_order'
    document_number: Optional[str] = None
    date: Optional[str] = None
    counterparty: Optional[str] = None  # customer or vendor name
    qty: Optional[float] = None
    unit_price: Optional[float] = None
    total: Optional[float] = None
    status: Optional[str] = None


class ItemRelatedResponse(BaseModel):
    """Response for item related documents endpoint."""
    success: bool = True
    invoices: List[RelatedDocument] = []
    bills: List[RelatedDocument] = []
    purchase_orders: List[RelatedDocument] = []


# =============================================================================
# REQUEST/RESPONSE - Categories
# =============================================================================

class CreateCategoryRequest(BaseModel):
    """Request to create a new category."""
    name: str = Field(..., min_length=1, max_length=100, description="Category name")
    parent_id: Optional[UUID] = Field(None, description="K-4: induk (sub kategori satu tingkat); kosong = tingkat atas")


class CreateCategoryResponse(BaseModel):
    """Response for create category."""
    success: bool = True
    message: str = ""
    category: str = ""
    id: Optional[str] = None      # K-3b: id kategori baru (FE langsung ke detail)
    data: Optional[dict] = None   # K-3b: baris daftar kategori baru (bentuk KD.baris)


class CategoryListResponse(BaseModel):
    """Response for list categories."""
    success: bool = True
    categories: List[str] = []


# =============================================================================
# RESPONSE MODELS - Activity Log
# =============================================================================

class ItemActivity(BaseModel):
    id: str
    type: str
    description: str
    actor_name: Optional[str] = None
    timestamp: str
    details: Optional[str] = None

class ItemActivityResponse(BaseModel):
    success: bool
    activities: List[ItemActivity]
    total: int
    has_more: bool

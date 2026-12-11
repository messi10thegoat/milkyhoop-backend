"""
Bills Router - Faktur Pembelian (Purchase Invoice) Management

Endpoints for managing bills, payments, and attachments.
Integrates with accounting kernel for AP and journal entries.
"""

from fastapi import APIRouter, HTTPException, Request, Response, Query, UploadFile, File, Body, Depends
from fastapi.responses import StreamingResponse
from typing import List, Optional, Literal
from uuid import UUID
from datetime import date, datetime, timedelta
from io import BytesIO
import logging
import asyncpg

from ..services.nama_pengguna import nama_pengguna, nama_untuk
from ..services import idem_buat  # AS-GP2: idempotensi aksi post/void/hapus/ubah v2 (kunci klien saja)
from ..services import nota_debit as _ND  # BUG-069 REOPEN: aksi_tersedia.nota_debit detail faktur
from ..services import ppn_vendor as PPNV  # BUG-030-BE: peringatan PPN vendor bukan PKP (non-fatal)
from ..services.fitur_parkir import fitur_belum_tersedia  # P2P-1 (25 Okt): rute tagihan v1 dipensiunkan
from ..utils.sorting import parse_sort_param

# Import schemas
from ..schemas.bills import (
    CreateBillRequest,
    UpdateBillRequest,
    RecordPaymentRequest,
    MarkPaidRequest,
    VoidBillRequest,
    BillListResponse,
    BillDetailResponse,
    CreateBillResponse,
    UpdateBillResponse,
    DeleteBillResponse,
    RecordPaymentResponse,
    MarkPaidResponse,
    VoidBillResponse,
    BillSummaryResponse,
    OutstandingSummaryResponse,
    UploadAttachmentResponse,
    # V2 schemas
    CreateBillRequestV2,
    CalculateBillRequestV2,
    UpdateBillRequestV2,
    CreateBillResponseV2,
    CalculateBillResponse,
    # Activity schemas
    BillActivity,
    BillActivityResponse,
)

# Import calculator for preview endpoint
from ..services.bills_service import PESAN_TAGIHAN_TAK_ADA, BillCalculator
from ..services import nomor_dokumen as NOMOR  # BUG-149: nomor dokumen SATU aturan
from ..services.tax_factor import resolve_dpp_factor
from ..services.role_resolver import (  # noqa: E402
    AccountRole,
    resolve_account_id_by_role,
    resolve_account_id_by_role_if_pkp,
)
from decimal import Decimal  # noqa: E402

# Import services
from ..services.bills_service import BillsService

# Import AccountingFacade for AP integration
try:
    import sys

    sys.path.insert(0, "/app/backend/services")
    from accounting_kernel.integration.facade import AccountingFacade

    HAS_ACCOUNTING = True
except ImportError:
    AccountingFacade = None
    HAS_ACCOUNTING = False
from ..services.pdf_service import get_pdf_service
from ..services.storage_service import get_storage_service
from ..utils.lampiran_unduh import (
    stream_lampiran,
    url_lampiran_dokumen,
    url_unduh_lampiran,
)

# Unit 1b: url lampiran faktur pembelian = path relatif rute download
# GET /api/bills/{bill_id}/attachments/{attachment_id}/download (stream lewat
# gateway). Presign MinIO mati sejak port publik ditutup (23 Sep).
_BILL_ATT_MODUL_URL = "bills"

# Rute download melayani DUA sumber, sama seperti GET .../attachments:
#  (1) bill_attachments (unggah dasbor; ditulis storage.upload_file -> MinIO,
#      jadi 's3' secara konstruksi; tabelnya TAK punya tenant_id -> pagar
#      tenant lewat JOIN bills);
#  (2) documents yang tertaut lewat document_attachments entity_type='bill'
#      (mis. bukti transfer dari chat, FIX_DOCLINK_PAYMENT).
# Id keduanya UUID dari tabel berbeda; (1) dicoba dulu, lalu (2) -- urutan
# yang sama dengan daftar (yang juga membuang duplikat id). Keduanya memaku
# faktur INI + tenant JWT; tak cocok -> 404.
_BILL_ATT_SQL_UNDUH_LAMA = """
    SELECT ba.filename AS file_name, ba.file_path, ba.mime_type AS file_type,
           's3' AS storage_type
    FROM bill_attachments ba
    JOIN bills b ON b.id = ba.bill_id
    WHERE ba.id = $1
      AND ba.bill_id = $2
      AND b.tenant_id = $3
"""
_BILL_ATT_SQL_UNDUH_DOKUMEN = """
    SELECT d.file_name, d.file_path, d.file_type, d.storage_type
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    JOIN bills b ON b.id = da.entity_id
    WHERE d.id = $1
      AND da.entity_id = $2
      AND da.entity_type = 'bill'
      AND b.tenant_id = $3
      AND da.tenant_id = $3
      AND d.tenant_id = $3
      AND d.deleted_at IS NULL
"""

# Import centralized config

logger = logging.getLogger(__name__)

# System filter presets (read-only, available to all users)
BILLS_SYSTEM_PRESETS = [
    {
        "id": "system:urgent",
        "name": "Jatuh Tempo Terdekat",
        "description": "Tagihan yang mendekati atau sudah lewat jatuh tempo",
        "config": {
            "sort": "due_date:asc,balance:desc",
            "filters": {"status": ["unpaid", "partial", "overdue"]},
        },
        "is_system": True,
        "icon": "clock",
    },
    {
        "id": "system:recently-paid",
        "name": "Terakhir Dibayar",
        "description": "Tagihan yang baru saja dibayar",
        "config": {
            "sort": "updated_at:desc",
            "filters": {"status": ["paid", "partial"]},
        },
        "is_system": True,
        "icon": "check-circle",
    },
    {
        "id": "system:largest-outstanding",
        "name": "Tagihan Terbesar",
        "description": "Tagihan dengan saldo terbesar",
        "config": {
            "sort": "balance:desc",
            "filters": {"status": ["unpaid", "partial", "overdue"]},
        },
        "is_system": True,
        "icon": "trending-up",
    },
    {
        "id": "system:newest",
        "name": "Terbaru",
        "description": "Tagihan terbaru berdasarkan tanggal dibuat",
        "config": {"sort": "created_at:desc", "filters": {}},
        "is_system": True,
        "icon": "plus-circle",
    },
    {
        "id": "system:by-supplier",
        "name": "Per Supplier",
        "description": "Diurutkan berdasarkan nama supplier",
        "config": {
            "sort": "supplier:asc,due_date:asc",
            "filters": {"status": ["unpaid", "partial", "overdue"]},
        },
        "is_system": True,
        "icon": "users",
    },
]

from ..services import tagihan_seri as TS  # BUG-449 V519

router = APIRouter()

# Connection pool (initialized on first request)


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


# Global accounting facade instance
_accounting_facade = None


async def get_accounting_facade():
    """Get or create AccountingFacade instance."""
    global _accounting_facade
    if HAS_ACCOUNTING and _accounting_facade is None:
        pool = await get_pool()
        _accounting_facade = AccountingFacade(pool)
    return _accounting_facade


async def get_bills_service() -> BillsService:
    """Get BillsService instance with connection pool and accounting facade."""
    pool = await get_pool()
    facade = await get_accounting_facade() if HAS_ACCOUNTING else None
    return BillsService(pool, accounting_facade=facade)


def get_user_context(request: Request) -> dict:
    """Extract and validate user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

    user = request.state.user
    tenant_id = user.get("tenant_id")
    user_id = user.get("user_id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

    return {"tenant_id": tenant_id, "user_id": UUID(user_id) if user_id else None}


# =============================================================================
# LIST BILLS
# =============================================================================
async def _bill_preview_debit_lines(conn, tenant_id, items_in, subtotal, acct_fn, num_fn, kapital=False):
    """Cermin PENUH _emit_bill_debit_lines (bills_service): agregasi baris debit PER-AKUN
    dari tiap baris item, bukan sink Persediaan tunggal utk tagihan CAMPUR. Nominal per
    baris = BillCalculator.calculate_item_total(qty, price, discount).total (== bill_items
    .total yang dibaca posting sbg `net`). Residu (subtotal - sum(net), dari diskon nota/
    tunai) -> sink Persediaan default (else akun pertama), persis seperti posting. Return
    daftar baris debit [{account_name, account_code, debit, credit, event}]. Item6 Sabtu."""
    from decimal import Decimal as _D
    from ..services import tagihan_aksi as TA
    from ..services import kategori_akun as KAK
    def_name, def_code, _ = await acct_fn(
        AccountRole.INVENTORY_MERCHANDISE, "Persediaan Barang Dagangan"
    )

    async def _akun_pilihan(_aid):
        """Akun pembelian pilihan untuk barang baru: penentu SAMA dengan GET /items/accounts/purchase (KAK.akun_sah), milik tenant ini."""
        try:
            _uid = str(UUID(_aid))
        except ValueError:
            _uid = None
        _r = await conn.fetchrow(
            "SELECT name, account_code, account_type, is_active, is_header FROM chart_of_accounts WHERE id=($1)::uuid AND tenant_id=$2",
            _uid, tenant_id,
        ) if _uid else None
        if not _r or not KAK.akun_sah("pembelian", dict(_r)):
            raise HTTPException(status_code=422, detail={"code": "AKUN_PEMBELIAN_TIDAK_SAH",
                                                         "message": "Akun pembelian yang dipilih tidak bisa dipakai. Pilih akun lain."})
        return _r["account_code"], _r["name"]

    async def _line_acct(_iid, _it):
        if not _iid:
            # Barang BARU yang belum ada di master (MilkyBook v5): petunjuk opsional item_type/track_inventory/purchase_account_id = isi barang yang
            # AKAN dibuat -> akun pratinjau == akun posting sesudah barang dibuat (TA.hitung_debit). Tanpa petunjuk = baris tanpa produk (lama).
            _tipe = _it.get("item_type")
            if _tipe == "goods" and _it.get("track_inventory"):
                _n, _c, _ = await acct_fn(AccountRole.INVENTORY_MERCHANDISE, "Persediaan Barang Dagangan")
                return _c or "", _n
            if _it.get("purchase_account_id"):
                return await _akun_pilihan(str(_it["purchase_account_id"]))
            _role = AccountRole.COGS_SERVICE if _tipe == "service" else AccountRole.COGS_SALES
            _n, _c, _ = await acct_fn(_role, "HPP - Pembelian Barang")
            return _c or "", _n
        _pr = await conn.fetchrow(
            "SELECT item_type, track_inventory, purchase_account_id "
            "FROM products WHERE id=($1)::uuid AND tenant_id=$2",
            _iid, tenant_id,
        )
        if _pr and _pr["item_type"] == "goods" and _pr["track_inventory"]:
            _n, _c, _ = await acct_fn(
                AccountRole.INVENTORY_MERCHANDISE, "Persediaan Barang Dagangan"
            )
            return _c or "", _n
        if _pr and _pr["purchase_account_id"]:
            _r = await conn.fetchrow(
                "SELECT name, account_code FROM chart_of_accounts WHERE id=$1",
                _pr["purchase_account_id"],
            )
            return (_r["account_code"], _r["name"]) if _r else ("", "")
        _role = (
            AccountRole.COGS_SERVICE
            if (_pr and _pr["item_type"] == "service")
            else AccountRole.COGS_SALES
        )
        _n, _c, _ = await acct_fn(_role, "HPP - Pembelian Barang")
        return _c or "", _n

    amt: dict = {}
    meta: dict = {}
    order: list = []
    baris = []
    for k, _it in enumerate(items_in):
        _c, _n = await _line_acct(_it.get("item_id") or _it.get("product_id"), _it)
        _qty = num_fn(_it.get("qty", _it.get("quantity", 0)), 0.0)
        _price = num_fn(_it.get("price", _it.get("unit_price", 0)), 0.0)
        _dpct = _D(str(num_fn(_it.get("discount_percent", 0), 0)))
        _net = _D(str(BillCalculator.calculate_item_total(_qty, _price, _dpct)["total"]))
        _pjk = (_net * _D(str(num_fn(_it.get("tax_rate"), 0))) / 100).quantize(_D("0.01")) if kapital else _D("0")
        baris.append({"id": k, "net": _net, "pajak": _pjk, "akun": _c, "nama": _n})
    # HPP-NETO: porsi diskon kepala/tunai (+ PPN non-PKP) pro-rata per baris == posting (tagihan_aksi.neto_baris, SATU aturan)
    nilai = TA.neto_baris(TA.bobot(baris, kapital), _D(str(subtotal)))
    for b in baris:
        if b["akun"] not in amt:
            amt[b["akun"]] = _D("0"); meta[b["akun"]] = b["nama"]; order.append(b["akun"])
        amt[b["akun"]] += nilai[b["id"]]

    out = []
    for _c in order:
        if amt[_c] == _D("0"):
            continue
        out.append({"account_name": meta[_c], "account_code": _c,
                    "debit": float(amt[_c]), "credit": 0, "event": "BILL"})
    if not out:
        out = [{"account_name": def_name, "account_code": def_code,
                "debit": subtotal, "credit": 0, "event": "BILL"}]
    return out


@router.post("/preview-journal")
async def preview_journal(request: Request, body: dict = Body(...)):
    """Pratinjau jurnal FAKTUR PEMBELIAN — READ-ONLY, nol tulis.

    Sampai commit ini, faktur pembelian adalah satu-satunya dokumen berbaris
    yang dampak jurnalnya TIDAK PERNAH terlihat user: registry menunjuk
    endpoint ini tetapi rutenya tak ada (405), dan `_get_journal_preview`
    menelan HTTP >=400 menjadi None sehingga kartu tampil tanpa bagian jurnal,
    tanpa satu pun tanda ada yang gagal (dok. 50). Dua bug uang minggu ini
    ditemukan justru di jalur ini (dok. 58) — jalur yang paling sering salah
    adalah jalur yang paling tak terlihat.

    Mencerminkan `BillsService.post_bill` baris demi baris:

        Dr Persediaan / WIP    = subtotal (grand_total - pajak)   (:3465)
        Dr PPN Masukan         = pajak, bila > 0 DAN tenant PKP   (:3475)
        Cr Hutang Usaha        = grand_total                       (:3491)

    TIGA PERBEDAAN dari faktur penjualan yang TIDAK boleh diasumsikan simetris:

    1. SATU akun debit untuk SELURUH tagihan — bukan per item. Baris jasa
       maupun barang sama-sama masuk akun yang sama. Bukan keputusan endpoint
       ini; itu yang dilakukan posting (`post_bill` me-resolve satu
       `debit_role` untuk seluruh dokumen).
    2. PPN Masukan DIGERBANGI is_pkp lewat `resolve_account_id_by_role_if_pkp`.
       Tenant non-PKP berpajak: PPN DIKAPITALISASI ke baris (tanpa Dr PPN
       Masukan; tagihan_aksi.dasar_tagihan, putusan pemilik 4 Nov 2026).
       Pratinjau meniru posting, bukan sisi penjualan.
    3. Nol pengakuan pendapatan, nol HPP — tagihan tidak menggerakkan laba
       saat diposting.

    Aritmetika memakai `BillCalculator.calculate()` — fungsi yang SAMA dengan
    jalur create/update. Nol aritmetika baru: salinan kedua akan menyimpang,
    dan itu justru cacat yang endpoint ini ada untuk menutup.

    Law 27: seluruh akun lewat peran, nol kode akun ditulis keras.

    YANG DIPERIKSA (dilaporkan di `warnings`, tidak menolak — ini pratinjau):
      - vendor ada dan milik tenant ini
      - tiap item ada, aktif, milik tenant ini
      - periode fiskal untuk tanggal tagihan terbuka
      - peran akun ter-resolve (AP_TRADE / debit / VAT_INPUT)
      - diskon >= nilai dokumen            -> tagihan menjadi nol/negatif

    YANG TIDAK DIPERIKSA (sengaja, dan harus tetap tertulis di sini):
      - subcontract routing: `post_bill` mengalihkan debit ke WIP_SUBCONTRACT
        bila tagihan tertaut production_subcontracts. Pratinjau berjalan
        SEBELUM tagihan ada, jadi tautan itu belum dapat diketahui —
        pratinjau selalu menampilkan akun persediaan. Tertulis, bukan
        tersembunyi.
      - duplikasi nomor faktur vendor, batas kredit, advisory lock,
        rantai hash, keabsahan faktur pajak masukan (nomor seri / e-Faktur)
    """
    ctx = get_user_context(request)
    pool = await get_pool()
    warnings: list[str] = []

    items_in = body.get("items") or []
    _items = []
    for it in items_in:
        _items.append(
            {
                "qty": it.get("qty", it.get("quantity", 0)) or 0,
                "price": it.get("price", it.get("unit_price", 0)) or 0,
                "discount_percent": it.get("discount_percent", 0) or 0,
            }
        )

    def _num(v, d=0):
        try:
            return type(d)(v) if v is not None else d
        except (TypeError, ValueError):
            return d

    async with pool.acquire() as _fconn:
        _dpp_factor = await resolve_dpp_factor(
            _fconn, ctx["tenant_id"], body.get("tax_code_id"),
            int(_num(body.get("tax_rate"), 11)), "input",
        )
    totals = BillCalculator.calculate(
        items=_items,
        invoice_discount_percent=Decimal(str(_num(body.get("invoice_discount_percent"), 0))),
        invoice_discount_amount=_num(body.get("invoice_discount_amount"), 0.0),
        cash_discount_percent=Decimal(str(_num(body.get("cash_discount_percent"), 0))),
        cash_discount_amount=_num(body.get("cash_discount_amount"), 0.0),
        tax_rate=int(_num(body.get("tax_rate"), 11)),
        dpp_factor=_dpp_factor,
    )
    # Item4: pratinjau HARUS sama dgn posting -- jangan int() (memangkas sen).
    grand_total = round(float(totals.get("grand_total") or 0), 2)
    bill_tax = round(float(totals.get("tax_amount") or 0), 2)
    subtotal = round(grand_total - bill_tax, 2)

    async with pool.acquire() as conn:
        async def _acct(role: str, fallback: str, pkp_gated: bool = False):
            """(nama, kode, ada?) untuk sebuah peran. Gagal -> warning, bukan diam."""
            try:
                if pkp_gated:
                    aid = await resolve_account_id_by_role_if_pkp(
                        conn, ctx["tenant_id"], role
                    )
                else:
                    aid = await resolve_account_id_by_role(conn, ctx["tenant_id"], role)
                if not aid:
                    return fallback, "", False
                row = await conn.fetchrow(
                    "SELECT name, account_code FROM chart_of_accounts WHERE id = $1", aid
                )
                if row:
                    return row["name"], row["account_code"], True
            except Exception as exc:  # noqa: BLE001
                logger.warning("preview-journal(bill): peran %s gagal: %s", role, exc)
                warnings.append(
                    f"Akun untuk '{fallback}' belum diatur di Daftar Akun. "
                    f"Hubungi admin sebelum tagihan ini diterbitkan."
                )
            return fallback, "", False

        # --- vendor ---
        _vid = body.get("vendor_id")
        if _vid:
            try:
                _v = await conn.fetchrow(
                    "SELECT id FROM vendors WHERE id = $1::uuid AND tenant_id = $2",
                    str(_vid),
                    ctx["tenant_id"],
                )
                if not _v:
                    warnings.append("Vendor tidak ditemukan.")
            except Exception:  # noqa: BLE001
                warnings.append("Vendor tidak dikenali.")
        else:
            warnings.append("Vendor belum dipilih untuk tagihan ini.")

        # --- item: ada, aktif, milik tenant ---
        for it in items_in:
            _iid = it.get("item_id") or it.get("product_id")
            if not _iid:
                continue
            try:
                prod = await conn.fetchrow(
                    """SELECT nama_produk, status FROM products
                       WHERE id = $1::uuid AND tenant_id = $2""",
                    str(_iid),
                    ctx["tenant_id"],
                )
            except Exception:  # noqa: BLE001
                prod = None
            if not prod:
                warnings.append(
                    "Ada barang di tagihan ini yang tidak dikenali — "
                    "mungkin sudah dihapus. Periksa kembali daftar barangnya."
                )
            elif prod["status"] and prod["status"] != "active":
                warnings.append(f"Barang '{prod['nama_produk']}' tidak aktif.")

        # --- periode fiskal ---
        _tgl = body.get("issue_date") or body.get("bill_date") or body.get("invoice_date")
        if _tgl:
            try:
                _d = _tgl if isinstance(_tgl, date) else date.fromisoformat(str(_tgl)[:10])
                period = await conn.fetchrow(
                    """SELECT period_name, status FROM fiscal_periods
                       WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
                       ORDER BY start_date DESC LIMIT 1""",
                    ctx["tenant_id"],
                    _d,
                )
                if period and period["status"] in ("CLOSED", "LOCKED"):
                    _t = "dikunci" if period["status"] == "LOCKED" else "ditutup"
                    warnings.append(
                        f"Pembukuan bulan {period['period_name']} sudah {_t}, "
                        f"jadi tagihan ini belum bisa diterbitkan."
                    )
                elif not period:
                    warnings.append("Belum ada periode fiskal untuk tanggal ini.")
            except ValueError:
                warnings.append("Tanggal tagihan tidak dikenali. Periksa kembali.")
            except Exception as _pe:  # noqa: BLE001
                logger.warning("preview-journal(bill): cek periode gagal: %s", _pe)
                warnings.append("Status pembukuan bulan ini belum dapat diperiksa.")

        # --- diskon menelan tagihannya sendiri (dok. 58) ---
        _disk = float(totals.get("invoice_discount_total") or 0) + float(
            totals.get("cash_discount_total") or 0
        )
        _bruto = float(totals.get("subtotal") or 0) - float(
            totals.get("item_discount_total") or 0
        )
        if _bruto > 0 and _disk >= _bruto:
            warnings.append(
                f"Diskon Rp {int(_disk):,} sama besar atau melebihi nilai "
                f"tagihannya (Rp {int(_bruto):,}) — tagihan menjadi nol. "
                f"Periksa kembali.".replace(",", ".")
            )

        # --- akun (Law 27) ---
        ap_name, ap_code, _ = await _acct(AccountRole.AP_TRADE, "Hutang Usaha")

        # Item6 Sabtu: pratinjau CAMPUR kini cermin PENUH posting (_emit_bill_debit_lines):
        # agregasi debit PER-AKUN + residu ke sink Persediaan, bukan sink tunggal utk
        # subtotal. Bill SERAGAM -> tetap satu baris (identik hasil lama).
        from ..services import tagihan_aksi as TA
        vat_name, vat_code, vat_ok = await _acct(AccountRole.VAT_INPUT, "PPN Masukan", pkp_gated=True) if bill_tax > 0 else (None, None, False)
        # non-PKP berpajak: PPN DIKAPITALISASI ke baris, tanpa Dr PPN Masukan (== posting, tagihan_aksi.dasar_tagihan)
        _bulat = await TA.pembulatan_dokumen(conn, ctx["tenant_id"], grand_total)  # c-2: == posting (total bulat, selisih)
        if _bulat["blok"]:
            warnings.append(_bulat["blok"]["message"])
        grand_total = float(_bulat["total"])
        dasar, kapital = TA.dasar_tagihan(grand_total, bill_tax, vat_code if vat_ok else None, _bulat["selisih"])
        lines = list(await _bill_preview_debit_lines(
            conn, ctx["tenant_id"], items_in, dasar, _acct, _num, kapital
        ))
        if bill_tax > 0 and vat_ok:
            lines.append({"account_name": vat_name, "account_code": vat_code,
                          "debit": bill_tax, "credit": 0, "event": "BILL"})
        _bb = TA.baris_pembulatan(_bulat, 1) if _bulat["akun"] else None
        if _bb:
            _bn, _bc, _ = await _acct(AccountRole.PURCHASE_ROUNDING, "Pembulatan Pembelian")
            lines.append({"account_name": _bn, "account_code": _bc, "debit": float(_bb["debit"]), "credit": float(_bb["credit"]), "event": "BILL"})
        lines.append({"account_name": ap_name, "account_code": ap_code,
                      "debit": 0, "credit": grand_total, "event": "BILL"})

        return {
            "journal_lines": lines,
            "warnings": warnings,
            "subtotal": subtotal,
            "tax_amount": bill_tax,
            "total_amount": grand_total,
        }


@router.get("", response_model=BillListResponse)
async def list_bills(
    request: Request,
    skip: int = Query(0, ge=0, description="Offset for pagination"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Literal["all", "active", "paid", "unpaid", "partial", "overdue"] = Query(
        "all", description="Filter by status. 'active' = exclude draft & void."
    ),
    search: Optional[str] = Query(None, description="Search invoice number or vendor"),
    sort: str = Query(
        default="created_at:desc",
        description="Comma-separated sort fields. Format: field:order,field:order. "
        "Fields: created_at, date, number, supplier, due_date, amount, "
        "balance, status, updated_at. Example: status:asc,amount:desc",
    ),
    # Keep legacy params for backward compatibility
    sort_by: Optional[str] = Query(
        None, description="[DEPRECATED] Use 'sort' param instead"
    ),
    sort_order: Optional[str] = Query(
        None, description="[DEPRECATED] Use 'sort' param instead"
    ),
    due_date_from: Optional[date] = Query(None, description="Filter due date from"),
    due_date_to: Optional[date] = Query(None, description="Filter due date to"),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor"),
    amount_min: Optional[float] = Query(None, description="Minimum amount filter"),
    amount_max: Optional[float] = Query(None, description="Maximum amount filter"),
    # Kontrak seragam (22 Okt 2026): pill AKSI = partisi services/tagihan_daftar.AKSI_TAGIHAN (nilai asing = 422)
    # 23 Okt 2026: segera_tempo (N hari tenant) kanonik; jatuh_tempo_minggu_ini = alias USANG (TD.AKSI_USANG) selama transisi FE
    aksi: Optional[Literal["lewat_jatuh_tempo", "segera_tempo", "perlu_diposting", "jatuh_tempo_minggu_ini",
                           "umur_current", "umur_1_30", "umur_31_60", "umur_61_90", "umur_90_plus", "terbuka"]] = Query(None),
    # sum_total (tanpa batal) / sum_sisa (Σ outstanding_amount) atas SEMUA hasil filter (opt-in)
    with_totals: bool = Query(False),
):
    """
    List bills with filtering, sorting, and pagination.

    **Status values:**
    - `all`: All bills (including draft & void)
    - `active`: All except draft & void (RECOMMENDED for hutang/AP queries)
    - `paid`: Fully paid (amount_paid >= amount)
    - `unpaid`: No payment yet, not overdue
    - `partial`: Partially paid
    - `overdue`: Past due date with balance remaining
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        # Parse sort parameter (with legacy fallback)
        # If legacy sort_by is explicitly provided, use it instead of new sort param
        if sort_by is not None:
            # Legacy mode: convert old params to new format
            legacy_order = sort_order or "desc"
            sort_fields = [(sort_by, legacy_order)]
        else:
            sort_fields = parse_sort_param(sort)

        result = await service.list_bills(
            tenant_id=ctx["tenant_id"],
            skip=skip,
            limit=limit,
            status=status,
            search=search,
            sort_fields=sort_fields,
            due_date_from=due_date_from,
            due_date_to=due_date_to,
            vendor_id=vendor_id,
            amount_min=amount_min,
            amount_max=amount_max,
            aksi=aksi if isinstance(aksi, str) else None,
            with_totals=with_totals is True,  # panggilan langsung (uji) = objek Query -> mati
        )

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing bills: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar faktur pembelian.")


# =============================================================================
# GET SUMMARY
# =============================================================================
@router.get("/summary", response_model=BillSummaryResponse)
async def get_bills_summary(
    request: Request,
    period: str = Query(
        "current_month",
        description="Period: current_month, last_month, current_year, or YYYY-MM",
    ),
    search: Optional[str] = Query(None, description="Predikat SAMA dengan ?search= daftar"),
):
    """
    Get bills summary statistics for dashboard.

    Returns total amounts, counts, and breakdown by status.
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        result = await service.get_summary(tenant_id=ctx["tenant_id"], period=period, search=search if isinstance(search, str) else None)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan.")


# =============================================================================
# GET OUTSTANDING SUMMARY (Proper Aging Separation)
# =============================================================================
@router.get("/outstanding-summary", response_model=OutstandingSummaryResponse)
async def get_outstanding_summary(request: Request):
    """
    Get outstanding bills summary with proper aging separation.

    This is the proper accounting view for current outstanding payables (hutang).
    Unlike /summary which filters by period, this shows the current state of
    all unpaid bills with proper aging-based categorization.

    **Aging Logic (mutually exclusive):**
    - `overdue`: due_date < TODAY (sudah jatuh tempo)
    - `current`: due_date >= TODAY OR NULL (belum jatuh tempo)

    **Invariants:**
    - `by_aging.overdue + by_aging.current == total_outstanding`
    - `sum(aging_breakdown.*) == by_aging.overdue`
    - `counts.overdue + counts.current == counts.total`

    **Response structure:**
    - `total_outstanding`: Total outstanding amount
    - `by_aging`: {overdue, current} - mutually exclusive amounts
    - `counts`: {total, overdue, current, partial, partial_overdue, partial_current, vendors, no_due_date}
    - `aging_breakdown`: {overdue_1_30, overdue_31_60, overdue_61_90, overdue_90_plus}
    - `urgency`: {oldest_days, largest_amount, due_within_7_days}

    **Note:** Bills without due_date are treated as "current" (conservative approach)
    and tracked separately via `counts.no_due_date` for visibility.
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        result = await service.get_outstanding_summary(tenant_id=ctx["tenant_id"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting outstanding summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan hutang.")


# =============================================================================
# FILTER PRESETS
# =============================================================================
@router.get("/presets", response_model=dict)
async def get_filter_presets(request: Request):
    """
    Get available filter presets for bills.

    Returns system presets that are available to all users.
    User-specific presets will be added in a future release.

    **Usage:**
    1. Fetch presets on page load
    2. Display as quick-filter buttons/chips
    3. When user clicks a preset, apply its `config.sort` and `config.filters`
    """
    try:
        get_user_context(request)  # Validate auth

        return {
            "success": True,
            "data": {
                "system_presets": BILLS_SYSTEM_PRESETS,
                "user_presets": [],  # TODO: Phase 2 - saved user presets
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting presets: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat filter tersimpan.")


# =============================================================================
# APPLY PRESET
# =============================================================================
@router.get("/presets/{preset_id}/apply", response_model=BillListResponse)
async def apply_preset(
    request: Request,
    preset_id: str,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(None),
):
    """
    Fetch bills using a preset's configuration.

    This is a convenience endpoint that applies a preset's sort and filters.
    Equivalent to calling GET /api/bills with the preset's config.
    """
    try:
        ctx = get_user_context(request)

        # Find preset
        preset = None
        for p in BILLS_SYSTEM_PRESETS:
            if p["id"] == preset_id:
                preset = p
                break

        if not preset:
            raise HTTPException(
                status_code=404, detail=f"Filter tersimpan {preset_id} tidak ditemukan."
            )

        config = preset["config"]
        sort_fields = parse_sort_param(config.get("sort", "created_at:desc"))
        filters = config.get("filters", {})

        # Map preset filters to service params
        status_filter = "all"
        if filters.get("status"):
            statuses = filters["status"]
            if len(statuses) == 1:
                status_filter = statuses[0]
            # Multiple statuses: use 'all' and let frontend filter
            # TODO: Support multiple status filter in service

        service = await get_bills_service()
        result = await service.list_bills(
            tenant_id=ctx["tenant_id"],
            skip=skip,
            limit=limit,
            status=status_filter,
            search=search,
            sort_fields=sort_fields,
        )

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error applying preset {preset_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menerapkan filter tersimpan.")


# =============================================================================
# HEALTH CHECK (must be before /{bill_id} to avoid route conflict)
# =============================================================================
@router.get("/health")
async def health_check():
    """Health check endpoint for the bills service."""
    return {"status": "ok", "service": "bills"}


# =============================================================================
# GET BILL DETAIL
# =============================================================================
@router.get("/next-number")
async def pratinjau_nomor_tagihan(request: Request, tanggal: Optional[str] = Query(None, alias="date", max_length=10)):
    """BUG-149: nomor otomatis BERIKUTNYA untuk form (PERKIRAAN: hanya baca, seri tak dimakan; penulis paralel bisa mengambilnya dulu)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, "data": {"number": await NOMOR.pratinjau(conn, ctx["tenant_id"], "bill", tanggal), "estimated": True}}


@router.get("/{bill_id}", response_model=BillDetailResponse)
async def get_bill_detail(request: Request, bill_id: UUID):
    """
    Get detailed information for a single bill.

    Includes items, payments, and attachments.
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        bill = await service.get_bill(tenant_id=ctx["tenant_id"], bill_id=bill_id)

        if not bill:
            raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

        pool = await get_pool()
        async with pool.acquire() as conn:  # BUG-069 REOPEN: penentu SAMA dengan pratinjau ND dari faktur
            aksi_t = await _ND.aksi_tersedia_tagihan(conn, ctx["tenant_id"], bill_id)
            bill["aksi_tersedia"] = await aksi_tersedia_fpb(conn, ctx, bill_id)  # gelombang 3 BELI: di DALAM data, satu transaksi RO
        return {"success": True, "data": bill, "aksi_tersedia": aksi_t}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat faktur pembelian.")


# =============================================================================
# GET BILL JOURNALS
# =============================================================================
@router.get("/{bill_id}/documents")
async def get_bill_documents(request: Request, bill_id: UUID):
    """Bundel panel berjangkar FAKTUR PEMBELIAN (kontrak seragam 22 Okt 2026): skema SAMA dgn bundel faktur/PO {anchor, default, groups};
    pembentuk SATU tempat (services/tagihan_daftar.kelompok_tagihan) = sumber documents[] baris daftar & detail.
    anchor.position_text/paid/balance = detail tagihan (compute_ap_rincian, ungkapan SAMA dgn kolom amount_paid/amount_due)."""
    from ..services import tagihan_daftar as TD
    from ..utils.tanggal_tenant import tanggal_dokumen
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            tid = ctx["tenant_id"]
            hari_ini = await tanggal_dokumen(conn, tid)
            b = await conn.fetchrow(
                f"""SELECT b.id, b.invoice_number, b.vendor_name, b.vendor_id, b.amount,
                           {TD.sql_keadaan("$3::date")} AS keadaan, {TD.sql_dibayar()} AS dibayar, {TD.sql_sisa()} AS sisa
                    FROM bills b {TD.join_rincian("$2")} WHERE b.id = $1 AND b.tenant_id = $2""", bill_id, tid, hari_ini)
            if not b:
                raise HTTPException(status_code=404, detail="Faktur pembelian tidak ditemukan.")
            kel = (await TD.kelompok_tagihan(conn, tid, [bill_id])).get(bill_id, [])
            kontak = await conn.fetchrow(
                "SELECT COALESCE(mobile_phone, phone) AS phone, email FROM vendors WHERE id = $1 AND tenant_id = $2",
                b["vendor_id"], tid) if b["vendor_id"] else None
            return {
                "anchor": {"kind": "bill", "id": str(b["id"]), "number": b["invoice_number"], "vendor": b["vendor_name"] or "",
                           "position_text": TD.posisi_tagihan(b["keadaan"], b["dibayar"]),
                           "total": TD._uang(b["amount"]), "paid": TD._uang(b["dibayar"]), "balance": TD._uang(b["sisa"]),
                           "vendor_phone": (kontak["phone"] if kontak else None) or None,
                           "vendor_email": (kontak["email"] if kontak else None) or None},
                "default": {"group": "faktur", "index": 0},
                "groups": kel,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bill documents {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat dokumen faktur pembelian.")


@router.get("/{bill_id}/history")
async def get_bill_history(request: Request, bill_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Riwayat Faktur Pembelian, bentuk SAMA dengan GET /sales-orders/{id}/history & /purchase-orders/{id}/history (services/tagihan_riwayat):
    tagihan beraktor + pembayaran keluar / uang muka / nota debit atas tagihan ini (per izin baca; tanpa izin -> `omitted`). Terbaru dulu."""
    from ..services.dashboard_izin import boleh_baca
    from ..services.tagihan_riwayat import riwayat_tagihan
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_tagihan(conn, ctx["tenant_id"], bill_id, lambda m: boleh_baca(request, m), limit if isinstance(limit, int) else 200)
    if data is None:
        raise HTTPException(status_code=404, detail="Faktur pembelian tidak ditemukan.")
    return {"success": True, "data": data}


async def _pratinjau_aksi(request: Request, bill_id: UUID, isi):
    """Kerangka pratinjau aksi tagihan (pola PO a1599359): transaksi READ ONLY, tanpa kunci, 200 walau diblok; 404 bila tak ada."""
    from ..services import tagihan_daftar as TD
    from ..utils.tanggal_tenant import tanggal_dokumen
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            hari = await tanggal_dokumen(conn, ctx["tenant_id"])
            b = await conn.fetchrow(
                f"""SELECT b.id, b.invoice_number, {TD.sql_keadaan("$3::date")} AS keadaan, {TD.sql_dibayar()} AS dibayar
                    FROM bills b {TD.join_rincian("$2")} WHERE b.id = $1 AND b.tenant_id = $2""", bill_id, ctx["tenant_id"], hari)
            if not b:
                raise HTTPException(status_code=404, detail="Faktur pembelian tidak ditemukan.")
            out = await isi(conn, ctx)
    out["blocks"] = out.get("blocks", [])
    return {"success": True, "data": {"bill_id": str(b["id"]), "invoice_number": b["invoice_number"], "status": b["keadaan"],
                                      "position_text": TD.posisi_tagihan(b["keadaan"], b["dibayar"]), "ok": not out["blocks"], **out}}


@router.post("/{bill_id}/post/preview")
async def preview_post_bill(request: Request, bill_id: UUID,
                            skip_deposit_ids: List[str] = Query(default=[], description="Berulang atau dipisah koma")):
    """Pratinjau POSTING draf (penentu SATU dgn post_bill: tagihan_aksi.blok_posting + hitung_debit). Isi: jurnal yang akan dibuat
    (Dr per baris / PPN Masukan / Cr Utang), grand_total, status_sesudah. payload = null (POST /post tanpa badan).
    UMP-PO U-B: + deposit_applications = uang muka ber-PO yang AKAN diterapkan otomatis (perencana SAMA dengan posting)."""
    from ..services import tagihan_aksi as TA
    from ..services import ump_terap_otomatis as UTO
    _skip = UTO.urai_skip(skip_deposit_ids)

    async def isi(conn, ctx):
        r = await TA.rencana_posting(conn, ctx["tenant_id"], bill_id)
        _bi = [dict(x) for x in await conn.fetch(
            "SELECT bi.product_id, bi.product_name, bi.quantity, bi.unit, bi.serials FROM bill_items bi JOIN bills b ON b.id = bi.bill_id "
            "WHERE bi.bill_id = $1 AND b.tenant_id = $2 ORDER BY bi.line_number", bill_id, ctx["tenant_id"])]
        _si, _sb = await TS.nilai(conn, ctx["tenant_id"], _bi)   # BUG-449 V519: == pintu kartu saat posting
        r["blocks"] = list(r["blocks"]) + _sb
        rencana = await UTO.rencana(conn, ctx["tenant_id"], bill_id, await UTO.sisa_untuk_rencana(conn, ctx["tenant_id"], bill_id), _skip)
        jurnal_um = await UTO.baris_jurnal_rencana(conn, ctx["tenant_id"], rencana, r["blocks"])
        return {"blocks": r["blocks"], "status_sesudah": "posted", "position_text_sesudah": "Belum lunas",
                "journal_lines": r["baris"], "grand_total": f"{r['grand_total']:.2f}", "tax_amount": f"{r['tax_amount']:.2f}",
                "deposit_applications": UTO.untuk_respons(rencana), "deposit_application_journals": jurnal_um,
                "skip_deposit_ids": _skip, "payload": None}
    return await _pratinjau_aksi(request, bill_id, isi)


@router.get("/{bill_id}/deposit-plan")
async def get_bill_deposit_plan(request: Request, bill_id: UUID,
                                skip_deposit_ids: List[str] = Query(default=[], description="Berulang atau dipisah koma")):
    """UMP-PO U-B -- READ-ONLY, cermin GET /sales-invoices/{id}/deposit-plan: uang muka ber-PO yang akan diterapkan posting ke
    tagihan ini (perencana SAMA dengan POST /post). Draf: terhadap total tagihan; terposting: terhadap sisa dari jurnal."""
    from ..services import ump_terap_otomatis as UTO
    ctx = get_user_context(request)
    _skip = UTO.urai_skip(skip_deposit_ids)
    pool = await get_pool()
    async with pool.acquire() as conn:
        b = await conn.fetchrow("SELECT id FROM bills WHERE id = $1 AND tenant_id = $2", bill_id, ctx["tenant_id"])
        if not b:
            raise HTTPException(status_code=404, detail="Faktur pembelian tidak ditemukan.")
        sisa = await UTO.sisa_untuk_rencana(conn, ctx["tenant_id"], bill_id)
        rencana = await UTO.rencana(conn, ctx["tenant_id"], bill_id, sisa, _skip)
        pos = await UTO.po_tagihan(conn, ctx["tenant_id"], bill_id)
    return {"success": True, "data": {
        "bill_id": str(bill_id), "purchase_order_ids": [str(p) for p in pos], "skip_deposit_ids": _skip, "outstanding": float(sisa),
        "total_planned": float(sum((p["planned_amount"] for p in rencana), Decimal("0"))), "deposits": UTO.untuk_respons(rencana)}}


@router.post("/{bill_id}/void/preview")
async def preview_void_bill(request: Request, bill_id: UUID, body: Optional[dict] = Body(None)):
    """Pratinjau BATAL (penentu SATU dgn void_bill: tagihan_aksi.blok_void). Isi: jurnal pembalik (cermin jurnal tagihan), uang muka yang
    akan DILEPAS otomatis (putusan pemilik 22 Okt), akibat (stok, PO). payload = {reason} badan POST /void."""
    from ..services import tagihan_aksi as TA

    async def isi(conn, ctx):
        r = await TA.rencana_void(conn, ctx["tenant_id"], bill_id)
        return {"blocks": r["blocks"], "status_sesudah": "void", "position_text_sesudah": "Batal", "journal_lines": r["baris"],
                "deposits_released": [{"deposit_number": u["deposit_number"], "amount": f"{u['amount']:.2f}"} for u in r["uang_muka_dilepas"]],
                "notes": r["akibat"], "payload": {"reason": (body or {}).get("reason") or ""}}
    return await _pratinjau_aksi(request, bill_id, isi)


@router.post("/{bill_id}/delete/preview")
async def preview_delete_bill(request: Request, bill_id: UUID):
    """Pratinjau HAPUS draf (penentu SATU dgn delete_bill: tagihan_aksi.blok_hapus + ref_hapus; teks lama). payload = null (DELETE tanpa badan)."""
    from ..services import tagihan_aksi as TA

    async def isi(conn, ctx):
        b = await conn.fetchrow("SELECT id, amount_paid, status, status_v2, accounting_status, operational_status FROM bills WHERE id = $1 AND tenant_id = $2",
                                bill_id, ctx["tenant_id"])
        from ..services.po_daftar import po_terkait_bill
        notes = ["Jumlah tertagih pesanan pembelian asal dipulihkan."] if await po_terkait_bill(conn, ctx["tenant_id"], bill_id) else []
        return {"blocks": TA.blok_hapus(b, await TA.ref_hapus(conn, bill_id)), "status_sesudah": None, "position_text_sesudah": None,
                "notes": notes, "payload": None}
    return await _pratinjau_aksi(request, bill_id, isi)


@router.get("/{bill_id}/journals")
async def get_bill_journals(request: Request, bill_id: UUID):
    """
    Get journal entries linked to a specific bill.

    Returns journals where source_type='BILL' and source_id={bill_id}.
    This is a READ-ONLY endpoint.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # First verify the bill exists and belongs to this tenant
            bill = await conn.fetchrow(
                """
                SELECT id, invoice_number FROM bills
                WHERE id = $1 AND tenant_id = $2
            """,
                bill_id,
                ctx["tenant_id"],
            )

            if not bill:
                raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

            # Get journals linked to this bill (AP invoice + payment journals)
            journals_rows = await conn.fetch(
                """
                SELECT je.id, je.journal_number, je.journal_date, je.description,
                       je.status, je.total_debit, je.total_credit, je.created_at
                FROM journal_entries je
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND (
                    -- AP invoice journal
                    (je.source_type = 'BILL' AND je.source_id = $2)
                    OR
                    -- Payment journals (via bill_payment_allocations)
                    je.id IN (
                      SELECT bp.journal_id FROM bill_payments_v2 bp
                      INNER JOIN bill_payment_allocations bpa ON bpa.payment_id = bp.id
                      WHERE bpa.bill_id = $2 AND bp.journal_id IS NOT NULL
                    )
                    OR
                    -- Void payment journals
                    je.id IN (
                      SELECT bp.void_journal_id FROM bill_payments_v2 bp
                      INNER JOIN bill_payment_allocations bpa ON bpa.payment_id = bp.id
                      WHERE bpa.bill_id = $2 AND bp.void_journal_id IS NOT NULL
                    )
                  )
                ORDER BY je.journal_date ASC, je.created_at ASC
            """,
                ctx["tenant_id"],
                bill_id,
            )

            journals = []
            for je_row in journals_rows:
                # Get lines for each journal
                lines_rows = await conn.fetch(
                    """
                    SELECT jl.id, jl.line_number, jl.debit, jl.credit, jl.memo,
                           coa.account_code, coa.name as account_name
                    FROM journal_lines jl
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE jl.journal_id = $1
                    ORDER BY jl.line_number
                """,
                    je_row["id"],
                )

                lines = [
                    {
                        "account_name": line["account_name"],
                        "account_code": line["account_code"],
                        "debit": float(line["debit"] or 0),
                        "credit": float(line["credit"] or 0),
                    }
                    for line in lines_rows
                ]

                journals.append(
                    {
                        "id": str(je_row["id"]),
                        "entry_number": je_row["journal_number"],
                        "posting_date": je_row["journal_date"].isoformat()
                        if je_row["journal_date"]
                        else None,
                        "description": je_row["description"],
                        "status": je_row["status"].lower()
                        if je_row["status"]
                        else "draft",
                        "total_debit": float(je_row["total_debit"] or 0),
                        "total_credit": float(je_row["total_credit"] or 0),
                        "lines": lines,
                    }
                )

            return {"journals": journals}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting journals for bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat jurnal faktur pembelian.")


# =============================================================================
# GET BILL PDF
# =============================================================================
@router.get("/{bill_id}/pdf")
async def get_bill_pdf(
    request: Request,
    bill_id: UUID,
    format: Literal["url", "inline"] = Query(
        "url",
        description="Response format: 'url' returns gateway path to the inline PDF (Unit 2), 'inline' returns PDF bytes",
    ),
):
    """
    Generate PDF for a bill (faktur pembelian).

    **Format options:**
    - `url` (default): Returns gateway path (?format=inline) for download/share; needs Bearer auth, no expiry (Unit 2)
    - `inline`: Returns PDF bytes directly for browser preview

    **Usage:**
    - For download button: use `?format=url` and redirect to returned URL
    - For inline preview: use `?format=inline` and embed in iframe/viewer
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        # Fetch bill with full details
        bill = await service.get_bill_v2(tenant_id=ctx["tenant_id"], bill_id=bill_id)

        if not bill:
            raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

        # Fetch tenant info for PDF header
        pool = await get_pool()
        async with pool.acquire() as conn:
            # PDF keluarga (3 Nov 2026): kop + kontak vendor + No. PO + syarat + keadaan cetak = SATU pelengkap
            # (services/cetak_bill.lengkapi_cetak_bill, sama dgn /api/documents/bill) -- dulu kop dirakit di sini
            from ..services.cetak_bill import lengkapi_cetak_bill
            bill = await lengkapi_cetak_bill(conn, ctx["tenant_id"], bill)

        # Generate PDF
        pdf_service = get_pdf_service()
        pdf_bytes = pdf_service.generate_bill_pdf(bill)

        # Generate filename
        invoice_num = bill.get("invoice_number") or str(bill_id)[:8]
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        filename = sanitize_filename(invoice_num) + ".pdf"

        if format == "inline":
            return StreamingResponse(
                BytesIO(pdf_bytes),
                media_type="application/pdf",
                headers={
                    "Content-Disposition": pdf_content_disposition(invoice_num),
                    "Cache-Control": "no-store",  # FIX_LOGO_CACHEBUST 2026-06-16
                },
            )

        # Unit 2: path relatif gateway, BUKAN presign MinIO (mati sejak port
        # publik ditutup 23 Sep) dan tanpa salinan PDF di bucket.
        from ..utils.pdf_url import respons_pdf_url
        return respons_pdf_url("bills", bill_id, filename)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating PDF for bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat PDF.")


# =============================================================================
# CREATE BILL
# =============================================================================
# P2P-1 (25 Okt 2026, MASTER): DIPARKIR -- pengganti POST /bills/v2 (idem BILL_CREATE + kalkulator v2). 0 pemakai FE/agen/log 14 hari.
@router.post("", response_model=CreateBillResponse, status_code=201, dependencies=[Depends(fitur_belum_tersedia)])
async def create_bill(request: Request, body: CreateBillRequest):
    """
    Create a new bill (faktur pembelian).

    - If `invoice_number` is not provided, it will be auto-generated.
    - Either `vendor_id` or `vendor_name` must be provided.
    - At least one item is required.

    This also creates:
    - An AP (Accounts Payable) record in the accounting kernel
    - A journal entry (DR Inventory/Expense, CR AP)
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        if not body.vendor_name and not body.vendor_id:
            raise HTTPException(
                status_code=400, detail="Vendor wajib diisi."
            )

        service = await get_bills_service()

        result = await service.create_bill(
            tenant_id=ctx["tenant_id"],
            request=body.model_dump(),
            user_id=ctx["user_id"],
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        galat_nomor = NOMOR.dari_pelanggaran_unik(e)
        if galat_nomor:
            raise galat_nomor from e
        logger.error(f"Error creating bill: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat faktur pembelian.")


# =============================================================================
# UPDATE BILL
# =============================================================================
# P2P-1: DIPARKIR -- pengganti PATCH /bills/v2/{id} (idem BILL_UPDATE, FOR UPDATE + TR.blok_ubah).
@router.patch("/{bill_id}", response_model=UpdateBillResponse, dependencies=[Depends(fitur_belum_tersedia)])
async def update_bill(request: Request, bill_id: UUID, body: UpdateBillRequest):
    """
    Update a bill.

    **Restrictions:**
    - Only bills with no payments can be updated
    - Voided bills cannot be updated
    """
    try:
        ctx = get_user_context(request)
        # Optimistic concurrency (opt-in If-Match): reject a stale write.
        from ..services.optimistic_concurrency import assert_if_match_row
        await assert_if_match_row(request, "bills", bill_id)
        service = await get_bills_service()

        result = await service.update_bill(
            tenant_id=ctx["tenant_id"],
            bill_id=bill_id,
            request=body.model_dump(exclude_unset=True),
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mengubah faktur pembelian.")


# =============================================================================
# DELETE BILL
# =============================================================================
@router.delete("/{bill_id}", response_model=DeleteBillResponse)
async def delete_bill(request: Request, bill_id: UUID, response: Response = None):
    """
    Delete a bill.

    **Restrictions:**
    - Only bills with no payments can be deleted
    - Use void endpoint for bills with payments
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        kunci = idem_buat.kunci_dari(request)  # AS-GP2 Law 14: kunci klien saja (BILL_DELETE)
        result = await service.delete_bill(
            tenant_id=ctx["tenant_id"], bill_id=bill_id, user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "isi": {}, "response": response} if kunci else None,
        )

        if not result["success"]:
            status_code = 404 if result["message"] == PESAN_TAGIHAN_TAK_ADA else 400  # 6a: konstanta bersama (dulu teks Inggris dicocokkan)
            raise HTTPException(status_code=status_code, detail=result["message"])
        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghapus faktur pembelian.")


# =============================================================================
# RECORD PAYMENT
# =============================================================================
def _galat_bayar(result: dict) -> HTTPException:
    """Hasil gagal service.record_payment -> galat. Blok penentu bayar_keluar_rencana membawa kode (mis. NOMINAL_HARUS_RUPIAH) ->
    galat BERKODE; selain itu kalimat polos seperti dulu (U2a: tagihan draf 422)."""
    status = result.get("status_code", 400)
    if result.get("code"):
        from ..services.galat_berkode import GalatBerkode
        return GalatBerkode(status, result["code"], result["message"])
    return HTTPException(status_code=status, detail=result["message"])


@router.post(
    "/{bill_id}/payments", response_model=RecordPaymentResponse, status_code=201
)
async def record_payment(request: Request, bill_id: UUID, body: RecordPaymentRequest, response: Response = None):
    """
    Record a payment for a bill.

    - Payment amount must not exceed the remaining balance
    - Creates a journal entry (DR AP, CR Kas/Bank)
    - Updates bill status automatically
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        service = await get_bills_service()

        # Law 14: X-Idempotency-Key (rute lama; inti bayar = POST /bill-payments yang sudah berkunci)
        from ..services import idem_buat
        kunci = idem_buat.kunci_dari(request)
        result = await service.record_payment(
            tenant_id=ctx["tenant_id"],
            bill_id=bill_id,
            request=body.model_dump(),
            user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "isi": body.model_dump(mode="json"), "response": response} if kunci else None,
        )

        if not result["success"]:
            raise _galat_bayar(result)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error recording payment for bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Gagal mencatat pembayaran: {e}")


@router.post("/{bill_id}/payments/preview")
async def preview_record_payment(request: Request, bill_id: UUID, body: RecordPaymentRequest):
    """Pratinjau POST /bills/{id}/payments (PAY-PREVIEW U1, 23 Okt 2026; mode jalur lama, nomor BP- lahir saat simpan). READ ONLY
    tanpa kunci; penentu = services/bayar_keluar_rencana.rencana_bayar_tagihan (SAMA dengan record_payment, dipanggil lagi di bawah
    kunci). Bentuk == POST /bill-payments/preview."""
    ctx = get_user_context(request)
    from ..services import bayar_keluar_rencana as BKR
    from ..services.nomor_bayar_keluar import perkiraan_nomor_pk
    pool = await get_pool()
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            r = await BKR.pratinjau_bayar_tagihan(conn, ctx["tenant_id"], bill_id, body.model_dump())
            # U-BP-NOMOR: perkiraan nomor BP- (rumus SAMA dengan get_next_journal_number(tenant, 'BP') di record_payment), baca saja
            nomor = await perkiraan_nomor_pk(conn, ctx["tenant_id"])  # == POST /bill-payments/preview (satu seri BP-)
        finally:
            await tr.rollback()  # pratinjau tak pernah menulis
    if r["after"] is None:
        raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)
    return {"success": True, "data": {
        "bill_id": str(bill_id), "action": "pay", "can_proceed": not r["blocks"],
        "payment_number_preview": nomor, "payment_number_estimated": True,
        "blocks": [{"code": b["code"], "message": b["message"]} for b in r["blocks"]],
        "before": r["before"], "after": r["after"], "journals": r["journals"], "bank_transactions": r["bank_transactions"],
        "bills": r["bills"], "pph": r.get("pph"), "payload": body.model_dump(mode="json"), "preview": True}}


# =============================================================================
# MARK AS PAID (Quick Action)
# =============================================================================
# P2P-1: DIPARKIR (dulu AS-GP7) -- bayar = POST /bill-payments atau POST /bills/{id}/payments (idem, sisa dari jurnal).
@router.patch("/{bill_id}/mark-paid", response_model=MarkPaidResponse, dependencies=[Depends(fitur_belum_tersedia)])
async def mark_bill_paid(request: Request, bill_id: UUID, body: MarkPaidRequest):
    """
    Mark a bill as fully paid.

    This is a convenience endpoint that pays the full remaining balance.
    Useful for swipe-to-pay actions in mobile apps.
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        service = await get_bills_service()

        result = await service.mark_paid(
            tenant_id=ctx["tenant_id"],
            bill_id=bill_id,
            request=body.model_dump(),
            user_id=ctx["user_id"],
        )

        if not result["success"]:
            raise _galat_bayar(result)

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error marking bill {bill_id} as paid: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menandai lunas.")


# =============================================================================
# VOID BILL
# =============================================================================
@router.post("/{bill_id}/void", response_model=VoidBillResponse)
async def void_bill(request: Request, bill_id: UUID, body: VoidBillRequest, response: Response = None):
    """
    Void a bill.

    - Reason is required for audit trail
    - DIBLOK bila ada pembayaran posted (sebut nomor + nominal) atau nota debit aktif diterapkan -- penentu SATU dgn
      POST /bills/{id}/void/preview (services/tagihan_aksi.blok_void). (Docstring lama "creates reversal journal entries if payments
      exist" SALAH: pembayaran tak pernah dibalik diam-diam; diukur 22 Okt.)
    - Jurnal tagihan dibalik (cermin), stok dikembalikan, qty tertagih PO dipulihkan
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        service = await get_bills_service()

        kunci = idem_buat.kunci_dari(request)  # AS-GP2 Law 14: kunci klien saja (BILL_VOID; alasan beda = 409)
        result = await service.void_bill(
            tenant_id=ctx["tenant_id"],
            bill_id=bill_id,
            request=body.model_dump(),
            user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "isi": body.model_dump(mode="json"), "response": response} if kunci else None,
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan faktur pembelian.")


# =============================================================================
# UPLOAD ATTACHMENT
# =============================================================================
@router.post(
    "/{bill_id}/attachments", response_model=UploadAttachmentResponse, status_code=201
)
async def upload_attachment(
    request: Request,
    bill_id: UUID,
    file: UploadFile = File(..., description="Image or PDF file (max 5MB)"),
):
    """Upload an attachment to a bill (stored in MinIO)."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        # Validate file size (5MB max)
        content = await file.read()
        if len(content) > 5 * 1024 * 1024:
            raise HTTPException(status_code=400, detail="Ukuran berkas melebihi batas 5 MB.")
        await file.seek(0)

        # L2: satu sumber aturan lampiran (dulu 4 tipe di sini + 6 di storage).
        from ..attachment_limits import baca_lampiran_atau_400

        tipe, _isi = await baca_lampiran_atau_400(file)

        tenant_id = ctx["tenant_id"]
        user_id = ctx["user_id"]
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

            # Verify bill exists
            bill = await conn.fetchrow(
                "SELECT id FROM bills WHERE id = $1 AND tenant_id = $2",
                bill_id,
                tenant_id,
            )
            if not bill:
                raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

            # Upload to MinIO
            # storage_service already imported at top level
            storage = get_storage_service()
            result = await storage.upload_file(
                file=file,
                tenant_id=tenant_id,
                category="bill-attachments",
            )

            # Insert into bill_attachments
            import uuid as uuid_mod

            attachment_id = uuid_mod.uuid4()
            await conn.execute(
                """INSERT INTO bill_attachments (id, bill_id, filename, file_path, file_size, mime_type, uploaded_by)
                   VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                attachment_id,
                bill_id,
                file.filename,
                result.file_path,
                len(content),
                tipe,
                user_id,
            )

            return {
                "success": True,
                "data": {
                    "id": str(attachment_id),
                    "filename": file.filename,
                    # Unit 1b: path relatif gateway, BUKAN result.url (presign).
                    "url": url_unduh_lampiran(
                        _BILL_ATT_MODUL_URL, bill_id, attachment_id
                    ),
                    "size": len(content),
                    "mime_type": tipe,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error uploading attachment for bill {bill_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal mengunggah lampiran.")


# =============================================================================
# LIST BILL ATTACHMENTS
# =============================================================================
@router.get("/{bill_id}/attachments")
async def list_bill_attachments(
    request: Request,
    bill_id: UUID,
):
    """List attachments for a bill with signed URLs."""
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

        bill = await conn.fetchrow(
            "SELECT id FROM bills WHERE id = $1 AND tenant_id = $2",
            bill_id,
            tenant_id,
        )
        if not bill:
            raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

        rows = await conn.fetch(
            """SELECT sa.id, sa.filename, sa.file_path, sa.file_size, sa.mime_type, sa.uploaded_at, sa.uploaded_by, COALESCE(NULLIF(trim(up.display_name), ''), NULLIF(trim(u.fullname), ''), NULLIF(trim(u.name), ''), u.email) AS uploaded_by_name FROM bill_attachments sa LEFT JOIN "User" u ON u.id = sa.uploaded_by::text LEFT JOIN user_profiles up ON up.user_id = u.id WHERE sa.bill_id = $1 ORDER BY sa.uploaded_at DESC""",
            bill_id,
        )

        attachments = []
        for r in rows:
            attachments.append(
                {
                    "id": str(r["id"]),
                    "filename": r["filename"],
                    # Unit 1b: path relatif rute download (stream lewat gateway).
                    "url": url_unduh_lampiran(_BILL_ATT_MODUL_URL, bill_id, r["id"]),
                    "size": r["file_size"],
                    "mime_type": r["mime_type"],
                    "uploaded_at": r["uploaded_at"].isoformat()
                    if r["uploaded_at"]
                    else None,
                    "uploaded_by_name": r["uploaded_by_name"],
                }
            )

        # FIX_DOCLINK_PAYMENT (2026-06-15): UNION document_attachments linked to
        # this bill (entity_type='bill') — e.g. a chat-uploaded bukti transfer
        # dual-linked at bill_payment confirm. Legacy bill_attachments only held
        # manual dashboard uploads, so chat-origin docs never surfaced here.
        # Mirrors bill_payments.list_payment_attachments; same item shape so the
        # FE Lampiran renders unchanged.
        try:
            _seen_ids = {a["id"] for a in attachments}
            doc_rows = await conn.fetch(
                """SELECT d.id, d.file_name, d.file_size, d.file_type, d.file_url,
                          d.storage_type, d.uploaded_at
                   FROM document_attachments da
                   JOIN documents d ON da.document_id = d.id
                   WHERE da.tenant_id = $1 AND da.entity_type = 'bill'
                     AND da.entity_id = $2 AND d.deleted_at IS NULL
                   ORDER BY da.display_order, da.attached_at DESC""",
                tenant_id,
                bill_id,
            )
            for r in doc_rows:
                if str(r["id"]) in _seen_ids:
                    continue
                attachments.append(
                    {
                        "id": str(r["id"]),
                        "filename": r["file_name"],
                        # Unit 1b/U1: semua baris -> rute download faktur ini
                        # (melayani sumber document_attachments juga).
                        "url": url_lampiran_dokumen(
                            _BILL_ATT_MODUL_URL,
                            bill_id,
                            r["id"],
                            r["storage_type"],
                            r["file_url"],
                        ),
                        "size": r["file_size"],
                        "mime_type": r["file_type"],
                        "uploaded_at": r["uploaded_at"].isoformat()
                        if r["uploaded_at"]
                        else None,
                        "uploaded_by_name": None,
                    }
                )
        except Exception as _doc_err:
            logger.warning(
                f"[FIX_DOCLINK_PAYMENT] bill document_attachments union skipped: {_doc_err}"
            )

        return {"attachments": attachments}


# =============================================================================
# DELETE BILL ATTACHMENT
# =============================================================================
@router.delete("/{bill_id}/attachments/{attachment_id}")
async def delete_bill_attachment(
    request: Request,
    bill_id: UUID,
    attachment_id: UUID,
):
    """Delete a bill attachment from storage and database."""
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

        row = await conn.fetchrow(
            """SELECT ba.id, ba.file_path FROM bill_attachments ba
               JOIN bills b ON b.id = ba.bill_id
               WHERE ba.id = $1 AND ba.bill_id = $2 AND b.tenant_id = $3""",
            attachment_id,
            bill_id,
            tenant_id,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")

        # Delete from MinIO
        # storage_service already imported at top level
        storage = get_storage_service()
        try:
            await storage.delete_file(row["file_path"])
        except Exception:
            pass  # File may already be gone

        # Delete from DB
        await conn.execute("DELETE FROM bill_attachments WHERE id = $1", attachment_id)

        return {"success": True, "message": "Lampiran dihapus."}


# =============================================================================
# V2 ENDPOINTS - Extended for Pharmacy
# =============================================================================


@router.post("/v2", response_model=CreateBillResponseV2, status_code=201)
async def create_bill_v2(request: Request, body: CreateBillRequestV2, response: Response = None):
    """
    Create a new pharmacy bill with extended fields (V2).

    **Features:**
    - Multi-level discounts: item, invoice, cash
    - Tax calculation: 0%, 11%, or 12%
    - Auto-create vendor if vendor_name provided without vendor_id
    - Auto-generate invoice number (format: PB-YYMM-0001)
    - Pharmacy fields: batch_no, exp_date, bonus_qty

    **Status options:**
    - `draft`: Bill saved but not posted (can be edited)
    - `posted`: Bill posted to accounting (creates AP and journal)

    **Discount rules:**
    - invoice_discount: use percent OR amount (percent takes precedence)
    - cash_discount: use percent OR amount (percent takes precedence)
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        if not body.vendor_name and not body.vendor_id:
            raise HTTPException(
                status_code=400, detail="Vendor wajib diisi."
            )

        # Law 14: X-Idempotency-Key (pola idem_buat; kunci satu per buka form). Format salah -> 400; kunci sama + badan beda -> 409.
        from ..services import idem_buat
        kunci = idem_buat.kunci_dari(request)
        service = await get_bills_service()
        async with (await get_pool()).acquire() as _c:   # SERIAL_WAJIB draf (putusan MASTER 29 Nov): penentu SAMA dgn /calculate
            await TS.tolak(_c, ctx["tenant_id"], body.model_dump().get("items") or [])
        result = await service.create_bill_v2(
            tenant_id=ctx["tenant_id"],
            request=body.model_dump(),
            user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "body": body, "response": response} if kunci else None,
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except asyncpg.exceptions.UniqueViolationError as e:
        logger.error(f"Duplicate bill: {e}")
        # balapan serentak nomor yang sama: UNIQUE (tenant, invoice_number) = penegak akhir -> 409 (hanya indeks nomor)
        galat_nomor = NOMOR.dari_pelanggaran_unik(e)
        if galat_nomor:
            raise galat_nomor from e
        raise HTTPException(status_code=409, detail="Data bertabrakan dengan data yang sudah ada.")
    except asyncpg.exceptions.ForeignKeyViolationError as e:
        logger.error(f"Foreign key error: {e}")
        raise HTTPException(
            status_code=400,
            detail="Data tidak valid: vendor atau produk tidak ditemukan",
        )
    except asyncpg.exceptions.CheckViolationError as e:
        logger.error(f"Check constraint error: {e}")
        raise HTTPException(
            status_code=400,
            detail="Data tidak valid: nilai di luar batas yang diizinkan",
        )
    except ValueError as e:
        logger.error(f"Validation error: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error creating bill v2: {e}", exc_info=True)
        # Include error type for debugging
        error_type = type(e).__name__
        raise HTTPException(
            status_code=500, detail=f"Gagal membuat faktur: {error_type} - {str(e)}"
        )


@router.post("/{bill_id}/post", response_model=CreateBillResponseV2)
async def post_bill(request: Request, bill_id: UUID, response: Response = None,
                    skip_deposit_ids: List[str] = Query(default=[], description="Berulang atau dipisah koma")):
    """
    Post a draft bill to accounting.

    This action:
    - Creates an AP (Accounts Payable) record
    - Creates a journal entry (DR Inventory/Expense, CR AP)
    - Changes status from 'draft' to 'posted'

    **Important:** Once posted, a bill cannot be edited. Void and recreate if needed.
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        service = await get_bills_service()
        kunci = idem_buat.kunci_dari(request)  # AS-GP2 Law 14: kunci klien saja (BILL_POST)
        from ..services import ump_terap_otomatis as UTO
        _skip = UTO.urai_skip(skip_deposit_ids)  # UMP-PO U-B: uang muka yang dilewati pengguna (cermin SI)
        result = await service.post_bill(
            tenant_id=ctx["tenant_id"], bill_id=bill_id, user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "isi": ({"skip_deposit_ids": sorted(_skip)} if _skip else {}), "response": response}
            if kunci else None,
            skip_deposit_ids=_skip,
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting bill {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memposting faktur pembelian.")


@router.patch("/v2/{bill_id}", response_model=CreateBillResponseV2)
async def update_bill_v2(request: Request, bill_id: UUID, body: UpdateBillRequestV2, response: Response = None):
    """
    Update a draft bill (V2).

    **Restrictions:**
    - Only draft bills can be updated
    - Posted, paid, or voided bills cannot be edited

    If items are provided, all existing items will be replaced.
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        service = await get_bills_service()
        kunci = idem_buat.kunci_dari(request)  # AS-GP2 Law 14: kunci klien saja (BILL_UPDATE; badan beda = 409)
        if body.model_dump(exclude_unset=True).get("items"):   # SERIAL_WAJIB draf: penentu SAMA dgn /edit/preview
            async with (await get_pool()).acquire() as _c:
                await TS.tolak(_c, ctx["tenant_id"], body.model_dump(exclude_unset=True)["items"])
        result = await service.update_bill_v2(
            tenant_id=ctx["tenant_id"],
            bill_id=bill_id,
            request=body.model_dump(exclude_unset=True),
            user_id=ctx["user_id"],
            idem={"ctx": ctx, "kunci": kunci, "isi": body.model_dump(mode="json", exclude_unset=True), "response": response} if kunci else None,
        )

        if not result["success"]:
            raise HTTPException(status_code=400, detail=result["message"])

        return result

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating bill v2 {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mengubah faktur pembelian.")


@router.get("/v2/{bill_id}", response_model=BillDetailResponse)
async def get_bill_v2(request: Request, bill_id: UUID):
    """
    Get detailed information for a single bill with V2 fields.

    Includes:
    - Extended calculation breakdown (subtotal, discounts, DPP, tax)
    - Pharmacy fields (batch_no, exp_date, bonus_qty)
    - Status v2 (draft, posted, paid, void)
    """
    try:
        ctx = get_user_context(request)
        service = await get_bills_service()

        bill = await service.get_bill_v2(tenant_id=ctx["tenant_id"], bill_id=bill_id)

        if not bill:
            raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

        pool = await get_pool()
        async with pool.acquire() as conn:  # BUG-069 REOPEN: penentu SAMA dengan pratinjau ND dari faktur
            aksi_t = await _ND.aksi_tersedia_tagihan(conn, ctx["tenant_id"], bill_id)
            bill["aksi_tersedia"] = await aksi_tersedia_fpb(conn, ctx, bill_id)  # gelombang 3 BELI: di DALAM data, satu transaksi RO
        return {"success": True, "data": bill, "aksi_tersedia": aksi_t}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bill v2 {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat faktur pembelian.")


@router.post("/calculate", response_model=CalculateBillResponse)
async def calculate_bill_totals(request: Request, body: CalculateBillRequestV2):
    """Pratinjau BUAT form Faktur Pembelian tanpa menyimpan (kontrak tahap 2, 22 Okt 2026; sejajar PO /calculate a1599359).
    Penentu SATU dengan POST /bills/v2 (services/tagihan_rencana): blok (vendor milik tenant, due_date, item) + kalkulator YANG SAMA
    (pajak kepala 0 bila ada pajak per baris; PPN per baris ikut grand_total). READ ONLY tanpa kunci; 200 walau diblok.
    `calculation` = bentuk lama (kepala, kini == nilai tersimpan); `data` = {ok, blocks, kepala, pajak_per_baris, items[], payload}."""
    from ..services import tagihan_rencana as TR
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        req = body.model_dump()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                bloks = await TR.blok_buat(conn, ctx["tenant_id"], req)
                h = await TR.hitung(conn, ctx["tenant_id"], req)
                peringatan = await PPNV.peringatan(conn, ctx["tenant_id"], req.get("vendor_id"), h["akhir"]["tax_amount"])  # BUG-030-BE
                from ..services import dimensi_barang as DIMB
                peringatan = list(peringatan) + await DIMB.peringatan_baris(conn, ctx["tenant_id"], req.get("items") or [], "beli")  # V517
                seri_info, seri_blok = await TS.nilai(conn, ctx["tenant_id"], req.get("items") or [])  # BUG-449 V519
                if req.get("status") == "posted":  # QTY-DASAR R1: == create_bill_v2 posted (blok_satuan_buat SAMA)
                    from ..services.bills_service import blok_satuan_buat
                    bs = [{"code": x["code"], "message": x["message"]} for x in await blok_satuan_buat(conn, ctx["tenant_id"], req.get("items") or [])]
                else:
                    bs = []
        if req.get("status") == "posted":  # SI-FPB-RP0: == create_bill_v2 posted
            from ..services.dokumen_nol import blok_faktur_nol
            bloks = bloks + blok_faktur_nol("bill", h["akhir"]["grand_total"]) + bs
        j = TR.hitung_json(req, h)
        TS.tempel(j.get("items"), seri_info)
        bloks = bloks + seri_blok
        kepala = {k: j[k] for k in ("subtotal", "item_discount_total", "invoice_discount_total", "cash_discount_total", "dpp", "tax_amount", "grand_total")}
        return {"success": True, "calculation": kepala,
                "data": {"ok": not bloks, "blocks": bloks, "peringatan": peringatan, **j, "payload": body.model_dump(mode="json")}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calculating bill: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghitung faktur pembelian.")


@router.post("/{bill_id}/edit/preview")
async def preview_edit_bill(request: Request, bill_id: UUID, body: UpdateBillRequestV2):
    """Pratinjau UBAH draf (badan = PATCH /bills/v2/{id}): blok penentu SATU dgn update_bill_v2 (tagihan_rencana.blok_ubah: bukan draf,
    vendor bukan milik tenant, due_date/items dikosongkan) + angka sesudah bila items dikirim (kalkulator SATU). READ ONLY tanpa kunci; 200.
    payload = badan PATCH (hanya medan yang dikirim)."""
    from ..services import tagihan_rencana as TR
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        req = body.model_dump(exclude_unset=True)
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                bill = await conn.fetchrow(
                    "SELECT id, invoice_number, status_v2, vendor_id, tax_rate, tax_code_id FROM bills WHERE id = $1 AND tenant_id = $2",
                    bill_id, ctx["tenant_id"])
                if not bill:
                    raise HTTPException(status_code=404, detail="Faktur pembelian tidak ditemukan.")
                bloks = await TR.blok_ubah(conn, ctx["tenant_id"], bill, req)
                angka = None
                if req.get("items"):
                    h = await TR.hitung(conn, ctx["tenant_id"], req)
                    angka = TR.hitung_json(req, h)
                    _si, _sb = await TS.nilai(conn, ctx["tenant_id"], req["items"])   # BUG-449 V519: nomor yang diisi dinilai
                    TS.tempel(angka.get("items"), _si)
                    bloks = list(bloks) + _sb
        out = {"bill_id": str(bill["id"]), "invoice_number": bill["invoice_number"], "status": bill["status_v2"],
               "ok": not bloks, "blocks": bloks, "payload": body.model_dump(mode="json", exclude_unset=True)}
        if angka is not None:
            out.update(angka)
        return {"success": True, "data": out}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing bill edit {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat pratinjau ubah faktur pembelian.")


# =============================================================================
# ACTIVITY ENDPOINT
# =============================================================================


@router.get("/{bill_id}/activity", response_model=BillActivityResponse)
async def get_bill_activity(request: Request, bill_id: UUID):
    """
    Get activity log / audit trail for a bill.

    Derives activities from:
    - Bill creation (created_at)
    - Bill payments (from bill_payments table)
    - Status changes (voided_at)
    - Updates (updated_at differs from created_at)

    This is a READ-ONLY endpoint.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Verify bill exists and get bill data
            bill = await conn.fetchrow(
                """
                SELECT
                    b.id, b.invoice_number, b.created_at, b.updated_at,
                    b.voided_at, b.voided_reason, b.created_by,
                    b.status_v2, b.posted_at, b.posted_by, b.amount,
                    u.name as creator_name, u.fullname as creator_fullname, up.display_name AS creator_profil
                FROM bills b
                LEFT JOIN "User" u ON b.created_by::text = u.id
                LEFT JOIN user_profiles up ON up.user_id = u.id
                WHERE b.id = $1 AND b.tenant_id = $2
                """,
                bill_id,
                ctx["tenant_id"],
            )

            if not bill:
                raise HTTPException(status_code=404, detail=PESAN_TAGIHAN_TAK_ADA)

            activities = []

            # 1. Bill created activity
            creator_name = nama_pengguna(bill["creator_profil"], bill["creator_fullname"], bill["creator_name"]) or "System"
            activities.append(
                BillActivity(
                    id=f"{bill_id}-created",
                    type="created",
                    description="Faktur dibuat",
                    actor_name=creator_name,
                    timestamp=bill["created_at"].isoformat()
                    if bill["created_at"]
                    else None,
                    amount=bill["amount"],
                    details=f"Invoice #{bill['invoice_number']}",
                )
            )

            # 2. Bill posted activity (if status_v2 is posted and posted_at exists)
            if bill["posted_at"] and bill["posted_at"] != bill["created_at"]:
                poster_name = (await nama_untuk(conn, [bill["posted_by"]], cadangan_email=False)).get(
                    str(bill["posted_by"])) or "System"  # 7 Okt: rantai SATU

                activities.append(
                    BillActivity(
                        id=f"{bill_id}-posted",
                        type="status_changed",
                        description="Faktur diposting",
                        actor_name=poster_name,
                        timestamp=bill["posted_at"].isoformat()
                        if bill["posted_at"]
                        else None,
                        old_value="draft",
                        new_value="posted",
                    )
                )

            # 3. Payment activities
            payments = await conn.fetch(
                """
                SELECT
                    bp.id, bpa.amount_applied as amount, bp.payment_date, bp.payment_method,
                    bp.reference_number as reference, bp.notes, bp.created_at, bp.created_by,
                    u.name as payer_name, u.fullname as payer_fullname, up.display_name AS payer_profil
                FROM bill_payments_v2 bp
                JOIN bill_payment_allocations bpa ON bpa.payment_id = bp.id AND bpa.bill_id = $1
                LEFT JOIN "User" u ON bp.created_by::text = u.id
                LEFT JOIN user_profiles up ON up.user_id = u.id
                WHERE bp.status != 'voided'
                ORDER BY bp.created_at ASC
                """,
                bill_id,
            )

            for payment in payments:
                payer_name = (
                    nama_pengguna(payment["payer_profil"], payment["payer_fullname"], payment["payer_name"]) or "System"
                )
                method_display = {
                    "cash": "tunai",
                    "transfer": "transfer",
                    "check": "cek/giro",
                    "other": "lainnya",
                }.get(payment["payment_method"], payment["payment_method"])

                activities.append(
                    BillActivity(
                        id=str(payment["id"]),
                        type="payment",
                        description=f"Pembayaran {method_display}",
                        actor_name=payer_name,
                        timestamp=payment["created_at"].isoformat()
                        if payment["created_at"]
                        else None,
                        amount=payment["amount"],
                        details=payment["reference"] or payment["notes"],
                    )
                )

            # 4. Voided activity
            if bill["voided_at"]:
                activities.append(
                    BillActivity(
                        id=f"{bill_id}-voided",
                        type="voided",
                        description="Faktur dibatalkan",
                        actor_name="System",  # void doesn't track who voided
                        timestamp=bill["voided_at"].isoformat(),
                        details=bill["voided_reason"],
                    )
                )

            # 5. Updated activity (if updated_at is significantly different from created_at)
            if bill["updated_at"] and bill["created_at"]:
                time_diff = (bill["updated_at"] - bill["created_at"]).total_seconds()
                # Only show update if more than 1 minute after creation
                if time_diff > 60:
                    activities.append(
                        BillActivity(
                            id=f"{bill_id}-updated",
                            type="updated",
                            description="Faktur diperbarui",
                            actor_name="System",
                            timestamp=bill["updated_at"].isoformat(),
                        )
                    )

            # Sort by timestamp descending (most recent first)
            activities.sort(
                key=lambda x: x.timestamp if x.timestamp else "", reverse=True
            )

            return BillActivityResponse(activities=activities)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bill activity for {bill_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat riwayat faktur pembelian.")


@router.get("/{bill_id}/attachments/{attachment_id}/download")
async def download_bill_attachment(
    request: Request,
    bill_id: UUID,
    attachment_id: UUID,
):
    """Stream satu lampiran faktur pembelian lewat gateway (Unit 1b).

    Dua sumber (lihat _BILL_ATT_SQL_UNDUH_*): bill_attachments dulu, lalu
    documents via document_attachments entity_type='bill'. Izin: pola READ
    `purchase_invoice` (modul yang sama dengan GET .../attachments). Baris
    local / objek hilang -> 404 (dulu 500); nama berkas disanitasi.
    """
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            row = await conn.fetchrow(
                _BILL_ATT_SQL_UNDUH_LAMA, attachment_id, bill_id, tenant_id
            )
            if not row:
                row = await conn.fetchrow(
                    _BILL_ATT_SQL_UNDUH_DOKUMEN, attachment_id, bill_id, tenant_id
                )
    if not row:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")

    return stream_lampiran(row, get_storage_service())


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL FAKTUR PEMBELIAN (gelombang 3 BELI, kontrak KONTRAK-jualbeli-aksi-standar-so §9; kunci = KUNCI-aksi-detail-per-modul §11,
# hanya jenis tulis, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail); isian wajib (alasan,
# nominal, rekening, tagihan tujuan, tanggal) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_FPB = ("fpbayar", "fpposting", "fphapus", "fpbatal", "fpnd")
KEADAAN_BAYAR_FPB = ("TAGIHAN_TIDAK_DITEMUKAN", "TAGIHAN_DIBATALKAN", "TAGIHAN_DRAF")


async def aksi_tersedia_fpb(conn, ctx: dict, bill_id) -> dict:
    """{kunci: {tersedia, alasan}} di DALAM data detail faktur pembelian (aksi_tersedia.nota_debit level ATAS tetap utuh sampai FE pindah;
    `fpnd` = penentu YANG SAMA). Pemanggil TIDAK di dalam transaksi."""
    from ..services import aksi_detail as AD
    from ..services import bayar_keluar_rencana as BKR
    from ..services import tagihan_aksi as TA
    tid = ctx["tenant_id"]

    async def fpbayar(c):  # nominal/rekening/tanggal = isian; sisa <= 0 = keadaan
        r = await BKR.rencana_bayar_tagihan(c, tid, bill_id, {"amount": 0}, pratinjau=True)
        a = AD.alasan_blok(r["blocks"], KEADAAN_BAYAR_FPB)
        if a:
            return a
        return BKR.kalimat_tagihan_lunas(r["bill"]["invoice_number"]) if r.get("remaining") is not None and r["remaining"] <= 0 else None

    async def fpposting(c):
        return AD.alasan_blok((await TA.rencana_posting(c, tid, bill_id))["blocks"], None)

    async def fphapus(c):  # == POST /bills/{id}/delete/preview
        b = await c.fetchrow("SELECT id, amount_paid, status, status_v2, accounting_status, operational_status FROM bills "
                             "WHERE id = $1 AND tenant_id = $2", bill_id, tid)
        return AD.alasan_blok(TA.blok_hapus(b, await TA.ref_hapus(c, bill_id)), None)

    async def fpbatal(c):
        return AD.alasan_blok((await TA.rencana_void(c, tid, bill_id))["blocks"], None)

    async def fpnd(c):
        x = (await _ND.aksi_tersedia_tagihan(c, tid, bill_id))["nota_debit"]
        return None if x["tersedia"] else x["alasan"]

    fn = {"fpbayar": fpbayar, "fpposting": fpposting, "fphapus": fphapus, "fpbatal": fpbatal, "fpnd": fpnd}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_FPB])

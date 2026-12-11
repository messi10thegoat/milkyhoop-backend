"""
Purchase Orders Router - Pesanan Pembelian

Endpoints for managing purchase orders (PO) for procurement.
IMPORTANT: PO does NOT create journal entries - journal is created only when Bill is created.

Flow:
1. Create draft PO
2. Send PO to vendor
3. Receive goods (partial or full)
4. Convert to Bill (creates journal entry via bill posting)
5. Close or Cancel PO

Status Flow:
draft -> sent -> partial_received/received -> partial_billed/billed -> closed
                                                                     ↓
                                                                cancelled

Endpoints:
- GET    /purchase-orders              - List purchase orders
- GET    /purchase-orders/pending      - Pending POs
- GET    /purchase-orders/summary      - Summary statistics
- GET    /purchase-orders/{id}         - Get PO detail
- POST   /purchase-orders              - Create draft PO
- PATCH  /purchase-orders/{id}         - Update draft/sent PO
- DELETE /purchase-orders/{id}         - Delete draft PO
- POST   /purchase-orders/{id}/send    - Mark as sent
- POST   /purchase-orders/{id}/receive - Record goods receipt
- POST   /purchase-orders/{id}/to-bill - Convert to Bill
- POST   /purchase-orders/{id}/cancel  - Cancel PO
- POST   /purchase-orders/{id}/close   - Close completed PO
- GET    /vendors/{id}/purchase-orders - POs for vendor
"""

from fastapi import APIRouter, HTTPException, Request, Query
from typing import Optional, Literal
from uuid import UUID
import logging
import asyncpg
from datetime import date
from decimal import Decimal, ROUND_HALF_UP

from ..utils.tanggal_tenant import tanggal_dokumen
from ..services.tanggal_uang_muka import tgl as _tgl_id  # BUG-095: "7 Nov 2026"
from ..services import po_daftar as PD  # P-U2: keadaan/aksi/position_text/documents SERVER (satu sumber)
from ..services import nomor_dokumen as NOMOR  # BUG-149: nomor dokumen SATU aturan
from ..services import po_agregat as PA  # #4 agregat Workspace (cermin so_agregat Q-012)
from ..services import po_hitung as PH  # P-U2 sisi tulis: uang Decimal 2dp HALF_UP (satu sumber)
from ..services import ppn_vendor as PPNV  # BUG-030-BE: peringatan PPN vendor bukan PKP (non-fatal)
from ..services import idem_buat  # idempotensi header X-Idempotency-Key (pola W0)
from ..services import grn_ditolak as GT  # BUG-203: teks ditolak + petunjuk sisa
from ..services.galat_berkode import GalatBerkode  # BUG-203: ITEMS_KOSONG berkode
from ..services import jual_bawah_hpp as JB  # BUG-207: peringatan biaya terima janggal
from ..services import po_alamat_kirim as PAK  # BUG-216: alamat kirim bawaan
from ..services import po_draft_pesan_ulang as PDP  # PU-1: Pesan ulang -> PO draf per vendor
from ..services import po_rencana as PR  # kontrak PO tahap 2: penentu per aksi = SATU sumber tulis + pratinjau
from ..services import grn_rencana as G  # Penerimaan Barang (GRN) di balik flag penerimaan_barang_v1
from ..services import audit_dokumen as _ad  # AUDIT-DOKUMEN: jejak audit kirim/batal/tutup + nama event (Law 12)
from ..services.so_riwayat import catat_riwayat  # riwayat beraktor (audit_logs) -- GET /{id}/history
from ..services.po_cetak import termin_syarat  # BUG-205: teks syarat bayar (satu fungsi: detail + PDF)
from ..services.termin_bayar import tentukan_jatuh_tempo_tagihan  # jatuh tempo tagihan = termin vendor (penentu SAMA tulis + pratinjau)
from fastapi import Response

from ..schemas.purchase_orders import (
    CreatePurchaseOrderRequest,
    UpdatePurchaseOrderRequest,
    ReceiveGoodsRequest,
    ConvertToBillRequest,
    CancelPurchaseOrderRequest,
    ReceivePreviewRequest,
    CancelPreviewRequest,
    ToBillPreviewRequest,
    PurchaseOrderResponse,
    PurchaseOrderDetailResponse,
    PurchaseOrderListResponse,
    PurchaseOrderSummaryResponse,
    PoDraftRequest,
    PoDraftPreviewResponse,
    PoDraftBuatResponse,
    PurchaseOrderItemCreate,
)

logger = logging.getLogger(__name__)

from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Connection pool


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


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


def _kunci_idem(request):
    """X-Idempotency-Key (alias Idempotency-Key) atau None; tanpa header = perilaku lama. Objek uji tanpa .headers -> None."""
    if getattr(request, "headers", None) is None:
        return None
    return idem_buat.kunci_dari(request)


async def _kunci_po(conn, tenant_id: str, po_id, kolom: str = "*"):
    """Law 13: kunci PO (advisory, per tenant+id) lalu baca FOR UPDATE; semua pemeriksaan status SESUDAHNYA di dalam lock. None bila tak ada."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"PO:{tenant_id}:{po_id}")
    return await conn.fetchrow(
        f"SELECT {kolom} FROM purchase_orders WHERE id = $1 AND tenant_id = $2 FOR UPDATE", po_id, tenant_id)  # nosec B608


async def bawaan_termin(conn, tenant_id: str, termin_body, vendor_id):
    """BUG-205: syarat bayar yang DISIMPAN di PO baru = isian (0..HARI_MAKS) atau, bila kosong, termin vendor SAAT ITU (snapshot; tak mengikuti vendor
    sesudahnya). Tanpa vendor / vendor tanpa termin sah -> None (tak ada syarat bayar tercatat)."""
    from ..services.termin_bayar import HARI_MAKS
    if termin_body is not None:
        return int(termin_body)
    if not vendor_id:
        return None
    n = await conn.fetchval("SELECT payment_terms_days FROM vendors WHERE id = $1::uuid AND tenant_id = $2", str(vendor_id), tenant_id)
    return int(n) if n is not None and 0 <= int(n) <= HARI_MAKS else None


async def _vendor_tenant(conn, tenant_id: str, vendor_id):
    """Law 24: vendor_id WAJIB milik tenant (422 bila bukan). None bila vendor_id kosong."""
    v, bloks = await PR.blok_vendor(conn, tenant_id, vendor_id)  # penentu SAMA dengan /calculate
    _tolak(bloks)
    return v


def _tolak(bloks: list) -> None:
    """Endpoint TULIS: blok pertama -> galat HTTP. 400 = pesan teks (bentuk lama); selain itu {code, message}."""
    if not bloks:
        return
    b = bloks[0]
    if b["status"] == 400:
        raise HTTPException(status_code=400, detail=b["message"])
    raise HTTPException(status_code=b["status"], detail={"code": b["code"], "message": b["message"]})


async def _simpan_baris(conn, po_id, baris: list):
    for idx, item in enumerate(baris, 1):
        await conn.execute(
            """
            INSERT INTO purchase_order_items (
                po_id, item_id, item_code, description,
                quantity, unit, unit_price,
                discount_percent, discount_amount,
                tax_code, tax_rate, tax_amount,
                subtotal, total, line_number
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
        """,
            po_id,
            UUID(item["item_id"]) if item.get("item_id") else None,
            item.get("item_code"),
            item["description"],
            Decimal(str(item["quantity"])),
            item.get("unit"),
            item["unit_price"],
            Decimal(str(item.get("discount_percent", 0))),
            item["discount_amount"],
            item.get("tax_code"),
            Decimal(str(item.get("tax_rate", 0))),
            item["tax_amount"],
            item["subtotal"],
            item["total"],
            idx,
        )


async def _hitung_ulang_total(conn, po_id, tenant_id: str):
    """Total header dari baris DB + diskon/pajak header (trigger DB penimpa total sudah di-DROP, V435). Dipanggil sesudah SETIAP tulis baris/header."""
    po = await conn.fetchrow("SELECT discount_percent, discount_amount, tax_rate FROM purchase_orders WHERE id = $1", po_id)
    baris = await conn.fetch("SELECT subtotal, discount_amount, tax_amount FROM purchase_order_items WHERE po_id = $1", po_id)
    t = (await PR.hitung_po(conn, tenant_id, [dict(b) for b in baris], po["discount_percent"], po["discount_amount"], po["tax_rate"]))["header"]
    await conn.execute(
        "UPDATE purchase_orders SET subtotal = $2, discount_amount = $3, tax_amount = $4, total_amount = $5, updated_at = NOW() WHERE id = $1",
        po_id, t["subtotal"], t["discount_amount"], t["tax_amount"], t["total_amount"])
    return t


# U-SI-LAW (2 Nov 2026): calculate_item_totals DIHAPUS -- kode mati (nol pemanggil); aturan baris PO SATU sumber: services/po_hitung.hitung_baris.


# =============================================================================
# LIST PURCHASE ORDERS
# =============================================================================


@router.get("", response_model=PurchaseOrderListResponse)
async def list_purchase_orders(
    request: Request,
    status: Optional[
        Literal[
            "all",
            "draft",
            "sent",
            "partial_received",
            "received",
            "partial_billed",
            "billed",
            "closed",
            "cancelled",
        ]
    ] = Query("all"),
    vendor_id: Optional[str] = Query(None),
    search: Optional[str] = Query(
        None, description="Cari no. PO, vendor, no. referensi, catatan (semua kata wajib cocok)"
    ),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    # 22 Okt 2026 (P-U2, aditif): page/per_page/offset di samping skip/limit (prioritas offset > page > skip; per_page = alias limit)
    page: int = Query(1, ge=1),
    per_page: Optional[int] = Query(None, ge=1, le=100),
    offset: Optional[int] = Query(None, ge=0),
    sort_by: Literal["po_date", "po_number", "total_amount", "created_at"] = Query(
        "created_at"
    ),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    aksi: Optional[Literal["perlu_dikirim", "telat_terima", "perlu_ditagih", "draf_tagihan", "perlu_diterima", "bisa_diterima"]] = Query(None),
    with_totals: bool = Query(False),
):
    """Daftar Pesanan Pembelian. Aditif (P-U2): terima_*, position_text, aksi (pill PARTISI), amount_*/sisa_ditagih TURUNAN dari baris,
    documents/doc_count, ?aksi=, ?with_totals=true (sum_total/sum_sisa atas SEMUA hasil filter), page/per_page/offset + has_more,
    urutan deterministik (`, id`)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        _i = lambda v, d: v if isinstance(v, int) and not isinstance(v, bool) else d  # noqa: E731  (panggilan langsung = objek Query)
        _limit = _i(per_page, None) or _i(limit, 20)
        _offset = _i(offset, None)
        _page, _skip = _i(page, 1), _i(skip, 0)
        _offset = _offset if _offset is not None and _offset > 0 else ((_page - 1) * _limit if _page > 1 else _skip)

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
            hari_ini = await PD.tanggal_hari_ini(conn, ctx["tenant_id"])

            # $1 = tenant, $2 = tanggal bisnis (predikat telat_terima)
            conditions = ["po.tenant_id = $1", "$2::date IS NOT NULL"]  # $2 SELALU dirujuk (asyncpg menolak parameter tak terpakai)
            params = [ctx["tenant_id"], hari_ini]
            param_idx = 3

            if isinstance(status, str) and status != "all":
                conditions.append(f"po.status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if isinstance(vendor_id, str) and vendor_id:
                conditions.append(f"po.vendor_id = ${param_idx}")
                params.append(UUID(vendor_id))
                param_idx += 1

            cari, par_cari = PD.syarat_cari(search, param_idx)
            if cari:
                conditions.append(cari)
                params.extend(par_cari)
                param_idx += len(par_cari)

            if isinstance(date_from, date):
                conditions.append(f"po.po_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if isinstance(date_to, date):
                conditions.append(f"po.po_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            if isinstance(aksi, str) and aksi in PD.AKSI:  # panggilan langsung tanpa aksi = objek Query -> mati
                conditions.append(PD.sql_aksi(aksi, "$2"))
            elif isinstance(aksi, str) and aksi in PD.SARINGAN:  # bisa_diterima: status = penentu terima (aturan D per flag)
                conditions.append(PD.sql_aksi(aksi, "$2", status_terima=PR.status_bisa_terima(await G.aktif(conn, ctx["tenant_id"]))))

            where_clause = " AND ".join(conditions)
            dari = f"FROM purchase_orders po {PD.SQL_AGREGAT}"

            valid_sorts = {
                "po_date": "po.po_date",
                "po_number": "po.po_number",
                "total_amount": "po.total_amount",
                "created_at": "po.created_at",
            }
            sort_field = valid_sorts.get(sort_by if isinstance(sort_by, str) else "created_at", "po.created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            total = await conn.fetchval(f"SELECT COUNT(*) {dari} WHERE {where_clause}", *params)

            rows = await conn.fetch(
                f"""
                SELECT po.id, po.po_number, po.vendor_id, po.vendor_name, po.po_date, po.expected_date, po.total_amount,
                       po.status, po.ref_no, po.created_at
                {dari}
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}, po.id
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
                """,
                *params, _limit, _offset,
            )

            ids = [row["id"] for row in rows]
            fakta = await PD.fakta_po(conn, ctx["tenant_id"], ids, hari_ini)
            draf = await PD.faktur_draf_po(conn, ctx["tenant_id"], ids)
            kel = await PD.dokumen_po(conn, ctx["tenant_id"], ids)

            items = []
            for row in rows:
                f = fakta[row["id"]]
                dok = PD.documents_baris(kel.get(row["id"], []))
                items.append({
                    "id": str(row["id"]),
                    "po_number": row["po_number"],
                    "vendor_id": str(row["vendor_id"]) if row["vendor_id"] else None,
                    "vendor_name": row["vendor_name"],
                    "po_date": row["po_date"].isoformat(),
                    "expected_date": row["expected_date"].isoformat() if row["expected_date"] else None,
                    "total_amount": float(row["total_amount"]),
                    "amount_received": float(f["amount_received"]),
                    "amount_billed": float(f["amount_billed"]),
                    "sisa_ditagih": float(f["sisa_ditagih"]),
                    "draft_bill_amount": float(f["draft_bill_amount"]),
                    "belum_ditagih_sesudah_draf": float(PD.r2(f["belum_ditagih_sesudah_draf"])),  # qty; 0 + draft_bills = "Buka faktur draf"
                    "draft_bills": draf.get(row["id"], []),
                    "status": row["status"],
                    "ref_no": row["ref_no"],
                    "created_at": row["created_at"].isoformat(),
                    "terima_terbuka": f["terima_terbuka"], "terima_hari": f["terima_hari"],
                    "terima_keadaan": f["terima_keadaan"], "terima_teks": f["terima_teks"],
                    "position_text": f["position_text"], "aksi": f["aksi"],
                    "terima_tersedia": f["terima_tersedia"], "tagih_tersedia": f["tagih_tersedia"],
                    "documents": dok, "doc_count": len(dok),
                })

            hasil = {"items": items, "total": total, "has_more": (_offset + _limit) < total}
            if with_totals is True:  # panggilan langsung (uji) = objek Query -> mati; agregat atas WHERE yang SAMA dengan COUNT (bukan halaman)
                t = await conn.fetchrow(
                    f"""SELECT COALESCE(SUM(po.total_amount) FILTER (WHERE {SG.sql_berlaku('purchase_order', 'po.status')}), 0) AS sum_total,
                               COALESCE(SUM({PD.sql_sisa_ditagih()}), 0) AS sum_sisa
                        {dari} WHERE {where_clause}""", *params)
                hasil["sum_total"] = float(PD.r2(t["sum_total"]))
                hasil["sum_sisa"] = float(PD.r2(t["sum_sisa"]))
            return hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing purchase orders: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar pesanan pembelian.")


# =============================================================================
# PENDING PURCHASE ORDERS
# =============================================================================


@router.get("/pending", response_model=PurchaseOrderListResponse)
async def list_pending_purchase_orders(
    request: Request,
    vendor_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    """List pending purchase orders (sent but not fully received/billed)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

            conditions = [
                "tenant_id = $1",
                "status IN ('sent', 'partial_received', 'received', 'partial_billed')",
            ]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if vendor_id:
                conditions.append(f"vendor_id = ${param_idx}")
                params.append(UUID(vendor_id))
                param_idx += 1

            where_clause = " AND ".join(conditions)

            count_query = f"SELECT COUNT(*) FROM purchase_orders WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)

            query = f"""
                SELECT id, po_number, vendor_id, vendor_name,
                       po_date, expected_date, total_amount,
                       amount_received, amount_billed, status, ref_no, created_at
                FROM purchase_orders
                WHERE {where_clause}
                ORDER BY expected_date ASC NULLS LAST, po_date ASC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = [
                {
                    "id": str(row["id"]),
                    "po_number": row["po_number"],
                    "vendor_id": str(row["vendor_id"]) if row["vendor_id"] else None,
                    "vendor_name": row["vendor_name"],
                    "po_date": row["po_date"].isoformat(),
                    "expected_date": row["expected_date"].isoformat()
                    if row["expected_date"]
                    else None,
                    "total_amount": row["total_amount"],
                    "amount_received": row["amount_received"] or 0,
                    "amount_billed": row["amount_billed"] or 0,
                    "status": row["status"],
                    "ref_no": row["ref_no"],
                    "created_at": row["created_at"].isoformat(),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing pending purchase orders: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Gagal memuat daftar pesanan pembelian yang menunggu."
        )


# =============================================================================
# SUMMARY
# =============================================================================


@router.get("/summary", response_model=PurchaseOrderSummaryResponse)
async def get_purchase_orders_summary(request: Request, search: Optional[str] = Query(None)):
    """Ringkasan Pesanan Pembelian. P-U2: jumlah uang TURUNAN dari baris PO (bukan kolom cache), ?search= (predikat daftar) membatasi SEMUA
    hitungan/nilai, + <aksi>_count/<aksi>_value (predikat SAMA dgn ?aksi= daftar)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
            hari_ini = await PD.tanggal_hari_ini(conn, ctx["tenant_id"])
            cari, par_cari = PD.syarat_cari(search, 3)
            w = f" AND {cari}" if cari else ""
            pill = ", ".join(
                f"COUNT(*) FILTER (WHERE {PD.sql_aksi(k, '$2')}) AS {k}_count, "
                f"COALESCE(SUM({PD.NILAI_AKSI.get(k, 'po.total_amount')}) FILTER (WHERE {PD.sql_aksi(k, '$2')}), 0) AS {k}_value" for k in PD.AKSI)
            query = f"""
                SELECT
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE po.status = 'draft') as draft_count,
                    COUNT(*) FILTER (WHERE po.status = 'sent') as sent_count,
                    COUNT(*) FILTER (WHERE po.status IN ('partial_received', 'received')) as received_count,
                    COUNT(*) FILTER (WHERE po.status IN ('partial_billed', 'billed')) as billed_count,
                    COUNT(*) FILTER (WHERE po.status = 'closed') as closed_count,
                    COUNT(*) FILTER (WHERE po.status = 'cancelled') as cancelled_count,
                    COALESCE(SUM(po.total_amount) FILTER (WHERE po.status <> 'cancelled'), 0) as total_value,
                    COALESCE(SUM(ag.amount_received) FILTER (WHERE po.status <> 'cancelled'), 0) as total_received,
                    COALESCE(SUM(ag.amount_billed) FILTER (WHERE po.status <> 'cancelled'), 0) as total_billed,
                    COALESCE(SUM({PD.sql_sisa_ditagih()}), 0) as pending_amount,
                    COALESCE(SUM(ag.draft_bill_amount) FILTER (WHERE {PD.sql_berjalan()}), 0) as draft_bill_amount,
                    {pill}
                FROM purchase_orders po {PD.SQL_AGREGAT}
                WHERE po.tenant_id = $1{w}
            """
            row = await conn.fetchrow(query, ctx["tenant_id"], hari_ini, *par_cari)

            data = {
                "total": row["total"] or 0,
                "draft_count": row["draft_count"] or 0,
                "sent_count": row["sent_count"] or 0,
                "received_count": row["received_count"] or 0,
                "billed_count": row["billed_count"] or 0,
                "closed_count": row["closed_count"] or 0,
                "cancelled_count": row["cancelled_count"] or 0,
                "total_value": float(PD.r2(row["total_value"])),
                "total_received": float(PD.r2(row["total_received"])),
                "total_billed": float(PD.r2(row["total_billed"])),
                "pending_amount": float(PD.r2(row["pending_amount"])),  # 1 Nov: Σ sisa_ditagih (himpunan fakta_po, bill POSTED)
                "draft_bill_amount": float(PD.r2(row["draft_bill_amount"])),
            }
            for k in PD.AKSI:
                data[f"{k}_count"] = row[f"{k}_count"] or 0
                data[f"{k}_value"] = float(PD.r2(row[f"{k}_value"]))
            return {"success": True, "data": data}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting purchase orders summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan pesanan pembelian.")


@router.get("/aggregate")
async def get_purchase_order_aggregate(
    request: Request,
    q: Optional[str] = Query(None),
    dari: Optional[str] = Query(None, alias="from"),
    sampai: Optional[str] = Query(None, alias="to"),
    vendor_id: Optional[str] = Query(None),
    limit: Optional[str] = Query(None),
):
    """#4 (1 Nov 2026): agregat SERVER untuk jawaban Workspace -- cermin GET /api/sales-orders/aggregate. Parameter salah -> 400.
    Definisi di services/po_agregat.py; "belum ditagih" = PD.fakta_po sisa_ditagih (SAMA dengan kolom Sisa daftar).
    WAJIB dideklarasikan SEBELUM /{po_id} (pemenang rute dijaga tes)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await PA.agregat(conn, ctx["tenant_id"], q, dari, sampai, vendor_id, limit)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error purchase order aggregate: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat agregat pesanan pembelian.")


# =============================================================================
# GET PURCHASE ORDER DETAIL
# =============================================================================


@router.get("/next-number")
async def nomor_po_berikut(request: Request, tanggal: Optional[str] = Query(None, alias="date", max_length=10)):
    """BUG-149: nomor otomatis BERIKUTNYA untuk form (PERKIRAAN: hanya baca, seri tak dimakan; penulis paralel bisa mengambilnya dulu)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, "data": {"number": await NOMOR.pratinjau(conn, ctx["tenant_id"], "purchase_order", tanggal), "estimated": True}}


@router.get("/{po_id}", response_model=PurchaseOrderDetailResponse)
async def get_purchase_order(request: Request, po_id: UUID):
    """Get detailed information for a purchase order."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

            # Get PO
            po = await conn.fetchrow(
                """
                SELECT * FROM purchase_orders
                WHERE id = $1 AND tenant_id = $2
            """,
                po_id,
                ctx["tenant_id"],
            )

            if not po:
                raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")

            # Get items
            # 1 Nov 2026: qty ditagih tampil = bill POSTED, draf terpisah (cache quantity_billed = PAGAR, tak ditampilkan)
            items = await conn.fetch(
                f"""
                SELECT i.*, {PD.sql_qty_tagih("posted")} AS q_posted, {PD.sql_qty_tagih("draf")} AS q_draf
                FROM purchase_order_items i
                WHERE i.po_id = $1
                ORDER BY i.line_number
            """,
                po_id, ctx["tenant_id"],
            )

            # Get linked bills
            # P-U2: kolom `bills.bill_date` TIDAK ADA (kolomnya issue_date) -> detail PO dulu selalu 500; kunci JSON `bill_date` dipertahankan
            bills = await conn.fetch(
                """
                SELECT id, invoice_number, issue_date AS bill_date, grand_total, COALESCE(status_v2, status) as status
                FROM bills
                WHERE purchase_order_id = $1 AND tenant_id = $2
                ORDER BY issue_date, invoice_number
            """,
                po_id,
                ctx["tenant_id"],
            )

            # paritas detail == baris: fungsi SAMA dengan daftar (services/po_daftar)
            hari_ini = await PD.tanggal_hari_ini(conn, ctx["tenant_id"])
            f = (await PD.fakta_po(conn, ctx["tenant_id"], [po_id], hari_ini))[po_id]
            draf = await PD.faktur_draf_po(conn, ctx["tenant_id"], [po_id])
            dok = PD.documents_baris((await PD.dokumen_po(conn, ctx["tenant_id"], [po_id])).get(po_id, []))

            return {
                "success": True,
                "data": {
                    "aksi_tersedia": await aksi_tersedia_po(conn, ctx, po["id"]),  # gelombang 3 BELI: satu transaksi READ ONLY
                    "id": str(po["id"]),
                    "po_number": po["po_number"],
                    "vendor_id": str(po["vendor_id"]) if po["vendor_id"] else None,
                    "vendor_name": po["vendor_name"],
                    "payment_terms_days": po.get("payment_terms_days"),                       # BUG-205
                    "syarat_bayar_text": termin_syarat(po.get("payment_terms_days")),
                    "subtotal": float(po["subtotal"] or 0),
                    "discount_percent": float(po["discount_percent"] or 0),
                    "discount_amount": float(po["discount_amount"] or 0),
                    "tax_rate": float(po["tax_rate"] or 0),
                    "tax_amount": float(po["tax_amount"] or 0),
                    "total_amount": float(po["total_amount"]),
                    "amount_received": float(f["amount_received"]),
                    "amount_billed": float(f["amount_billed"]),
                    "sisa_ditagih": float(f["sisa_ditagih"]),
                    "draft_bill_amount": float(f["draft_bill_amount"]),
                    "belum_ditagih_sesudah_draf": float(PD.r2(f["belum_ditagih_sesudah_draf"])),  # qty; 0 + draft_bills = "Buka faktur draf"
                    "draft_bills": draf.get(po_id, []),
                    "terima_terbuka": f["terima_terbuka"], "terima_hari": f["terima_hari"],
                    "terima_keadaan": f["terima_keadaan"], "terima_teks": f["terima_teks"],
                    "position_text": f["position_text"], "aksi": f["aksi"],
                    "terima_tersedia": f["terima_tersedia"], "tagih_tersedia": f["tagih_tersedia"],
                    "documents": dok, "doc_count": len(dok),
                    "status": po["status"],
                    "po_date": po["po_date"].isoformat(),
                    "expected_date": po["expected_date"].isoformat()
                    if po["expected_date"]
                    else None,
                    "ship_to_address": po["ship_to_address"],
                    "warehouse_id": str(po["warehouse_id"]) if po.get("warehouse_id") else None,  # BUG-216: hanya yang DIPILIH
                    "warehouse_name": await conn.fetchval("SELECT name FROM warehouses WHERE id = $1 AND tenant_id = $2", po["warehouse_id"], ctx["tenant_id"]) if po.get("warehouse_id") else None,
                    "alamat_kirim_sumber": await PAK.sumber_tersimpan(conn, ctx["tenant_id"], po["ship_to_address"], po.get("warehouse_id")),
                    "ref_no": po["ref_no"],
                    "notes": po["notes"],
                    "items": [
                        {
                            "id": str(item["id"]),
                            "item_id": str(item["item_id"])
                            if item["item_id"]
                            else None,
                            "item_code": item["item_code"],
                            "description": item["description"],
                            "quantity": float(item["quantity"]),
                            "quantity_received": float(item["quantity_received"] or 0),
                            "quantity_billed": float(item["q_posted"] or 0),
                            "quantity_billed_draft": float(item["q_draf"] or 0),
                            "unit": item["unit"],
                            "unit_price": float(item["unit_price"] or 0),
                            "discount_percent": float(item["discount_percent"] or 0),
                            "discount_amount": float(item["discount_amount"] or 0),
                            "tax_code": item["tax_code"],
                            "tax_rate": float(item["tax_rate"] or 0),
                            "tax_amount": float(item["tax_amount"] or 0),
                            "subtotal": float(item["subtotal"] or 0),
                            "total": float(item["total"] or 0),
                            "line_number": item["line_number"],
                        }
                        for item in items
                    ],
                    "bills": [
                        {
                            "id": str(bill["id"]),
                            "invoice_number": bill["invoice_number"],
                            "bill_date": bill["bill_date"].isoformat()
                            if bill["bill_date"]
                            else None,
                            "grand_total": float(bill["grand_total"] or 0),
                            "status": bill["status"],
                        }
                        for bill in bills
                    ],
                    "sent_at": po["sent_at"].isoformat() if po["sent_at"] else None,
                    "sent_by": str(po["sent_by"]) if po["sent_by"] else None,
                    "cancelled_at": po["cancelled_at"].isoformat()
                    if po["cancelled_at"]
                    else None,
                    "cancelled_by": str(po["cancelled_by"])
                    if po["cancelled_by"]
                    else None,
                    "cancelled_reason": po["cancelled_reason"],
                    "closed_at": po["closed_at"].isoformat()
                    if po["closed_at"]
                    else None,
                    "closed_by": str(po["closed_by"]) if po["closed_by"] else None,
                    "created_at": po["created_at"].isoformat(),
                    "updated_at": po["updated_at"].isoformat(),
                    "created_by": str(po["created_by"]) if po["created_by"] else None,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat pesanan pembelian.")


@router.get("/{po_id}/history")
async def get_purchase_order_history(request: Request, po_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Riwayat Pesanan Pembelian, bentuk SAMA dengan GET /sales-orders/{id}/history (services/po_riwayat): siklus PO beraktor + audit
    (diubah, barang diterima) + tagihan bertaut (izin baca purchase_invoice; tanpa izin -> `omitted`). Terbaru dulu."""
    from ..services.dashboard_izin import boleh_baca
    from ..services.po_riwayat import riwayat_po
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_po(conn, ctx["tenant_id"], po_id, lambda m: boleh_baca(request, m), limit if isinstance(limit, int) else 200)
    if data is None:
        raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{po_id}/documents")
async def get_purchase_order_documents(request: Request, po_id: UUID):
    """Bundel panel berjangkar PESANAN PEMBELIAN (P-U2): skema SAMA dgn bundel SO/faktur {anchor, default, groups[{key,label,docs[]}]};
    pembentuk SATU tempat (services/po_daftar.dokumen_po) = sumber kolom documents[] daftar. paid/balance jangkar = null (PO bukan dokumen uang)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
            po = await conn.fetchrow(
                "SELECT id, po_number, vendor_name, vendor_id, total_amount, status FROM purchase_orders WHERE id = $1 AND tenant_id = $2",
                po_id, ctx["tenant_id"])
            if not po:
                raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
            kel = (await PD.dokumen_po(conn, ctx["tenant_id"], [po_id])).get(po_id, [])
            hari_ini = await PD.tanggal_hari_ini(conn, ctx["tenant_id"])
            fakta = (await PD.fakta_po(conn, ctx["tenant_id"], [po_id], hari_ini))[po_id]  # BUG-112 (c1): teks SAMA dgn baris/detail
            kontak = await conn.fetchrow(
                "SELECT phone, email FROM vendors WHERE id = $1 AND tenant_id = $2", po["vendor_id"], ctx["tenant_id"]) if po["vendor_id"] else None
            return {
                "anchor": {"kind": "purchase_order", "id": str(po["id"]), "number": po["po_number"], "vendor": po["vendor_name"] or "",
                           "position_text": fakta["position_text"], "total": f"{PD.r2(po['total_amount']):.2f}", "paid": None, "balance": None,
                           "vendor_phone": (kontak["phone"] if kontak else None) or None,
                           "vendor_email": (kontak["email"] if kontak else None) or None},
                "default": {"group": "po", "index": 0},
                "groups": kel,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting purchase order documents {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat dokumen pesanan pembelian.")


# =============================================================================
# CREATE PURCHASE ORDER (DRAFT)
# =============================================================================


@router.post("", response_model=PurchaseOrderResponse, status_code=201)
async def create_purchase_order(request: Request, body: CreatePurchaseOrderRequest, response: Response = None):
    """
    Buat Pesanan Pembelian (draf). PO TIDAK membuat jurnal -- jurnal lahir saat Bill diposting.

    P-U2 (22 Okt 2026): idempotensi X-Idempotency-Key (kunci sama + isi sama = respons asli; isi beda = 409), vendor_id wajib milik tenant,
    uang Decimal 2dp HALF_UP (services/po_hitung), diskon & pajak header ikut tersimpan.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        kunci = _kunci_idem(request)

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

                kp, sidik, lama = await idem_buat.mulai(conn, ctx, kunci, "PO_CREATE", body, "purchase_orders", "po", response)
                if lama is not None:
                    return lama

                vendor = await _vendor_tenant(conn, ctx["tenant_id"], body.vendor_id)
                _alamat = await PAK.tentukan(conn, ctx["tenant_id"], body.warehouse_id, body.ship_to_address)  # BUG-216: manual > gudang dipilih > gudang utama > alamat usaha
                if _alamat["blocks"]:
                    _c, _m, _st = _alamat["blocks"][0]
                    raise GalatBerkode(_st, _c, _m)
                terms = await bawaan_termin(conn, ctx["tenant_id"], body.payment_terms_days, vendor["id"] if vendor else None)  # BUG-205: snapshot

                # Nomor: manual (sudah dipakai -> 409) atau otomatis yang melompati terpakai (V475). UNIQUE = penegak akhir.
                po_number = await NOMOR.tetapkan_nomor(conn, ctx["tenant_id"], "purchase_order", body.po_number, tanggal=getattr(body, "po_date", None))

                h = await PR.hitung_po(conn, ctx["tenant_id"], [item.model_dump() for item in body.items], body.discount_percent,
                                       body.discount_amount, body.tax_rate, tolak=True)  # BUG-088: + faktor DPP
                baris, tot = h["baris"], h["header"]

                po_id = await conn.fetchval(
                    """
                    INSERT INTO purchase_orders (
                        tenant_id, po_number, vendor_id, vendor_name,
                        subtotal, discount_percent, discount_amount,
                        tax_rate, tax_amount, total_amount,
                        status, po_date, expected_date,
                        ship_to_address, ref_no, notes, created_by, payment_terms_days, warehouse_id
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                              'draft', $11, $12, $13, $14, $15, $16, $17, $18)
                    RETURNING id
                """,
                    ctx["tenant_id"],
                    po_number,
                    vendor["id"] if vendor else None,
                    body.vendor_name,
                    tot["subtotal"],
                    Decimal(str(body.discount_percent)),
                    tot["discount_amount"],
                    Decimal(str(body.tax_rate)),
                    tot["tax_amount"],
                    tot["total_amount"],
                    body.po_date,
                    body.expected_date,
                    _alamat["ship_to_address"],
                    body.ref_no,
                    body.notes,
                    ctx["user_id"],
                    terms,
                    _alamat["warehouse_id"],  # BUG-216: HANYA gudang yang dipilih (bawaan tak disimpan) -> GRN tetap ikut gudang bawaan tenant
                )

                await _simpan_baris(conn, po_id, baris)
                t = await _hitung_ulang_total(conn, po_id, ctx["tenant_id"])  # sumber angka tersimpan = baris DB (satu jalur dgn patch)

                logger.info(f"Purchase order created: {po_id}, number={po_number}")

                resp = {
                    "success": True,
                    "message": "Pesanan pembelian dibuat.",
                    "data": {
                        "id": str(po_id),
                        "po_number": po_number,
                        "total_amount": t["total_amount"],
                        "status": "draft",
                        "ship_to_address": _alamat["ship_to_address"],
                        "alamat_kirim_sumber": _alamat["sumber"],
                    },
                }
                return await idem_buat.simpan(conn, ctx, kp, sidik, "PO_CREATE", resp, po_id)

    except HTTPException:
        raise
    except Exception as e:
        galat_nomor = NOMOR.dari_pelanggaran_unik(e)   # balapan serentak nomor manual yang sama
        if galat_nomor:
            raise galat_nomor from e
        logger.error(f"Error creating purchase order: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat pesanan pembelian.")


# =============================================================================
# UPDATE PURCHASE ORDER (DRAFT/SENT ONLY)
# =============================================================================


@router.patch("/{po_id}", response_model=PurchaseOrderResponse)
async def update_purchase_order(
    request: Request, po_id: UUID, body: UpdatePurchaseOrderRequest, response: Response = None
):
    """
    Ubah pesanan pembelian (hanya Draf atau Terkirim). Kunci PO + baca ulang di dalam lock; total dihitung ulang dari baris + diskon/pajak
    header sesudah SETIAP perubahan (baris ATAU diskon/pajak header).
    PO-IM (25 Okt 2026): If-Match opt-in (pola AS-GP4b/AS-G1b) diperiksa SESUDAH replay idem PO_UPDATE dan SESUDAH kunci PO -- ulang ber-kunci =
    jawaban pertama (bukan 412), dan If-Match tak berpacu dengan penulis lain (kirim/terima/tagih juga memajukan updated_at di bawah kunci yang sama).
    """
    from ..services.optimistic_concurrency import assert_if_match_row
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "PO_UPDATE", po_id, lambda: body.model_dump(mode="json", exclude_unset=True), response)
                if _lama is not None:  # AS-GP1 (24 Okt): ulang ber-kunci = respons SAMA, tanpa tulis/blok status kedua
                    return _lama

                po = await _kunci_po(conn, ctx["tenant_id"], po_id)
                if not po:
                    raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
                await assert_if_match_row(request, "purchase_orders", po_id)  # PO-IM: sesudah replay & kunci

                _rc = await PR.rencana_ubah(conn, ctx["tenant_id"], po, body)  # = /edit/preview
                _tolak(_rc["blocks"])

                update_data = _rc["data_efektif"]  # BUG-216: alamat kirim/gudang sudah ditentukan penentu yang SAMA dgn pratinjau
                if not update_data:
                    _resp = {"success": True, "message": "Tidak ada perubahan.", "data": {"id": str(po_id)}}
                    return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_UPDATE", _resp, po_id) if _kp else _resp

                ubah_uang = False

                if "items" in update_data and update_data["items"]:
                    await conn.execute("DELETE FROM purchase_order_items WHERE po_id = $1", po_id)
                    baris = (await PR.hitung_po(conn, ctx["tenant_id"], [item.model_dump() for item in body.items], tolak=True))["baris"]
                    await _simpan_baris(conn, po_id, baris)
                    ubah_uang = True
                update_data.pop("items", None)

                if update_data:
                    updates, params = [], []
                    for i, (field, value) in enumerate(update_data.items(), 1):
                        updates.append(f"{field} = ${i}")
                        if field in ("vendor_id", "warehouse_id"):
                            params.append(UUID(value) if value else None)
                        elif field in ("discount_percent", "discount_amount", "tax_rate"):
                            ubah_uang = True
                            params.append(Decimal(str(value if value is not None else 0)))
                        else:
                            params.append(value)
                    params.extend([po_id, ctx["tenant_id"]])
                    await conn.execute(
                        f"UPDATE purchase_orders SET {', '.join(updates)}, updated_at = NOW() "  # nosec B608 -- nama kolom dari skema, bukan masukan
                        f"WHERE id = ${len(updates) + 1} AND tenant_id = ${len(updates) + 2}",
                        *params,
                    )

                if ubah_uang:
                    await _hitung_ulang_total(conn, po_id, ctx["tenant_id"])

                await catat_riwayat(conn, ctx["tenant_id"], "purchase_order", po_id, po["po_number"], _ad.nama("purchase_order", "updated"), ctx["user_id"],
                                    f"Pesanan pembelian {po['po_number']} diubah", meta={"fields": sorted(body.model_dump(exclude_unset=True))},
                                    source="api:purchase_orders")

                logger.info(f"Purchase order updated: {po_id}")

                _resp = {
                    "success": True,
                    "message": "Pesanan pembelian diperbarui.",
                    "data": {"id": str(po_id)},
                }
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_UPDATE", _resp, po_id) if _kp else _resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memperbarui pesanan pembelian.")


# =============================================================================
# DELETE PURCHASE ORDER (DRAFT ONLY)
# =============================================================================


async def hapus_po_draf_core(conn, ctx: dict, po_id) -> dict:
    """Inti DELETE /purchase-orders/{id} (Draf saja), di transaksi PEMANGGIL: rute tunggal DAN hapus massal (B1b-1). Isi = isi rute lama
    (dipindah dari handler): app.user_id (V230 trg_log_deletion) -> kunci PO -> 404 -> penentu rencana_hapus -> DELETE. -> {id, po_number}."""
    await conn.execute("SELECT set_config('app.user_id', $1, true)", str(ctx["user_id"] or ""))
    po = await _kunci_po(conn, ctx["tenant_id"], po_id, "id, status, po_number")
    if not po:
        raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
    _tolak(PR.rencana_hapus(po)["blocks"])  # = /delete/preview
    await conn.execute("DELETE FROM purchase_orders WHERE id = $1 AND tenant_id = $2", po_id, ctx["tenant_id"])
    logger.info(f"Purchase order deleted: {po_id}")
    return {"id": str(po_id), "po_number": po["po_number"]}


@router.delete("/{po_id}", response_model=PurchaseOrderResponse)
async def delete_purchase_order(request: Request, po_id: UUID, response: Response = None):
    """Hapus pesanan pembelian berstatus Draf. Yang sudah terkirim dibatalkan (cancel), bukan dihapus. Isi + aturan: hapus_po_draf_core."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # V230: trigger trg_log_deletion membaca app.user_id yang HANYA hidup di dalam transaksi -> SET dan DELETE satu transaksi.
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "PO_DELETE", po_id, {}, response)
                if _lama is not None:  # AS-GP1 (24 Okt): ulang ber-kunci = respons SAMA, tanpa tulis/blok status kedua
                    return _lama
                _resp = {"success": True, "message": "Pesanan pembelian dihapus.", "data": await hapus_po_draf_core(conn, ctx, po_id)}
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_DELETE", _resp, po_id) if _kp else _resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghapus pesanan pembelian.")


# =============================================================================
# SEND PURCHASE ORDER
# =============================================================================


async def kirim_po_core(conn, ctx: dict, po_id) -> dict:
    """Inti POST /{id}/send (Draf -> Terkirim), di transaksi PEMANGGIL: rute tunggal DAN kirim massal (B1b-1). Kunci PO; status dibaca
    di dalam lock (penentu rencana_kirim). ctx["user_id"] wajib (pemanggil memeriksa). -> {id, po_number, status}."""
    po = await _kunci_po(conn, ctx["tenant_id"], po_id, "id, status, po_number")
    if not po:
        raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
    _tolak((await PR.rencana_kirim(conn, ctx["tenant_id"], po))["blocks"])  # = /send/preview
    await conn.execute(
        """
        UPDATE purchase_orders
        SET status = 'sent', sent_at = NOW(), sent_by = $2, updated_at = NOW()
        WHERE id = $1
    """,
        po_id,
        ctx["user_id"],
    )
    await _ad.catat_dokumen(conn, ctx["tenant_id"], "purchase_order", "sent", po_id, po["po_number"], ctx["user_id"])
    logger.info(f"Purchase order sent: {po_id}")
    return {"id": str(po_id), "po_number": po["po_number"], "status": "sent"}


@router.post("/{po_id}/send", response_model=PurchaseOrderResponse)
async def send_purchase_order(request: Request, po_id: UUID, response: Response = None):
    """Tandai pesanan pembelian terkirim ke vendor (Draf -> Terkirim). Isi + aturan: kirim_po_core."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "PO_SEND", po_id, {}, response)
                if _lama is not None:  # AS-GP1 (24 Okt): ulang ber-kunci = respons SAMA, tanpa tulis/blok status kedua
                    return _lama
                _resp = {"success": True, "message": "Pesanan pembelian ditandai terkirim.", "data": await kirim_po_core(conn, ctx, po_id)}
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_SEND", _resp, po_id) if _kp else _resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mengirim pesanan pembelian.")


# =============================================================================
# RECEIVE GOODS
# =============================================================================


def _sidik_terima(body: ReceiveGoodsRequest) -> dict:
    """Sidik idempotensi /receive (Law 14). TERIMA-TABEL: kunci ditolak bernilai BAWAAN (0 / null) dibuang -> payload bentuk lama = hash
    lama (kirim ulang melewati rilis tetap = respons asli, bukan 409); penolakan sungguhan tetap masuk hash."""
    d = body.model_dump(mode="json")
    for it in d.get("items") or []:
        if Decimal(str(it.get("quantity_rejected") or 0)) == 0 and it.get("reject_reason") is None:
            it.pop("quantity_rejected", None)
            it.pop("reject_reason", None)
        if it.get("serials") is None:   # Serial S1: kunci bawaan dibuang -> bentuk lama = hash lama
            it.pop("serials", None)
        for k in ("batch_number", "expiry_date", "manufacture_date"):   # BUG-438: idem
            if it.get(k) is None:
                it.pop(k, None)
    return d


@router.post("/{po_id}/receive", response_model=PurchaseOrderResponse)
async def receive_goods(request: Request, po_id: UUID, body: ReceiveGoodsRequest, response: Response = None):
    """
    Record goods receipt for a purchase order.

    Updates quantity_received for specified items. Flag `penerimaan_barang_v1` MATI = tanpa dokumen & tanpa jurnal (perilaku lama).
    Flag HIDUP (GRN, services/grn_rencana): + dokumen goods_receipts; baris ber-stok masuk gudang (WAC) + jurnal Dr Persediaan / Cr
    Barang Diterima Belum Ditagih (putusan pemilik P1); baris non-stok dokumen saja (P2).
    """
    try:
        if not body.items:  # BUG-203: tulis TAK menerima "semua sisa" (itu bawaan PRATINJAU, yang menghasilkan payload eksplisit)
            raise GalatBerkode(422, "ITEMS_KOSONG", "Pilih barang yang diterima; pratinjau memberi daftar sisa.")
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

                # Law 14 (P-U2): X-Idempotency-Key -> kirim ulang (retry/klik ganda) = respons asli, BUKAN penerimaan kedua
                kp, sidik, lama = await idem_buat.mulai_aksi(
                    conn, ctx, _kunci_idem(request), "PO_RECEIVE", po_id, lambda: _sidik_terima(body), response)
                if lama is not None:
                    return lama

                # Law 13 / P-U1 G1: PO dikunci (FOR UPDATE) sebelum baca sisa -> dua penerimaan bersamaan tak bisa melebihi qty
                po = await conn.fetchrow(
                    """
                    SELECT * FROM purchase_orders
                    WHERE id = $1 AND tenant_id = $2
                    FOR UPDATE
                """,
                    po_id,
                    ctx["tenant_id"],
                )

                if not po:
                    raise HTTPException(
                        status_code=404, detail="Pesanan pembelian tidak ditemukan."
                    )

                # Penentu SAMA dengan /receive/preview (status, tanggal bisnis tenant, baris milik PO, qty <= sisa). Penyimpanan
                # tanggal per penerimaan menunggu dokumen GRN (P-U4); sampai itu penghitung kumulatif tak punya kolom tanggal.
                _hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
                _rt = await PR.rencana_terima(conn, po, body.receive_date, [i.model_dump() for i in body.items], _hari_ini)
                _tolak(_rt["blocks"])
                _peringatan_terima = await JB.peringatan_terima(conn, ctx["tenant_id"], request.state.user, _rt)  # BUG-207: SEBELUM stok masuk (HPP pembanding = sebelum penerimaan ini)
                _grn = None
                if await G.aktif(conn, ctx["tenant_id"]):  # GRN di balik flag (P6): penentu SAMA dengan /receive/preview
                    _grn = await G.rencana_grn(conn, ctx["tenant_id"], po, _rt, body.warehouse_id)
                    _tolak(_grn["blocks"])

                # qty per baris = keputusan PENENTU di bawah lock (baris milik PO, sisa + toleransi, ditolak bukan penerimaan); baris PO
                # sudah FOR UPDATE di rencana_terima(kunci=True). Baris yang hanya ditolak tak menggeser penghitung.
                items_received = []
                _baris = {str(r["id"]): r for r in _rt["semua"]}
                for _pid, _qty_terima in _rt["akan"].items():
                    if _qty_terima <= 0:
                        continue
                    new_qty_received = Decimal(str(_baris[_pid]["quantity_received"] or 0)) + _qty_terima
                    await conn.execute(
                        """
                        UPDATE purchase_order_items
                        SET quantity_received = $2
                        WHERE id = $1
                    """,
                        UUID(_pid),
                        new_qty_received,
                    )
                    items_received.append({"po_item_id": _pid, "quantity_received": _qty_terima, "total_received": new_qty_received})

                # Nilai diterima = TURUNAN baris (qty_diterima x total / qty, 2dp HALF_UP per baris); dulu ::BIGINT memotong sen
                all_items = await conn.fetch(
                    """
                    SELECT quantity, quantity_received, quantity_billed, total FROM purchase_order_items
                    WHERE po_id = $1
                """,
                    po_id,
                )
                total_received = PD.jumlah_turunan([dict(i) for i in all_items])["amount_received"]

                all_received = all(
                    Decimal(str(item["quantity_received"] or 0)) >= Decimal(str(item["quantity"]))
                    for item in all_items
                )

                new_status = "received" if all_received else "partial_received"

                await conn.execute(
                    """
                    UPDATE purchase_orders
                    SET amount_received = $2, status = $3, updated_at = NOW()
                    WHERE id = $1
                """,
                    po_id,
                    total_received,
                    new_status,
                )

                await catat_riwayat(conn, ctx["tenant_id"], "purchase_order", po_id, po["po_number"], _ad.nama("purchase_order", "received"), ctx["user_id"],
                                    f"Barang diterima untuk {po['po_number']}: {len(items_received)} baris (tanggal terima {_tgl_id(body.receive_date)})"
                    + (f"; ada barang ditolak ({sum(1 for b in _rt['baris'] if b['akan_ditolak'] > 0)} baris)" if any(b["akan_ditolak"] > 0 for b in _rt["baris"]) else ""),
                                    meta={"items": [{"po_item_id": i["po_item_id"], "qty": str(i["quantity_received"])} for i in items_received]},
                                    source="api:purchase_orders")

                _dok = await G.tulis_grn(conn, ctx, po, body.receive_date, _grn, body.notes, body.vendor_delivery_note,
                                         {str(i.po_item_id): i.serials for i in body.items if i.serials is not None}) if _grn is not None else None
                if _grn is not None and po["status"] in PR.STATUS_DITAGIH:
                    # GRN aturan D: PO sudah (sebagian) ditagih -> status dihitung ulang dgn aturan bersama (tagih menang atas terima), bukan
                    # diturunkan ke received/partial_received oleh UPDATE di atas. Flag mati: jalur ini tak tercapai (perilaku lama utuh).
                    await PD.sinkron_tagih(conn, ctx["tenant_id"], po_id)

                logger.info(
                    f"Goods received for PO: {po_id}, items={len(items_received)}"
                )

                # BUG-203: sisa PO TETAP terbuka (menunggu kirim ulang); ditolak tercatat di GRN; menutup sisa = aksi eksplisit yang SUDAH ADA
                _sisa = [{"po_item_id": b["po_item_id"], "description": b.get("description"), "unit": b.get("unit"), "sisa": _f2(b["sisa_sesudah"])}
                         for b in _rt["baris"] if b["sisa_sesudah"] > 0]
                _ditolak = [{"po_item_id": b["po_item_id"], "description": b.get("description"), "unit": b.get("unit"), "quantity_rejected": _f2(b["akan_ditolak"]),
                             "reject_reason": _rt["alasan"].get(b["po_item_id"])} for b in _rt["baris"] if b["akan_ditolak"] > 0]
                resp = {
                    "success": True,
                    "message": f"Barang diterima: {len(items_received)} baris.",
                    "data": {
                        "id": str(po_id),
                        "items_received": items_received,
                        "total_received": total_received,
                        "status": new_status,
                        "sisa_belum_diterima": _sisa,
                        "ditolak": _ditolak,
                        "peringatan": _peringatan_terima,  # BUG-207
                        **({"petunjuk": GT.petunjuk_sisa(len(_sisa)), "tutup_po": {"rute": f"/api/purchase-orders/{po_id}/close", "pratinjau": f"/api/purchase-orders/{po_id}/close/preview"}}
                           if _sisa else {}),
                        **({"goods_receipt_id": str(_dok["goods_receipt_id"]), "receipt_number": _dok["receipt_number"],
                            "journal_id": str(_dok["journal_id"]) if _dok["journal_id"] else None} if _dok else {}),
                    },
                }
                return await idem_buat.simpan(conn, ctx, kp, sidik, "PO_RECEIVE", resp, po_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error receiving goods for PO {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menerima barang.")


# =============================================================================
# CONVERT TO BILL
# =============================================================================


@router.post("/{po_id}/to-bill", response_model=PurchaseOrderResponse)
async def convert_to_bill(request: Request, po_id: UUID, body: ConvertToBillRequest, response: Response = None):
    """
    Convert purchase order to a Bill.

    Creates a Bill with items from the PO.
    NOTE: Journal entry is created when Bill is posted, not here.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

                # Law 14 (P-U2): kirim ulang dengan X-Idempotency-Key sama = respons asli, BUKAN tagihan kedua
                kp, sidik, lama = await idem_buat.mulai_aksi(
                    conn, ctx, _kunci_idem(request), "PO_TOBILL", po_id, lambda: body.model_dump(mode="json"), response)
                if lama is not None:
                    return lama

                # Law 13 (P-U2): PO dikunci (advisory + FOR UPDATE) sebelum baca sisa tertagih -> dua konversi bersamaan tak bisa menagih ganda
                po = await _kunci_po(conn, ctx["tenant_id"], po_id)

                if not po:
                    raise HTTPException(
                        status_code=404, detail="Pesanan pembelian tidak ditemukan."
                    )

                # Penentu SAMA dengan /to-bill/preview (status, baris milik PO, qty <= sisa belum tertagih, rumus BillCalculator), di bawah lock
                rt = await PR.rencana_tagih(conn, po, [i.model_dump() for i in body.items] if body.items else None, kunci=True)
                _tolak(rt["blocks"])
                _po_lines, bill_subtotal, bill_tax, bill_total = rt["lines"], rt["bill_subtotal"], rt["bill_tax"], rt["bill_total"]

                # Generate bill number
                bill_number = await conn.fetchval(
                    "SELECT generate_bill_number($1, 'BILL')", ctx["tenant_id"]
                )

                if not bill_number:
                    # Fallback if function doesn't exist
                    bill_number = f"BILL-{po['po_number']}"

                jt = await tentukan_jatuh_tempo_tagihan(conn, ctx["tenant_id"], body.bill_date, body.due_date, po["vendor_id"], po_terms=po.get("payment_terms_days"))

                # Create Bill
                bill_id = await conn.fetchval(
                    """
                    INSERT INTO bills (
                        tenant_id, invoice_number, vendor_id, vendor_name,
                        issue_date, due_date, amount, grand_total,
                        subtotal, tax_amount,
                        purchase_order_id, notes, status_v2, created_by, tax_rate, tax_code_id
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, 'draft', $13, $14, $15)
                    RETURNING id
                """,
                    ctx["tenant_id"],
                    bill_number,
                    po["vendor_id"],
                    po["vendor_name"],
                    body.bill_date,
                    jt["due_date"],
                    bill_total,
                    bill_total,
                    bill_subtotal,
                    bill_tax,
                    po_id,
                    body.notes or f"Dari pesanan pembelian {po['po_number']}",
                    ctx["user_id"],
                    rt["tax_rate"],  # (5) tarif header = pajak yang dipakai; 0 bila pajak per baris
                    rt["tax_code_id"],
                )

                # Create bill items (D: pakai _po_lines pra-hitung; nilai == bill manual)
                for idx, l in enumerate(_po_lines, 1):
                    po_item = l["po_item"]
                    ic = l["ic"]

                    await conn.execute(
                        """
                        INSERT INTO bill_items (
                            bill_id, product_id, product_code, description,
                            quantity, unit, unit_price,
                            discount_percent, discount_amount,
                            tax_rate, tax_amount,
                            subtotal, total, line_number, purchase_order_item_id, tax_code_id
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16)
                    """,
                        bill_id,
                        po_item["item_id"],
                        po_item["item_code"],
                        po_item["description"],
                        l["qty"],
                        po_item["unit"],
                        l["unit_price"],
                        float(l["disc_pct"]),
                        ic["discount_amount"],
                        l["tax_rate"],
                        l["tax"],
                        ic["subtotal"],
                        ic["total"],
                        idx,
                        po_item["id"],  # V436: tautan baris PO -> qty tertagih TURUNAN (PD.sinkron_tagih), pulih saat bill dihapus/void
                        l["tax_code_id"],  # (5) kode pajak masukan dari tarif baris PO
                    )

                # qty/jumlah tertagih + status PO TURUNAN dari bill_items bertaut (bill tak-void; draf ikut = pola NetSuite 'Partially Billed' sejak
                # bill dibuat dari PO). Satu fungsi dgn pemulihan saat bill dihapus/void (dipanggil BACKEND dari bills.py).
                hasil_tagih = await PD.sinkron_tagih(conn, ctx["tenant_id"], po_id)
                new_status = hasil_tagih["status"]

                logger.info(f"Bill created from PO: {po_id}, bill={bill_id}")

                resp = {
                    "success": True,
                    "message": "Tagihan dibuat dari pesanan pembelian.",
                    "data": {
                        "id": str(po_id),
                        "bill_id": str(bill_id),
                        "bill_number": bill_number,
                        "bill_total": bill_total,
                        "po_status": new_status,
                        "due_date": jt["due_date"].isoformat(),
                        "due_date_source": jt["due_date_source"],
                    },
                }
                return await idem_buat.simpan(conn, ctx, kp, sidik, "PO_TOBILL", resp, po_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error converting PO to bill {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat tagihan dari pesanan pembelian.")


# =============================================================================
# CANCEL PURCHASE ORDER
# =============================================================================


async def batal_po_core(conn, ctx: dict, po_id, alasan: str) -> dict:
    """Inti POST /{id}/cancel, di transaksi PEMANGGIL: rute tunggal DAN batal massal (B1b-1). Hanya bila belum ada barang diterima dan
    belum ada tagihan (diukur dari BARIS, bukan kolom cache; penentu rencana_batal di dalam lock). -> {id, status}."""
    po = await _kunci_po(conn, ctx["tenant_id"], po_id, "id, status, po_number")
    if not po:
        raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
    _tolak((await PR.rencana_batal(conn, ctx["tenant_id"], po, alasan))["blocks"])  # = /cancel/preview
    await conn.execute(
        """
        UPDATE purchase_orders
        SET status = 'cancelled', cancelled_at = NOW(),
            cancelled_by = $2, cancelled_reason = $3, updated_at = NOW()
        WHERE id = $1
    """,
        po_id,
        ctx["user_id"],
        alasan,
    )
    await _ad.catat_dokumen(conn, ctx["tenant_id"], "purchase_order", "cancelled", po_id, po["po_number"], ctx["user_id"])
    logger.info(f"Purchase order cancelled: {po_id}")
    return {"id": str(po_id), "status": "cancelled"}


@router.post("/{po_id}/cancel", response_model=PurchaseOrderResponse)
async def cancel_purchase_order(
    request: Request, po_id: UUID, body: CancelPurchaseOrderRequest, response: Response = None
):
    """Batalkan pesanan pembelian. Isi + aturan: batal_po_core."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "PO_CANCEL", po_id, lambda: body.model_dump(mode="json"), response)
                if _lama is not None:  # AS-GP1 (24 Okt): ulang ber-kunci = respons SAMA, tanpa tulis/blok status kedua
                    return _lama
                _resp = {"success": True, "message": "Pesanan pembelian dibatalkan.", "data": await batal_po_core(conn, ctx, po_id, body.reason)}
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_CANCEL", _resp, po_id) if _kp else _resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error cancelling purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan pesanan pembelian.")


# =============================================================================
# CLOSE PURCHASE ORDER
# =============================================================================


@router.post("/{po_id}/close", response_model=PurchaseOrderResponse)
async def close_purchase_order(request: Request, po_id: UUID, response: Response = None):
    """Tutup pesanan pembelian (selesai manual, mis. sisa barang tak akan datang). Kunci PO; status dibaca di dalam lock."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "PO_CLOSE", po_id, {}, response)
                if _lama is not None:  # AS-GP1 (24 Okt): ulang ber-kunci = respons SAMA, tanpa tulis/blok status kedua
                    return _lama
                po = await _kunci_po(conn, ctx["tenant_id"], po_id, "id, status, po_number")
                if not po:
                    raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
                _tolak((await PR.rencana_tutup(conn, po))["blocks"])  # = /close/preview
                await conn.execute(
                    """
                    UPDATE purchase_orders
                    SET status = 'closed', closed_at = NOW(),
                        closed_by = $2, updated_at = NOW()
                    WHERE id = $1
                """,
                    po_id,
                    ctx["user_id"],
                )

                await _ad.catat_dokumen(conn, ctx["tenant_id"], "purchase_order", "closed", po_id, po["po_number"], ctx["user_id"])
                logger.info(f"Purchase order closed: {po_id}")
                _resp = {
                    "success": True,
                    "message": "Pesanan pembelian ditutup.",
                    "data": {"id": str(po_id), "status": "closed"},
                }
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "PO_CLOSE", _resp, po_id) if _kp else _resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error closing purchase order {po_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menutup pesanan pembelian.")


# =============================================================================
# PRATINJAU (kontrak PO tahap 2, 22 Okt 2026; pola SO /calculate + /{id}/<aksi>/preview)
# Penentu = services/po_rencana (SAMA dengan endpoint tulis). 200 walau ditolak; SEMUA blok; transaksi SELALU di-ROLLBACK;
# `payload` = badan siap kirim ke endpoint tulisnya (FE mengirim apa adanya + X-Idempotency-Key).
# =============================================================================


def _f2(v):
    return float(PD.r2(v)) if v is not None else None


async def _pratinjau(request: Request, po_id: UUID, isi) -> dict:
    """Transaksi READ ONLY tanpa kunci (pratinjau = baca; commit memvalidasi ulang di bawah lock) -> isi(conn, ctx, po) -> data; ROLLBACK
    selalu. 404 bila PO tak ada di tenant ini."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            po = await conn.fetchrow("SELECT * FROM purchase_orders WHERE id = $1 AND tenant_id = $2", po_id, ctx["tenant_id"])
            if not po:
                raise HTTPException(status_code=404, detail="Pesanan pembelian tidak ditemukan.")
            r = await isi(conn, ctx, po)
        finally:
            await tr.rollback()  # pratinjau tak pernah menulis
    bloks = r.pop("blocks")
    sesudah = r.get("status_sesudah")
    return {"success": True, "data": {
        "po_id": str(po["id"]), "po_number": po["po_number"], "status": po["status"], "position_text": PD.position_text(po["status"]),
        "ok": not bloks, "blocks": PR.untuk_respons(bloks),
        **({"status_sesudah": sesudah, "position_text_sesudah": PD.position_text(sesudah)} if sesudah else {}),
        **r,
    }}


@router.post("/calculate")
async def calculate_purchase_order(request: Request, body: CreatePurchaseOrderRequest):
    """Pratinjau BUAT/UBAH form PO tanpa menyimpan: kalkulator YANG SAMA dengan create/PATCH (po_rencana.hitung -> po_hitung, Decimal 2dp
    HALF_UP). Bentuk sejajar SO /calculate (per baris + header). vendor_id dicek milik tenant (blok, bukan galat). payload = badan create."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        h = await PR.hitung_po(conn, ctx["tenant_id"], [i.model_dump() for i in body.items], body.discount_percent, body.discount_amount,
                               body.tax_rate)
        _, bloks = await PR.blok_vendor(conn, ctx["tenant_id"], body.vendor_id)
        peringatan = await PPNV.peringatan(conn, ctx["tenant_id"], body.vendor_id, h["header"]["tax_amount"])  # BUG-030-BE non-fatal
        from ..services import dimensi_barang as DIMB
        peringatan = list(peringatan) + await DIMB.peringatan_baris(conn, ctx["tenant_id"], [i.model_dump() for i in body.items], "beli")  # V517
        _alamat = await PAK.tentukan(conn, ctx["tenant_id"], body.warehouse_id, body.ship_to_address)  # BUG-216-6: penentu SAMA dgn buat/ubah
    bloks = list(bloks) + [PR.blok(c, m, st) for c, m, st in _alamat["blocks"]] + PH.blok_diskon_baris([i.model_dump() for i in body.items])  # U-SI-LAW: kalimat == 400 create
    return {"success": True, "data": {"ok": not bloks, "blocks": PR.untuk_respons(bloks), "peringatan": peringatan, **PR.hitung_json(h),
                                      "alamat_kirim_bawaan": PAK.petunjuk(_alamat), "payload": body.model_dump(mode="json")}}


def _turunan_idem(request: Request, kunci: str) -> Request:
    """Salinan Request dgn X-Idempotency-Key diganti (PU-1: satu kunci per vendor, penulis create PO dipakai UTUH). state (user) ikut."""
    h = [(k, v) for k, v in request.scope["headers"] if k.lower() not in (b"x-idempotency-key", b"idempotency-key")]
    sc = dict(request.scope)
    sc["headers"] = h + [(b"x-idempotency-key", kunci.encode())]
    return Request(sc)


async def _rencana_po_draft(request: Request, body: PoDraftRequest):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        bl: list = []
        r = await PDP.rencana(conn, ctx["tenant_id"], body, bl)
        hari_ini = body.po_date or await tanggal_dokumen(conn, ctx["tenant_id"])
    return ctx, r, bl, hari_ini


@router.post("/po-draft/preview", response_model=PoDraftPreviewResponse)
async def preview_po_draft(request: Request, body: PoDraftRequest):
    """PU-1 pratinjau Pesan ulang -> PO draf per vendor (tanpa menyimpan). Vendor: body.vendor_id > vendor utama barang > vendor tagihan terakhir; tanpa vendor = diblok per barang."""
    _ctx, r, bl, _tgl = await _rencana_po_draft(request, body)
    if not bl and not r["kelompok"]:
        bl.append(PR.blok("TIDAK_ADA_PO", "Tidak ada PO yang bisa dibuat: pilih vendor untuk barang yang belum punya vendor.", 422))
    return {"success": True, "data": {"ok": not bl, "blocks": PR.untuk_respons(bl), "peringatan": r["peringatan"],
                                      "payload": body.model_dump(mode="json", exclude_none=True),
                                      "rencana": {"teks": PDP.teks_ringkas(r), "total_text": PDP.total_text(r),
                                                  "kelompok": [{k: v for k, v in g.items() if k not in ("items", "total_nilai")} for g in r["kelompok"]],
                                                  "diblok": r["diblok"]}}}


@router.post("/po-draft", response_model=PoDraftBuatResponse, status_code=201)
async def buat_po_draft(request: Request, body: PoDraftRequest, response: Response = None):
    """PU-1: buat PO DRAF per vendor lewat penulis create PO yang SAMA (nomor, harga, alamat, idempotensi tak diduplikasi). Idempotensi: X-Idempotency-Key
    klien (kunci per vendor = <kunci>:<vendor>); tanpa header = kunci dari isi permintaan, jadi ulang yang sama TIDAK membuat PO ganda. PO draf tanpa jurnal."""
    import hashlib
    ctx, r, bl, tgl = await _rencana_po_draft(request, body)
    if bl:
        raise GalatBerkode(bl[0]["status"], bl[0]["code"], bl[0]["message"])
    if not r["kelompok"]:
        raise GalatBerkode(422, "TIDAK_ADA_PO", "Tidak ada PO yang bisa dibuat: pilih vendor untuk barang yang belum punya vendor.")
    dasar = _kunci_idem(request) or "pu1-" + hashlib.sha256(
        (ctx["tenant_id"] + "|" + str(ctx["user_id"]) + "|" + body.model_dump_json()).encode()).hexdigest()[:24]
    dibuat = []
    for g in r["kelompok"]:
        po = CreatePurchaseOrderRequest(
            vendor_id=g["vendor_id"], vendor_name=g["vendor_nama"] or "Vendor", po_date=tgl, notes="Dibuat dari Pesan ulang",
            items=[PurchaseOrderItemCreate(item_id=i["item_id"], item_code=i["item_code"], description=i["description"], quantity=i["quantity"],
                                           unit=i["unit"], unit_price=i["unit_price"]) for i in g["items"]])
        hasil = await create_purchase_order(_turunan_idem(request, f"{dasar}:{g['vendor_id']}"[:200]), po, Response())
        d = hasil["data"] if isinstance(hasil, dict) else hasil.data
        dibuat.append({"id": d["id"], "nomor": d["po_number"], "vendor_id": g["vendor_id"], "vendor_nama": g["vendor_nama"], "total_text": g["total_text"]})
    return {"success": True, "message": f"{len(dibuat)} PO draf dibuat.",
            "data": {"po": dibuat, "diblok": r["diblok"], "ringkas_text": PDP.teks_ringkas(r)}}


@router.post("/{po_id}/edit/preview")
async def preview_edit_purchase_order(request: Request, po_id: UUID, body: UpdatePurchaseOrderRequest):
    """Pratinjau UBAH (badan = PATCH): blok (status bukan Draf/Terkirim, vendor bukan milik tenant, baris sudah diterima/ditagih) +
    perubahan {field, before, after} + angka sesudah (bila uang berubah). payload = badan PATCH (hanya medan yang dikirim)."""
    async def isi(conn, ctx, po):
        r = await PR.rencana_ubah(conn, ctx["tenant_id"], po, body)
        t = r["header_sesudah"]
        out = {"blocks": r["blocks"], "perubahan": r["perubahan"], "payload": body.model_dump(mode="json", exclude_unset=True)}
        if r["alamat_kirim_sumber"] is not None:
            out["alamat_kirim_sumber"] = r["alamat_kirim_sumber"]  # BUG-216: teks sumber alamat kirim sesudah ubah
        if t is not None:
            out.update({"subtotal_sesudah": _f2(t["subtotal"]), "discount_amount_sesudah": _f2(t["discount_amount"]),
                        "tax_amount_sesudah": _f2(t["tax_amount"]), "total_amount_sesudah": _f2(t["total_amount"])})
        if r["baris_baru"] is not None:
            out["items"] = PR.hitung_json({"baris": r["baris_baru"], "header": t})["items"]
        return out
    return await _pratinjau(request, po_id, isi)


@router.post("/{po_id}/send/preview")
async def preview_send_purchase_order(request: Request, po_id: UUID):
    """Pratinjau KIRIM (Draf -> Terkirim). payload = {} (POST /send tanpa badan)."""
    async def isi(conn, ctx, po):
        return {**(await PR.rencana_kirim(conn, ctx["tenant_id"], po)), "payload": {}}
    return await _pratinjau(request, po_id, isi)


@router.post("/{po_id}/receive/preview")
async def preview_receive_goods(request: Request, po_id: UUID, body: Optional[ReceivePreviewRequest] = None):
    """Pratinjau TERIMA. Badan kosong = bawaan SEMUA sisa per baris pada tanggal bisnis hari ini. Per baris {po_item_id, description,
    qty, sudah_diterima, sisa, akan_diterima}; nilai penerimaan ini + amount_received sesudah (turunan baris, 2dp HALF_UP per baris);
    status sesudah; blok (status, tanggal di masa depan / sebelum tanggal PO, baris bukan milik PO, qty > sisa). payload = badan /receive."""
    async def isi(conn, ctx, po):
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        items = [i.model_dump() for i in body.items] if body and body.items else None
        r = await PR.rencana_terima(conn, po, body.receive_date if body else None, items, hari, kunci=False,
                                    notes=body.notes if body else None, sj_vendor=body.vendor_delivery_note if body else None)
        g = (await _pratinjau_grn(conn, ctx["tenant_id"], po, r, body.warehouse_id if body else None,
                                  body.vendor_delivery_note if body else None))
        if g.get("goods_receipt"):  # nomor GRN PERKIRAAN (baca saja, tanpa kunci); final terbit saat simpan
            from ..services.nomor_jurnal_perkiraan import perkiraan_nomor_jurnal
            g["goods_receipt"] = {**g["goods_receipt"], "estimated": True, "number_preview": await perkiraan_nomor_jurnal(
                conn, ctx["tenant_id"], "GRN", date.fromisoformat(r["payload"]["receive_date"]))}
        return {"blocks": r["blocks"], "status_sesudah": r["status_sesudah"], "receive_date": r["payload"]["receive_date"],
                "items": [_baris_terima_json(b) for b in r["baris"]],
                "toleransi_persen": float(r["toleransi_persen"]),
                "nilai_diterima": _f2(r["nilai_diterima"]), "amount_received_sesudah": _f2(r["amount_received_sesudah"]),
                "payload": r["payload"], **g, "notes": r["notes"] + g.get("notes", []),
                "peringatan": [] if r["blocks"] else await JB.peringatan_terima(conn, ctx["tenant_id"], request.state.user, r),  # BUG-207
                # BUG-203: items kosong = bawaan SEMUA sisa (di-materialisasi ke payload eksplisit); tulis /receive menolak items kosong (ITEMS_KOSONG)
                "bawaan_semua_sisa": not (body and body.items)}
    return await _pratinjau(request, po_id, isi)


def _baris_terima_json(b: dict) -> dict:
    """Baris pratinjau TERIMA (kolom TabelQty): angka penentu (Decimal 4dp) -> float 2dp, seragam untuk kolom lama dan baru."""
    return {**b, "qty": _f2(b["qty"]), "sudah_diterima": _f2(b["sudah_diterima"]), "sisa": _f2(b["sisa"]),
            "akan_diterima": _f2(b["akan_diterima"]), "akan_ditolak": _f2(b["akan_ditolak"]), "sisa_sesudah": _f2(b["sisa_sesudah"]),
            "lebih": _f2(b["lebih"]), "toleransi_persen": float(b["toleransi_persen"])}


async def _pratinjau_grn(conn, tid: str, po, terima: dict, warehouse_id, sj_vendor=None) -> dict:
    """GRN (flag penerimaan_barang_v1): blok GRN digabung ke blok terima + rincian dokumen & jurnal yang AKAN terbentuk. Flag mati = {}.
    GRN-SJ-VENDOR: notes[] = catatan (bukan blok) No. SJ vendor sudah dipakai GRN lain vendor yang sama."""
    if not await G.aktif(conn, tid):
        return {}
    g = await G.rencana_grn(conn, tid, po, terima, warehouse_id)
    terima["blocks"].extend(g["blocks"])
    dipakai = await G.sj_vendor_dipakai(conn, tid, po.get("vendor_id"), sj_vendor)
    return {"goods_receipt": G.untuk_respons(g), "notes": [G.catatan_sj_dipakai(sj_vendor, dipakai)] if dipakai else []}


@router.post("/{po_id}/close/preview")
async def preview_close_purchase_order(request: Request, po_id: UUID):
    """Pratinjau TUTUP: blok + akibat. sisa_ditagih_sesudah = 0 (PD.STATUS_TANPA_SISA_TAGIH; pola NetSuite PO Closed); catatan sisa barang
    tak diterima / sudah diterima belum ditagih. payload = {}."""
    async def isi(conn, ctx, po):
        r = await PR.rencana_tutup(conn, po)
        return {**r, "sisa_ditagih_sesudah": _f2(r["sisa_ditagih_sesudah"]), "payload": {}}
    return await _pratinjau(request, po_id, isi)


@router.post("/{po_id}/cancel/preview")
async def preview_cancel_purchase_order(request: Request, po_id: UUID, body: Optional[CancelPreviewRequest] = None):
    """Pratinjau BATAL (badan {reason} boleh kosong -> blok ALASAN_WAJIB). Blok: status Selesai/Dibatalkan, sudah diterima, sudah ditagih.
    Catatan: uang muka pembelian bertaut tetap tercatat. payload = {reason}."""
    alasan = ((body.reason if body else None) or "").strip() or None
    async def isi(conn, ctx, po):
        r = await PR.rencana_batal(conn, ctx["tenant_id"], po, alasan)
        return {**r, "sisa_ditagih_sesudah": _f2(r["sisa_ditagih_sesudah"]), "reason": alasan, "payload": {"reason": alasan}}
    return await _pratinjau(request, po_id, isi)


@router.post("/{po_id}/to-bill/preview")
async def preview_convert_to_bill(request: Request, po_id: UUID, body: Optional[ToBillPreviewRequest] = None):
    """Pratinjau TAGIH: baris yang akan jadi Bill DRAF (qty belum tertagih x harga; rumus = /to-bill = bill manual) + total + blok
    (status, baris bukan milik PO, qty > sisa belum tertagih, tak ada sisa). Badan kosong = semua sisa, tanggal tagihan = hari ini bisnis.
    Sesudah Bill dibuat, status/qty tertagih PO = turunan bill_items (PD.sinkron_tagih; pulih saat bill dihapus/void, hook G5). payload = badan /to-bill."""
    async def isi(conn, ctx, po):
        items = [i.model_dump() for i in body.items] if body and body.items else None
        r = await PR.rencana_tagih(conn, po, items, kunci=False)
        tgl = (body.bill_date if body and body.bill_date else await tanggal_dokumen(conn, ctx["tenant_id"]))
        jt = await tentukan_jatuh_tempo_tagihan(conn, ctx["tenant_id"], tgl, body.due_date if body else None, po["vendor_id"], po_terms=po.get("payment_terms_days"))
        jatuh = jt["due_date"]
        return {"blocks": r["blocks"], "bill_date": tgl.isoformat(), "due_date": jatuh.isoformat(),
                "due_date_source": jt["due_date_source"], "payment_terms_days": jt["payment_terms_days"], "due_date_text": jt["due_date_text"],
                "items": [{"po_item_id": str(ln["po_item"]["id"]), "description": ln["po_item"]["description"], "unit": ln["po_item"]["unit"],
                           "quantity": _f2(ln["qty"]), "unit_price": _f2(ln["unit_price"]), "discount_percent": float(ln["disc_pct"]),
                           "discount_amount": _f2(ln["ic"]["discount_amount"]), "subtotal": _f2(ln["ic"]["subtotal"]),
                           "tax_rate": ln["tax_rate"], "tax_amount": _f2(ln["tax"]), "total": _f2(ln["ic"]["total"]),
                           "tax_code_id": str(ln["tax_code_id"]) if ln["tax_code_id"] else None,
                           "dasar": ln["batas"]["dasar"], "qty_dasar": _f2(ln["batas"]["qty_dasar"]),
                           "sudah_ditagih": _f2(ln["batas"]["sudah_ditagih"]), "akan_ditagih": _f2(ln["qty"])} for ln in r["lines"]],
                "tax_rate": r["tax_rate"], "tax_code_id": str(r["tax_code_id"]) if r["tax_code_id"] else None,
                "bill_subtotal": _f2(r["bill_subtotal"]), "bill_tax": _f2(r["bill_tax"]), "bill_total": _f2(r["bill_total"]),
                "payload": {"bill_date": tgl.isoformat(), "due_date": jatuh.isoformat(),
                            "items": [{"po_item_id": str(ln["po_item"]["id"]), "quantity_to_bill": str(ln["qty"])} for ln in r["lines"]],
                            "notes": body.notes if body else None}}
    return await _pratinjau(request, po_id, isi)


@router.post("/{po_id}/delete/preview")
async def preview_delete_purchase_order(request: Request, po_id: UUID):
    """Pratinjau HAPUS (hanya Draf). payload = null (DELETE tanpa badan)."""
    async def isi(conn, ctx, po):
        return {**PR.rencana_hapus(po), "payload": None}
    return await _pratinjau(request, po_id, isi)


# =============================================================================
# LIST PURCHASE ORDERS FOR VENDOR
# =============================================================================


@router.get("/vendor/{vendor_id}", response_model=PurchaseOrderListResponse)
async def list_purchase_orders_by_vendor(
    request: Request,
    vendor_id: UUID,
    status: Optional[str] = Query("all"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    """List purchase orders for a specific vendor."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

            conditions = ["tenant_id = $1", "vendor_id = $2"]
            params = [ctx["tenant_id"], vendor_id]
            param_idx = 3

            if status and status != "all":
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1

            where_clause = " AND ".join(conditions)

            count_query = f"SELECT COUNT(*) FROM purchase_orders WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)

            query = f"""
                SELECT id, po_number, vendor_id, vendor_name,
                       po_date, expected_date, total_amount,
                       amount_received, amount_billed, status, ref_no, created_at
                FROM purchase_orders
                WHERE {where_clause}
                ORDER BY po_date DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = [
                {
                    "id": str(row["id"]),
                    "po_number": row["po_number"],
                    "vendor_id": str(row["vendor_id"]) if row["vendor_id"] else None,
                    "vendor_name": row["vendor_name"],
                    "po_date": row["po_date"].isoformat(),
                    "expected_date": row["expected_date"].isoformat()
                    if row["expected_date"]
                    else None,
                    "total_amount": row["total_amount"],
                    "amount_received": row["amount_received"] or 0,
                    "amount_billed": row["amount_billed"] or 0,
                    "status": row["status"],
                    "ref_no": row["ref_no"],
                    "created_at": row["created_at"].isoformat(),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing POs for vendor {vendor_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar pesanan pembelian vendor.")


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL PESANAN PEMBELIAN (gelombang 3 BELI, kontrak KONTRAK-jualbeli-aksi-standar-so §9; kunci = KUNCI-aksi-detail-per-modul §9,
# hanya jenis tulis, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail); isian wajib (alasan,
# nominal, rekening, tagihan tujuan, tanggal) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_PO = ("pokirim", "pohapus", "poterima", "potagih", "potutup", "pobatal", "poum")
KEADAAN_TERIMA_PO = ("PO_TAK_BISA_DITERIMA", "PO_TANPA_BARANG", "TAK_ADA_SISA_TERIMA")
KEADAAN_TAGIH_PO = ("PO_TAK_BISA_DITAGIH", "TAK_ADA_SISA_TAGIH")
KEADAAN_UM_PO = ("VENDOR_TIDAK_DITEMUKAN", "PO_TIDAK_DITEMUKAN", "PO_BEDA_VENDOR", "PO_DIBATALKAN")


async def aksi_tersedia_po(conn, ctx: dict, po_id) -> dict:
    """{kunci: {tersedia, alasan}} detail PO (petunjuk lama terima_tersedia/tagih_tersedia tetap). Pemanggil TIDAK di dalam transaksi."""
    from types import SimpleNamespace
    from ..services import aksi_detail as AD
    from ..services import uang_muka_po as UPO
    from ..services import uang_muka_vendor_rencana as UVR
    tid = ctx["tenant_id"]

    async def po(c):
        return await c.fetchrow("SELECT * FROM purchase_orders WHERE id = $1 AND tenant_id = $2", po_id, tid)

    async def pokirim(c):
        return AD.alasan_blok((await PR.rencana_kirim(c, tid, await po(c)))["blocks"], None)

    async def pohapus(c):
        return AD.alasan_blok(PR.rencana_hapus(await po(c))["blocks"], None)

    async def poterima(c):  # tanggal + baris = isian (bawaan semua sisa)
        r = await PR.rencana_terima(c, await po(c), None, None, await tanggal_dokumen(c, tid), kunci=False)
        return AD.alasan_blok(r["blocks"], KEADAAN_TERIMA_PO)

    async def potagih(c):
        return AD.alasan_blok((await PR.rencana_tagih(c, await po(c), None, kunci=False))["blocks"], KEADAAN_TAGIH_PO)

    async def potutup(c):
        return AD.alasan_blok((await PR.rencana_tutup(c, await po(c)))["blocks"], None)

    async def pobatal(c):
        return AD.alasan_blok((await PR.rencana_batal(c, tid, await po(c), None))["blocks"], None, kecuali=("ALASAN_WAJIB",))

    async def poum(c):  # nominal/rekening/tanggal = isian; sisa plafon habis = keadaan
        p = await po(c)
        r = await UVR.rencana_buat(c, ctx, SimpleNamespace(vendor_id=p["vendor_id"], purchase_order_id=p["id"], amount=0, bank_account_id=None,
                                                           simpan_dan_posting=False, deposit_date=None), pratinjau=True)
        a = AD.alasan_blok(r["blocks"], KEADAAN_UM_PO)
        if a:
            return a
        rinci = await UPO.rincian_po(c, tid, p["id"], kunci=False)
        return UPO.rincian_lebih(rinci) if rinci and rinci["sisa"] <= UPO.TOLERANSI else None

    fn = {"pokirim": pokirim, "pohapus": pohapus, "poterima": poterima, "potagih": potagih, "potutup": potutup, "pobatal": pobatal, "poum": poum}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_PO])

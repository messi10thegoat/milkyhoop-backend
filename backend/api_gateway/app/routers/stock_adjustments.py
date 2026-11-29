"""
Stock Adjustments Router - Inventory Adjustments with Journal

Endpoints for managing stock adjustments (penyesuaian persediaan).
Adjustments create journal entries to track inventory value changes.

Flow:
1. Create draft stock adjustment
2. Post to accounting (creates journal + updates inventory)
3. Void if needed (creates reversal journal + reverses inventory)

Endpoints:
- GET    /stock-adjustments              - List adjustments
- GET    /stock-adjustments/summary      - Summary statistics
- GET    /stock-adjustments/{id}         - Get adjustment detail
- POST   /stock-adjustments              - Create draft
- PATCH  /stock-adjustments/{id}         - Update draft
- DELETE /stock-adjustments/{id}         - Delete draft
- POST   /stock-adjustments/{id}/post    - Post to accounting
- POST   /stock-adjustments/{id}/void    - Void with reversal
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from typing import Optional, Literal
from uuid import UUID
import logging
import asyncpg
from datetime import date
from decimal import Decimal
import uuid as uuid_module

from ..services.ledger_kartu import tulis_kartu
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services import idem_buat
from ..services import nomor_jurnal as NJ
from ..services import stok_sesuai as SS
from ..services import audit_dokumen as _ad_sa  # BUG-197: nama event audit ubah/hapus draf
from ..services.galat_berkode import GalatBerkode
from ..services.bayar_keluar_rencana import Blok
from ..schemas.stock_adjustments import (
    CreateStockAdjustmentRequest,
    UpdateStockAdjustmentRequest,
    VoidStockAdjustmentRequest,
    VoidStockAdjustmentPreviewRequest,
    StockAdjustmentResponse,
    StockAdjustmentDetailResponse,
    StockAdjustmentListResponse,
    StockAdjustmentSummaryResponse,
    PostStockAdjustmentRequest,
)
from ..services.resolve_account import resolve_account_id  # noqa: F401  (kept for back-compat)
from ..services.role_resolver import (
    AccountRole,
    resolve_account_id_by_role,
)
from ..services.role_precondition import assert_required_roles_for_path

logger = logging.getLogger(__name__)
router = APIRouter()

# Connection pool

# Fase D3.3: role-based CoA resolution for stock adjustment posting.
# Replaces hardcoded literals 1-10600 (INVENTORY_MERCHANDISE) and
# 5-50100 (INVENTORY_ADJUSTMENT_EXPENSE). Void/reverse path reads
# account_id from journal_lines (Law 2/26) and is NOT touched.
_STOCK_ADJ_REQUIRED_ROLES = [
    AccountRole.INVENTORY_MERCHANDISE,
    AccountRole.INVENTORY_ADJUSTMENT_EXPENSE,
]
_stock_adj_precondition_checked_tenants: set = set()


async def _ensure_stock_adj_role_preconditions(pool, tenant_id=None):
    """Run role-mapping precondition once per tenant for stock_adjustments.

    Fails loud (PreconditionFailedError) if any tenant lacks any required
    role mapping. After first successful check the audit is skipped.
    """
    if tenant_id is None:
        # legacy/global fallback (unchanged behavior)
        await assert_required_roles_for_path(
            pool, "stock_adjustments", _STOCK_ADJ_REQUIRED_ROLES
        )
        return
    if tenant_id in _stock_adj_precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "stock_adjustments", _STOCK_ADJ_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _stock_adj_precondition_checked_tenants.add(tenant_id)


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


async def get_product_info(conn, tenant_id: str, product_id: UUID) -> Optional[dict]:
    """Get product info with current stock and weighted average cost.

    Law 16: Stock is derived from inventory_ledger (SUM(quantity_in) - SUM(quantity_out)),
    NOT from the legacy 'persediaan' table.
    """
    # Try products table first
    product = await conn.fetchrow(
        """
        SELECT p.id, p.nama_produk as name, COALESCE(NULLIF(p.base_unit, ''), p.satuan) as unit, p.barcode as code,
               COALESCE(p.purchase_price, 0) as purchase_price
        FROM products p
        WHERE p.id = $1 AND p.tenant_id = $2
    """,
        product_id,
        tenant_id,
    )

    if not product:
        return None

    # Get current stock from inventory_ledger (Law 16 compliant)
    current_stock = (
        await conn.fetchval(
            """
        SELECT COALESCE(SUM(quantity_in) - SUM(quantity_out), 0)
        FROM inventory_ledger
        WHERE product_id = $1 AND tenant_id = $2
    """,
            product_id,
            tenant_id,
        )
        or 0
    )

    # Get weighted average cost from inventory_ledger
    avg_cost = await conn.fetchval(
        """
        SELECT average_cost FROM inventory_ledger
        WHERE tenant_id = $1 AND product_id = $2
        ORDER BY created_at DESC LIMIT 1
    """,
        tenant_id,
        product_id,
    )

    # Fall back to purchase_price if no ledger history
    if avg_cost is None or avg_cost == 0:
        avg_cost = product["purchase_price"] or 0

    return {
        "id": product["id"],
        "name": product["name"],
        "code": product["code"],
        "unit": product["unit"],
        "current_stock": int(current_stock),  # Law 25: read path
        "unit_cost": int(avg_cost) if avg_cost else 0,  # Law 25: read path
    }


# =============================================================================
# LIST STOCK ADJUSTMENTS
# =============================================================================


@router.get("", response_model=StockAdjustmentListResponse)
async def list_stock_adjustments(
    request: Request,
    status: Optional[Literal["all", "draft", "posted", "void"]] = Query("all"),
    adjustment_type: Optional[
        Literal["increase", "decrease", "recount", "damaged", "expired"]
    ] = Query(None),
    search: Optional[str] = Query(None, description="Cari: nomor, catatan, nama/SKU barang di baris (semua kata wajib cocok)"),
    warehouse_id: Optional[UUID] = Query(None, description="BUG-385: gudang header ATAU gudang baris"),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    sort_by: Literal[
        "adjustment_date", "adjustment_number", "total_value", "created_at"
    ] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    aksi: Optional[Literal["draf", "bulan_ini"]] = Query(None, description="Kunci standar SO (services/stok_sesuai)"),
    with_totals: bool = Query(False, description="sum_total = Σ total_value baris terfilter tanpa void"),
):
    """List stock adjustments with filters and pagination (+ ?aksi=, with_totals, position_text/aksi/documents per baris)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            conditions = ["tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if date_from and date_to and date_from > date_to:
                raise HTTPException(status_code=422, detail="Tanggal awal tidak boleh setelah tanggal akhir")
            _sc, _sp = SS.syarat_saring(status, adjustment_type, warehouse_id, date_from, date_to, param_idx)  # BUG-385: SATU predikat dgn /summary
            conditions.extend(_sc)
            params.extend(_sp)
            param_idx += len(_sp)

            if search:  # BUG-197: SATU predikat daftar + /summary (nomor, catatan, nama/SKU barang di baris); sum_total memakai WHERE yang sama
                _c, _p = SS.syarat_cari(search, param_idx)
                if _c:
                    conditions.append(_c)
                    params.extend(_p)
                    param_idx += len(_p)

            if aksi in SS.SEMUA_KUNCI:
                predikat = SS.sql_aksi(aksi, f"${param_idx}")
                conditions.append(predikat)
                if f"${param_idx}" in predikat:  # hanya kunci bertanggal memakai tanggal bisnis (pelajaran ?aksi=draf Kas&Bank)
                    params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
                    param_idx += 1

            where_clause = " AND ".join(conditions)

            valid_sorts = {
                "adjustment_date": "adjustment_date",
                "adjustment_number": "adjustment_number",
                "total_value": "total_value",
                "created_at": "created_at",
            }
            sort_field = valid_sorts.get(sort_by, "created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            count_query = f"SELECT COUNT(*) FROM stock_adjustments WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            jumlah = {}
            if with_totals is True:  # Query() default = objek truthy saat dipanggil langsung -> `is True`
                jumlah = {"sum_total": SS.rp(await conn.fetchval(
                    f"SELECT COALESCE(SUM(total_value), 0) FROM stock_adjustments WHERE {where_clause} AND status <> 'void'", *params))}
                _net = SS._d(await conn.fetchval(  # BUG-228-3: Σ bertanda = Σ baris (naik - turun), cakupan/filter SAMA dgn sum_total (void dikecualikan)
                    f"""SELECT COALESCE(SUM((SELECT COALESCE(SUM(CASE WHEN i.quantity_adjustment < 0 THEN -i.total_value ELSE i.total_value END), 0)
                                           FROM stock_adjustment_items i WHERE i.stock_adjustment_id = stock_adjustments.id)), 0)
                        FROM stock_adjustments WHERE {where_clause} AND status <> 'void'""", *params))
                jumlah.update(sum_total_signed=int(_net), sum_total_signed_text=SS.teks_bertanda(_net))

            query = f"""
                SELECT id, adjustment_number, adjustment_date, adjustment_type,
                       storage_location_name, total_value, item_count,
                       status, reference_no, created_at, journal_id
                FROM stock_adjustments
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)
            # BUG-228-3: nilai bertanda per dokumen = SATU agregat per halaman dari baris (sumber sama dgn total_value header: Σ baris), tanpa N+1
            bertanda = {str(r["stock_adjustment_id"]): r for r in await conn.fetch(
                """SELECT stock_adjustment_id, COALESCE(SUM(total_value) FILTER (WHERE quantity_adjustment > 0), 0) AS naik,
                          COALESCE(SUM(total_value) FILTER (WHERE quantity_adjustment <= 0), 0) AS turun
                   FROM stock_adjustment_items WHERE stock_adjustment_id = ANY($1::uuid[]) GROUP BY stock_adjustment_id""",
                [r["id"] for r in rows])} if rows else {}

            ringkas = await SS.ringkas_baris(conn, [r["id"] for r in rows], ctx["tenant_id"])
            items = [
                {
                    "id": str(row["id"]),
                    **(ringkas.get(str(row["id"])) or {}),
                    "adjustment_number": row["adjustment_number"],
                    "adjustment_date": row["adjustment_date"].isoformat(),
                    "adjustment_type": row["adjustment_type"],
                    "storage_location_name": row["storage_location_name"],
                    "total_value": row["total_value"] or 0,
                    "item_count": row["item_count"] or 0,
                    "status": row["status"],
                    "reference_no": row["reference_no"],
                    "created_at": row["created_at"].isoformat(),
                    **SS.medan_bertanda((bertanda.get(str(row["id"])) or {}).get("naik", 0), (bertanda.get(str(row["id"])) or {}).get("turun", 0)),
                    "jenis_text": SS.jenis_text(row["adjustment_type"]),
                    "position_text": SS.position_text(row["status"], row["adjustment_type"]),
                    "aksi": (SS.aksi_semua(row["status"]) or [None])[0],
                    "aksi_semua": SS.aksi_semua(row["status"]),
                    "documents": SS.documents_baris(row["status"], row["journal_id"]),
                    "doc_count": len(SS.documents_baris(row["status"], row["journal_id"])),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total, "filter_tersedia": SS.filter_tersedia(), **jumlah}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing stock adjustments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list stock adjustments")


# =============================================================================
# SUMMARY
# =============================================================================


@router.get("/summary", response_model=StockAdjustmentSummaryResponse)
async def get_stock_adjustments_summary(
    request: Request,
    search: Optional[str] = Query(None),
    status: Optional[Literal["all", "draft", "posted", "void"]] = Query("all"),
    adjustment_type: Optional[Literal["increase", "decrease", "recount", "damaged", "expired"]] = Query(None),
    warehouse_id: Optional[UUID] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
):
    """Get summary statistics for stock adjustments. + {k}_count/_value standar SO = predikat SAMA dgn ?aksi= daftar (services/stok_sesuai)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            if date_from and date_to and date_from > date_to:
                raise HTTPException(status_code=422, detail="Tanggal awal tidak boleh setelah tanggal akhir")
            _sc, _sp = SS.syarat_saring(status, adjustment_type, warehouse_id, date_from, date_to, 2)  # BUG-385: predikat SAMA dgn daftar
            saring = "".join(f" AND {c}" for c in _sc)
            query = f"""
                SELECT
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE status = 'draft') as draft_count,
                    COUNT(*) FILTER (WHERE status = 'posted') as posted_count,
                    COUNT(*) FILTER (WHERE status = 'void') as void_count,
                    COUNT(*) FILTER (WHERE adjustment_type = 'increase') as increase_count,
                    COUNT(*) FILTER (WHERE adjustment_type = 'decrease') as decrease_count,
                    COUNT(*) FILTER (WHERE adjustment_type = 'recount') as recount_count,
                    COUNT(*) FILTER (WHERE adjustment_type = 'damaged') as damaged_count,
                    COUNT(*) FILTER (WHERE adjustment_type = 'expired') as expired_count,
                    COALESCE(SUM(total_value) FILTER (WHERE status = 'posted'), 0) as total_value
                FROM stock_adjustments
                WHERE stock_adjustments.tenant_id = $1{saring}
            """
            row = await conn.fetchrow(query, ctx["tenant_id"], *_sp)
            _pc, par_cari = SS.syarat_cari(search, 3)  # predikat cari SAMA dgn daftar (BUG-197: nomor, catatan, nama/SKU barang)
            cari = f" AND {_pc}" if _pc else ""
            _kc, _kp = SS.syarat_saring(status, adjustment_type, warehouse_id, date_from, date_to, 3 + len(par_cari))  # kartu/pill ikut tersaring
            cari += "".join(f" AND {c}" for c in _kc)
            k_aksi = await conn.fetchrow(
                "SELECT " + ", ".join(
                    f"COUNT(*) FILTER (WHERE {SS.sql_aksi(k, '$2')}) AS {k}_count, "
                    f"COALESCE(SUM(total_value) FILTER (WHERE {SS.sql_aksi(k, '$2')}), 0) AS {k}_value" for k in SS.SEMUA_KUNCI)
                + f" FROM stock_adjustments WHERE stock_adjustments.tenant_id = $1{cari}",
                ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]), *par_cari, *_kp)

            return {
                "success": True,
                "data": {
                    **{f"{k}_count": int(k_aksi[f"{k}_count"]) for k in SS.SEMUA_KUNCI},
                    **{f"{k}_value": SS.rp(k_aksi[f"{k}_value"]) for k in SS.SEMUA_KUNCI},
                    "total": row["total"] or 0,
                    "draft_count": row["draft_count"] or 0,
                    "posted_count": row["posted_count"] or 0,
                    "void_count": row["void_count"] or 0,
                    "by_type": {
                        "increase": row["increase_count"] or 0,
                        "decrease": row["decrease_count"] or 0,
                        "recount": row["recount_count"] or 0,
                        "damaged": row["damaged_count"] or 0,
                        "expired": row["expired_count"] or 0,
                    },
                    "total_value": int(row["total_value"] or 0),  # Law 25: read path
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting stock adjustments summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get summary")


# =============================================================================
# GET STOCK ADJUSTMENT DETAIL
# =============================================================================


@router.get("/counter-accounts")
async def daftar_akun_lawan_penyesuaian(request: Request):
    """Dropdown akun lawan jurnal penyesuaian (putusan pemilik 10 Nov #7a): HANYA akun sah (bukan persediaan/induk/nonaktif/piutang-utang/kas-bank),
    predikat SAMA dengan validasi tulis. bawaan_id = akun peran penyesuaian persediaan."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        return {"success": True, "data": await SS.daftar_akun_lawan(conn, ctx["tenant_id"])}


@router.get("/dari-pemindahan")
async def daftar_pemindahan_tertunda(request: Request):
    """BUG-261 (Ambil > Pemindahan Barang, ikut Accurate): pemindahan di Transit yang masih punya selisih terima tertunda. Baca saja."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        return {"success": True, "data": await SS.pemindahan_tertunda(conn, ctx["tenant_id"])}


@router.get("/dari-pemindahan/{transfer_id}")
async def tarik_dari_pemindahan(request: Request, transfer_id: UUID):
    """BUG-261: baris Pengurangan siap pakai (gudang Transit terkunci, qty = tertunda, source_transfer_id, alasan 'Hilang (selisih terima <no>)'); kirim apa adanya
    (qty boleh diperkecil = tarik sebagian) ke POST /stock-adjustments + /preview -- HANYA isian masukan (ISIAN_DARI_PEMINDAHAN); medan tampil (product_name, unit_cost, ...) ditolak 422 sejak isian tegas. Baca saja."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        d = await SS.tarik_pemindahan(conn, ctx["tenant_id"], transfer_id)
    if d is None:
        raise GalatBerkode(404, "PEMINDAHAN_TIDAK_DITEMUKAN", "Pemindahan barang tidak ditemukan.")
    return {"success": True, "data": d}


@router.get("/{adjustment_id}", response_model=StockAdjustmentDetailResponse)
async def get_stock_adjustment(request: Request, adjustment_id: UUID):
    """Get detailed information for a stock adjustment."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            sa = await conn.fetchrow(
                """
                SELECT sa.*, je.journal_number, w.name AS warehouse_name
                FROM stock_adjustments sa
                LEFT JOIN journal_entries je ON sa.journal_id = je.id AND je.tenant_id = sa.tenant_id
                LEFT JOIN warehouses w ON w.id = sa.warehouse_id AND w.tenant_id = sa.tenant_id
                WHERE sa.id = $1 AND sa.tenant_id = $2
            """,
                adjustment_id,
                ctx["tenant_id"],
            )

            if not sa:
                raise GalatBerkode(404, "PENYESUAIAN_TIDAK_DITEMUKAN", "Penyesuaian stok tidak ditemukan.")

            items = await conn.fetch(
                """
                SELECT i.*, w.name AS warehouse_name, t.transfer_number AS source_transfer_number
                FROM stock_adjustment_items i
                LEFT JOIN warehouses w ON w.id = i.warehouse_id AND w.tenant_id = $2
                LEFT JOIN stock_transfers t ON t.id = i.source_transfer_id AND t.tenant_id = $2
                WHERE i.stock_adjustment_id = $1
                ORDER BY i.line_number
            """,
                adjustment_id,
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "data": {
                    "id": str(sa["id"]),
                    "adjustment_number": sa["adjustment_number"],
                    "adjustment_date": sa["adjustment_date"].isoformat(),
                    "adjustment_type": sa["adjustment_type"],
                    "storage_location_id": str(sa["storage_location_id"])
                    if sa["storage_location_id"]
                    else None,
                    "storage_location_name": sa["storage_location_name"],
                    "reference_no": sa["reference_no"],
                    "notes": sa["notes"],
                    "total_value": sa["total_value"] or 0,
                    **SS.medan_bertanda(sum((SS.nilai_bertanda(i["quantity_adjustment"], i["total_value"]) for i in items if SS._d(i["quantity_adjustment"]) > 0), SS.NOL),
                                        sum((-SS.nilai_bertanda(i["quantity_adjustment"], i["total_value"]) for i in items if SS._d(i["quantity_adjustment"]) <= 0), SS.NOL)),  # BUG-228-3
                    "item_count": sa["item_count"] or 0,
                    "status": sa["status"],
                    "journal_id": str(sa["journal_id"]) if sa["journal_id"] else None,
                    "journal_number": sa["journal_number"],
                    "items": [
                        {
                            "id": str(item["id"]),
                            "product_id": str(item["product_id"]),
                            "product_code": item["product_code"],
                            "product_name": item["product_name"],
                            "quantity_before": float(item["quantity_before"]),  # Law 25: read path
                            "quantity_adjustment": float(item["quantity_adjustment"]),  # Law 25: read path
                            "quantity_after": float(item["quantity_after"]),  # Law 25: read path
                            "unit": item["unit"],
                            "unit_cost": item["unit_cost"],
                            "total_value": item["total_value"],
                            "total_value_signed": int(SS.nilai_bertanda(item["quantity_adjustment"], item["total_value"])),  # BUG-228-3
                            "nilai_bertanda_text": SS.teks_bertanda(SS.nilai_bertanda(item["quantity_adjustment"], item["total_value"])),
                            "reason_detail": item["reason_detail"],
                            "reason_text": SS.teks_alasan(item["reason_detail"]),  # BUG-379: tanpa gema kode jenis mentah
                            "system_quantity": float(item["system_quantity"])
                            if item["system_quantity"]
                            else None,  # Law 25: read path
                            "physical_quantity": float(item["physical_quantity"])
                            if item["physical_quantity"]
                            else None,  # Law 25: read path
                            "line_number": item["line_number"],
                            "warehouse_id": str(item["warehouse_id"]) if item["warehouse_id"] else None,      # BUG-261: NULL = gudang dokumen
                            "warehouse_name": item["warehouse_name"] or sa["warehouse_name"],
                            "gudang_terkunci": bool(item["source_transfer_id"]),
                            "source_transfer_id": str(item["source_transfer_id"]) if item["source_transfer_id"] else None,
                            "source_transfer_number": item["source_transfer_number"],
                        }
                        for item in items
                    ],
                    "posted_at": sa["posted_at"].isoformat()
                    if sa["posted_at"]
                    else None,
                    "posted_by": str(sa["posted_by"]) if sa["posted_by"] else None,
                    "voided_at": sa["voided_at"].isoformat()
                    if sa["voided_at"]
                    else None,
                    "voided_reason": sa["voided_reason"],
                    "created_at": sa["created_at"].isoformat(),
                    "updated_at": sa["updated_at"].isoformat(),
                    "created_by": str(sa["created_by"]) if sa["created_by"] else None,
                    "warehouse_id": str(sa["warehouse_id"]) if sa["warehouse_id"] else None,
                    "warehouse_name": sa["warehouse_name"],
                    "jenis_text": SS.jenis_text(sa["adjustment_type"]),
                    "position_text": SS.position_text(sa["status"], sa["adjustment_type"]),
                    "aksi_tersedia": await SS.aksi_tersedia(conn, ctx["tenant_id"], sa, await SS.izin_aksi(request.state.user, sa["id"])),   # BUG-199: + izin pengguna
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting stock adjustment {adjustment_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get stock adjustment")


# =============================================================================
# CREATE STOCK ADJUSTMENT
# =============================================================================


async def _tulis_baris_draf(conn, sa_id, baris) -> None:
    """Baris draf dari penentu SS.susun_baris (== pratinjau). Total induk diisi trigger trg_update_sa_totals (diukur pg_trigger)."""
    for b in baris:
        await conn.execute(
            f"""
            INSERT INTO stock_adjustment_items (
                id, stock_adjustment_id, product_id, product_code, product_name,
                quantity_before, quantity_adjustment, quantity_after, unit,
                unit_cost, total_value, reason_detail,
                system_quantity, physical_quantity, line_number, warehouse_id, source_transfer_id{", serials" if b.get("serials") is not None else ""}
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17{", $18" if b.get("serials") is not None else ""})
        """,
            uuid_module.uuid4(), sa_id, b["product_id"], b["product_code"], b["product_name"],
            b["quantity_before"], b["quantity_adjustment"], b["quantity_after"], b["unit"],
            b["unit_cost"], b["total_value"], b["reason_detail"], b["system_quantity"], b["physical_quantity"], b["line_number"],
            b.get("warehouse_id"), b.get("source_transfer_id"),     # BUG-261 (V503): NULL = ikut gudang dokumen / baris biasa
            *([b["serials"]] if b.get("serials") is not None else []),   # Serial S1 (V513): kolom hanya disebut bila ada nomor seri
        )                                                                     # (kode aman hidup SEBELUM migrasi; 0 data lama)


async def _lokasi(conn, tid: str, storage_location_id) -> Optional[str]:
    if not storage_location_id:
        return None
    loc = await conn.fetchrow("SELECT name FROM storage_locations WHERE id = $1 AND tenant_id = $2", UUID(storage_location_id), tid)
    return loc["name"] if loc else None


async def _buat_draf(conn, ctx, body, r):
    """Tulis dokumen penyesuaian DRAF + baris dari penentu `r` (SS.rencana_buat). DI DALAM transaksi pemanggil. -> (sa_id, nomor, total_nilai).
    SATU penulis: handler POST /stock-adjustments DAN quick adjust items.py (penyesuaian-3) memakainya."""
    sa_number = await conn.fetchval(
        "SELECT generate_stock_adjustment_number($1, 'SA')",
        ctx["tenant_id"],
    )
    sa_id = uuid_module.uuid4()

    await conn.execute(
        """
        INSERT INTO stock_adjustments (
            id, tenant_id, adjustment_number, adjustment_date, adjustment_type,
            storage_location_id, storage_location_name,
            reference_no, notes, status, created_by, warehouse_id
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, 'draft', $10, $11)
    """,
        sa_id,
        ctx["tenant_id"],
        sa_number,
        body.adjustment_date,
        body.adjustment_type,
        UUID(body.storage_location_id) if body.storage_location_id else None,
        await _lokasi(conn, ctx["tenant_id"], body.storage_location_id),
        body.reference_no,
        body.notes,
        ctx["user_id"],
        r["gudang"]["id"],
    )
    await _tulis_baris_draf(conn, sa_id, r["baris_draf"])
    total_value = sum((b["total_value"] for b in r["baris_draf"]), Decimal(0))
    return sa_id, sa_number, total_value


@router.post("/preview")
async def preview_create_stock_adjustment(request: Request, body: CreateStockAdjustmentRequest):
    """Standar SO: pratinjau buat -- penentu SAMA dengan POST (gudang, stok sebelum PER gudang, selisih, nilai), READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await SS.pratinjau(await get_pool(), tid, lambda c: SS.rencana_buat(c, tid, body, Blok(True)), body.model_dump(mode="json"))


@router.post("", response_model=StockAdjustmentResponse, status_code=201)
async def create_stock_adjustment(request: Request, body: CreateStockAdjustmentRequest, response: Response = None):
    """Create a new stock adjustment in draft status. Penentu SS.rencana_buat (== /preview); X-Idempotency-Key opsional."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                _kp, _sd, _lama = await idem_buat.mulai(conn, ctx, idem_buat.kunci_dari(request), "STOCK_ADJ_CREATE", body,
                                                        "stock_adjustments", "adjustment", response)
                if _lama is not None:
                    return _lama
                r = await SS.rencana_buat(conn, ctx["tenant_id"], body, Blok(False))
                sa_id, sa_number, total_value = await _buat_draf(conn, ctx, body, r)

                logger.info(f"Stock adjustment created: {sa_id}, number={sa_number}")

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "STOCK_ADJ_CREATE", {
                    "success": True,
                    "message": "Stock adjustment created successfully",
                    "data": {
                        "id": str(sa_id),
                        "adjustment_number": sa_number,
                        "total_value": total_value,
                        "status": "draft",
                        "warehouse_id": str(r["gudang"]["id"]),
                    },
                }, sa_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating stock adjustment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create stock adjustment")


# =============================================================================
# UPDATE STOCK ADJUSTMENT
# =============================================================================


@router.post("/{adjustment_id}/edit/preview")
async def preview_update_stock_adjustment(request: Request, adjustment_id: UUID, body: UpdateStockAdjustmentRequest):
    """Standar SO: pratinjau ubah draf -- penentu SAMA dengan PATCH (SS.rencana_ubah), READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await SS.pratinjau(await get_pool(), tid, lambda c: SS.rencana_ubah(c, tid, adjustment_id, body, Blok(True)),
                              body.model_dump(mode="json"))


@router.patch("/{adjustment_id}", response_model=StockAdjustmentResponse)
async def update_stock_adjustment(
    request: Request, adjustment_id: UUID, body: UpdateStockAdjustmentRequest
):
    """Update a draft stock adjustment. Penentu SS.rencana_ubah (== /edit/preview)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        # Optimistic concurrency (opt-in If-Match): reject a stale write.
        from ..services.optimistic_concurrency import assert_if_match_row
        await assert_if_match_row(request, "stock_adjustments", adjustment_id)

        async with pool.acquire() as conn:
            async with conn.transaction():
                r = await SS.rencana_ubah(conn, ctx["tenant_id"], adjustment_id, body, Blok(False))

                updates = []
                params = []
                param_idx = 1
                for kolom, nilai in (("adjustment_date", body.adjustment_date), ("adjustment_type", body.adjustment_type),
                                     ("reference_no", body.reference_no), ("notes", body.notes)):
                    if nilai is not None:
                        updates.append(f"{kolom} = ${param_idx}")
                        params.append(nilai)
                        param_idx += 1

                if body.storage_location_id is not None:
                    updates.append(f"storage_location_id = ${param_idx}")
                    params.append(UUID(body.storage_location_id) if body.storage_location_id else None)
                    param_idx += 1
                    updates.append(f"storage_location_name = ${param_idx}")
                    params.append(await _lokasi(conn, ctx["tenant_id"], body.storage_location_id))
                    param_idx += 1

                if r["gudang"] and r["gudang"]["id"] != r["sa"]["warehouse_id"]:
                    updates.append(f"warehouse_id = ${param_idx}")
                    params.append(r["gudang"]["id"])
                    param_idx += 1

                if updates:
                    updates.append("updated_at = NOW()")
                    params.extend([adjustment_id, ctx["tenant_id"]])

                    query = f"""
                        UPDATE stock_adjustments
                        SET {", ".join(updates)}
                        WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                    """
                    await conn.execute(query, *params)

                # Update items if provided (baris dari penentu; total induk lewat trigger trg_update_sa_totals)
                if r["baris_draf"] is not None:
                    await conn.execute(
                        "DELETE FROM stock_adjustment_items WHERE stock_adjustment_id = $1",
                        adjustment_id,
                    )
                    await _tulis_baris_draf(conn, adjustment_id, r["baris_draf"])

                # BUG-197 (Law 12): jejak ubah draf di transaksi YANG SAMA (gagal catat = ubah batal); BUKAN di pratinjau /edit/preview (read only)
                _medan = sorted(body.model_dump(exclude_unset=True))
                if _medan:
                    from ..services.so_riwayat import catat_riwayat
                    _sesudah = await conn.fetchval("SELECT total_value FROM stock_adjustments WHERE id = $1 AND tenant_id = $2", adjustment_id, ctx["tenant_id"])
                    await catat_riwayat(conn, ctx["tenant_id"], "stock_adjustments", adjustment_id, r["sa"]["adjustment_number"],
                                        _ad_sa.nama("stock_adjustment", "updated"), ctx.get("user_id"),
                                        SS.ringkas_ubah(r["sa"]["adjustment_number"], _medan, r["sa"]["total_value"], _sesudah),
                                        meta={"medan": _medan, "total_sebelum": str(r["sa"]["total_value"]), "total_sesudah": str(_sesudah)},
                                        source="api:stock_adjustments.update")

                logger.info(f"Stock adjustment updated: {adjustment_id}")

                return {
                    "success": True,
                    "message": "Stock adjustment updated successfully",
                    "data": {"id": str(adjustment_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error updating stock adjustment {adjustment_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to update stock adjustment")


# =============================================================================
# DELETE STOCK ADJUSTMENT
# =============================================================================


async def _catat_hapus_draf(conn, ctx, sa, sumber: str) -> None:
    """BUG-197: baris audit hapus draf (riwayat=True; dokumen tiada sesudahnya -> riwayat dibaca dari audit_logs). Pemanggil: DELETE dan void-draf."""
    from ..services.so_riwayat import catat_riwayat
    await catat_riwayat(conn, ctx["tenant_id"], "stock_adjustments", sa["id"], sa["adjustment_number"], _ad_sa.nama("stock_adjustment", "deleted"),
                        ctx.get("user_id"), f"Draf penyesuaian stok {sa['adjustment_number']} dihapus",
                        meta={"jenis": sa["adjustment_type"], "total_sebelum": str(sa["total_value"])}, source=sumber)


@router.post("/{adjustment_id}/delete/preview")
async def preview_delete_stock_adjustment(request: Request, adjustment_id: UUID):
    """Standar SO: pratinjau hapus draf -- penentu SAMA dengan DELETE (SS.rencana_hapus), READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await SS.pratinjau(await get_pool(), tid, lambda c: SS.rencana_hapus(c, tid, adjustment_id, Blok(True)),
                              {"adjustment_id": str(adjustment_id)})


@router.delete("/{adjustment_id}", response_model=StockAdjustmentResponse)
async def delete_stock_adjustment(request: Request, adjustment_id: UUID):
    """Delete a draft stock adjustment. Penentu SS.rencana_hapus (== /delete/preview)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                r = await SS.rencana_hapus(conn, ctx["tenant_id"], adjustment_id, Blok(False))
                sa = r["sa"]
                await _catat_hapus_draf(conn, ctx, sa, "api:stock_adjustments.delete")  # BUG-197: jejak hapus draf di transaksi yang SAMA

                await conn.execute(
                    "DELETE FROM stock_adjustments WHERE id = $1 AND tenant_id = $2", adjustment_id, ctx["tenant_id"]
                )

                logger.info(f"Stock adjustment deleted: {adjustment_id}")

                return {
                    "success": True,
                    "message": "Stock adjustment deleted",
                    "data": {
                        "id": str(adjustment_id),
                        "adjustment_number": sa["adjustment_number"],
                    },
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error deleting stock adjustment {adjustment_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to delete stock adjustment")


# =============================================================================
# POST STOCK ADJUSTMENT
# =============================================================================


async def _tulis_posting(conn, ctx, adjustment_id, r):
    """Tulis jurnal + gerak inventory_ledger + status 'posted' dari penentu `r` (SS.rencana_posting). DI DALAM transaksi pemanggil.
    -> (journal_id|None, journal_number|None). SATU penulis: handler POST /{id}/post DAN quick adjust items.py (penyesuaian-3).
    BUG-212 (putusan pemilik 13 Nov): total nilai 0 (barang tanpa harga pokok) = TANPA jurnal, stok tetap bergerak -- SATU aturan untuk dokumen DAN quick adjust
    (dulu dokumen menulis jurnal POSTED 0 tanpa baris)."""
    sa = r["sa"]
    journal_id = journal_number = None
    if r["baris"]:
        # Law 20: Create journal entry as DRAFT first
        journal_id = uuid_module.uuid4()
        trace_id = uuid_module.uuid4()
        journal_number = await NJ.nomor_jurnal_dokumen(conn, ctx["tenant_id"], sa["adjustment_number"], "SAJ")

        # Step 1: INSERT as DRAFT (Law 20)
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                status, total_debit, total_credit, created_by
            ) VALUES ($1, $2, $3, $4, $5, 'STOCK_ADJUSTMENT', $6, $7, 'DRAFT', $8, $8, $9)
        """,
            journal_id,
            ctx["tenant_id"],
            journal_number,
            sa["adjustment_date"],
            f"Stock Adjustment {sa['adjustment_number']} - {sa['adjustment_type'].title()}",
            adjustment_id,
            str(trace_id),
            r["total"],  # Law 25: pass Decimal directly
            ctx["user_id"],
        )

        # Step 2: INSERT journal_lines dari penentu (== pratinjau)
        for line_number, (_akun, _debit, _kredit, _memo) in enumerate(r["baris"], 1):
            await conn.execute(
                """
                INSERT INTO journal_lines (
                    id, journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
                uuid_module.uuid4(), journal_id, line_number, _akun, _debit, _kredit, _memo,
            )

        # Step 3: UPDATE to POSTED (Law 20)
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            journal_id,
        )


    # inventory_ledger per gerak penentu (barang goods + track_inventory), di gudang penyesuaian
    for g in r["gerak"]:
        adj_warehouse_id = g.get("warehouse_id") or r["gudang"]["id"]     # BUG-261: gudang PER BARIS (kosong = gudang dokumen)
        unit_cost = g["unit_cost"]
        if g["masuk"] > 0:
            # INBOUND: WAC recompute + ledger insert lewat helper KANONIK (milkyhoop-inventory Rule 3, L09)
            from ..services.inventory_helpers import (
                record_inventory_inbound,
            )

            await record_inventory_inbound(
                conn,
                tenant_id=ctx["tenant_id"],
                product_id=g["product_id"],
                product_code=g["product_code"],
                product_name=g["product_name"],
                warehouse_id=adj_warehouse_id,
                quantity=g["masuk"],
                unit_cost=unit_cost,
                source_type="STOCK_ADJUSTMENT",
                source_id=adjustment_id,
                source_number=sa["adjustment_number"],
                user_id=ctx["user_id"],
                notes=f"Stock Adjustment {sa['adjustment_number']} - {sa['adjustment_type'].title()}",
                movement_date=sa["adjustment_date"],
                journal_id=journal_id,
                movement_type="STOCK_ADJUSTMENT",
                storage_location_id=sa["storage_location_id"],
                serials=g.get("serials"),   # Serial S1 (V513)
            )
        else:
            # OUTBOUND: WAC does NOT change (Rule 3). Snapshot current net-on-hand WAC, insert outbound row.
            qty_out = g["keluar"]
            total_cost = unit_cost * qty_out
            balance_row = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(quantity_in) - SUM(quantity_out), 0) as balance
                FROM inventory_ledger
                WHERE tenant_id = $1 AND product_id = $2
            """,
                ctx["tenant_id"],
                g["product_id"],
            )
            current_balance = Decimal(str(balance_row["balance"])) if balance_row else Decimal("0")
            new_balance = current_balance - qty_out

            avg_cost_row = await conn.fetchrow(
                """
                SELECT
                    COALESCE(SUM(quantity_in * unit_cost)
                             - SUM(quantity_out * unit_cost), 0) as net_value,
                    COALESCE(SUM(quantity_in) - SUM(quantity_out), 0) as total_qty
                FROM inventory_ledger
                WHERE tenant_id = $1 AND product_id = $2
            """,
                ctx["tenant_id"],
                g["product_id"],
            )
            if avg_cost_row and Decimal(str(avg_cost_row["total_qty"])) > 0:
                new_avg_cost = Decimal(str(avg_cost_row["net_value"])) / Decimal(str(avg_cost_row["total_qty"]))
            else:
                new_avg_cost = unit_cost

            # BUG-452: barang ber-batch keluar per batch (FEFO bawaan); satu baris kartu per batch, trigger trg_update_batch_stock menggeser saldo batch.
            # Σ potongan = qty_out persis; total_cost potongan terakhir = sisa agar Σ = total_cost (jurnal dari penentu tak bergeser).
            from ..services import batch_alokasi as _BAL
            _potong = ([(None, qty_out)] if g.get("serials") else   # barang ber-serial: satu baris (jumlah seri harus = qty baris)
                       await _BAL.fefo_keluar(conn, ctx["tenant_id"], g["product_id"], adj_warehouse_id, qty_out))
            _sisa_nilai, _saldo = total_cost, current_balance
            for _n, (_bid, _q) in enumerate(_potong):
                _nilai = _sisa_nilai if _n == len(_potong) - 1 else unit_cost * _q
                _sisa_nilai -= _nilai
                _saldo -= _q
                await tulis_kartu(
                    conn,
                    tenant_id=ctx["tenant_id"], product_id=g["product_id"], product_code=g["product_code"], product_name=g["product_name"],
                    movement_type='STOCK_ADJUSTMENT', movement_date=sa["adjustment_date"], source_type='STOCK_ADJUSTMENT',
                    source_id=adjustment_id, source_number=sa["adjustment_number"], quantity_in=0, quantity_out=_q,
                    quantity_balance=_saldo, unit_cost=unit_cost, total_cost=_nilai, average_cost=new_avg_cost,
                    warehouse_id=adj_warehouse_id, storage_location_id=sa["storage_location_id"], journal_id=journal_id,
                    created_by=ctx["user_id"], notes=f"Stock Adjustment {sa['adjustment_number']} - {sa['adjustment_type'].title()}",
                    serials=g.get("serials") if _n == 0 else None, batch_id=_bid)   # Serial S1 (V513): nomor seri hanya di potongan pertama

    # Update stock adjustment status (+ gudang yang benar-benar dipakai, untuk draf lama tanpa warehouse_id)
    await conn.execute(
        """
        UPDATE stock_adjustments
        SET status = 'posted', journal_id = $2, warehouse_id = $4,
            posted_at = NOW(), posted_by = $3, updated_at = NOW()
        WHERE id = $1 AND tenant_id = $5
    """,
        adjustment_id,
        journal_id,
        ctx["user_id"],
        r["gudang"]["id"],
        ctx["tenant_id"],
    )

    return journal_id, journal_number


@router.post("/{adjustment_id}/post/preview")
async def preview_post_stock_adjustment(request: Request, adjustment_id: UUID, body: Optional[PostStockAdjustmentRequest] = None):
    """Standar SO: pratinjau posting -- jurnal + gerak stok per gudang + isyarat (stok minus, harga pokok berubah sejak draf), penentu SAMA
    dengan /post (SS.rencana_posting), READ ONLY. Body opsional counter_account_id = akun lawan pilihan (penyesuaian-2)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    lawan = body.counter_account_id if body else None
    return await SS.pratinjau(await get_pool(), tid, lambda c: SS.rencana_posting(c, tid, adjustment_id, Blok(True), counter_account_id=lawan),
                              {"adjustment_id": str(adjustment_id), "counter_account_id": lawan})


@router.post("/{adjustment_id}/post", response_model=StockAdjustmentResponse)
async def post_stock_adjustment(request: Request, adjustment_id: UUID, response: Response = None,
                                body: Optional[PostStockAdjustmentRequest] = None):
    """
    Post stock adjustment to accounting.

    For INCREASE: Dr. Persediaan, Cr. Penyesuaian Persediaan
    For DECREASE: Dr. Penyesuaian Persediaan, Cr. Persediaan
    Penentu SS.rencana_posting (== /post/preview): baris jurnal + gerak stok di gudang penyesuaian (putusan pemilik 9 Nov: gudang dipilih,
    bawaan UTAMA). Nomor jurnal = nomor dokumen (nomor_jurnal_dokumen, putusan MASTER; data baru saja). X-Idempotency-Key opsional.
    Body opsional counter_account_id = akun lawan jurnal pilihan pengguna (putusan pemilik 10 Nov #7a), divalidasi SS.akun_lawan.
    """
    lawan = body.counter_account_id if body else None
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_stock_adj_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock to prevent concurrent posting
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"STOCK_ADJ:{adjustment_id}",
                )
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "STOCK_ADJ_POST", adjustment_id,
                                                             {"counter_account_id": lawan} if lawan else {}, response)
                if _lama is not None:
                    return _lama
                r = await SS.rencana_posting(conn, ctx["tenant_id"], adjustment_id, Blok(False), kunci=True, counter_account_id=lawan)
                sa = r["sa"]

                journal_id, journal_number = await _tulis_posting(conn, ctx, adjustment_id, r)

                logger.info(
                    f"Stock adjustment posted: {adjustment_id}, journal={journal_id}"
                )

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "STOCK_ADJ_POST", {
                    "success": True,
                    "message": "Stock adjustment posted to accounting",
                    "data": {
                        "id": str(adjustment_id),
                        "journal_id": str(journal_id) if journal_id else None,  # BUG-212: nilai 0 = tanpa jurnal
                        "journal_number": journal_number,
                        "status": "posted",
                    },
                }, adjustment_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error posting stock adjustment {adjustment_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to post stock adjustment")


async def _tulis_void(conn, ctx, adjustment_id, r, alasan):
    """Tulis jurnal pembalik + pembalikan gerak stok + status 'void' dari penentu `r` (SS.rencana_batal, bukan draf). DI DALAM transaksi pemanggil.
    -> reversal_journal_id|None. SATU penulis: handler POST /{id}/void DAN Stok Opname (void opname = void SA tertaut)."""
    sa = r["sa"]
    hari_ini = r["hari_ini"]  # t10-tanggal-bisnis

    # Create reversal journal
    reversal_journal_id = None
    if sa["journal_id"]:
        reversal_journal_id = uuid_module.uuid4()

        # Canonical reversal number via self-healing generator
        # (V176): GREATEST(counter+1, anchored-actual-max+1). Mirrors
        # sales_invoices.void_invoice -- avoids hardcoded RV-{num}
        # collisions and keeps the JV counter in sync. chain_sequence
        # is left NULL so the AFTER trigger (assign_hash_and_sequence)
        # assigns max+1 atomically (Law 22 -- no (tenant,seq) collision).
        reversal_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            ctx["tenant_id"],
            "JV-REV",
            hari_ini,  # t10-tanggal-bisnis
        )
        reversal_trace = str(uuid_module.uuid4())

        # Step 1: INSERT reversal as DRAFT (Law 20)
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, reversal_of_id,
                trace_id, status, total_debit, total_credit, created_by
            ) VALUES ($1, $2, $3, $10, $4, 'STOCK_ADJUSTMENT', $5, $6, $7, 'DRAFT', $8, $8, $9)
        """,
            reversal_journal_id,
            ctx["tenant_id"],
            reversal_number,
            f"Void {sa['adjustment_number']} - {alasan}",
            adjustment_id,
            sa["journal_id"],
            reversal_trace,
            sa["total_value"],  # Law 25: pass Decimal directly
            ctx["user_id"],
            hari_ini,  # t10-tanggal-bisnis
        )

        # Step 2: INSERT reversal journal_lines dari penentu (== pratinjau): debit/kredit ditukar
        for idx, (_akun, _debit, _kredit, _memo) in enumerate(r["baris"], 1):
            await conn.execute(
                """
                INSERT INTO journal_lines (
                    id, journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
                uuid_module.uuid4(), reversal_journal_id, idx, _akun, _debit, _kredit, _memo,
            )

        # Step 3: UPDATE reversal to POSTED (Law 20)
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            reversal_journal_id,
        )

        # Law 26 + Law 2: Link reversal -- set reversed_by_id (+
        # reversed_at) on the ORIGINAL journal and leave it
        # status='POSTED' (immutability). is_effective_journal()
        # drops it via reversed_by_id; the reversal carries
        # reversal_of_id. Mirrors sales_invoices.void_invoice exactly.
        await conn.execute(
            """
            UPDATE journal_entries
            SET reversed_by_id = $2, reversed_at = NOW()
            WHERE id = $1
        """,
            sa["journal_id"],
            reversal_journal_id,
        )

    # Reverse inventory changes via the canonical shared helper (milkyhoop-inventory Rule 9)
    # BUG-212: SELALU balik gerak stok -- dokumen nilai 0 tak punya jurnal (reversal_journal_id None), tetap harus dibalik (putusan pemilik).
    from ..services.inventory_helpers import (
        record_inventory_reversal,
    )

    await record_inventory_reversal(
        conn,
        ctx["tenant_id"],
        source_type="STOCK_ADJUSTMENT",
        source_id=adjustment_id,
        reversal_journal_id=reversal_journal_id,
        created_by=ctx["user_id"],
        reversal_date=hari_ini,  # t10-tanggal-bisnis
        notes_prefix=f"VOID {sa['adjustment_number']}",
        pindah_batch=False,  # BE-A: trigger trg_update_batch_stock sudah menggeser batch dari baris pembalik ber-batch_id
    )
    # batch yang sempat 'depleted' oleh penyesuaian dokumen ini aktif lagi bila saldonya pulih
    await conn.execute(
        "UPDATE item_batches SET status = 'active', updated_at = NOW() WHERE tenant_id = $1 AND status = 'depleted' AND current_quantity > 0 "
        "AND id IN (SELECT batch_id FROM inventory_ledger WHERE tenant_id = $1 AND source_type = 'STOCK_ADJUSTMENT' AND source_id = $2 AND batch_id IS NOT NULL)",
        ctx["tenant_id"], adjustment_id)

    # Update status
    await conn.execute(
        """
        UPDATE stock_adjustments
        SET status = 'void', voided_at = NOW(),
            voided_by = $2, voided_reason = $3, updated_at = NOW()
        WHERE id = $1 AND tenant_id = $4
    """,
        adjustment_id,
        ctx["user_id"],
        alasan,
        ctx["tenant_id"],
    )
    return reversal_journal_id


# =============================================================================
# VOID STOCK ADJUSTMENT
# =============================================================================


@router.post("/{adjustment_id}/void/preview")
async def preview_void_stock_adjustment(request: Request, adjustment_id: UUID, body: Optional[VoidStockAdjustmentPreviewRequest] = None):
    """Standar SO: pratinjau batal -- jurnal pembalik + cermin gerak stok + isyarat stok minus, penentu SAMA dengan /void, READ ONLY.
    BUG-197 (pola Biaya B3): `reason` OPSIONAL di pratinjau: kosong -> penentu dijalankan dgn alasan pengganti (blok lain tetap muncul, jurnal pembalik tetap terlihat)
    + blok PENYESUAIAN_ALASAN_WAJIB, 200 ok=false. /void tulis tetap wajib alasan."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    alasan = ((body.reason if body else None) or "").strip()
    hasil = await SS.pratinjau(await get_pool(), tid, lambda c: SS.rencana_batal(c, tid, adjustment_id, alasan or "(alasan belum diisi)", Blok(True)),
                               {"reason": alasan or None})
    if not alasan:
        d = hasil["data"]
        d["blocks"].append({"code": "PENYESUAIAN_ALASAN_WAJIB", "message": "Isi alasan pembatalan."})
        d["ok"] = False
    return hasil


@router.post("/{adjustment_id}/void", response_model=StockAdjustmentResponse)
async def void_stock_adjustment(
    request: Request, adjustment_id: UUID, body: VoidStockAdjustmentRequest, response: Response = None
):
    """Void a stock adjustment with reversal. Penentu SS.rencana_batal (== /void/preview); putusan pemilik 9 Nov: periode TANGGAL
    penyesuaian juga harus terbuka. X-Idempotency-Key opsional."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock to prevent concurrent voiding
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"STOCK_ADJ_VOID:{adjustment_id}",
                )
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "STOCK_ADJ_VOID", adjustment_id,
                                                             {"reason": body.reason}, response)
                if _lama is not None:
                    return _lama
                r = await SS.rencana_batal(conn, ctx["tenant_id"], adjustment_id, body.reason, Blok(False), kunci=True)
                sa = r["sa"]

                if r["hapus_draf"]:
                    await _catat_hapus_draf(conn, ctx, sa, "api:stock_adjustments.void_draf")  # BUG-197
                    await conn.execute(
                        "DELETE FROM stock_adjustments WHERE id = $1 AND tenant_id = $2", adjustment_id, ctx["tenant_id"]
                    )
                    return await idem_buat.simpan(conn, ctx, _kp, _sd, "STOCK_ADJ_VOID", {
                        "success": True,
                        "message": "Draft stock adjustment deleted",
                        "data": {"id": str(adjustment_id)},
                    }, adjustment_id)

                reversal_journal_id = await _tulis_void(conn, ctx, adjustment_id, r, body.reason)

                logger.info(f"Stock adjustment voided: {adjustment_id}")

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "STOCK_ADJ_VOID", {
                    "success": True,
                    "message": "Stock adjustment voided successfully",
                    "data": {
                        "id": str(adjustment_id),
                        "status": "void",
                        "reversal_journal_id": str(reversal_journal_id)
                        if reversal_journal_id
                        else None,
                    },
                }, adjustment_id)

    except HTTPException:
        raise
    except asyncpg.exceptions.CheckViolationError as e:   # BUG-471: jaring pengaman (penentu utama = rencana_batal)
        if "chk_ws_quantity" in str(e):
            raise GalatBerkode(409, "PENYESUAIAN_BATAL_STOK_MINUS", "Pembatalan membuat stok gudang minus. Batalkan dulu transaksi yang memakai stok ini.")
        raise
    except Exception as e:
        logger.error(
            f"Error voiding stock adjustment {adjustment_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to void stock adjustment")


@router.get("/{adjustment_id}/history")
async def get_stock_adjustment_history(request: Request, adjustment_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Standar SO: riwayat satu penyesuaian, bentuk SAMA dgn /sales-orders/{id}/history (services/stok_sesuai)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await SS.riwayat(conn, ctx["tenant_id"], adjustment_id, limit)
    if data is None:
        raise GalatBerkode(404, "PENYESUAIAN_TIDAK_DITEMUKAN", "Penyesuaian stok tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{adjustment_id}/documents")
async def get_stock_adjustment_documents(request: Request, adjustment_id: UUID):
    """Standar SO: bundel dokumen {anchor, default, groups} -- penyesuaian · jurnal (+pembalik) · gerak stok."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await SS.dokumen(conn, ctx["tenant_id"], adjustment_id)
    if data is None:
        raise GalatBerkode(404, "PENYESUAIAN_TIDAK_DITEMUKAN", "Penyesuaian stok tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{adjustment_id}/journal-entries")
async def get_stock_adjustment_journal_entries(request: Request, adjustment_id: str):
    """
    Tab: Journal Entries - Get journal entries linked to this stock adjustment.
    Includes the original posting journal and any reversal journal.
    """
    try:
        try:
            uuid_module.UUID(adjustment_id)
        except (ValueError, TypeError):
            raise GalatBerkode(400, "ID_PENYESUAIAN_TIDAK_VALID", "Format ID penyesuaian tidak valid.")

        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            sa = await conn.fetchrow(
                """
                SELECT id, adjustment_number, journal_id, status
                FROM stock_adjustments
                WHERE id = $1::uuid AND tenant_id = $2
                """,
                adjustment_id,
                ctx["tenant_id"],
            )

            if not sa:
                raise GalatBerkode(404, "PENYESUAIAN_TIDAK_DITEMUKAN", "Penyesuaian stok tidak ditemukan.")

            journal_ids = []
            if sa["journal_id"]:
                journal_ids.append(sa["journal_id"])
                reversal = await conn.fetchrow(
                    """
                    SELECT reversed_by_id FROM journal_entries
                    WHERE id = $1 AND reversed_by_id IS NOT NULL
                    """,
                    sa["journal_id"],
                )
                if reversal and reversal["reversed_by_id"]:
                    journal_ids.append(reversal["reversed_by_id"])

            if not journal_ids:
                return {
                    "success": True,
                    "data": [],
                    "total": 0,
                    "summary": {
                        "total_debit": 0,
                        "total_credit": 0,
                        "is_balanced": True,
                    },
                }

            journals = await conn.fetch(
                """
                SELECT je.id, je.journal_number, je.journal_date, je.memo as description,
                       je.source_type, je.status, je.total_debit, je.total_credit
                FROM journal_entries je
                WHERE je.id = ANY($1::uuid[])
                ORDER BY je.journal_date, je.created_at
                """,
                journal_ids,
            )

            journal_data = []
            total_debit = 0
            total_credit = 0

            for journal in journals:
                lines = await conn.fetch(
                    """
                    SELECT jl.id, jl.line_number, jl.account_id, jl.debit, jl.credit, jl.memo,
                           coa.account_code, coa.name as account_name
                    FROM journal_lines jl
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE jl.journal_id = $1
                    ORDER BY jl.line_number
                    """,
                    journal["id"],
                )

                line_data = [
                    {
                        "id": str(line["id"]),
                        "line_number": line["line_number"],
                        "account_id": str(line["account_id"]),
                        "account_code": line["account_code"],
                        "account_name": line["account_name"],
                        "debit": int(line["debit"] or 0),  # Law 25: read path
                        "credit": int(line["credit"] or 0),  # Law 25: read path
                        "memo": line["memo"] or "",
                    }
                    for line in lines
                ]

                journal_debit = int(journal["total_debit"] or 0)  # Law 25: read path
                journal_credit = int(journal["total_credit"] or 0)  # Law 25: read path
                total_debit += journal_debit
                total_credit += journal_credit

                journal_data.append(
                    {
                        "id": str(journal["id"]),
                        "journal_number": journal["journal_number"],
                        "journal_date": journal["journal_date"].isoformat()
                        if journal["journal_date"]
                        else None,
                        "description": journal["description"],
                        "source_type": journal["source_type"],
                        "status": journal["status"],
                        "total_debit": journal_debit,
                        "total_credit": journal_credit,
                        "is_balanced": abs(journal_debit - journal_credit) < 0.01,
                        "lines": line_data,
                    }
                )

            return {
                "success": True,
                "data": journal_data,
                "total": len(journal_data),
                "summary": {
                    "total_debit": total_debit,
                    "total_credit": total_credit,
                    "is_balanced": abs(total_debit - total_credit) < 0.01,
                },
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting stock adjustment journal entries: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get journal entries")

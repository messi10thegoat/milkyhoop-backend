"""
Vendor Credits Router - Purchase Returns and AP Adjustments

Endpoints for managing vendor credits (kredit vendor).
Vendor credits reduce Accounts Payable and can be applied to bills or refunded by vendor.

Flow:
1. Create draft vendor credit
2. Post to accounting (creates AP reduction journal)
3. Apply to bill(s) OR receive refund from vendor
4. Void if needed (only if unapplied)

Endpoints:
- GET    /vendor-credits              - List vendor credits
- GET    /vendor-credits/summary      - Summary statistics
- GET    /vendor-credits/{id}         - Get vendor credit detail
- POST   /vendor-credits              - Create draft vendor credit
- PATCH  /vendor-credits/{id}         - Update draft vendor credit
- DELETE /vendor-credits/{id}         - Delete draft vendor credit
- POST   /vendor-credits/{id}/post    - Post to accounting
- POST   /vendor-credits/{id}/apply   - Apply to bill(s)
- POST   /vendor-credits/{id}/receive-refund - Record refund from vendor
- POST   /vendor-credits/{id}/void    - Void vendor credit
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from pydantic import BaseModel, Field
from typing import List, Optional, Literal
from uuid import UUID
import logging
import asyncpg
from datetime import date
from decimal import Decimal
from ..services import nomor_dokumen as NOMOR
from ..services.sales_doc_calc import q2 as _q2  # item 7: 0.01 HALF_UP (simetri NK)

from ..services.pihak_helpers import segarkan_cache_hutang_tagihan
from ..services import audit_dokumen as _ad  # AUDIT-DOKUMEN: jejak audit posting/void/hapus (Law 12)
from ..services import serial_gerak  # Serial S3 (V514)
from ..services import nota_debit as ND  # U3a (22 Okt 2026): terapkan/lepas/sisa jurnal/void lengkap
from ..services import teks_jurnal as TJ  # TEKS-JURNAL-NKND
from ..services import teks_galat as tg  # BUG-112 (b): Rupiah baku untuk pesan
from ..services import nota_debit_daftar as NDD  # U3c (23 Okt 2026): daftar/detail/bundel seragam (kembar nota_kredit_daftar)
from ..services import nomor_jurnal as NJ  # ND-JURNAL-NOMOR (1 Nov 2026): jurnal posting = nomor ND
from ..services import nota_debit_rencana as NDR  # U3d (23 Okt 2026): penentu per aksi SATU untuk tulis + pratinjau
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services.tax_factor import resolve_dpp_factor  # ND-BUAT pagar DPP: resolver YANG SAMA dengan faktur pembelian
from ..schemas.vendor_credits import (
    UnapplyVendorCreditRequest,
    CreateVendorCreditRequest,
    UpdateVendorCreditRequest,
    VendorCreditItemCreate,
    ApplyVendorCreditRequest,
    ReceiveRefundRequest,
    VoidVendorCreditRequest,
    VendorCreditResponse,
    VendorCreditDetailResponse,
    VendorCreditListResponse,
    VendorCreditSummaryResponse,
)
from ..services.resolve_account import resolve_account_id  # noqa: F401  (read-side helpers may still use)
from ..services.role_resolver import (
    AccountRole,
    resolve_account_id_by_role,
    resolve_account_id_by_role_if_pkp,
)
from ..services.role_precondition import assert_required_roles_for_path

logger = logging.getLogger(__name__)
from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Fase D2.2: required role mappings for vendor_credits posting path.
# - AP_TRADE: settled by the credit (Dr AP reduces liability).
# - VAT_INPUT: PKP-gated reversal (Cr VAT_INPUT reduces PPN Masukan asset).
# - COGS_PURCHASE_RETURN: contra-COGS for returned goods (Cr 5-10300).
#   Physical inventory layer decrement is handled separately by
#   record_inventory_outbound() — journal credit is the COGS reversal side,
#   NOT a second persediaan debit/credit (which would double-count).
VENDOR_CREDIT_REQUIRED_ROLES = [
    AccountRole.AP_TRADE,
    AccountRole.VAT_INPUT,
    AccountRole.COGS_PURCHASE_RETURN,
]

# One-time precondition check flag.
_precondition_checked_tenants: set = set()


async def _ensure_role_preconditions(pool, tenant_id=None):
    """Run role-mapping precondition for vendor_credits.

    Scopes the audit to the ACTING tenant when tenant_id is supplied (cached
    per-tenant); tenant_id=None preserves the legacy all-tenants behavior.
    Fails loud (PreconditionFailedError) if the audited tenant lacks any
    required role mapping.
    """
    if tenant_id is None:
        await assert_required_roles_for_path(
            pool, "vendor_credits", VENDOR_CREDIT_REQUIRED_ROLES
        )
        return
    if tenant_id in _precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "vendor_credits", VENDOR_CREDIT_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _precondition_checked_tenants.add(tenant_id)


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


async def get_bill_remaining_from_journal(conn, tenant_id: str, bill_id) -> Decimal:
    """Sisa hutang tagihan dari JURNAL -- compute_ap_rincian (V440/V441), SATU sumber dgn daftar/detail Faktur Pembelian.
    U3a (22 Okt 2026): dulu SQL sendiri yang mengurangkan SELURUH debit AP nota debit ke tiap tagihan bertaut. 0 = tagihan tak aktif."""
    v = await ND.sisa_tagihan_jurnal(conn, tenant_id, bill_id)
    # item 7: tanpa int() (dulu sisa 274,50 -> 274); bulat -> eksponen 0 (teks "Sisa tagihan: 50000" & JSON int tetap seperti dulu)
    d = Decimal(str(v)) if v is not None else Decimal("0")
    return d.quantize(Decimal(1)) if d == d.to_integral_value() else d


def _uang(v):
    """Item 7 (Law 9): nominal tampilan = Decimal 0.01 HALF_UP (dulu int() memotong sen). Bulat -> int (JSON "50000" SAMA seperti dulu),
    ber-sen -> float ("999.9")."""
    d = _q2(Decimal(str(v if v is not None else 0)))
    return int(d) if d == d.to_integral_value() else float(d)

def calculate_item_totals(item: dict) -> dict:
    """Calculate item totals with discount and tax."""
    quantity = Decimal(str(item.get("quantity", 0)))
    unit_price = Decimal(str(item.get("unit_price", 0)))
    discount_percent = Decimal(str(item.get("discount_percent", 0)))
    discount_amount = Decimal(str(item.get("discount_amount", 0)))
    tax_rate = Decimal(str(item.get("tax_rate", 0)))

    subtotal = quantity * unit_price

    # Apply discount (percent takes precedence)
    if discount_percent > 0:
        discount = subtotal * discount_percent / 100
    else:
        discount = discount_amount

    after_discount = subtotal - discount

    # Apply tax
    tax_amount = after_discount * tax_rate / 100

    total = after_discount + tax_amount

    return {
        **item,
        # item 7 (Law 9): 0.01 HALF_UP == credit_notes.calculate_item_totals (dulu int() memotong)
        "subtotal": _q2(subtotal),
        "discount_amount": _q2(Decimal(str(discount))),
        "tax_amount": _q2(tax_amount),
        "total": _q2(total),
    }


# =============================================================================
# LIST VENDOR CREDITS
# =============================================================================


@router.get("", response_model=VendorCreditListResponse)
async def list_vendor_credits(
    request: Request,
    status: Optional[
        Literal["all", "draft", "posted", "partial", "applied", "void"]
    ] = Query("all"),
    vendor_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Search by number or vendor name"),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    sort_by: Literal[
        "credit_date", "credit_number", "total_amount", "created_at"
    ] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    # U3c (23 Okt 2026, kembar S2-NK): pill AKSI (predikat SAMA dengan /summary) + total atas SEMUA hasil filter (opt-in)
    aksi: Optional[Literal["belum_terpakai"]] = Query(None),
    with_totals: bool = Query(False),
):
    """List vendor credits with filters and pagination."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Build query conditions
            conditions = ["tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if status and status != "all":
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if vendor_id:
                conditions.append(f"vendor_id = ${param_idx}")
                params.append(UUID(vendor_id))
                param_idx += 1

            if isinstance(search, str) and search.strip():  # U3c: per kata (nomor, vendor, ref, tagihan asal) == /summary?search=
                _c, _p = NDD.syarat_cari(search, param_idx)
                conditions.append(_c)
                params.extend(_p)
                param_idx += len(_p)

            if aksi:
                conditions.append(NDD.sql_aksi(aksi))

            if date_from:
                conditions.append(f"credit_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                conditions.append(f"credit_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            where_clause = " AND ".join(conditions)

            # Sort
            valid_sorts = {
                "credit_date": "credit_date",
                "credit_number": "credit_number",
                "total_amount": "total_amount",
                "created_at": "created_at",
            }
            sort_field = valid_sorts.get(sort_by, "created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            # Count total
            count_query = f"SELECT COUNT(*) FROM vendor_credits WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            jumlah = {}
            if with_totals is True:  # Query(False) truthy pada panggilan langsung -> `is True` (== NK)
                t = await conn.fetchrow(
                    f"""SELECT COALESCE(SUM(total_amount) FILTER (WHERE {SG.sql_berlaku('vendor_credit', 'status')}), 0) AS sum_total,
                               COALESCE(SUM({ND.sql_sisa_nd()}), 0) AS sum_sisa
                        FROM vendor_credits WHERE {where_clause}""", *params)
                jumlah = {"sum_total": float(t["sum_total"]), "sum_sisa": float(t["sum_sisa"])}

            # Get items
            query = f"""
                SELECT id, credit_number, vendor_id, vendor_name,
                       credit_date, total_amount, amount_applied, amount_received,
                       status, reason, ref_no, created_at, original_bill_id, original_bill_number
                FROM vendor_credits
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = [
                {
                    "id": str(row["id"]),
                    "vendor_credit_number": row["credit_number"],
                    "vendor_id": str(row["vendor_id"]) if row["vendor_id"] else None,
                    "vendor_name": row["vendor_name"],
                    "vendor_credit_date": row["credit_date"].isoformat(),
                    "total_amount": row["total_amount"],
                    "amount_applied": row["amount_applied"] or 0,
                    "amount_refunded": row["amount_received"] or 0,
                    "status": row["status"],
                    "reason": row["reason"],
                    "ref_no": row["ref_no"],
                    "created_at": row["created_at"].isoformat(),
                }
                for row in rows
            ]
            # U3c: server menghitung, FE memformat -- SATU fungsi baris == detail (NDD.medan_baris), kueri ber-batch per halaman
            _medan = await NDD.medan_banyak(conn, ctx["tenant_id"], rows)
            for it, row in zip(items, rows):
                it.update(_medan.get(row["id"], {}))

            return {"items": items, "total": total, "has_more": (skip + limit) < total, **jumlah}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing vendor credits: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar nota debit.")


# =============================================================================
# SUMMARY
# =============================================================================


@router.get("/summary", response_model=VendorCreditSummaryResponse)
async def get_vendor_credits_summary(request: Request, search: Optional[str] = Query(None)):
    """Get summary statistics for vendor credits."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Law 16: Counts from table, amounts from journal (truth)
            query = """
                WITH vc_journal AS (
                    SELECT vc.id,
                           COALESCE(SUM(CASE WHEN coa.account_type = 'PAYABLE' AND jl.debit > 0 THEN jl.debit ELSE 0 END), 0) as journal_value
                    FROM vendor_credits vc
                    JOIN journal_entries je ON je.source_id = vc.id AND je.source_type = 'VENDOR_CREDIT'
                    JOIN journal_lines jl ON jl.journal_id = je.id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE vc.tenant_id = $1 AND vc.status != 'void'
                      AND je.status = 'POSTED' AND je.reversed_by_id IS NULL
                    GROUP BY vc.id
                )
                SELECT
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE vc.status = 'draft') as draft_count,
                    COUNT(*) FILTER (WHERE vc.status = 'posted') as posted_count,
                    COUNT(*) FILTER (WHERE vc.status = 'partial') as partial_count,
                    COUNT(*) FILTER (WHERE vc.status = 'applied') as applied_count,
                    COALESCE(SUM(vcj.journal_value), 0) as total_value,
                    COALESCE(SUM(vc.amount_applied), 0) as total_applied,
                    COALESCE(SUM(vc.amount_received), 0) as total_refunded,
                    COALESCE(SUM(__SISA__), 0) as available_balance
                FROM vendor_credits vc
                LEFT JOIN vc_journal vcj ON vcj.id = vc.id
                WHERE vc.tenant_id = $1 AND vc.status != 'void' AND __CARI__
            """
            # U3c ?search= (predikat SAMA dgn daftar): batasi ke id hasil cari
            _cari_sql, _cari_p = NDD.syarat_cari(search if isinstance(search, str) else "", 2)
            query = query.replace("__SISA__", ND.sql_sisa_nd("vc"))  # BUG-070: Σ sisa jurnal (draf/void/bertaut 0)
            query = query.replace("__CARI__", NDD.syarat_cari(search if isinstance(search, str) else "", 2, a="vc")[0])
            row = await conn.fetchrow(query, ctx["tenant_id"], *_cari_p)
            # U3c pill AKSI belum_terpakai (predikat SAMA dgn ?aksi=) + total_applied = Σ terpakai turunan JURNAL (kembar NK, SATU definisi
            # dengan medan baris `terpakai`)
            aksi_row = await conn.fetchrow(
                f"""SELECT COUNT(*) AS n, COALESCE(SUM({ND.sql_sisa_nd()}), 0) AS v FROM vendor_credits
                    WHERE vendor_credits.tenant_id = $1 AND {NDD.sql_aksi(NDD.AKSI_BELUM_TERPAKAI)} AND {_cari_sql}""", ctx["tenant_id"], *_cari_p)
            _ids = [r["id"] for r in await conn.fetch(
                f"SELECT id FROM vendor_credits WHERE tenant_id = $1 AND status != 'void' AND {_cari_sql}", ctx["tenant_id"], *_cari_p)]
            _total_terpakai = sum((v["terpakai"] for v in (await NDD.rincian_nd_many(conn, ctx["tenant_id"], _ids)).values()), Decimal("0"))

            return {
                "success": True,
                "data": {
                    "total": row["total"] or 0,
                    "draft_count": row["draft_count"] or 0,
                    "posted_count": row["posted_count"] or 0,
                    "partial_count": row["partial_count"] or 0,
                    "applied_count": row["applied_count"] or 0,
                    "total_value": _uang(row["total_value"]),
                    "total_applied": _uang(_total_terpakai),  # U3c: Σ terpakai turunan jurnal (== Σ medan baris; kembar NK)
                    "total_refunded": _uang(row["total_refunded"]),
                    "available_balance": _uang(row["available_balance"]),
                    f"{NDD.AKSI_BELUM_TERPAKAI}_count": aksi_row["n"] or 0,
                    f"{NDD.AKSI_BELUM_TERPAKAI}_value": float(aksi_row["v"] or 0),
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting vendor credits summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan.")


# =============================================================================
# GET VENDOR CREDIT DETAIL
# =============================================================================


@router.get("/{vendor_credit_id}", response_model=VendorCreditDetailResponse)
async def get_vendor_credit(request: Request, vendor_credit_id: UUID):
    """Get detailed information for a vendor credit."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Get vendor credit
            vc = await conn.fetchrow(
                """
                SELECT * FROM vendor_credits
                WHERE id = $1 AND tenant_id = $2
            """,
                vendor_credit_id,
                ctx["tenant_id"],
            )

            if not vc:
                raise HTTPException(status_code=404, detail="Nota debit tidak ditemukan.")

            # Get items
            items = await conn.fetch(
                """
                SELECT * FROM vendor_credit_items
                WHERE vendor_credit_id = $1
                ORDER BY line_number
            """,
                vendor_credit_id,
            )

            # Get applications with bill numbers
            applications = await conn.fetch(
                """
                SELECT a.*, b.invoice_number as bill_number
                FROM vendor_credit_applications a
                LEFT JOIN bills b ON a.bill_id = b.id
                WHERE a.vendor_credit_id = $1
                ORDER BY a.application_date, a.created_at, (a.reversed_at IS NULL), a.id  -- 23 Okt: deterministik; seri -> yang dilepas dulu, aktif terakhir
            """,
                vendor_credit_id,
            )

            # Get refunds
            refunds = await conn.fetch(
                """
                SELECT * FROM vendor_credit_refunds
                WHERE vendor_credit_id = $1
                ORDER BY refund_date
            """,
                vendor_credit_id,
            )

            # Build response
            _medan = (await NDD.medan_banyak(conn, ctx["tenant_id"], [vc])).get(vc["id"], {})  # U3c: == baris daftar

            return {
                "success": True,
                "data": {
                    "aksi_tersedia": await aksi_tersedia_nd(conn, ctx, vc["id"]),  # gelombang 3 BELI: satu transaksi READ ONLY
                    "id": str(vc["id"]),
                    "vendor_credit_number": vc["credit_number"],
                    "vendor_id": str(vc["vendor_id"]) if vc["vendor_id"] else None,
                    "vendor_name": vc["vendor_name"],
                    "original_bill_id": str(vc["original_bill_id"])
                    if vc["original_bill_id"]
                    else None,
                    "original_bill_number": vc["original_bill_number"],
                    "subtotal": vc["subtotal"],
                    "discount_percent": float(vc["discount_percent"] or 0),
                    "discount_amount": vc["discount_amount"] or 0,
                    "tax_rate": float(vc["tax_rate"] or 0),
                    "tax_amount": vc["tax_amount"] or 0,
                    "total_amount": vc["total_amount"],
                    "amount_applied": vc["amount_applied"] or 0,
                    "amount_refunded": vc["amount_received"] or 0,
                    "remaining_amount": _medan["remaining_amount"],  # BUG-070: sisa jurnal (== baris daftar)
                    "status": vc["status"],
                    "vendor_credit_date": vc["credit_date"].isoformat(),
                    "reason": vc["reason"],
                    "reason_detail": vc["reason_detail"],
                    "ref_no": vc["ref_no"],
                    "notes": vc["notes"],
                    "ap_id": str(vc["ap_id"]) if vc["ap_id"] else None,
                    "journal_id": str(vc["journal_id"]) if vc["journal_id"] else None,
                    "items": [
                        {
                            "id": str(item["id"]),
                            "item_id": str(item["item_id"])
                            if item["item_id"]
                            else None,
                            "item_code": item["item_code"],
                            "description": item["description"],
                            "quantity": float(item["quantity"]),
                            "unit": item["unit"],
                            "unit_price": item["unit_price"],
                            "discount_percent": float(item["discount_percent"] or 0),
                            "discount_amount": item["discount_amount"] or 0,
                            "tax_code": item["tax_code"],
                            "tax_rate": float(item["tax_rate"] or 0),
                            "tax_amount": item["tax_amount"] or 0,
                            "subtotal": item["subtotal"],
                            "total": item["total"],
                            "line_number": item["line_number"],
                        }
                        for item in items
                    ],
                    "applications": [
                        {
                            "id": str(app["id"]),
                            "bill_id": str(app["bill_id"]),
                            "bill_number": app["bill_number"],
                            "amount_applied": app["amount_applied"],
                            "application_date": app["application_date"].isoformat(),
                            "created_at": app["created_at"].isoformat(),
                            # 23 Okt 2026 (aditif, temuan ANDROID): riwayat penerapan V443 append-only -- baris DILEPAS tetap tampil, ditandai
                            "status": app["status"] or "active",
                            "reversed_at": app["reversed_at"].isoformat() if app["reversed_at"] else None,
                            "reversal_reason": app["reversal_reason"],
                        }
                        for app in applications
                    ],
                    "refunds": [
                        {
                            "id": str(ref["id"]),
                            "amount": ref["amount"],
                            "refund_date": ref["refund_date"].isoformat(),
                            "payment_method": ref["payment_method"],
                            "account_id": str(ref["account_id"]),
                            "reference": ref["reference"],
                            "created_at": ref["created_at"].isoformat(),
                        }
                        for ref in refunds
                    ],
                    "posted_at": vc["posted_at"].isoformat()
                    if vc["posted_at"]
                    else None,
                    "posted_by": str(vc["posted_by"]) if vc["posted_by"] else None,
                    "voided_at": vc["voided_at"].isoformat()
                    if vc["voided_at"]
                    else None,
                    "voided_reason": vc["voided_reason"],
                    "created_at": vc["created_at"].isoformat(),
                    "updated_at": vc["updated_at"].isoformat(),
                    "created_by": str(vc["created_by"]) if vc["created_by"] else None,
                    **_medan,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting vendor credit {vendor_credit_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal memuat nota debit.")


@router.get("/{vendor_credit_id}/documents")
async def get_vendor_credit_documents(request: Request, vendor_credit_id: UUID):
    """Bundel panel berjangkar NOTA DEBIT (U3c 23 Okt 2026): skema SAMA dgn bundel tagihan/PO {anchor, default, groups}; pembentuk SATU
    tempat (NDD.kelompok_nd = sumber documents[] baris). Jangkar paid/balance = null untuk bukan-posted (pola bundel bayar keluar);
    posted: paid = terpakai + dikembalikan, balance = sisa jurnal."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            tid = ctx["tenant_id"]
            v = await conn.fetchrow(
                f"""SELECT vendor_credits.*, {ND.sql_sisa_nd()} AS sisa FROM vendor_credits
                    WHERE vendor_credits.tenant_id = $1 AND vendor_credits.id = $2""", tid, vendor_credit_id)
            if not v:
                raise HTTPException(status_code=404, detail="Nota debit tidak ditemukan.")
            kel = (await NDD.kelompok_nd(conn, tid, [{"id": vendor_credit_id}])).get(vendor_credit_id, [])
            r = (await NDD.rincian_nd_many(conn, tid, [vendor_credit_id])).get(str(vendor_credit_id), {})
            kontak = await conn.fetchrow(
                "SELECT COALESCE(mobile_phone, phone) AS phone, email FROM vendors WHERE id = $1 AND tenant_id = $2",
                v["vendor_id"], tid) if v["vendor_id"] else None
            sd = NDD.status_detail_nd(v["status"], v["amount_applied"], v["amount_received"])
            terbit = v["status"] not in ("draft", "void")
            return {
                "anchor": {"kind": "debit_note", "id": str(v["id"]), "number": v["credit_number"], "vendor": v["vendor_name"] or "",
                           "position_text": NDD.status_text_nd(v["status"], sd, v["original_bill_id"]),
                           "total": f"{Decimal(str(v['total_amount'] or 0)):.2f}",
                           "paid": f"{(r.get('terpakai', Decimal(0)) + r.get('dikembalikan', Decimal(0))):.2f}" if terbit else None,
                           "balance": f"{Decimal(str(v['sisa'] or 0)):.2f}" if terbit else None,
                           "vendor_phone": (kontak["phone"] if kontak else None) or None,
                           "vendor_email": (kontak["email"] if kontak else None) or None},
                "default": {"group": "nota_debit", "index": 0},
                "groups": kel,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting vendor credit documents {vendor_credit_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat dokumen nota debit.")


@router.get("/{vendor_credit_id}/history")
async def get_vendor_credit_history(request: Request, vendor_credit_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Riwayat NOTA DEBIT (U3c), bentuk SAMA dengan riwayat tagihan/PO/SO (services/nota_debit_riwayat). Terbaru dulu."""
    from ..services.dashboard_izin import boleh_baca
    from ..services.nota_debit_riwayat import riwayat_nota_debit
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_nota_debit(conn, ctx["tenant_id"], vendor_credit_id, lambda m: boleh_baca(request, m),
                                        limit if isinstance(limit, int) else 200)
    if data is None:
        raise HTTPException(status_code=404, detail="Nota debit tidak ditemukan.")
    return {"success": True, "data": data}


# =============================================================================
# CREATE VENDOR CREDIT (DRAFT)
# =============================================================================


PESAN_DISKON_BARIS = "Diskon per baris belum didukung di nota debit."


async def _pagar_nd(conn, tid: str, body, bl) -> None:
    """ND-BUAT (29 Okt 2026, MASTER; tiket ND-PAJAK): pagar SEMENTARA di penyusun TUNGGAL (create + /preview + dari-FPB) sampai kalkulator ND
    kembar NK (faktor DPP per kode, diskon dokumen sebelum PPN, diskon baris mengurangi total) dibangun bersama migrasi vendor_credit_items:
    (a) tarif > 0 (kepala + baris) yang kode PPN masukan-nya ber-faktor DPP != 1 di tenant ini (resolve_dpp_factor, SAMA dengan faktur
    pembelian; tak ada tarif yang dipatok) -> ND_PAJAK_DPP_BELUM_DIDUKUNG (kalkulator ND memajaki DPP penuh = PPN Masukan dibalik terlalu besar);
    (b) diskon baris -> ND_DISKON_BARIS_BELUM_DIDUKUNG (penyusun menjumlah subtotal KOTOR: diskon baris tak mengurangi total). Ukuran cacat saat
    pagar dipasang: 0 ND berpajak / 0 baris ND berdiskon di seluruh sistem (diukur baca-saja 29 Okt)."""
    tarif = {Decimal(str(body.tax_rate or 0))} | {Decimal(str(i.tax_rate or 0)) for i in body.items}
    for r in sorted(t for t in tarif if t > 0):
        fak = await bl.coba("ND_PAJAK_DPP_BELUM_DIDUKUNG", resolve_dpp_factor(conn, tid, None, r, "input"))
        if fak and int(fak[0]) != int(fak[1]):
            bl.galat("ND_PAJAK_DPP_BELUM_DIDUKUNG", 400, {
                "code": "ND_PAJAK_DPP_BELUM_DIDUKUNG",
                "message": f"PPN {r.normalize():f}% (DPP {int(fak[0])}/{int(fak[1])}) belum didukung di nota debit."})
    if any(Decimal(str(i.discount_percent or 0)) > 0 or Decimal(str(i.discount_amount or 0)) > 0 for i in body.items):
        bl.galat("ND_DISKON_BARIS_BELUM_DIDUKUNG", 400, {"code": "ND_DISKON_BARIS_BELUM_DIDUKUNG", "message": PESAN_DISKON_BARIS})


async def _susun_nd(conn, ctx: dict, body: CreateVendorCreditRequest, bl) -> dict:
    """P2P-3b: penyusun ND BERSAMA create_vendor_credit (bl = NDR.Blok(False) -> galat pertama dilempar persis seperti dulu) dan
    POST /vendor-credits/preview (NDR.Blok(True) -> blok dikumpulkan). Urutan == kode lama: vendor milik tenant · hitung baris (calculate_item_totals)
    · diskon & pajak dokumen · nomor tagihan asal (ND.tagihan_milik: tenant + vendor yang sama). Nol tulis, nol kunci."""
    if body.vendor_id and not await conn.fetchval(
            "SELECT 1 FROM vendors WHERE id = $1 AND tenant_id = $2", UUID(body.vendor_id), ctx["tenant_id"]):
        bl.galat("VENDOR_TIDAK_DITEMUKAN", 400, "Vendor tidak ditemukan.")
    await _pagar_nd(conn, ctx["tenant_id"], body, bl)

    # Calculate items and totals
    calculated_items = [
        calculate_item_totals(item.model_dump()) for item in body.items
    ]
    subtotal = sum(item["subtotal"] for item in calculated_items)
    total_tax = sum(item["tax_amount"] for item in calculated_items)

    # Apply overall discount
    if body.discount_percent > 0:
        overall_discount = _q2(subtotal * Decimal(str(body.discount_percent)) / 100)
    else:
        overall_discount = body.discount_amount

    # Apply overall tax if specified
    after_discount = subtotal - overall_discount
    if body.tax_rate > 0:
        overall_tax = _q2(after_discount * Decimal(str(body.tax_rate)) / 100)
    else:
        overall_tax = total_tax

    total_amount = after_discount + overall_tax

    # Get original bill number if provided
    original_bill_number = None
    if body.original_bill_id:
        # U3a: tagihan WAJIB milik tenant ini & vendor yang sama (dulu tanpa filter tenant -> nomor tagihan tenant lain bocor).
        # tagihan_milik melempar 400 (mis. "milik vendor lain"): penulis -> dilempar ulang PERSIS; pratinjau -> blok (200).
        bill = await bl.coba("TAGIHAN_TIDAK_SESUAI", ND.tagihan_milik(conn, ctx["tenant_id"], body.original_bill_id,
                                                                     UUID(body.vendor_id) if body.vendor_id else None))
        if bill:
            original_bill_number = bill["invoice_number"]
    return_bill_id, return_bill_number = None, None   # BUG-069 (V485): sumber retur = return_bill_id, atau atribusi bila bukan potongan
    if body.return_bill_id:
        rb = await bl.coba("TAGIHAN_TIDAK_SESUAI", ND.tagihan_milik(conn, ctx["tenant_id"], body.return_bill_id,
                                                                   UUID(body.vendor_id) if body.vendor_id else None))
        if rb:
            return_bill_id, return_bill_number = rb["id"], rb["invoice_number"]
    elif body.original_bill_id and body.reason not in ND.ALASAN_POTONGAN:
        return_bill_id, return_bill_number = UUID(str(body.original_bill_id)), original_bill_number
    return {"items": calculated_items, "subtotal": subtotal, "discount_amount": overall_discount, "tax_amount": overall_tax,
            "total_amount": total_amount, "original_bill_number": original_bill_number,
            "return_bill_id": return_bill_id, "return_bill_number": return_bill_number}


@router.post("", response_model=VendorCreditResponse, status_code=201)
async def create_vendor_credit(request: Request, body: CreateVendorCreditRequest, response: Response = None):
    """
    Create a new vendor credit in draft status.

    Draft vendor credits can be edited before posting.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        from ..services import idem_buat
        kunci = idem_buat.kunci_dari(request)  # Law 14 (22 Okt 2026): VC_CREATE, pola idem_buat

        async with pool.acquire() as conn:
            async with conn.transaction():
                kp, sidik, lama = await idem_buat.mulai(conn, ctx, kunci, "VC_CREATE", body, "vendor_credits", "vendor_credit", response)
                if lama is not None:
                    return lama
                # P2P-3b: penyusun SATU dgn POST /vendor-credits/preview (vendor milik tenant · hitung baris & total · nomor tagihan asal)
                s = await _susun_nd(conn, ctx, body, NDR.Blok(False))

                # Generate vendor credit number
                vc_number = await NOMOR.nomor_otomatis(
                    conn, ctx["tenant_id"], "SELECT generate_vendor_credit_number($1, 'VC')", NOMOR.medan(body, "vendor_credit_date")
                )
                calculated_items, subtotal, overall_discount = s["items"], s["subtotal"], s["discount_amount"]
                overall_tax, total_amount, original_bill_number = s["tax_amount"], s["total_amount"], s["original_bill_number"]

                # Insert vendor credit
                vc_id = await conn.fetchval(
                    """
                    INSERT INTO vendor_credits (
                        tenant_id, credit_number, vendor_id, vendor_name,
                        original_bill_id, original_bill_number,
                        subtotal, discount_percent, discount_amount,
                        tax_rate, tax_amount, total_amount,
                        status, credit_date, reason, reason_detail,
                        ref_no, notes, created_by, return_bill_id, return_bill_number
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                              'draft', $13, $14, $15, $16, $17, $18, $19, $20)
                    RETURNING id
                """,
                    ctx["tenant_id"],
                    vc_number,
                    UUID(body.vendor_id) if body.vendor_id else None,
                    body.vendor_name,
                    UUID(body.original_bill_id) if body.original_bill_id else None,
                    original_bill_number,
                    subtotal,
                    body.discount_percent,
                    overall_discount,
                    body.tax_rate,
                    overall_tax,
                    total_amount,
                    body.vendor_credit_date,
                    body.reason,
                    body.reason_detail,
                    body.ref_no,
                    body.notes,
                    ctx["user_id"],
                    s["return_bill_id"],
                    s["return_bill_number"],
                )

                # Insert items
                for idx, item in enumerate(calculated_items, 1):
                    await conn.execute(
                        """
                        INSERT INTO vendor_credit_items (
                            vendor_credit_id, item_id, item_code, description,
                            quantity, unit, unit_price,
                            discount_percent, discount_amount,
                            tax_code, tax_rate, tax_amount,
                            subtotal, total, line_number
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                    """,
                        vc_id,
                        UUID(item["item_id"]) if item.get("item_id") else None,
                        item.get("item_code"),
                        item["description"],
                        item["quantity"],
                        item.get("unit"),
                        item["unit_price"],
                        item.get("discount_percent", 0),
                        item.get("discount_amount", 0),
                        item.get("tax_code"),
                        item.get("tax_rate", 0),
                        item.get("tax_amount", 0),
                        item["subtotal"],
                        item["total"],
                        idx,
                    )
                    await serial_gerak.simpan_draf(conn, "vendor_credit_items", vc_id, idx, body.items[idx - 1].serials)   # Serial S3 (V514)

                logger.info(f"Vendor credit created: {vc_id}, number={vc_number}")

                return await idem_buat.simpan(conn, ctx, kp, sidik, "VC_CREATE", {
                    "success": True,
                    "message": "Nota debit dibuat.",
                    "data": {
                        "id": str(vc_id),
                        "vendor_credit_number": vc_number,
                        "total_amount": _uang(total_amount),
                        "status": "draft",
                    },
                }, vc_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating vendor credit: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat nota debit.")


class VendorCreditFromBillLine(BaseModel):
    original_bill_item_id: str
    quantity: Decimal = Field(..., ge=0)
    unit: Optional[str] = Field(None, max_length=50)  # BUG-085: satuan ketikan; dikonversi ke satuan baris tagihan (absen = satuan baris)


class VendorCreditPreviewRequest(BaseModel):
    """Badan /vendor-credits/preview (ND-BUAT 29 Okt, kembar CreditNotePreviewRequest). Dua bentuk: (1) `items` diisi = sama persis dengan
    POST /vendor-credits; (2) `items` ABSEN + `original_bill_id` = "dari faktur pembelian": server mengisi baris dari bill_items (harga, qty,
    barang), vendor dari tagihan, diskon dokumen tagihan pro-rata, tarif PPN tagihan; `lines` memilih baris & qty (absen = semua baris penuh)."""
    vendor_id: Optional[str] = None
    vendor_name: Optional[str] = None
    vendor_credit_date: Optional[date] = None
    original_bill_id: Optional[str] = None
    reason: Literal["return", "pricing_error", "discount", "damaged", "other"]
    reason_detail: Optional[str] = Field(None, max_length=500)
    ref_no: Optional[str] = Field(None, max_length=100)
    notes: Optional[str] = None
    items: Optional[List[VendorCreditItemCreate]] = None
    lines: Optional[List[VendorCreditFromBillLine]] = None
    discount_percent: float = Field(0, ge=0, le=100)
    discount_amount: Decimal = Field(Decimal("0"), ge=0)
    tax_rate: float = Field(0, ge=0, le=100)


def _b(code: str, message: str, **x) -> dict:
    return {"code": code, "message": message, **x}


async def rakit_dari_tagihan(conn, tid: str, body: VendorCreditPreviewRequest) -> dict:
    """Bentuk (2): baris ND dari baris FAKTUR PEMBELIAN asal, NOL hitung di FE, nol tulis. Cermin rakit_dari_faktur (NK) + BillCalculator mode
    kepala: harga & qty dari bill_items; diskon dokumen tagihan (invoice + tunai, aturan _dpp_header_discount) dibagi pro-rata neto baris terpilih
    -> diskon dokumen ND (SEBELUM PPN kepala, sama dengan tagihan); PPN = tarif kepala tagihan. Yang belum bisa dicerminkan PERSIS DIBLOK
    (bukan angka salah): PPN per baris + diskon dokumen, harga termasuk PPN, DPP manual; faktor DPP != 1 + diskon baris ditolak _pagar_nd.
    Tautan per baris (original_bill_item_id) belum ada kolomnya (tiket ND-PAJAK) -> catatan per PRODUK "sudah diretur X dari Y" (BUG-081).
    -> {blocks, notes, lines, create (badan POST /vendor-credits | None), tagihan {id, nomor, amount}, penuh (semua baris qty penuh)}."""
    from ..services.bills_service import BillCalculator, _dpp_header_discount
    blocks, notes = [], []
    kosong = {"blocks": blocks, "notes": notes, "lines": [], "create": None, "tagihan": None, "penuh": False}
    try:
        bid = UUID(str(body.original_bill_id))
    except (ValueError, TypeError):
        blocks.append(_b("ND_TAGIHAN_TAK_ADA", "Faktur pembelian tidak ditemukan."))
        return kosong
    bill = await conn.fetchrow(
        """SELECT id, invoice_number, vendor_id, vendor_name, status_v2, tax_rate, tax_code_id, tax_inclusive, dpp_manual,
                  invoice_discount_total, cash_discount_total, amount
           FROM bills WHERE id = $1 AND tenant_id = $2""", bid, tid)
    if not bill:
        blocks.append(_b("ND_TAGIHAN_TAK_ADA", "Faktur pembelian tidak ditemukan."))
        return kosong
    nomor = bill["invoice_number"]
    kosong["tagihan"] = {"id": str(bill["id"]), "invoice_number": nomor, "amount": float(bill["amount"] or 0)}
    if body.vendor_id and bill["vendor_id"] and str(bill["vendor_id"]) != str(body.vendor_id):
        blocks.append(_b("ND_TAGIHAN_VENDOR_LAIN", f"Faktur pembelian {nomor} milik vendor lain."))
    rows = await conn.fetch(
        """SELECT id, product_id, product_code, product_name, description, quantity, unit, unit_price, discount_percent, discount_amount,
                  tax_rate, tax_code_id
           FROM bill_items WHERE bill_id = $1 ORDER BY line_number""", bid)
    per_baris = any(Decimal(str(r["tax_rate"] or 0)) > 0 for r in rows)
    diskon_dok_tagihan = _dpp_header_discount(bill["invoice_discount_total"], bill["cash_discount_total"])
    # blok kepala = penentu SAMA dengan aksi_tersedia.nota_debit detail faktur (BUG-069 REOPEN)
    blocks.extend(_b(c, m) for c, m in ND.blok_kepala_dari_tagihan(bill, per_baris, diskon_dok_tagihan))
    from ..services import nota_debit_gudang as NG  # BUG-081: angka nyata per produk (termasuk draf), bukan catatan umum
    notes.extend(await NG.catatan_sudah_diretur(conn, tid, bid, rows))
    pilih = None
    if body.lines is not None:
        from ..services import satuan_dasar as SD
        pilih = {}
        milik = {str(r["id"]): r for r in rows}
        ktx = await SD.muat(conn, tid, [milik[str(x.original_bill_item_id).lower()]["product_id"] for x in body.lines
                                        if SD.normal(x.unit) and str(x.original_bill_item_id).lower() in milik])
        for ln in body.lines:
            k = str(ln.original_bill_item_id).lower()
            if k not in milik:
                blocks.append(_b("ND_BARIS_BUKAN_TAGIHAN", f"Baris {ln.original_bill_item_id} bukan baris faktur pembelian {nomor}.",
                                 original_bill_item_id=ln.original_bill_item_id))
                continue
            r = milik[k]
            h = SD.ke_satuan_baris(ktx, r["product_id"], ln.unit, ln.quantity, r["unit"], r["product_name"] or r["description"] or "-")
            if h["blok"]:
                blocks.append(_b(h["blok"]["code"], h["blok"]["message"], original_bill_item_id=ln.original_bill_item_id))
                continue
            pilih[k] = pilih.get(k, Decimal("0")) + h["qty"]
    lines, items = [], []
    net_semua, net_pilih, penuh = Decimal("0"), Decimal("0"), True
    for r in rows:
        qty = Decimal(str(r["quantity"]))
        q = pilih.get(str(r["id"]), Decimal("0")) if pilih is not None else qty
        pct = Decimal(str(r["discount_percent"] or 0))
        lines.append({"original_bill_item_id": str(r["id"]), "description": r["description"] or r["product_name"], "unit": r["unit"],
                      "billed": float(qty), "quantity": float(q)})
        net_semua += Decimal(str(BillCalculator.calculate_item_total(qty, r["unit_price"], pct)["total"]))
        if q != qty:
            penuh = False
        if q <= 0:
            continue
        if q > qty:
            blocks.append(_b("ND_QTY_MELEBIHI_TAGIHAN", f"Qty {r['description'] or r['product_name'] or '-'} melebihi qty faktur pembelian "
                             f"({qty.normalize():f}).", original_bill_item_id=str(r["id"])))
        net_pilih += Decimal(str(BillCalculator.calculate_item_total(q, r["unit_price"], pct)["total"]))
        items.append({"item_id": str(r["product_id"]) if r["product_id"] else None, "item_code": r["product_code"],
                      "description": r["description"] or r["product_name"] or "-", "quantity": q, "unit": r["unit"],
                      "unit_price": Decimal(str(r["unit_price"])), "discount_percent": float(pct),
                      "discount_amount": Decimal("0") if pct > 0 else Decimal(str(r["discount_amount"] or 0)),
                      "tax_rate": float(r["tax_rate"] or 0) if per_baris else 0})
    if not items and not blocks:
        blocks.append(_b("ND_TAK_ADA_BARIS", "Tidak ada baris yang dinotadebitkan."))
    diskon_dok = _q2(diskon_dok_tagihan * net_pilih / net_semua) if diskon_dok_tagihan > 0 and net_semua > 0 else Decimal("0")
    if penuh:
        diskon_dok = _q2(diskon_dok_tagihan)  # ND penuh = diskon dokumen tagihan PENUH (tanpa selisih pembulatan pro-rata)
    create = None
    # BUG-069 (putusan pemilik LANGSUNG 7 Nov, pola Accurate/NetSuite): faktur sudah LUNAS (sisa hutang jurnal 0) -> retur tetap dari
    # faktur ini (return_bill_id: batas qty, gudang, WAC) tetapi TANPA atribusi hutang -> nilai ND = saldo kredit vendor (compute_ap
    # cabang 5), dipotong ke tagihan berikut (terapkan) atau diterima tunai (receive-refund). Sebagian lunas -> blok MELEBIHI_SISA_TAGIHAN.
    _sisa_t = await ND.sisa_tagihan_jurnal(conn, tid, bid)   # None = tagihan tak aktif (draf/batal) -> BUKAN lunas (blok lain berlaku)
    lunas = body.reason not in ND.ALASAN_POTONGAN and _sisa_t is not None and _sisa_t <= 0
    if lunas and items:
        notes.append(_b("ND_JADI_KREDIT_VENDOR", f"Faktur pembelian {nomor} sudah lunas — nilai nota debit jadi saldo kredit vendor "
                        "(bisa dipotong ke tagihan berikutnya atau diterima tunai)."))
    if items:
        create = {"vendor_id": str(bill["vendor_id"]) if bill["vendor_id"] else None, "vendor_name": bill["vendor_name"] or "-",
                  "vendor_credit_date": body.vendor_credit_date, "original_bill_id": None if lunas else str(bill["id"]),
                  **({"return_bill_id": str(bill["id"])} if lunas else {}), "reason": body.reason,
                  "reason_detail": body.reason_detail, "ref_no": body.ref_no, "notes": body.notes, "items": items,
                  "discount_percent": 0, "discount_amount": diskon_dok, "tax_rate": 0 if per_baris else float(bill["tax_rate"] or 0)}
    return {**kosong, "lines": lines, "create": create, "penuh": penuh and bool(items)}


def _baris_maya(items: list) -> list:
    """BUG-081 REOPEN (6 Nov): baris ND MAYA pratinjau-buat = baris vendor_credit_items yang AKAN ditulis create (medan SAMA: item_id, quantity,
    unit, total, ... + id baris acak + line_number) -- rencana_keluar (item_row_id, satuan) dan rencana_retur (bagian/semua per id baris)
    membaca baris ini persis seperti baris DB penulis. Dulu {item_id, quantity} saja -> KeyError 'id' (500) begitu ada barang dilacak."""
    import uuid as _uuid
    return [{**it, "id": _uuid.uuid4(), "item_id": UUID(it["item_id"]) if it.get("item_id") else None, "line_number": i}
            for i, it in enumerate(items, 1)]


@router.post("/preview")
async def preview_create_vendor_credit(request: Request, body: VendorCreditPreviewRequest):
    """P2P-3b PRATINJAU buat nota debit (kembar /credit-notes/preview AS-G7b): penyusun _susun_nd (SAMA dgn create) + penentu posting
    NDR.rencana_posting atas ND MAYA (id acak, status draf) -> jurnal/HPP/stok/sisa tagihan yang AKAN lahir saat diposting. Transaksi READ ONLY,
    tanpa kunci/penomoran/tulis; nomor ND = perkiraan, nomor jurnal null. 200 walau diblok. Tulis = POST /vendor-credits (`payload`, lahir DRAF)
    lalu POST /vendor-credits/{id}/post.
    ND-BUAT (29 Okt): bentuk (2) "dari faktur pembelian" (items absen + original_bill_id [+ lines]) -> rakit_dari_tagihan lalu penyusun YANG SAMA;
    tambahan respons (aditif): lines, notes; ND yang mencakup SELURUH tagihan wajib berjumlah == tagihan (beda = blok ND_TOTAL_BEDA_TAGIHAN)."""
    import uuid as _uuid
    from pydantic import ValidationError
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])  # sama dengan /post
        dari_tagihan = body.items is None and bool(body.original_bill_id)
        async with pool.acquire() as conn:
            tr = conn.transaction(readonly=True)  # DB menolak tulisan apa pun
            await tr.start()
            try:
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"]))
                tid = ctx["tenant_id"]
                tgl = body.vendor_credit_date or await tanggal_dokumen(conn, tid)
                rakit = None
                if dari_tagihan:
                    rakit = await rakit_dari_tagihan(conn, tid, body.model_copy(update={"vendor_credit_date": tgl}))
                    badan = CreateVendorCreditRequest(**rakit["create"]) if rakit["create"] is not None else None
                else:
                    try:
                        badan = CreateVendorCreditRequest(**{**body.model_dump(exclude={"lines"}, exclude_none=False),
                                                             "vendor_credit_date": tgl})
                    except ValidationError as e:
                        raise HTTPException(status_code=422, detail=e.errors(include_url=False, include_context=False))
                bl = NDR.Blok(True)
                if rakit is not None:
                    bl.daftar += [{"code": b["code"], "message": b["message"], "status": 400} for b in rakit["blocks"]]
                s = await _susun_nd(conn, ctx, badan, bl) if badan is not None else None
                if s is not None and rakit is not None and rakit["penuh"] and not bl.daftar:
                    jumlah_tagihan = Decimal(str(rakit["tagihan"]["amount"]))
                    from ..services import tagihan_aksi as _ta
                    _nd_bulat = (await _ta.pembulatan_dokumen(conn, tid, s["total_amount"]))["total"]  # c-2: dibandingkan nilai BULAT
                    if _q2(_nd_bulat) != _q2(jumlah_tagihan):  # MASTER (a): ND penuh == tagihan PERSIS, selisih = blok, bukan catatan
                        bl.galat("ND_TOTAL_BEDA_TAGIHAN", 400, {"code": "ND_TOTAL_BEDA_TAGIHAN", "message": (
                            f"Nota debit penuh {tg.rp(_nd_bulat)} tidak sama dengan faktur pembelian {tg.rp(jumlah_tagihan)}; "
                            "belum didukung.")})
                nomor, r = None, {}
                if s is not None and not bl.daftar:
                    nomor = await NDR.perkiraan_nomor_nd(conn, tid)
                    # ND MAYA: id acak yang tak ada di mana pun (= ND belum ditulis); medan == baris yang AKAN ditulis create
                    vc = {"id": _uuid.uuid4(), "status": "draft", "credit_number": nomor, "vendor_name": badan.vendor_name,
                          "original_bill_id": UUID(badan.original_bill_id) if badan.original_bill_id else None,
                          "original_bill_number": s["original_bill_number"], "subtotal": s["subtotal"], "tax_amount": s["tax_amount"],
                          "return_bill_id": s["return_bill_id"], "return_bill_number": s["return_bill_number"],
                          "total_amount": s["total_amount"], "reason": badan.reason, "credit_date": badan.vendor_credit_date}
                    baris = _baris_maya(s["items"])
                    r = await NDR.rencana_posting(conn, ctx, vc, pratinjau=True, items=baris)
                    bl.daftar += r["blocks"].daftar
            finally:
                await tr.rollback()  # SELALU: pratinjau tak pernah menulis
        ok = not bl.daftar
        s = s or {"items": [], "subtotal": None, "discount_amount": None, "tax_amount": None, "total_amount": None, "original_bill_number": None}
        f = (lambda v: float(v) if v is not None else None)
        data = {
            "action": "create", "can_proceed": ok, "blocks": bl.respons(),
            "vendor_credit_number_preview": nomor if ok else None, "vendor_credit_number_estimated": ok and nomor is not None,
            "items": [{k: (float(v) if isinstance(v, Decimal) else v) for k, v in it.items()
                       if k in ("item_id", "item_code", "description", "quantity", "unit", "unit_price", "discount_percent",
                                "discount_amount", "tax_rate", "tax_amount", "subtotal", "total")} for it in s["items"]],
            "subtotal": f(s["subtotal"]), "discount_amount": f(s["discount_amount"]), "tax_amount": f(s["tax_amount"]),
            "total_amount": f(s["total_amount"]), "original_bill_number": s["original_bill_number"],
            "journals": r.get("journals", []) if ok else [], "stock": r.get("stock", []) if ok else [],
            "bills": r.get("bills", []) if ok else [], "bank_transactions": [],
            "payload": (badan.model_dump(mode="json") if (rakit is None or ok) else None) if badan is not None else None, "preview": True}
        if rakit is not None:  # ND-BUAT: tambahan aditif bentuk (2)
            data["lines"], data["notes"] = rakit["lines"], rakit["notes"]
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing vendor credit create: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau nota debit.")


# =============================================================================
# UPDATE VENDOR CREDIT (DRAFT ONLY)
# =============================================================================


@router.patch("/{vendor_credit_id}", response_model=VendorCreditResponse)
async def update_vendor_credit(
    request: Request, vendor_credit_id: UUID, body: UpdateVendorCreditRequest, response: Response = None
):
    """
    Update a draft vendor credit.

    Only draft vendor credits can be updated.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat as _ib
        from ..services.optimistic_concurrency import assert_if_match

        async with pool.acquire() as conn:
            async with conn.transaction():
                # P2P-3a (25 Okt): Law 14 kunci klien (VC_UPDATE) PERTAMA di tx; lalu kunci posting yang SAMA (VENDOR_CREDIT) + FOR UPDATE ->
                # ubah||posting berurutan; If-Match + status dibaca DI BAWAH kunci (dulu If-Match di koneksi lain, status tanpa kunci).
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_UPDATE", vendor_credit_id,
                                                       lambda: body.model_dump(mode="json", exclude_unset=True), response)
                if _lama is not None:
                    return _lama

                async def _jawab(r):
                    return (await _ib.simpan(conn, ctx, _kp, _sd, "VC_UPDATE", r, vendor_credit_id)) if _kp else r

                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"VENDOR_CREDIT:{vendor_credit_id}")
                vc = await conn.fetchrow(
                    "SELECT id, status, updated_at FROM vendor_credits WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                    vendor_credit_id,
                    ctx["tenant_id"],
                )
                if vc:
                    assert_if_match(request, vc["updated_at"])

                if not vc:
                    raise HTTPException(
                        status_code=404, detail="Nota debit tidak ditemukan."
                    )

                if vc["status"] != "draft":
                    raise HTTPException(
                        status_code=400,
                        detail="Hanya nota debit berstatus Draf yang bisa diubah.",
                    )

                # Build update data
                update_data = body.model_dump(exclude_unset=True)

                if not update_data:
                    return await _jawab({
                        "success": True,
                        "message": "Tidak ada perubahan.",
                        "data": {"id": str(vendor_credit_id)},
                    })

                # ND-BUAT pagar (penentu SAMA dengan create/preview): tarif ber-faktor DPP != 1 / diskon baris DITOLAK sebelum tulis apa pun
                if ("items" in update_data and update_data["items"]) or update_data.get("tax_rate"):
                    from types import SimpleNamespace
                    await _pagar_nd(conn, ctx["tenant_id"], SimpleNamespace(tax_rate=update_data.get("tax_rate") or 0, items=body.items or []),
                                    NDR.Blok(False))

                # Handle items if provided
                if "items" in update_data and update_data["items"]:
                    # Delete existing items
                    await conn.execute(
                        "DELETE FROM vendor_credit_items WHERE vendor_credit_id = $1",
                        vendor_credit_id,
                    )

                    # Calculate and insert new items
                    calculated_items = [
                        calculate_item_totals(item.model_dump()) for item in body.items
                    ]

                    subtotal = sum(item["subtotal"] for item in calculated_items)
                    total_tax = sum(item["tax_amount"] for item in calculated_items)

                    # Recalculate totals
                    discount_percent = update_data.get("discount_percent", 0)
                    discount_amount = update_data.get("discount_amount", 0)
                    tax_rate = update_data.get("tax_rate", 0)

                    if discount_percent > 0:
                        overall_discount = _q2(subtotal * Decimal(str(discount_percent)) / 100)  # item 7
                    else:
                        overall_discount = discount_amount

                    after_discount = subtotal - overall_discount

                    if tax_rate > 0:
                        overall_tax = _q2(after_discount * Decimal(str(tax_rate)) / 100)  # item 7
                    else:
                        overall_tax = total_tax

                    total_amount = after_discount + overall_tax

                    # Update totals
                    await conn.execute(
                        """
                        UPDATE vendor_credits
                        SET subtotal = $2, discount_amount = $3, tax_amount = $4, total_amount = $5
                        WHERE id = $1
                    """,
                        vendor_credit_id,
                        subtotal,
                        overall_discount,
                        overall_tax,
                        total_amount,
                    )

                    # Insert new items
                    for idx, item in enumerate(calculated_items, 1):
                        await conn.execute(
                            """
                            INSERT INTO vendor_credit_items (
                                vendor_credit_id, item_id, item_code, description,
                                quantity, unit, unit_price,
                                discount_percent, discount_amount,
                                tax_code, tax_rate, tax_amount,
                                subtotal, total, line_number
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15)
                        """,
                            vendor_credit_id,
                            UUID(item["item_id"]) if item.get("item_id") else None,
                            item.get("item_code"),
                            item["description"],
                            item["quantity"],
                            item.get("unit"),
                            item["unit_price"],
                            item.get("discount_percent", 0),
                            item.get("discount_amount", 0),
                            item.get("tax_code"),
                            item.get("tax_rate", 0),
                            item.get("tax_amount", 0),
                            item["subtotal"],
                            item["total"],
                            idx,
                        )
                        await serial_gerak.simpan_draf(conn, "vendor_credit_items", vendor_credit_id, idx, body.items[idx - 1].serials)   # Serial S3 (V514)

                    del update_data["items"]

                # U3a: medan skema `vendor_credit_date` -> kolom `credit_date` (dulu SET kolom hantu -> 500)
                if "vendor_credit_date" in update_data:
                    update_data["credit_date"] = update_data.pop("vendor_credit_date")
                if update_data.get("original_bill_id"):
                    _vid = update_data.get("vendor_id") or await conn.fetchval(
                        "SELECT vendor_id FROM vendor_credits WHERE id = $1 AND tenant_id = $2", vendor_credit_id, ctx["tenant_id"])
                    _b = await ND.tagihan_milik(conn, ctx["tenant_id"], update_data["original_bill_id"], UUID(str(_vid)) if _vid else None)
                    update_data["original_bill_number"] = _b["invoice_number"]

                # Update other fields
                if update_data:
                    excluded = {"items"}
                    updates = []
                    params = []
                    param_idx = 1

                    for field, value in update_data.items():
                        if field in excluded:
                            continue
                        updates.append(f"{field} = ${param_idx}")
                        if field in ("vendor_id", "original_bill_id") and value:
                            params.append(UUID(value))
                        else:
                            params.append(value)
                        param_idx += 1

                    if updates:
                        params.extend([vendor_credit_id, ctx["tenant_id"]])
                        query = f"""
                            UPDATE vendor_credits
                            SET {', '.join(updates)}, updated_at = NOW()
                            WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                        """
                        await conn.execute(query, *params)

                logger.info(f"Vendor credit updated: {vendor_credit_id}")

                return await _jawab({
                    "success": True,
                    "message": "Nota debit diubah.",
                    "data": {"id": str(vendor_credit_id)},
                })

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error updating vendor credit {vendor_credit_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal mengubah nota debit.")


# =============================================================================
# DELETE VENDOR CREDIT (DRAFT ONLY)
# =============================================================================


def rencana_hapus_nd(vc) -> list:
    """Penentu hapus ND (B1b-2; SATU sumber untuk DELETE tunggal + pratinjau/tulis massal): hanya Draf. -> blok [{code, message, status}]."""
    if vc["status"] != "draft":
        return [{"code": "ND_BUKAN_DRAF", "status": 400,
                 "message": "Hanya nota debit berstatus Draf yang bisa dihapus. Nota debit terbit dibatalkan, bukan dihapus."}]
    return []


async def hapus_draf_nd_core(conn, ctx: dict, vendor_credit_id) -> dict:
    """Inti DELETE /vendor-credits/{id} (draf saja), di transaksi PEMANGGIL: rute tunggal DAN hapus massal (B1b-2). Isi = isi lama (dipindah
    apa adanya): kunci posting yang SAMA (VENDOR_CREDIT:) + FOR UPDATE -> 404 -> penentu rencana_hapus_nd -> DELETE bersyarat draf + tenant
    (berubah di sela = 409). -> {id, vendor_credit_number}."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"VENDOR_CREDIT:{vendor_credit_id}")
    vc = await conn.fetchrow(
        "SELECT id, status, credit_number FROM vendor_credits WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
        vendor_credit_id,
        ctx["tenant_id"],
    )

    if not vc:
        raise HTTPException(status_code=404, detail="Nota debit tidak ditemukan.")

    _blok = rencana_hapus_nd(vc)
    if _blok:
        raise HTTPException(status_code=_blok[0]["status"], detail=_blok[0]["message"])

    # Delete (cascade will delete items) -- bersyarat: status berubah di sela = 409, bukan menghapus dokumen terbit
    if not await conn.fetchval(
        "DELETE FROM vendor_credits WHERE id = $1 AND tenant_id = $2 AND status = 'draft' RETURNING id",
        vendor_credit_id, ctx["tenant_id"],
    ):
        raise HTTPException(status_code=409, detail="Nota debit sudah berubah status. Muat ulang halaman.")
    await _ad.catat_dokumen(conn, ctx["tenant_id"], "vendor_credit", "deleted", vendor_credit_id, vc["credit_number"], ctx["user_id"])

    logger.info(f"Vendor credit deleted: {vendor_credit_id}")
    return {"id": str(vendor_credit_id), "vendor_credit_number": vc["credit_number"]}


@router.delete("/{vendor_credit_id}", response_model=VendorCreditResponse)
async def delete_vendor_credit(request: Request, vendor_credit_id: UUID, response: Response = None):
    """
    Delete a draft vendor credit.

    Only draft vendor credits can be deleted. Use void for posted vendor credits.
    P2P-3a (25 Okt): satu transaksi -- idem VC_DELETE pertama, kunci posting yang SAMA (VENDOR_CREDIT:) + FOR UPDATE, DELETE bersyarat
    status draf + tenant (dulu tanpa transaksi: hapus||posting bisa menghapus ND yang baru diposting; DELETE tanpa tenant).
    Isi + aturan: hapus_draf_nd_core (juga hapus massal B1b-2).
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat as _ib

        async with pool.acquire() as conn:
            async with conn.transaction():
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_DELETE", vendor_credit_id, {}, response)
                if _lama is not None:
                    return _lama
                resp = {
                    "success": True,
                    "message": "Nota debit dihapus.",
                    "data": await hapus_draf_nd_core(conn, ctx, vendor_credit_id),
                }
                return (await _ib.simpan(conn, ctx, _kp, _sd, "VC_DELETE", resp, vendor_credit_id)) if _kp else resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error deleting vendor credit {vendor_credit_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal menghapus nota debit.")


# =============================================================================
# POST VENDOR CREDIT TO ACCOUNTING
# =============================================================================


@router.post("/{vendor_credit_id}/post", response_model=VendorCreditResponse)
async def post_vendor_credit(request: Request, vendor_credit_id: UUID, response: Response = None):
    """
    Post vendor credit to accounting.

    Creates journal entry:
    - Dr. Accounts Payable
    - Cr. Persediaan (qty x WAC) + Cr/Dr Selisih Harga 5-10400 (BUG-053 perpetual); sisa non-stok Cr. Retur Pembelian
    - Cr. VAT Receivable (if tax)

    Changes status from 'draft' to 'posted'.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14 (23 Okt 2026, putusan pemilik LANGSUNG; kembar NK CN_*): X-Idempotency-Key klien saja -- kirim ulang = respons
                # pertama (SATU tulisan), isi beda = 409; tanpa kunci = perilaku lama.
                from ..services import idem_buat as _ib
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_POST", vendor_credit_id,
                                                       {}, response)
                if _lama is not None:
                    return _lama
                # Law 13 (U3a): kunci DULU, baru baca (dulu dibaca sebelum kunci -> dua posting serentak lolos cek status)
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"VENDOR_CREDIT:{vendor_credit_id}",
                )
                # Get vendor credit
                vc = await conn.fetchrow(
                    """
                    SELECT * FROM vendor_credits
                    WHERE id = $1 AND tenant_id = $2
                """,
                    vendor_credit_id,
                    ctx["tenant_id"],
                )

                if not vc:
                    raise HTTPException(
                        status_code=404, detail="Nota debit tidak ditemukan."
                    )

                # U3d: PENENTU SATU dgn POST /{id}/post/preview (NDR.rencana_posting; urutan + pesan == kode lama): kaitan tagihan draf
                # (dibukukan? <= sisa) · status draf · akun peran · pagar potongan PPN (409) · akun dipetakan · periode
                _r = await NDR.rencana_posting(conn, ctx, vc)
                ap_account_id, purchase_return_account_id, potongan = _r["ap"], _r["akun_kredit"], _r["potongan"]

                # Generate journal number
                import uuid as uuid_module

                journal_id = uuid_module.uuid4()

                # ND-JURNAL-NOMOR: jurnal = nomor ND-nya (satu ruang nama); sudah dipakai jurnal lama -> seri 'NDJ'
                journal_number = await NJ.nomor_jurnal_dokumen(conn, ctx["tenant_id"], vc["credit_number"], "NDJ")

                # Calculate amounts
                total_amount = vc["total_amount"]
                tax_amount = vc["tax_amount"] or 0
                subtotal = total_amount - tax_amount
                # c-2 (V479): baris dari penentu SATU (Dr Hutang total BULAT + pembulatan); header = Σ debit (Law 4)
                _baris_nd = await NDR.baris_posting_nd(conn, ctx["tenant_id"], vc, ap_account_id, purchase_return_account_id, potongan, _r["retur"])
                total_amount = sum((Decimal(str(b[1])) for b in _baris_nd), Decimal("0"))
                if _r["bulat"]["selisih"] != 0:
                    await conn.execute("UPDATE vendor_credits SET total_amount = $1, pembulatan = $2 WHERE id = $3 AND tenant_id = $4",
                                       _r["bulat"]["total"], _r["bulat"]["selisih"], vendor_credit_id, ctx["tenant_id"])

                # Law 20: Create journal entry as DRAFT (Law 25: no float())
                await conn.execute(
                    """
                    INSERT INTO journal_entries (
                        id, tenant_id, journal_number, journal_date,
                        description, source_type, source_id,
                        status, total_debit, total_credit, created_by
                    ) VALUES ($1, $2, $3, $4, $5, 'VENDOR_CREDIT', $6, 'DRAFT', $7, $7, $8)
                """,
                    journal_id,
                    ctx["tenant_id"],
                    journal_number,
                    vc["credit_date"],
                    TJ.nd(vc['credit_number'], vc['vendor_name']),
                    vendor_credit_id,
                    total_amount,
                    ctx["user_id"],
                )

                # Baris = NDR.baris_posting_nd (SATU sumber dgn pratinjau; Law 25: Decimal langsung): Dr Hutang · Cr Retur/Diskon · Cr PPN Masukan
                tax_jl_id = None
                for line_number, (_akun, _d, _k, _memo, _peran) in enumerate(_baris_nd, 1):
                    _jl = uuid_module.uuid4()
                    if _peran == "pajak":
                        tax_jl_id = _jl
                    await conn.execute(
                        """
                        INSERT INTO journal_lines (
                            id, journal_id, line_number, account_id, debit, credit, memo
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                        _jl,
                        journal_id,
                        line_number,
                        _akun,
                        _d,
                        _k,
                        _memo,
                    )

                # Law 20: Post after all lines
                await conn.execute(
                    "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                    journal_id,
                )

                # ── Kartu stok keluar barang diretur (BUG-053 perpetual): satu gerak per baris barang dilacak dari penentu SATU (NDR.rencana_retur;
                # potongan/koreksi harga = tanpa stok, U3b); nilai sudah di jurnal posting (Cr Persediaan) -> tanpa jurnal HPP, bertaut jurnal ini
                from ..services.inventory_helpers import record_inventory_outbound

                for _b in (_r["retur"] or {}).get("baris", []):
                    _g = await record_inventory_outbound(
                        conn=conn,
                        tenant_id=ctx["tenant_id"],
                        product_id=_b["produk"]["id"],
                        product_code=_b["produk"]["item_code"],
                        product_name=_b["produk"]["nama_produk"],
                        warehouse_id=_b["gudang_id"],
                        quantity=float(_b["qty"]),
                        source_type="VENDOR_CREDIT",
                        source_id=vendor_credit_id,
                        source_number=vc["credit_number"],
                        user_id=ctx["user_id"],
                        notes=f"Return to vendor - Vendor Credit {vc['credit_number']}",
                        receipt_date=vc["credit_date"],
                        jurnal_pemanggil=journal_id,
                        serials=await serial_gerak.baca_draf(conn, "vendor_credit_items", _b["item_row_id"]),   # Serial S3 (V514)
                    )
                    if _b["akun"] and _g["total_cost"] != _b["total"]:  # GL == kartu stok (HC15): biaya dibaca ulang harus SAMA dengan baris jurnal
                        raise HTTPException(status_code=409, detail="Biaya persediaan berubah saat posting nota debit. Coba lagi.")

                # Wave 3: Write document_tax_lines (PPN reversal on VC)
                if tax_amount > 0 and tax_jl_id:
                    ppn_tc_id = await conn.fetchval(
                        """
                        SELECT id FROM tax_codes
                        WHERE tenant_id = $1 AND tax_type = 'ppn' AND rate > 0 AND is_active = true
                        LIMIT 1
                        """,
                        ctx["tenant_id"],
                    )
                    if ppn_tc_id:
                        tc_coa = await conn.fetchval(
                            "SELECT coa_id FROM tax_codes WHERE id = $1",
                            ppn_tc_id,
                        )
                        dpp_val = float(subtotal)
                        await conn.execute(
                            """
                            INSERT INTO document_tax_lines (
                                id, tenant_id, document_type, document_id,
                                tax_code_id, direction, base_amount, tax_amount,
                                coa_id, journal_line_id
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                            """,
                            uuid_module.uuid4(),
                            ctx["tenant_id"],
                            "VENDOR_CREDIT",
                            vendor_credit_id,
                            ppn_tc_id,
                            "input",
                            dpp_val,
                            float(tax_amount),
                            tc_coa,
                            tax_jl_id,
                        )

                # Update vendor credit status
                await conn.execute(
                    """
                    UPDATE vendor_credits
                    SET status = 'posted', journal_id = $2,
                        posted_at = NOW(), posted_by = $3, updated_at = NOW()
                    WHERE id = $1
                """,
                    vendor_credit_id,
                    journal_id,
                    ctx["user_id"],
                )
                await _ad.catat_dokumen(conn, ctx["tenant_id"], "vendor_credit", "posted", vendor_credit_id, vc["credit_number"],
                                        ctx["user_id"])  # AUDIT-DOKUMEN (Law 12)

                logger.info(
                    f"Vendor credit posted: {vendor_credit_id}, journal={journal_id}"
                )

                return await _ib.simpan(conn, ctx, _kp, _sd, "VC_POST", {
                    "success": True,
                    "message": "Nota debit diposting.",
                    "data": {
                        "id": str(vendor_credit_id),
                        "journal_id": str(journal_id),
                        "journal_number": journal_number,
                        "status": "posted",
                    },
                }, vendor_credit_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error posting vendor credit {vendor_credit_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal memposting nota debit.")


# =============================================================================
# APPLY VENDOR CREDIT TO BILL(S)
# =============================================================================


@router.post("/{vendor_credit_id}/apply", response_model=VendorCreditResponse)
async def apply_vendor_credit(
    request: Request, vendor_credit_id: UUID, body: ApplyVendorCreditRequest, response: Response = None
):
    """Terapkan nota debit ke SATU tagihan, seluruh nilainya (U3a, putusan pemilik 22 Okt; kembar Nota Kredit, pola NetSuite apply credit).
    TANPA jurnal: hutang sudah didebit saat posting; terapkan hanya mengatribusikan (V441 cabang 4 lewat original_bill_id, pagar V443)."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        if len(body.applications) != 1:
            raise HTTPException(status_code=400, detail="Nota debit hanya bisa diterapkan ke satu tagihan.")
        app = body.applications[0]

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14 (23 Okt 2026, putusan pemilik LANGSUNG; kembar NK CN_*): X-Idempotency-Key klien saja -- kirim ulang = respons
                # pertama (SATU tulisan), isi beda = 409; tanpa kunci = perilaku lama.
                from ..services import idem_buat as _ib
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_APPLY", vendor_credit_id,
                                                       lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama
                tanggal = body.application_date or await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
                hasil = await ND.terapkan_nota_debit(conn, ctx, vendor_credit_id, app.bill_id, app.amount, tanggal)
                logger.info(f"Nota debit diterapkan: {vendor_credit_id} -> tagihan {hasil['bill_id']}")
                return await _ib.simpan(conn, ctx, _kp, _sd, "VC_APPLY", {
                    "success": True,
                    "message": f"Nota debit diterapkan ke tagihan {hasil['bill_number']}.",
                    "data": {"id": str(vendor_credit_id), "applications": [hasil]},
                }, vendor_credit_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error applying vendor credit {vendor_credit_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menerapkan nota debit.")


@router.post("/{vendor_credit_id}/unapply", response_model=VendorCreditResponse)
async def unapply_vendor_credit(
    request: Request, vendor_credit_id: UUID, body: UnapplyVendorCreditRequest, response: Response = None
):
    """Lepas penerapan nota debit dari tagihan (U3a; kembar /credit-notes/{id}/unapply). TANPA jurnal; riwayat aplikasi append-only."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14 (23 Okt 2026, putusan pemilik LANGSUNG; kembar NK CN_*): X-Idempotency-Key klien saja -- kirim ulang = respons
                # pertama (SATU tulisan), isi beda = 409; tanpa kunci = perilaku lama.
                from ..services import idem_buat as _ib
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_UNAPPLY", vendor_credit_id,
                                                       lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama
                hasil = await ND.lepas_nota_debit(conn, ctx, vendor_credit_id, body.reason)
                return await _ib.simpan(conn, ctx, _kp, _sd, "VC_UNAPPLY", {"success": True, "message": "Penerapan nota debit dilepas.",
                                        "data": {"id": str(vendor_credit_id), **hasil}}, vendor_credit_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error unapplying vendor credit {vendor_credit_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal melepas penerapan nota debit.")


# =============================================================================
# RECEIVE REFUND FROM VENDOR
# =============================================================================


@router.post("/{vendor_credit_id}/receive-refund", response_model=VendorCreditResponse)
async def receive_refund(
    request: Request, vendor_credit_id: UUID, body: ReceiveRefundRequest, response: Response = None
):
    """
    Record cash refund received from vendor.

    Creates journal entry:
    - Dr. Cash/Bank
    - Cr. Accounts Payable

    Vendor credit must be in 'posted' or 'partial' status.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14 (23 Okt 2026, putusan pemilik LANGSUNG; kembar NK CN_*): X-Idempotency-Key klien saja -- kirim ulang = respons
                # pertama (SATU tulisan), isi beda = 409; tanpa kunci = perilaku lama.
                from ..services import idem_buat as _ib
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_REFUND", vendor_credit_id,
                                                       lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama
                # U3d: PENENTU SATU dgn POST /{id}/refund/preview (NDR.rencana_kembali; urutan + pesan == kode lama)
                _r = await NDR.rencana_kembali(conn, ctx, vendor_credit_id, body)
                vc, resolved_account_id = _r["vc"], _r["akun_id"]

                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"VENDOR_CREDIT_REFUND:{vendor_credit_id}",
                )

                import uuid as uuid_module

                refund_id = uuid_module.uuid4()
                journal_id = uuid_module.uuid4()

                # Create refund journal
                journal_number = (
                    await conn.fetchval(
                        "SELECT get_next_journal_number($1, 'RR')", ctx["tenant_id"]
                    )
                    or f"RR-{vc['credit_number']}"
                )

                # Law 27 + Fase D2.2: Resolve AP via role.
                ap_account_id = await resolve_account_id_by_role(
                    conn, ctx["tenant_id"], AccountRole.AP_TRADE
                )

                # Law 20: Create journal as DRAFT (Law 25: no float())
                await conn.execute(
                    """
                    INSERT INTO journal_entries (
                        id, tenant_id, journal_number, journal_date,
                        description, source_type, source_id,
                        status, total_debit, total_credit, created_by
                    ) VALUES ($1, $2, $3, $4, $5, 'VENDOR_CREDIT_REFUND', $6, 'DRAFT', $7, $7, $8)
                """,
                    journal_id,
                    ctx["tenant_id"],
                    journal_number,
                    body.refund_date,
                    TJ.nd_refund(vc['credit_number'], vc['vendor_name']),
                    vendor_credit_id,
                    body.amount,
                    ctx["user_id"],
                )

                # Baris = NDR.baris_refund_nd (SATU sumber dgn pratinjau; Law 25: no float()): Dr Kas-Bank / Cr Hutang
                for _n, (_akun, _d, _k, _memo) in enumerate(NDR.baris_refund_nd(resolved_account_id, ap_account_id, body.amount, vc["credit_number"]), 1):
                    await conn.execute(
                        """
                        INSERT INTO journal_lines (
                            id, journal_id, line_number, account_id, debit, credit, memo
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                        uuid_module.uuid4(),
                        journal_id,
                        _n,
                        _akun,
                        _d,
                        _k,
                        _memo,
                    )

                # Law 20: Post after all lines
                await conn.execute(
                    "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                    journal_id,
                )

                # Create refund record
                await conn.execute(
                    """
                    INSERT INTO vendor_credit_refunds (
                        id, tenant_id, vendor_credit_id, amount, refund_date,
                        payment_method, account_id, bank_account_id,
                        reference, notes, journal_id, created_by
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                """,
                    refund_id,
                    ctx["tenant_id"],
                    vendor_credit_id,
                    body.amount,
                    body.refund_date,
                    body.payment_method,
                    resolved_account_id,
                    UUID(body.bank_account_id) if body.bank_account_id else None,
                    body.reference,
                    body.notes,
                    journal_id,
                    ctx["user_id"],
                )
                await _ad.catat_dokumen(conn, ctx["tenant_id"], "vendor_credit", "refunded", vendor_credit_id, vc["credit_number"],
                                        ctx["user_id"], kunci=refund_id)  # AUDIT (Law 12)

                # U3a (banksync Rule 1 / Law 31 gerbang 4): uang masuk rekening bank -> bank_transactions di transaksi yang SAMA
                if body.bank_account_id:
                    await conn.execute(
                        """
                        INSERT INTO bank_transactions (
                            id, tenant_id, bank_account_id, transaction_date, transaction_type, amount, running_balance,
                            reference_type, reference_id, reference_number, description, journal_id, status, origin_type,
                            source_module, created_by, posted_by, posted_at
                        ) VALUES ($1, $2, $3, $4, 'deposit', $5, 0, 'vendor_credit_refund', $6, $7, $8, $9, 'POSTED', 'SYSTEM',
                                  'vendor_credit', $10, $10, NOW())
                        """,
                        uuid_module.uuid4(), ctx["tenant_id"], UUID(body.bank_account_id), body.refund_date, body.amount,
                        refund_id, vc["credit_number"], f"Pengembalian dana nota debit {vc['credit_number']}", journal_id, ctx["user_id"],
                    )

                # Status will be updated by trigger
                logger.info(
                    f"Vendor credit refund received: {vendor_credit_id}, amount={body.amount}"
                )

                return await _ib.simpan(conn, ctx, _kp, _sd, "VC_REFUND", {
                    "success": True,
                    "message": "Pengembalian dana dicatat.",
                    "data": {
                        "id": str(vendor_credit_id),
                        "refund_id": str(refund_id),
                        "journal_id": str(journal_id),
                        "amount": body.amount,
                    },
                }, vendor_credit_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error receiving refund for vendor credit {vendor_credit_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Gagal mencatat pengembalian dana.")


# =============================================================================
# VOID VENDOR CREDIT
# =============================================================================


@router.post("/{vendor_credit_id}/void", response_model=VendorCreditResponse)
async def void_vendor_credit(
    request: Request, vendor_credit_id: UUID, body: VoidVendorCreditRequest, response: Response = None
):
    """
    Void a vendor credit.

    Creates reversal journal entry.
    Vendor credit must have no applications or refunds.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14 (23 Okt 2026, putusan pemilik LANGSUNG; kembar NK CN_*): X-Idempotency-Key klien saja -- kirim ulang = respons
                # pertama (SATU tulisan), isi beda = 409; tanpa kunci = perilaku lama.
                from ..services import idem_buat as _ib
                _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_VOID", vendor_credit_id,
                                                       lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"VENDOR_CREDIT_VOID:{vendor_credit_id}",
                )

                # U3d: PENENTU SATU dgn POST /{id}/void/preview (NDR.rencana_batal; urutan + pesan == kode lama)
                _r = await NDR.rencana_batal(conn, ctx, vendor_credit_id, body.reason)
                vc = _r["vc"]
                if _r["hapus"]:
                    # Just delete draft
                    await conn.execute(
                        "DELETE FROM vendor_credits WHERE id = $1", vendor_credit_id
                    )
                    return await _ib.simpan(conn, ctx, _kp, _sd, "VC_VOID", {
                        "success": True,
                        "message": "Nota debit draf dihapus.",
                        "data": {"id": str(vendor_credit_id)},
                    }, vendor_credit_id)

                # Create reversal journal if original was posted
                if vc["journal_id"]:
                    import uuid as uuid_module

                    reversal_journal_id = uuid_module.uuid4()

                    hari_ini = _r["hari_ini"]  # t10-tanggal-bisnis; periode (Law 5) sudah dicek di NDR.rencana_batal

                    # Get original journal lines
                    original_lines = await conn.fetch(
                        """
                        SELECT * FROM journal_lines WHERE journal_id = $1
                    """,
                        vc["journal_id"],
                    )

                    journal_number = (
                        await conn.fetchval(
                            "SELECT get_next_journal_number($1, 'RV')", ctx["tenant_id"]
                        )
                        or f"RV-{vc['credit_number']}"
                    )

                    # Law 20: Create reversal header as DRAFT (Law 25: no float())
                    await conn.execute(
                        """
                        INSERT INTO journal_entries (
                            id, tenant_id, journal_number, journal_date,
                            description, source_type, source_id, reversal_of_id,
                            status, total_debit, total_credit, created_by
                        ) VALUES ($1, $2, $3, $9, $4, 'VENDOR_CREDIT', $5, $6, 'DRAFT', $7, $7, $8)
                    """,
                        reversal_journal_id,
                        ctx["tenant_id"],
                        journal_number,
                        TJ.nd_batal(vc['credit_number'], vc['vendor_name']),
                        vendor_credit_id,
                        vc["journal_id"],
                        sum((Decimal(str(x["debit"])) for x in original_lines), Decimal("0")),  # c-2: == Σ baris asli (pembulatan ikut)
                        ctx["user_id"],
                        hari_ini,  # t10-tanggal-bisnis
                    )

                    # Create reversed lines (swap debit/credit)
                    for idx, line in enumerate(original_lines, 1):
                        await conn.execute(
                            """
                            INSERT INTO journal_lines (
                                id, journal_id, line_number, account_id, debit, credit, memo
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                        """,
                            uuid_module.uuid4(),
                            reversal_journal_id,
                            idx,
                            line["account_id"],
                            line["credit"],  # Swap
                            line["debit"],  # Swap
                            f"Reversal - {line['memo'] or ''}",
                        )

                    # Law 20: Post reversal after all lines
                    await conn.execute(
                        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                        reversal_journal_id,
                    )

                    # Mark original journal as reversed (Law 26)
                    await conn.execute(
                        """
                        UPDATE journal_entries
                        SET reversed_by_id = $2, reversed_at = NOW()  -- Law 2: status asli TETAP POSTED (lihat backend/docs/TEMUAN-rantai-nomor-ganda-20260912.md)
                        WHERE id = $1
                    """,
                        vc["journal_id"],
                        reversal_journal_id,
                    )

                    # U3a (Law 31 gerbang 5): balik SEMUA lapisan posting -- jurnal HPP, kartu stok, baris pajak
                    await ND.balik_hpp_stok_pajak(conn, ctx, vc, await tanggal_dokumen(conn, ctx["tenant_id"]), reversal_journal_id)

                # Update vendor credit status
                await conn.execute(
                    """
                    UPDATE vendor_credits
                    SET status = 'void', voided_at = NOW(),
                        voided_by = $2, voided_reason = $3, updated_at = NOW()
                    WHERE id = $1
                """,
                    vendor_credit_id,
                    ctx["user_id"],
                    body.reason,
                )
                await _ad.catat_dokumen(conn, ctx["tenant_id"], "vendor_credit", "voided", vendor_credit_id, vc["credit_number"],
                                        ctx["user_id"])  # AUDIT-DOKUMEN (Law 12)

                logger.info(f"Vendor credit voided: {vendor_credit_id}")

                return await _ib.simpan(conn, ctx, _kp, _sd, "VC_VOID", {
                    "success": True,
                    "message": "Nota debit dibatalkan.",
                    "data": {"id": str(vendor_credit_id), "status": "void"},
                }, vendor_credit_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error voiding vendor credit {vendor_credit_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal membatalkan nota debit.")


# =============================================================================
# PRATINJAU AKSI (U3d, 23 Okt 2026): penentu = services/nota_debit_rencana (SAMA dgn tulis). READ ONLY tanpa kunci/sequence (BUKAN pola
# tulis-lalu-rollback pratinjau NK). Bentuk == pratinjau UM vendor: {vendor_credit_id, action, can_proceed, blocks[], before, after,
# journals[] (journal_number null), bank_transactions[], bills[], stock[], payload, preview:true}. 200 walau diblok; 404 bila tak ada.
# =============================================================================


class _PratinjauAlasan(BaseModel):
    reason: Optional[str] = None


async def _keadaan_nd(conn, tid: str, vc_id) -> dict:
    """before/after: medan U3c (NDD) + sisa jurnal + cache trigger (total/applied/refunded, == NK); exists false bila tak ada."""
    v = await conn.fetchrow("SELECT * FROM vendor_credits WHERE id = $1 AND tenant_id = $2", vc_id, tid)
    if not v:
        return {"exists": False}
    m = (await NDD.medan_banyak(conn, tid, [v])).get(v["id"], {})
    return {"exists": True, "status": v["status"], "sisa_keadaan": m.get("sisa_keadaan"), "status_text": m.get("status_text"),
            "remaining": float(await ND.sisa_nd(conn, tid, vc_id)), "terpakai": m.get("terpakai"), "dikembalikan": m.get("dikembalikan"),
            "original_bill_id": m.get("original_bill_id"), "original_bill_number": m.get("original_bill_number"),
            "total_amount": float(v["total_amount"] or 0), "amount_applied": float(v["amount_applied"] or 0),
            "amount_refunded": float(v["amount_received"] or 0)}


def _sesudah(sebelum: dict, r: dict, picu: bool = False, **ubah) -> dict:
    """after = before + FAKTA sesudah aksi; status (picu: penerapan/refund berubah -> kembar trigger) lalu sisa_keadaan + status_text
    DIHITUNG ULANG dengan penentu daftar/detail (dulu status_text disalin dari before -> pratinjau posting tetap "Draf"). Diblok = tak
    berubah (== NK)."""
    if not sebelum.get("exists") or r["blocks"].daftar:
        return sebelum
    out = {**sebelum, **ubah}
    if picu:
        out["status"] = NDD.status_picu(out["status"], out["total_amount"], out["amount_applied"], out["amount_refunded"])
    return {**out, **NDD.teks_keadaan(out)}


async def _pratinjau_nd(request: Request, vendor_credit_id: UUID, aksi: str, isi, payload) -> dict:
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            sebelum = await _keadaan_nd(conn, ctx["tenant_id"], vendor_credit_id)
            if not sebelum["exists"]:
                raise HTTPException(status_code=404, detail="Nota debit tidak ditemukan.")
            r, sesudah = await isi(conn, ctx, sebelum)
        finally:
            await tr.rollback()  # pratinjau tak pernah menulis
    bl = r["blocks"]
    return {"success": True, "data": {
        "vendor_credit_id": str(vendor_credit_id), "action": aksi, "can_proceed": not bl.daftar, "blocks": bl.respons(),
        "before": sebelum, "after": sesudah, "journals": r.get("journals", []), "bank_transactions": r.get("bank_transactions", []),
        "bills": r.get("bills", []), "stock": r.get("stock", []), "payload": payload, "preview": True}}


@router.post("/{vendor_credit_id}/post/preview")
async def preview_post_vendor_credit(request: Request, vendor_credit_id: UUID):
    """Pratinjau POSTING: jurnal VENDOR_CREDIT (baris_posting_nd == tulis) + stok retur barang dilacak (BUG-053: Cr Persediaan di jurnal itu; NDR.rencana_retur)."""
    async def isi(conn, ctx, sebelum):
        vc = await conn.fetchrow("SELECT * FROM vendor_credits WHERE id = $1 AND tenant_id = $2", vendor_credit_id, ctx["tenant_id"])
        r = await NDR.rencana_posting(conn, ctx, vc, pratinjau=True)
        bertaut = vc["original_bill_id"] is not None
        return r, _sesudah(sebelum, r, status="posted",
                           remaining=0.0 if bertaut else float(vc["total_amount"]), terpakai=float(vc["total_amount"]) if bertaut else 0.0)
    return await _pratinjau_nd(request, vendor_credit_id, "post", isi, {})


@router.post("/{vendor_credit_id}/apply/preview")
async def preview_apply_vendor_credit(request: Request, vendor_credit_id: UUID, body: ApplyVendorCreditRequest):
    """Pratinjau TERAPKAN ke satu tagihan (tanpa jurnal): sisa tagihan sebelum -> sesudah."""
    async def isi(conn, ctx, sebelum):
        if len(body.applications) != 1:
            bl = NDR.Blok(True)
            bl.galat("SATU_TAGIHAN", 400, "Nota debit hanya bisa diterapkan ke satu tagihan.")
            return {"blocks": bl}, sebelum
        a = body.applications[0]
        r = await NDR.rencana_terapkan(conn, ctx["tenant_id"], vendor_credit_id, a.bill_id, a.amount, pratinjau=True)
        b = r.get("bill")
        jml = float(r.get("total") or 0)
        return r, _sesudah(sebelum, r, picu=True, remaining=0.0, terpakai=jml, amount_applied=sebelum["amount_applied"] + jml,
                           original_bill_id=str(b["id"]) if b else None, original_bill_number=b["invoice_number"] if b else None)
    return await _pratinjau_nd(request, vendor_credit_id, "apply", isi, body.model_dump(mode="json"))


@router.post("/{vendor_credit_id}/unapply/preview")
async def preview_unapply_vendor_credit(request: Request, vendor_credit_id: UUID, body: Optional[_PratinjauAlasan] = None):
    """Pratinjau LEPAS penerapan (tanpa jurnal): sisa tagihan sebelum -> sesudah."""
    alasan = body.reason if body else None
    async def isi(conn, ctx, sebelum):
        r = await NDR.rencana_lepas(conn, ctx["tenant_id"], vendor_credit_id, alasan, pratinjau=True)
        app = r.get("app")
        jml = float(app["amount_applied"]) if app else 0.0
        return r, _sesudah(sebelum, r, picu=True, remaining=jml, terpakai=0.0, amount_applied=sebelum["amount_applied"] - jml,
                           original_bill_id=None, original_bill_number=None)
    return await _pratinjau_nd(request, vendor_credit_id, "unapply", isi, {"reason": alasan})


async def _pratinjau_refund(request: Request, vendor_credit_id: UUID, body: ReceiveRefundRequest):
    async def isi(conn, ctx, sebelum):
        r = await NDR.rencana_kembali(conn, ctx, vendor_credit_id, body, pratinjau=True)
        sisa = (r.get("sisa") or Decimal("0")) - Decimal(str(body.amount))
        return r, _sesudah(sebelum, r, picu=True, remaining=float(max(sisa, Decimal("0"))),
                           dikembalikan=float(Decimal(str(sebelum.get("dikembalikan") or 0)) + Decimal(str(body.amount))),
                           amount_refunded=float(Decimal(str(sebelum["amount_refunded"])) + Decimal(str(body.amount))))
    return await _pratinjau_nd(request, vendor_credit_id, "refund", isi, body.model_dump(mode="json"))


@router.post("/{vendor_credit_id}/receive-refund/preview")
async def preview_receive_refund_vendor_credit(request: Request, vendor_credit_id: UUID, body: ReceiveRefundRequest):
    """Pratinjau TERIMA PENGEMBALIAN DANA (nama rute == rute tulis /receive-refund; putusan MASTER 23 Okt: tanpa alias /refund/preview):
    jurnal Dr Kas-Bank / Cr Hutang (baris_refund_nd == tulis) + cermin bank."""
    return await _pratinjau_refund(request, vendor_credit_id, body)


@router.post("/{vendor_credit_id}/void/preview")
async def preview_void_vendor_credit(request: Request, vendor_credit_id: UUID, body: Optional[_PratinjauAlasan] = None):
    """Pratinjau BATAL: cermin jurnal posting + cermin tiap jurnal HPP. Draf = akan DIHAPUS (after.exists false)."""
    alasan = body.reason if body else None
    async def isi(conn, ctx, sebelum):
        r = await NDR.rencana_batal(conn, ctx, vendor_credit_id, alasan, pratinjau=True)
        if r.get("hapus"):
            return r, {"exists": False}
        return r, _sesudah(sebelum, r, status="void", remaining=0.0, terpakai=0.0)  # jurnal dibalik -> terpakai 0 (refund memblok void)
    return await _pratinjau_nd(request, vendor_credit_id, "void", isi, {"reason": alasan})


@router.post("/{vendor_credit_id}/create-tax-invoice")
async def create_tax_invoice_from_vc(request: Request, vendor_credit_id: str, response: Response = None):
    """Create faktur pajak retur masukan dari vendor credit.
    P2P-3a: idem VC_TAX_INV + kunci per sumber DIPEGANG sampai panggilan internal selesai (klik ganda = berurutan, yang kedua melihat
    tautan yang sudah ada -> 400); respons tercatat untuk replay. Gagal -> transaksi batal, kunci klien tak terpakai."""
    from ..services import idem_buat as _ib
    ctx = get_user_context(request)
    pool = await get_pool()

    async with pool.acquire() as conn, conn.transaction():
        _kp, _sd, _lama = await _ib.mulai_aksi(conn, ctx, _ib.kunci_dari(request), "VC_TAX_INV", vendor_credit_id, {}, response)
        if _lama is not None:
            return _lama
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"TAX_INV_SRC:vendor_credit:{vendor_credit_id}")
        tid = ctx["tenant_id"]
        await conn.execute(f"SET LOCAL app.tenant_id = '{tid}'")
        vc = await conn.fetchrow(
            "SELECT id, status, EXISTS (SELECT 1 FROM tax_invoice_sources tis JOIN tax_invoices ti ON ti.id = tis.tax_invoice_id "
            "WHERE tis.source_type = 'vendor_credit' AND tis.source_id = vendor_credits.id AND ti.tenant_id = $2 "
            "AND ti.status NOT IN ('cancelled', 'replaced')) AS tax_invoice_id FROM vendor_credits "  # U3a: kolom hantu -> tautan nyata
            "WHERE id = $1 AND tenant_id = $2",
            vendor_credit_id,
            ctx["tenant_id"],
        )
        if not vc:
            raise HTTPException(404, "Vendor credit tidak ditemukan")
        if vc["status"] == "draft":
            raise HTTPException(400, "Vendor credit belum di-post")
        if vc["tax_invoice_id"]:
            raise HTTPException(400, "Vendor credit sudah punya faktur pajak")

        # Delegate to main tax-invoices create endpoint via internal HTTP (kunci per sumber tetap dipegang transaksi ini)
        import httpx

        auth_header = request.headers.get("authorization", "")
        async with httpx.AsyncClient(verify=False) as client:
            resp = await client.post(
                "http://localhost:8000/api/tax-invoices",
                json={"source_type": "vendor_credit", "source_ids": [vendor_credit_id]},
                headers={"Authorization": auth_header, "Content-Type": "application/json"},
                timeout=30.0,
            )
        if resp.status_code >= 400:
            try:
                detail = resp.json().get("detail", resp.text)
            except Exception:
                detail = resp.text
            raise HTTPException(resp.status_code, detail)
        hasil = resp.json()
        return (await _ib.simpan(conn, ctx, _kp, _sd, "VC_TAX_INV", hasil, vendor_credit_id)) if _kp else hasil


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL NOTA DEBIT (gelombang 3 BELI, kontrak KONTRAK-jualbeli-aksi-standar-so §9; kunci = KUNCI-aksi-detail-per-modul §13,
# hanya jenis tulis, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail); isian wajib (alasan,
# nominal, rekening, tagihan tujuan, tanggal) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_ND = ("ndposting", "ndterapkan", "ndkembali", "ndlepas", "ndbatal")
KEADAAN_TERAPKAN_ND = ("TIDAK_DITEMUKAN", "ND_SUDAH_BERTAUT", "BELUM_DIBUKUKAN", "SUDAH_DIKEMBALIKAN")
KEADAAN_KEMBALI_ND = ("TIDAK_DITEMUKAN", "STATUS_TAK_SAH", "ND_BERTAUT")


async def aksi_tersedia_nd(conn, ctx: dict, vc_id) -> dict:
    """{kunci: {tersedia, alasan}} detail nota debit. Pemanggil TIDAK di dalam transaksi."""
    from types import SimpleNamespace
    from ..services import aksi_detail as AD
    tid = ctx["tenant_id"]

    async def ndposting(c):
        vc = await c.fetchrow("SELECT * FROM vendor_credits WHERE id = $1 AND tenant_id = $2", vc_id, tid)
        return AD.alasan_blok((await NDR.rencana_posting(c, ctx, vc, pratinjau=True))["blocks"], None)

    async def ndterapkan(c):  # tagihan tujuan + nominal = isian
        return AD.alasan_blok((await NDR.rencana_terapkan(c, tid, vc_id, None, 0, pratinjau=True))["blocks"], KEADAAN_TERAPKAN_ND)

    async def ndkembali(c):  # nominal/rekening/tanggal = isian
        body = SimpleNamespace(amount=0, bank_account_id=None, account_id=None, refund_date=await tanggal_dokumen(c, tid))
        return AD.alasan_blok((await NDR.rencana_kembali(c, ctx, vc_id, body, pratinjau=True))["blocks"], KEADAAN_KEMBALI_ND)

    async def ndlepas(c):
        return AD.alasan_blok((await NDR.rencana_lepas(c, tid, vc_id, None, pratinjau=True))["blocks"], None, kecuali=("ALASAN_WAJIB",))

    async def ndbatal(c):  # draf = dihapus
        return AD.alasan_blok((await NDR.rencana_batal(c, ctx, vc_id, None, pratinjau=True))["blocks"], None,
                              kecuali=("VOID_REASON_REQUIRED",))

    fn = {"ndposting": ndposting, "ndterapkan": ndterapkan, "ndkembali": ndkembali, "ndlepas": ndlepas, "ndbatal": ndbatal}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_ND])

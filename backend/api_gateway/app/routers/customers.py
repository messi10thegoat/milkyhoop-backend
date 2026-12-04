"""
Customers Router - Customer Master Data Management

CRUD endpoints for managing customers with search and pagination.
Integrates with AR module for balance tracking.
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from datetime import date as _date
from decimal import Decimal
from typing import Optional, Literal
from uuid import UUID
import logging
import asyncpg

from ..services.termin_bayar import termin_hari
from ..services.pelanggan_unik import tolak_nama_dipakai, tolak_nomor_dipakai
from ..services.galat_berkode import GalatBerkode
from ..services import kategori_pelanggan as KP
from ..schemas.identitas_pajak import tolak_identitas_pajak_tak_lengkap
from ..services.pelanggan_penjualan import KOSONG as KOSONG_PENJUALAN, penjualan_pelanggan
from ..services.pelanggan_ringkas_so import KOSONG as KOSONG_RINGKAS_SO, ringkas_so_pelanggan
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services import dh_pelanggan_massal as DHM  # BUG-255 pasang daftar harga massal
from ..services import kontak_daftar as KD  # B1 4 Nov 2026: daftar/ringkasan Pelanggan + Vendor satu penentu
from ..services import kontak_riwayat as KR  # B4: riwayat + /activity satu sumber
from ..services.saldo_awal_patch import saring_saldo_awal
from ..services import kontak_detail as KDT  # B2 detail + aksi_tersedia + rename-impact (satu penentu dua modul)
from ..services import alamat_pelanggan as _alamat  # V428 alamat terstruktur
from ..services import histori_harga_pelanggan as histori_harga  # BUG-257 histori harga per pelanggan
from ..schemas.customers import (
    CreateCustomerRequest,
    UpdateCustomerRequest,
    CustomerResponse,
    CustomerListResponse,
    CustomerDetailResponse,
    CustomerAutocompleteResponse,
    CustomerBalanceResponse,
    CustomerActivity,
    CustomerActivityResponse,
)
from ..services.role_resolver import (
    AccountRole,
    resolve_account_id_by_role,
)
from ..services.role_precondition import assert_required_roles_for_path

logger = logging.getLogger(__name__)
router = APIRouter()

# Connection pool (initialized on first request)


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


# Fase C1.6: required role mappings for customers.py per-customer
# opening-balance posting path.
#
# AR_TRADE                -- debit leg (Piutang Usaha) of the per-customer
#                            OB journal.
# EQUITY_OPENING_BALANCE  -- credit (balancing) leg (Modal Saldo Awal).
#                            FLIP from legacy 3-10100 (Modal Pemilik) ->
#                            3-50000 (Modal Saldo Awal), konsisten dengan
#                            vendors.py per-vendor OB. Historical journals
#                            posted to 3-10100 stay there (Law 2);
#                            reclassify = tiket terpisah.
CUSTOMERS_REQUIRED_ROLES = [
    AccountRole.AR_TRADE,
    AccountRole.EQUITY_OPENING_BALANCE,
]

# One-time precondition flag (mirrors Fase C1.2/C1.3/C1.4/C1.5 pattern).
_precondition_checked_tenants: set = set()


async def _ensure_role_preconditions(pool, tenant_id=None) -> None:
    """Run role-mapping precondition once per process for customers.

    Fails loud (PreconditionFailedError) if any tenant lacks any required
    role mapping. After first successful check the audit is skipped; a
    tenant added later without mapping will still fail loud at
    resolve_account_id_by_role(...) via AccountRoleUnmappedError.
    """
    if tenant_id is None:
        # legacy/global fallback (unchanged behavior)
        await assert_required_roles_for_path(pool, "customers", CUSTOMERS_REQUIRED_ROLES)
        return
    if tenant_id in _precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "customers", CUSTOMERS_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _precondition_checked_tenants.add(tenant_id)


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
# HEALTH CHECK (must be before /{customer_id} to avoid route conflict)
# =============================================================================
@router.get("/health")
async def health_check():
    """Health check endpoint for the customers service."""
    return {"status": "ok", "service": "customers"}


# =============================================================================
# AUTOCOMPLETE (for quick search in forms)
# =============================================================================
@router.get("/autocomplete", response_model=CustomerAutocompleteResponse)
async def autocomplete_customers(
    request: Request,
    q: str = Query(default="", description="Search query"),
    limit: int = Query(10, ge=1, le=50),
):
    """
    Quick customer search for autocomplete in forms.
    Returns minimal data for fast response.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Multi-word AND split + similarity fallback
            words = q.strip().split()
            params: list = [ctx["tenant_id"]]
            word_clauses = []
            for word in words:
                idx = len(params) + 1
                word_clauses.append(
                    f"(nama ILIKE ${idx} OR nomor_member ILIKE ${idx} OR company_name ILIKE ${idx} OR display_name ILIKE ${idx} OR telepon ILIKE ${idx})"
                )
                params.append(f"%{word}%")
            where_search = " AND ".join(word_clauses) if word_clauses else "TRUE"
            limit_idx = len(params) + 1
            params.append(limit)
            query = f"""
                SELECT id, nama, nomor_member, telepon, company_name, display_name
                FROM customers
                WHERE tenant_id = $1
                  AND is_active = true
                  AND {where_search}
                ORDER BY nama ASC
                LIMIT ${limit_idx}
            """
            rows = await conn.fetch(query, *params)
            if not rows:
                rows = await conn.fetch(
                    """
                    SELECT id, nama, nomor_member, telepon, company_name, display_name
                    FROM customers
                    WHERE tenant_id = $1 AND is_active = true AND similarity(nama, $2) > 0.25
                    ORDER BY similarity(nama, $2) DESC LIMIT $3
                """,
                    ctx["tenant_id"],
                    q,
                    limit,
                )

            items = [
                {
                    "id": str(row["id"]),
                    "name": row["nama"],
                    "company_name": row["company_name"],
                    "display_name": row["display_name"],
                    "code": row["nomor_member"],
                    "phone": row["telepon"],
                }
                for row in rows
            ]

            return {"items": items}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in customer autocomplete: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Autocomplete failed")


# =============================================================================
# LIST CUSTOMERS
# =============================================================================
KOLOM_DH_PELANGGAN = ("price_list_id, (SELECT pl.name FROM price_lists pl WHERE pl.id = customers.price_list_id "
                      "AND pl.tenant_id = customers.tenant_id) AS price_list_name, "
                      "category_id, (SELECT k.name FROM customer_categories k WHERE k.id = customers.category_id "
                      "AND k.tenant_id = customers.tenant_id) AS category_name")  # BUG-341: SATU sumber untuk daftar + detail (tanpa N+1); BUG-338A kategori


def medan_dh_pelanggan(row) -> dict:
    """BUG-341 (aditif): daftar harga pelanggan (kolom customers.price_list_id; NULL = daftar bawaan tenant) -- bentuk SAMA di daftar dan detail.
    Nama = nama daftar apa adanya (nonaktif tetap bernama; DH terhapus -> FK SET NULL -> keduanya null)."""
    return {"price_list_id": str(row["price_list_id"]) if row["price_list_id"] else None, "price_list_name": row["price_list_name"],
            "category_id": str(row["category_id"]) if row["category_id"] else None, "category_name": row["category_name"]}  # BUG-338A (aditif)


def _syarat_pelanggan(tid: str, search: Optional[str], tipe: Optional[str], is_active: Optional[bool]) -> tuple:
    """Syarat daftar pelanggan -- SATU pembangun untuk GET /customers dan /customers/summary (predikat sama). -> (where, params, idx)."""
    # Exclude soft-deleted customers by default (Iron Law 12)
    conditions = ["tenant_id = $1", "deleted_at IS NULL"]
    params = [tid]
    param_idx = 2

    if search:
        # Split search into words for fuzzy matching
        words = search.strip().split()
        if len(words) == 1:
            conditions.append(
                f"(nama ILIKE ${param_idx} OR nomor_member ILIKE ${param_idx} "
                f"OR company_name ILIKE ${param_idx} OR display_name ILIKE ${param_idx} "
                f"OR telepon ILIKE ${param_idx} OR search_text ILIKE ${param_idx})"
            )
            params.append(f"%{words[0]}%")
            param_idx += 1
        else:
            word_conds = []
            for word in words:
                word_conds.append(
                    f"(nama ILIKE ${param_idx} OR nomor_member ILIKE ${param_idx} "
                    f"OR company_name ILIKE ${param_idx} OR display_name ILIKE ${param_idx} "
                    f"OR telepon ILIKE ${param_idx} OR search_text ILIKE ${param_idx})"
                )
                params.append(f"%{word}%")
                param_idx += 1
            conditions.append(f"({' AND '.join(word_conds)})")

    if tipe is not None:
        conditions.append(f"tipe = ${param_idx}")
        params.append(tipe)
        param_idx += 1

    # Filter by is_active (None = show all)
    if is_active is not None:
        conditions.append(f"is_active = ${param_idx}")
        params.append(is_active)
        param_idx += 1

    return " AND ".join(conditions), params, param_idx


@router.get("", response_model=CustomerListResponse)
async def list_customers(
    request: Request,
    skip: int = Query(0, ge=0, description="Offset for pagination"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    search: Optional[str] = Query(None, description="Search name, code, or contact"),
    tipe: Optional[str] = Query(None, description="Filter by customer type"),
    is_active: Optional[bool] = Query(
        None, description="Filter by active status (null = all)"
    ),
    sort_by: Literal["name", "code", "created_at", "updated_at"] = Query(
        "created_at", description="Sort field"
    ),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort order"),
    with_totals: bool = Query(False, description="B1: sum_sisa (Σ piutang hasil filter) + urut nama, id"),
    aksi: Optional[Literal["lewat_jatuh_tempo", "punya_piutang"]] = Query(None, description="B1: saring aksi (kontak_daftar)"),
):
    """
    List customers with search, filtering, and pagination.

    **Search:** Matches nama, nomor_member, or telepon.
    B1 (4 Nov 2026): tanpa with_totals/aksi = perilaku lama (+ medan aditif); dengan salah satunya = urut nama, id, total/sum_sisa
    dari services/kontak_daftar (satu penentu dengan vendor).
    """
    # dipanggil langsung (Milkybook/tes) tanpa FastAPI: default Query(...) -> anggap tak dikirim
    with_totals = with_totals is True
    aksi = aksi if isinstance(aksi, str) else None
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            where_clause, params, param_idx = _syarat_pelanggan(ctx["tenant_id"], search, tipe, is_active)
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])

            # Validate sort field
            valid_sorts = {
                "name": "nama",
                "code": "nomor_member",
                "created_at": "created_at",
                "updated_at": "updated_at",
            }
            sort_field = valid_sorts.get(sort_by, "nama")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            kolom = """id, nomor_member, nama, company_name, display_name, tipe, telepon, email, alamat, city,
                       points, total_transaksi, total_nilai, is_active, created_at,
                       phone2, community, nitku, jenis_id, negara, nomor_dokumen, """ + KOLOM_DH_PELANGGAN
            sum_sisa = None
            if with_totals or aksi:  # B1: filter aksi + urut nama, id + total/sum_sisa dari penentu bersama
                h = await KD.halaman(conn, ctx["tenant_id"], "customer", "customers", where_clause, params, param_idx, hari_ini,
                                     skip=skip, limit=limit, aksi=aksi, with_totals=with_totals)
                total, sum_sisa = h["total"], h.get("sum_sisa")
                urut = {str(i): n for n, i in enumerate(h["ids"])}
                rows = sorted(await conn.fetch(f"SELECT {kolom} FROM customers WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
                                               ctx["tenant_id"], h["ids"]), key=lambda r: urut[str(r["id"])])
            else:
                # Get total count
                count_query = f"SELECT COUNT(*) FROM customers WHERE {where_clause}"
                total = await conn.fetchval(count_query, *params)

                # Get items
                query = f"""
                    SELECT {kolom}
                    FROM customers
                    WHERE {where_clause}
                    ORDER BY {sort_field} {sort_dir}
                    LIMIT ${param_idx} OFFSET ${param_idx + 1}
                """
                params.extend([limit, skip])

                rows = await conn.fetch(query, *params)

            # B1: saldo / lewat tempo dari JURNAL lewat kontak_daftar (satu penentu dengan vendor; dulu int() memotong sen)
            customer_ids = [str(row["id"]) for row in rows]
            fakta = await KD.fakta_kontak(conn, ctx["tenant_id"], "customer", customer_ids, hari_ini)

            # Q-015: ringkasan SO per pelanggan (jumlah pesanan non-draf non-batal, SO terakhir, DP% terakhir)
            # — SATU kueri untuk seluruh halaman, berpagar tenant (services/pelanggan_ringkas_so.py).
            ringkas_so = await ringkas_so_pelanggan(conn, ctx["tenant_id"], customer_ids)
            # 26 Sep 2026: penjualan per pelanggan TURUNAN JURNAL (services/pelanggan_penjualan) — cache kolom
            # total_nilai/total_transaksi mati (0 di semua tenant) sehingga total_value/total_transactions -> null.
            penjualan = await penjualan_pelanggan(conn, ctx["tenant_id"], customer_ids)

            items = [
                {
                    "id": str(row["id"]),
                    "code": row["nomor_member"],
                    "name": row["nama"],
                    "company_name": row["company_name"],
                    "display_name": row["display_name"],
                    "type": row["tipe"],
                    "phone": row["telepon"],
                    "phone2": row["phone2"],
                    "email": row["email"],
                    "community": row["community"],
                    "address": row["alamat"],
                    "nitku": row["nitku"],
                    "jenis_id": row["jenis_id"],
                    "negara": row["negara"],
                    "nomor_dokumen": row["nomor_dokumen"],
                    **medan_dh_pelanggan(row),  # BUG-341
                    "points": row["points"],
                    "total_transactions": None,  # cache mati (26 Sep 2026) -> pakai jumlah_faktur
                    "total_value": None,  # cache mati (26 Sep 2026) -> pakai total_penjualan
                    **penjualan.get(str(row["id"]), KOSONG_PENJUALAN),
                    "outstanding_balance": KD.medan_baris("customer", row, fakta)["saldo"],
                    **KD.medan_baris("customer", row, fakta),
                    **ringkas_so.get(str(row["id"]), KOSONG_RINGKAS_SO),
                    "is_active": row["is_active"],
                    "created_at": row["created_at"].isoformat()
                    if row["created_at"]
                    else None,
                }
                for row in rows
            ]

            out = {"items": items, "total": total, "has_more": (skip + limit) < total}
            if with_totals:
                out["sum_sisa"] = sum_sisa
            return out

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing customers: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list customers")


# =============================================================================
# =============================================================================


@router.get("/summary")
async def customers_summary(request: Request, search: Optional[str] = Query(None), tipe: Optional[str] = Query(None),
                            is_active: Optional[bool] = Query(None)):
    """B1: ringkasan daftar pelanggan -- predikat SAMA dengan GET /customers (_syarat_pelanggan + kontak_daftar). Didaftarkan SEBELUM
    /{customer_id} (dulu tertangkap -> 422)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        where, params, idx = _syarat_pelanggan(ctx["tenant_id"], search, tipe, is_active)
        data = await KD.ringkasan(conn, ctx["tenant_id"], "customer", "customers", where, params, idx,
                                  await tanggal_dokumen(conn, ctx["tenant_id"]))
    return {"success": True, "data": data}


# BUG-028 (5 Nov 2026): dulu kode TERBARU + 1 -> kode terbaru tak berpola ("TOKO-A") jatuh ke "C0001" walau C0001 dipakai (409).
# Kini: awalan = awalan kode berpola TERBARU (bawaan "C"); angka = MAX seri awalan itu + 1, termasuk pelanggan terhapus (tak dipakai ulang).
SQL_KODE_BERPOLA = """
    SELECT m[1] AS awalan, m[2] AS angka, created_at
    FROM (SELECT regexp_match(nomor_member, '^([A-Z]*)([0-9]+)$') AS m, created_at
          FROM customers WHERE tenant_id = $1 AND nomor_member IS NOT NULL) t
    WHERE m IS NOT NULL
"""


def kode_berikut(baris) -> str:
    """baris = [{awalan, angka, created_at}] kode berpola tenant -> kode berikut (C%04d bila belum ada)."""
    if not baris:
        return "C0001"
    mentah = max(baris, key=lambda r: r["created_at"])["awalan"]
    awalan = mentah or "C"
    n = max(int(r["angka"]) for r in baris if r["awalan"] in (mentah, awalan))
    return f"{awalan}{n + 1:04d}"


@router.get("/next-code")
async def get_next_customer_code(request: Request):
    """Get the next available customer code for auto-generation."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            baris = await conn.fetch(SQL_KODE_BERPOLA, ctx["tenant_id"])
            return {"success": True, "next_code": kode_berikut(baris)}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting next customer code: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get next code")


# GET CUSTOMER DETAIL
# =============================================================================
# Jejak transaksi yang menolak hapus pelanggan -- SATU daftar untuk DELETE (smart_delete) dan aksi detail B2 (cek_jejak)
JEJAK_PELANGGAN = [  # lengkap = SEMUA tabel ber-FK NO ACTION ke tabel ini (+ dokumen tanpa FK); diukur pg_constraint 9 Nov 2026 -- yang
    # terlewat dulu membuat DELETE 500 (FK) atau meninggalkan dokumen yatim. Penjaga: test_kontak_aksi_pratinjau.test_jejak_hapus_lengkap
        (
            "sales_invoices",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang sudah memiliki transaksi. Nonaktifkan saja.",
        ),
        (
            "receive_payments",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang sudah memiliki transaksi pembayaran.",
        ),
        (
            "accounts_receivable",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki catatan piutang. Nonaktifkan saja.",
            "",
        ),
        (
            "credit_notes",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki nota kredit. Nonaktifkan saja.",
        ),
        (
            "customer_deposits",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki deposit. Nonaktifkan saja.",
        ),
        (
            "sales_orders",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki pesanan penjualan. Nonaktifkan saja.",
        ),
        (
            "quotes",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki penawaran. Nonaktifkan saja.",
        ),
        (
            "proformas",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki proforma. Nonaktifkan saja.",
        ),
        (
            "sales_receipts",
            "customer_id",
            "Tidak bisa menghapus pelanggan yang memiliki kwitansi penjualan. Nonaktifkan saja.",
        ),
    ]


async def saldo_awal_pelanggan(conn, tid: str, customer_id) -> Optional[str]:
    """Nomor saldo awal pelanggan yang masih berlaku (faktur pembuka tak-void, atau jurnal OPENING lama belum dibalik); None = belum ada.
    SATU pemeriksa untuk POST /opening-balance dan aksi detail B2 (saldo_awal boleh / alasan)."""
    ada = await conn.fetchval(
        "SELECT invoice_number FROM sales_invoices WHERE tenant_id = $1 AND customer_id = $2::uuid AND is_opening_balance AND status <> 'void'",
        tid, str(customer_id))
    return ada or await conn.fetchval(  # jurnal lepas OPENING lama (tak masuk sub-ledger piutang) yang belum dibalik
        """SELECT journal_number FROM journal_entries WHERE tenant_id = $1 AND source_type = 'OPENING' AND source_id = $2::uuid
           AND status = 'POSTED' AND reversed_by_id IS NULL AND reversal_of_id IS NULL""", tid, str(customer_id))


@router.get("/{customer_id}", response_model=CustomerDetailResponse)
async def get_customer(request: Request, customer_id: str):
    """Get detailed information for a single customer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            query = """
                SELECT id, nomor_member, nama, company_name, display_name, tipe, telepon, email, alamat,
                       points, points_per_50k, total_transaksi, total_nilai,
                       last_transaction_at, created_at, updated_at,
                       default_currency_id, is_active,
                       contact_person, city, province, postal_code,
                       tax_id, payment_terms_days, credit_limit, notes,
                       mobile_phone, website, company_name, display_name,
                       customer_type, is_pkp, nik, currency,
                       ar_opening_balance, opening_balance_date, opening_balance_notes,
                       phone2, community, nitku, jenis_id, negara, nomor_dokumen, price_list_id,
                       (SELECT pl.name FROM price_lists pl WHERE pl.id = customers.price_list_id) AS price_list_name,
                       category_id, (SELECT k.name FROM customer_categories k WHERE k.id = customers.category_id AND k.tenant_id = customers.tenant_id) AS category_name
                FROM customers
                WHERE id = $1 AND tenant_id = $2
            """
            row = await conn.fetchrow(query, customer_id, ctx["tenant_id"])

            if not row:
                raise HTTPException(status_code=404, detail="Customer not found")

            # Check if customer has any transactions
            has_tx = await conn.fetchval(
                """
                SELECT EXISTS(
                    SELECT 1 FROM sales_invoices WHERE tenant_id = $1 AND customer_id = $2
                    UNION ALL
                    SELECT 1 FROM receive_payments WHERE tenant_id = $1 AND customer_id = $2
                )
            """,
                ctx["tenant_id"],
                customer_id,
            )

            # B2 (4 Nov 2026): total penjualan TURUNAN JURNAL (pelanggan_penjualan) -- SUM(sales_invoices.total_amount) DIHAPUS (total_value
            # lama kini = total_penjualan jurnal); saldo / lewat tempo = kontak_daftar (satu penentu dengan daftar); uang muka = sisa
            # jurnal deposit (compute_deposit_remaining_many)
            _penjualan = (await penjualan_pelanggan(conn, ctx["tenant_id"], [customer_id]))[str(customer_id)]
            _hari = await tanggal_dokumen(conn, ctx["tenant_id"])
            _fakta = await KD.fakta_kontak(conn, ctx["tenant_id"], "customer", [str(row["id"])], _hari)
            _medan = KD.medan_baris("customer", row, _fakta)
            from .customer_deposits import compute_deposit_remaining_many
            _dp_ids = [r["id"] for r in await conn.fetch(
                """SELECT id FROM customer_deposits WHERE tenant_id = $1 AND customer_id = $2 AND status IN ('posted', 'partial')""",
                ctx["tenant_id"], str(row["id"]))]
            _uang_muka = sum((await compute_deposit_remaining_many(conn, ctx["tenant_id"], _dp_ids)).values(), Decimal("0"))
            from ..services.smart_delete import cek_jejak
            _aksi = KDT.aksi_detail(row["is_active"], await cek_jejak(conn, str(row["id"]), row["nama"], JEJAK_PELANGGAN),
                                    await saldo_awal_pelanggan(conn, ctx["tenant_id"], row["id"]))
            # F3: sumber termin menurut aturan YANG SAMA dengan pembuat faktur (termin_bayar)
            _, _termin_sumber = await termin_hari(conn, ctx["tenant_id"], None, customer_id)
            # V428: alamat aktif (bawaan dulu); medan datar di bawah = cermin bawaan tagih
            _alamat_daftar = await _alamat.daftar(conn, ctx["tenant_id"], row["id"])

            _hasil = {
                "success": True,
                "data": {
                    "id": str(row["id"]),
                    "code": row["nomor_member"],
                    "name": row["nama"],
                    "company_name": row["company_name"],
                    "display_name": row["display_name"],
                    # Contact
                    "contact_person": row["contact_person"],
                    "phone": row["telepon"],
                    "mobile_phone": row["mobile_phone"],
                    "phone2": row["phone2"],
                    "email": row["email"],
                    "website": row["website"],
                    "community": row["community"],
                    # Address
                    "address": row["alamat"],
                    "city": row["city"],
                    "province": row["province"],
                    "postal_code": row["postal_code"],
                    "addresses": _alamat_daftar,
                    "default_billing_address_id": next((a["id"] for a in _alamat_daftar if a["is_default_billing"]), None),
                    "default_shipping_address_id": next((a["id"] for a in _alamat_daftar if a["is_default_shipping"]), None),
                    # Tax info
                    "tax_id": row["tax_id"],
                    "nik": row["nik"],
                    "is_pkp": row["is_pkp"] or False,
                    "customer_type": row["customer_type"],
                    "nitku": row["nitku"],
                    "jenis_id": row["jenis_id"],
                    "negara": row["negara"],
                    "nomor_dokumen": row["nomor_dokumen"],
                    # Financial
                    "currency": row["currency"] or "IDR",
                    "payment_terms_days": row["payment_terms_days"] or 0,
                    "payment_terms_source": _termin_sumber,
                    "credit_limit": row["credit_limit"],
                    **medan_dh_pelanggan(row),  # NULL = daftar bawaan (BUG-341: satu bentuk dgn daftar)
                    # Opening balance
                    "ar_opening_balance": row["ar_opening_balance"] or 0,
                    "opening_balance_date": row["opening_balance_date"].isoformat()
                    if row["opening_balance_date"]
                    else None,
                    "opening_balance_notes": row["opening_balance_notes"],
                    # Statistics (live query values, fallback to cached)
                    "points": row["points"],
                    "points_per_50k": row["points_per_50k"],
                    "total_transactions": _penjualan["jumlah_faktur"],  # B2: dari jurnal (pelanggan_penjualan)
                    "total_value": _penjualan["total_penjualan"],
                    **_penjualan,
                    "jumlah_dokumen": _penjualan["jumlah_faktur"],
                    "outstanding_balance": _medan["saldo"],
                    "saldo": _medan["saldo"],
                    "lewat_tempo_nilai": _medan["lewat_tempo_nilai"],
                    "lewat_tempo_jumlah": _medan["lewat_tempo_jumlah"],
                    "uang_muka": KD.uang_json(_uang_muka),
                    "kontak_teks": _medan["kontak_teks"],
                    "identitas_text": KD.identitas_text("customer", row),  # MASTER 9 Nov: satu baris identitas detail
                    "status_text": _medan["status_text"],
                    "tipe_text": KDT.tipe_text(row["customer_type"]),
                    "termin_text": KDT.termin_text(row["payment_terms_days"]),
                    "aksi": _aksi,
                    "aksi_tersedia": KDT.aksi_tersedia(_aksi),
                    "last_transaction_at": _penjualan["last_invoice_date"],
                    # Metadata
                    "has_transactions": bool(has_tx),
                    "default_currency_id": str(row["default_currency_id"])
                    if row["default_currency_id"]
                    else None,
                    "is_active": row["is_active"],
                    "notes": row["notes"],
                    "created_at": row["created_at"].isoformat()
                    if row["created_at"]
                    else None,
                    "updated_at": row["updated_at"].isoformat()
                    if row["updated_at"]
                    else None,
                },
            }
            # K2b: agregat dokumen hanya untuk yang boleh BACA modulnya (pola omitted B4; medan null, bukan 0 palsu)
            from ..services.dashboard_izin import boleh_baca
            await KDT.saring_agregat("customer", _hasil["data"], lambda m: boleh_baca(request, m))
            return _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting customer {customer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get customer")


# =============================================================================
# RENAME IMPACT (25 Sep 2026)
# =============================================================================
# Kasus pemilik SO-2609-0013: pelanggan di-rename 2 hari sesudah dokumen terbit
# -> dokumen tetap mencetak nama LAMA (customer_name = snapshot; PATCH
# /api/customers/{id} tak menyebarkan nama, dan memang tak boleh mengubah
# dokumen terbit). FE butuh angka untuk memperingatkan SEBELUM menyimpan nama
# baru. Daftar tabel = dokumen ber-snapshot `customer_name` yang merujuk
# customer_id (diukur information_schema 25 Sep; accounts_receivable turunan
# faktur -> tak dihitung dua kali).
PENANDA_RENAME_IMPACT = "rename-impact-jumlah-dokumen"
RENAME_TABEL = KDT.GANTI_NAMA["customer"]["dok"]  # satu daftar dengan penentu (kontak_detail.dampak_ganti_nama)


@router.get("/{customer_id}/rename-impact")
async def get_customer_rename_impact(request: Request, customer_id: UUID):
    """Jumlah dokumen yang menyimpan nama pelanggan ini sebagai snapshot.

    `per_jenis[k].total` = semua dokumen (termasuk draf/void: semuanya tetap
    mencetak nama yang tersimpan); `per_jenis[k].nama_berbeda` = yang namanya
    SUDAH berbeda dari nama sekarang (sisa rename sebelumnya). Hanya baca.
    """
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tenant_id)
            data = await KDT.dampak_ganti_nama(conn, tenant_id, "customer", customer_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {"success": True, "data": data}


# =============================================================================
# GET CUSTOMER BALANCE (AR Balance)
# =============================================================================
@router.get("/{customer_id}/price-history")
async def get_customer_price_history(
    request: Request,
    customer_id: UUID,
    item_id: UUID = Query(..., description="Barang"),
    unit: Optional[str] = Query(None, description="Satuan tujuan: harga + qty dikonversi di server; kosong = satuan asli baris"),
    limit: int = Query(10, ge=1, le=50),
    exclude_doc_id: Optional[UUID] = Query(None, description="Saat UBAH dokumen: jangan tampilkan dokumennya sendiri"),
):
    """BUG-257: histori harga jual barang itu ke pelanggan ini (faktur terposting non-void), terbaru dulu. Hanya baca (izin baca faktur)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            ada = await conn.fetchval("SELECT 1 FROM customers WHERE id = $1 AND tenant_id = $2", str(customer_id), ctx["tenant_id"])
            if not ada:
                raise HTTPException(status_code=404, detail="Pelanggan tidak ditemukan")
            brg = await conn.fetchval("SELECT 1 FROM products WHERE id = $1 AND tenant_id = $2 AND deleted_at IS NULL", str(item_id), ctx["tenant_id"])
            if not brg:
                raise HTTPException(status_code=404, detail="Barang tidak ditemukan")
            return {"success": True, "data": await histori_harga.riwayat(conn, ctx["tenant_id"], customer_id, item_id, unit, limit, exclude_doc_id)}
    except (HTTPException, GalatBerkode):
        raise
    except Exception as e:
        logger.error(f"Error price history: {e}")
        raise HTTPException(status_code=500, detail="Gagal memuat riwayat harga")


async def _urai_dh_massal(conn, tid: str, body: dict) -> tuple:
    """BUG-255: badan -> (rencana, target). Tepat satu dari customer_ids / saringan; price_list_id WAJIB ada (null = daftar bawaan). Penentu SATU pratinjau == tulis."""
    b = body or {}
    if "price_list_id" not in b:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "price_list_id wajib (null = daftar bawaan).", "field": "price_list_id"})
    ada_ids, ada_sar = isinstance(b.get("customer_ids"), list), isinstance(b.get("saringan"), dict)
    if ada_ids == ada_sar:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "Isi tepat satu: customer_ids atau saringan.", "field": "customer_ids"})
    tujuan = b["price_list_id"]
    try:
        tujuan = str(UUID(str(tujuan))) if tujuan else None
    except ValueError:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "price_list_id tidak sah.", "field": "price_list_id"})
    if ada_ids:
        try:
            ids = list(dict.fromkeys(str(UUID(str(x))) for x in b["customer_ids"]))
        except ValueError:
            raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "customer_ids berisi id tak sah.", "field": "customer_ids"})
        diminta = len(ids)
    else:
        sar = b["saringan"]
        sekarang = sar.get("price_list_id_sekarang")
        where, params, idx = _syarat_pelanggan(tid, sar.get("search"), sar.get("tipe"), sar.get("is_active", True))
        if sekarang == "bawaan":
            where += " AND price_list_id IS NULL"
        elif sekarang:
            try:
                params.append(str(UUID(str(sekarang))))
            except ValueError:
                raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "price_list_id_sekarang tidak sah.", "field": "saringan"})
            where += f" AND price_list_id = ${idx}::uuid"
        ids = [str(r["id"]) for r in await conn.fetch(f"SELECT id FROM customers WHERE {where} ORDER BY lower(nama), id LIMIT {DHM.BATAS_SARINGAN + 1}", *params)]
        diminta = len(ids)
    target = await DHM.ukur_target(conn, tid, tujuan)
    rows = await DHM.ukur_pelanggan(conn, tid, ids[: (DHM.BATAS_SARINGAN if ada_sar else DHM.BATAS_ID)])
    return DHM.rencana(target, tujuan is not None, rows, diminta, ada_sar), target


@router.post("/bulk/price-list/preview")
async def preview_dh_massal(request: Request, body: dict):
    """BUG-255: pratinjau pasang daftar harga ke banyak pelanggan (READ ONLY): ringkas, daftar lama->baru, contoh baris, payload (id terurai). Penentu SAMA dgn tulis."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            r, _ = await _urai_dh_massal(conn, ctx["tenant_id"], body)
        finally:
            await tr.rollback()
    r.pop("_semua", None)
    return {"success": True, "data": r}


@router.post("/bulk/price-list")
async def pasang_dh_massal(request: Request, body: dict, response: Response = None):
    """BUG-255: pasang daftar harga ke banyak pelanggan, ATOMIK (satu transaksi + kunci advisory, satu UPDATE). Badan = payload pratinjau (customer_ids) atau saringan.
    X-Idempotency-Key opsional (kunci sama + isi beda = 409). Blok -> 422 BULK_DITOLAK, nol tulis. Aktivitas per pelanggan + satu audit."""
    from ..services import idem_buat
    ctx = get_user_context(request)
    user_id, user_name = _pelaku(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            kp, sd, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "CUSTOMER_DH_BULK", "batch", lambda: body, response)
            if lama is not None:
                return lama
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CUSTOMER_DH_BULK:{ctx['tenant_id']}")
            r, _ = await _urai_dh_massal(conn, ctx["tenant_id"], body)      # validasi ULANG di bawah kunci (penentu sama dgn pratinjau)
            if not r["ok"]:
                raise HTTPException(status_code=422, detail={"code": "BULK_DITOLAK", "message": "Pemasangan daftar harga ditolak; tidak ada pelanggan yang diubah.", "blocks": r["blocks"]})
            hasil = await DHM.tulis(conn, {**ctx, "user_id": user_id}, r, user_name)
            resp = {"success": True, "message": f"Daftar harga '{hasil['target']['nama']}' dipasang ke {hasil['jumlah_berubah']} pelanggan.", "data": {**hasil, "peringatan": r["peringatan"]}}
            return await idem_buat.simpan(conn, ctx, kp, sd, "CUSTOMER_DH_BULK", resp, None)


@router.get("/{customer_id}/balance", response_model=CustomerBalanceResponse)
async def get_customer_balance(request: Request, customer_id: str):
    """
    Get customer's accounts receivable balance.

    Returns the total outstanding balance from unpaid invoices.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Check if customer exists
            customer = await conn.fetchrow(
                "SELECT id, nama FROM customers WHERE id = $1 AND tenant_id = $2",
                customer_id,
                ctx["tenant_id"],
            )
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")

            # Phase 3: AR balance from compute_customer_ar() DB function (Law 16)
            balance_query = """
                SELECT
                    COALESCE(SUM(outstanding), 0) as total_balance,
                    COUNT(*) FILTER (WHERE invoice_status IN ('posted', 'OPEN')) as open_count,
                    COUNT(*) FILTER (WHERE invoice_status IN ('partial', 'PARTIAL')) as partial_count,
                    COUNT(*) FILTER (WHERE due_date < $3::date AND outstanding > 0) as overdue_count
                FROM compute_customer_ar($1, $2)
                WHERE outstanding > 0
            """
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            balance = await conn.fetchrow(
                balance_query, ctx["tenant_id"], customer_id, hari_ini
            )

            return {
                "success": True,
                "data": {
                    "customer_id": str(customer_id),
                    "customer_name": customer["nama"],
                    "total_balance": int(balance["total_balance"] or 0),
                    "open_invoices": balance["open_count"] or 0,
                    "partial_invoices": balance["partial_count"] or 0,
                    "overdue_invoices": balance["overdue_count"] or 0,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting customer balance {customer_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get customer balance")


# =============================================================================
# CREATE CUSTOMER
# =============================================================================
# ---- AS-G14 (Milkybook T0, 24 Okt 2026): penentu BUAT pelanggan SATU untuk pratinjau dan tulis (pratinjau == tulis) ----
PESAN_SALDO_AWAL_SAAT_BUAT = ("Saldo awal piutang tidak bisa diisi saat membuat pelanggan. "
                              "Simpan pelanggan dulu, lalu isi lewat Saldo awal di halaman pelanggan.")
KODE_SALDO_AWAL_SAAT_BUAT = "SALDO_AWAL_SAAT_BUAT"


async def _siapkan_buat_pelanggan(conn, tenant_id: str, body: CreateCustomerRequest):
    """Aturan buat pelanggan (baca saja; galat = HTTPException SAMA dengan sebelum refaktor). -> tanggal saldo awal (date|None).
    Audit F1 (10 Okt 2026, Law 1/16): angka piutang awal HANYA lewat POST /customers/{id}/opening-balance (jurnal Dr Piutang /
    Cr Modal Saldo Awal); 10 Okt (B2): nama aktif persis sama / kode belum-dihapus -> 409 {code, message}."""
    if (body.ar_opening_balance or 0) > 0:
        raise HTTPException(status_code=422, detail=PESAN_SALDO_AWAL_SAAT_BUAT)
    await tolak_nama_dipakai(conn, tenant_id, body.name)
    await tolak_nomor_dipakai(conn, tenant_id, body.code)
    if body.opening_balance_date:
        try:
            from datetime import datetime
            return datetime.strptime(body.opening_balance_date, "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid opening_balance_date format. Use YYYY-MM-DD")
    return None


def blok_dari_galat(e: HTTPException) -> dict:
    """HTTPException penentu -> blok pratinjau {code, message, field?, id?}: kode BE yang ada (satu kosakata dengan galat tulis)."""
    d = e.detail
    if isinstance(e, GalatBerkode):  # VENDOR-DUPLIKAT: kode di atribut, detail = kalimat
        return {"code": e.code, "message": str(d), **({"field": e.field} if e.field else {})}
    if isinstance(d, dict):
        b = {"code": d.get("code") or f"HTTP_{e.status_code}", "message": d.get("message") or str(d)}
        for k in ("field", "id"):
            if d.get(k) is not None:
                b[k] = str(d[k])
        return b
    if d == PESAN_SALDO_AWAL_SAAT_BUAT:
        return {"code": KODE_SALDO_AWAL_SAAT_BUAT, "message": d, "field": "ar_opening_balance"}
    return {"code": f"HTTP_{e.status_code}", "message": str(d)}


def blok_validasi(err) -> list:
    """pydantic ValidationError -> blok DATA_TIDAK_SAH per medan (pratinjau 200; tulis tetap 422). Kalimat Indonesia = T-G5 galat_validasi."""
    from ..services.galat_validasi import kalimat
    return [{"code": "DATA_TIDAK_SAH", "message": kalimat(x),
             "field": ".".join(str(p) for p in x.get("loc", ()) if p != "body")} for x in err.errors()]


@router.post("/preview")
async def preview_create_customer(request: Request, body: dict):
    """Pratinjau BUAT pelanggan (AS-G14): penentu SAMA dengan POST /customers (_siapkan_buat_pelanggan), transaksi READ ONLY,
    nol tulis. 200 {success, data:{ok, blocks[{code,message,field?,id?}], rencana{...}, payload}}. Badan = badan POST byte-identik;
    galat skema -> blok DATA_TIDAK_SAH (bukan 422) supaya agen tak buntu."""
    from pydantic import ValidationError
    ctx = get_user_context(request)
    payload = dict(body or {})
    try:
        cb = CreateCustomerRequest.model_validate(payload)
    except ValidationError as e:
        return {"success": True, "data": {"ok": False, "blocks": blok_validasi(e), "rencana": None, "payload": payload}}
    bloks = []
    pool = await get_pool()
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            try:
                await _siapkan_buat_pelanggan(conn, ctx["tenant_id"], cb)
            except HTTPException as e:
                bloks.append(blok_dari_galat(e))
        finally:
            await tr.rollback()
    rencana = {"name": cb.name, "code": cb.code, "customer_type": getattr(cb, "customer_type", None),
               "payment_terms_days": getattr(cb, "payment_terms_days", None), "efek": []}  # nol jurnal: saldo awal lewat rute terpisah
    return {"success": True, "data": {"ok": not bloks, "blocks": bloks, "rencana": rencana, "payload": payload}}


@router.post("", response_model=CustomerResponse, status_code=201)
async def create_customer(request: Request, body: CreateCustomerRequest, response: Response = None):
    """
    Create a new customer.

    **Constraints:**
    - Customer name must be unique within tenant
    - Customer code (if provided) must be unique within tenant
    """
    try:
        ctx = get_user_context(request)
        from ..services import idem_buat
        _kunci = idem_buat.kunci_dari(request)  # AS-G14: X-Idempotency-Key opsional (pola QUOTE_CREATE)
        if (body.ar_opening_balance or 0) > 0:  # tanpa koneksi bila badan sudah pasti ditolak (galat SAMA dgn penentu)
            raise HTTPException(status_code=422, detail=PESAN_SALDO_AWAL_SAAT_BUAT)
        pool = await get_pool()

        async with pool.acquire() as conn, conn.transaction():
            _kp, _sd, _lama = await idem_buat.mulai(conn, ctx, _kunci, "CUSTOMER_CREATE", body, "customers", "customer", response)
            if _lama is not None:
                return _lama
            new_id = await tulis_pelanggan_baru(conn, ctx, body, *_pelaku(request))
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "CUSTOMER_CREATE", {
                "success": True,
                "message": "Customer created successfully",
                "data": {"id": str(new_id), "name": body.name, "code": body.code},
            }, new_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating customer: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create customer")


def _pelaku(request) -> tuple:
    """(user_id, user_name) pencatat aktivitas dari token (bentuk lama create_customer)."""
    if not hasattr(request.state, "user"):
        return None, None
    u = request.state.user
    return u.get("user_id"), u.get("username") or u.get("email")


async def pastikan_daftar_harga(conn, tid: str, price_list_id) -> None:
    """DAFTAR-HARGA: daftar harga pelanggan wajib milik usaha ini dan aktif (None = daftar bawaan). SATU pemeriksa buat + ubah."""
    if price_list_id is not None and not await conn.fetchval(
            "SELECT 1 FROM price_lists WHERE id = $1 AND tenant_id = $2 AND is_active", price_list_id, tid):
        raise HTTPException(status_code=400, detail="Daftar harga tidak ditemukan di usaha ini.")


async def tulis_pelanggan_baru(conn, ctx: dict, body: CreateCustomerRequest, user_id, user_name) -> str:
    """Tulis SATU pelanggan di transaksi PEMANGGIL (POST /customers dan Milkybook v2 buat atomik, 1 Nov 2026): penentu
    _siapkan_buat_pelanggan + INSERT + aktivitas + alamat V428. -> id baru (str)."""
    opening_date = await _siapkan_buat_pelanggan(conn, ctx["tenant_id"], body)
    await pastikan_daftar_harga(conn, ctx["tenant_id"], body.price_list_id)
    await KP.pastikan_kategori(conn, ctx["tenant_id"], body.category_id)  # BUG-338A

    # Generate UUID for customer ID
    import uuid as uuid_mod

    new_id = str(uuid_mod.uuid4())

    async with conn.transaction():
        # Insert customer with ALL fields
        await conn.execute(
            """
            INSERT INTO customers (
            id, tenant_id, nomor_member, nama, telepon, email, alamat,
            contact_person, city, province, postal_code,
            tax_id, payment_terms_days, credit_limit, notes,
            mobile_phone, website, company_name, display_name,
            customer_type, is_pkp, nik, currency,
            ar_opening_balance, opening_balance_date, opening_balance_notes,
            created_by, phone2, community,
            nitku, jenis_id, negara, nomor_dokumen, price_list_id, category_id
        ) VALUES (
            $1, $2, $3, $4, $5, $6, $7,
            $8, $9, $10, $11,
            $12, $13, $14, $15,
            $16, $17, $18, $19,
            $20, $21, $22, $23,
            $24, $25, $26,
            $27, $28, $29,
            $30, $31, $32, $33, $34, $35
        )
    """,
            new_id,  # $1  id
            ctx["tenant_id"],  # $2  tenant_id
            body.code,  # $3  nomor_member
            body.name,  # $4  nama
            body.phone,  # $5  telepon
            body.email,  # $6  email
            body.address,  # $7  alamat
            body.contact_person,  # $8  contact_person
            body.city,  # $9  city
            body.province,  # $10 province
            body.postal_code,  # $11 postal_code
            body.tax_id,  # $12 tax_id
            body.payment_terms_days,  # $13 payment_terms_days
            body.credit_limit,  # $14 credit_limit
            body.notes,  # $15 notes
            body.mobile_phone,  # $16 mobile_phone
            body.website,  # $17 website
            body.company_name,  # $18 company_name
            body.display_name
            or body.name,  # $19 display_name (default to name)
            body.customer_type or "BADAN",  # $20 customer_type
            body.is_pkp,  # $21 is_pkp
            body.nik,  # $22 nik
            body.currency or "IDR",  # $23 currency
            body.ar_opening_balance or 0,  # $24 ar_opening_balance
            opening_date,  # $25 opening_balance_date
            body.opening_balance_notes,  # $26 opening_balance_notes
            ctx["user_id"],  # $27 created_by
            body.phone2,  # $28 phone2
            body.community,  # $29 community
            body.nitku,  # $30 nitku (V420)
            body.jenis_id,  # $31 jenis_id
            body.negara,  # $32 negara
            body.nomor_dokumen,  # $33 nomor_dokumen
            body.price_list_id,  # $34 price_list_id (null = daftar bawaan)
            body.category_id,  # $35 category_id (BUG-338A; null = tanpa kategori)
        )

        # Log activity
        await conn.execute(
            """
            INSERT INTO customer_activities (customer_id, tenant_id, type, description, actor_id, actor_name)
            VALUES ($1, $2, 'created', 'Pelanggan dibuat', $3, $4)
        """,
            new_id,
            ctx["tenant_id"],
            user_id,
            user_name,
        )

        # V428: alamat datar -> bawaan tagih (+kirim); alamat kirim terpisah (opsional) -> bawaan kirim
        await _alamat.cermin_dari_datar(conn, ctx["tenant_id"], new_id, user_id)
        if body.shipping_address is not None:
            _kirim = body.shipping_address.model_dump(include=set(_alamat.MEDAN) & body.shipping_address.model_fields_set)
            if any(_alamat._isi(_kirim.get(k)) for k in _alamat.MEDAN_ISI):
                await _alamat.tambah(conn, ctx["tenant_id"], new_id, _kirim, kirim=True, oleh=user_id, nama=user_name)

        logger.info(f"Customer created: {new_id}, name={body.name}")
    return new_id


# PATCH pelanggan: nama medan skema -> kolom DB (selain ini nama sama) + label riwayat. SATU sumber untuk tulis, aktivitas, dan pratinjau ubah.
UBAH_KOLOM = {"name": "nama", "code": "nomor_member", "phone": "telepon", "address": "alamat"}
UBAH_LABEL = {
    "name": "Nama", "company_name": "Perusahaan", "phone": "Telepon", "email": "Email", "credit_limit": "Limit kredit",
    "payment_terms_days": "Termin pembayaran", "is_active": "Status aktif", "contact_person": "Kontak person", "city": "Kota",
    "province": "Provinsi", "postal_code": "Kode pos", "tax_id": "NPWP", "notes": "Catatan", "mobile_phone": "HP", "website": "Website",
    "display_name": "Nama tampilan", "customer_type": "Tipe pelanggan", "is_pkp": "PKP", "nik": "NIK", "nitku": "NITKU",
    "jenis_id": "Jenis ID", "negara": "Negara", "nomor_dokumen": "No. dokumen", "currency": "Mata uang", "address": "Alamat",
    "category_id": "Kategori pelanggan", "price_list_id": "Kategori harga",  # BUG-341b (MASTER 22 Nov): label Tinjau/riwayat; kunci medan tetap price_list_id; galat 400 "Daftar harga tidak ditemukan..." TIDAK berubah
}


async def _siapkan_ubah_pelanggan(conn, tid: str, customer_id, body: UpdateCustomerRequest) -> tuple:
    """Aturan PATCH pelanggan (BACA SAJA; galat = HTTPException yang sama dengan tulis). -> (baris sekarang, update_data siap tulis).
    Dipakai PATCH /{id} DAN POST /{id}/edit/preview -- pratinjau tak bisa berbeda dari simpan."""
    current = await conn.fetchrow(
        """SELECT id, nama, company_name, telepon, email, credit_limit, payment_terms_days,
                is_active, contact_person, city, province, postal_code,
                tax_id, notes, mobile_phone, website, display_name,
                customer_type, is_pkp, nik, currency, alamat,
                phone2, community, nitku, jenis_id, negara, nomor_dokumen,
                nomor_member, price_list_id, category_id, ar_opening_balance, opening_balance_date, opening_balance_notes
           FROM customers WHERE id = $1 AND tenant_id = $2""",  # SEMUA kolom yang bisa di-PATCH (perubahan[].lama terisi; tes)
        customer_id,
        tid,
    )
    if not current:
        raise HTTPException(status_code=404, detail="Customer not found")
    if body.name and body.name != current["nama"]:
        await tolak_nama_dipakai(conn, tid, body.name, kecuali_id=customer_id)
    # 10 Okt (B2): `code` -> nomor_member dulu ditulis TANPA cek; V402 kini menjaganya di DB
    await tolak_nomor_dipakai(conn, tid, body.code, kecuali_id=customer_id)
    # V420: Passport/Other wajib bernomor dokumen -- cek keadaan GABUNGAN (badan + DB), bukan badan saja
    if {"jenis_id", "nomor_dokumen"} & body.model_fields_set:
        tolak_identitas_pajak_tak_lengkap(
            body.jenis_id if "jenis_id" in body.model_fields_set else current["jenis_id"],
            body.nomor_dokumen if "nomor_dokumen" in body.model_fields_set else current["nomor_dokumen"],
        )
    update_data = body.model_dump(exclude_unset=True)
    # T13: saldo awal hanya lewat POST /opening-balance (berjurnal); sama = dibuang, beda = 409
    saring_saldo_awal(update_data, current, {"ar_opening_balance": "ar_opening_balance"},
                      {"opening_balance_date": "opening_balance_date"})
    if not update_data:
        return current, update_data
    # DAFTAR-HARGA: daftar harga wajib milik usaha ini dan aktif (null = kembali ke daftar bawaan tenant)
    await pastikan_daftar_harga(conn, tid, update_data.get("price_list_id"))
    await KP.pastikan_kategori(conn, tid, update_data.get("category_id"))  # BUG-338A (null = lepas kategori)
    if update_data.get("opening_balance_date"):
        try:
            from datetime import datetime
            update_data["opening_balance_date"] = datetime.strptime(update_data["opening_balance_date"], "%Y-%m-%d").date()
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid opening_balance_date format. Use YYYY-MM-DD")
    return current, update_data


def perubahan_pelanggan(current, update_data: dict) -> list:
    """[{field, label, lama, baru}] medan yang nilainya BERUBAH (aturan banding SAMA dengan riwayat per medan, KDT.teks_ubah)."""
    out = []
    for field, baru in update_data.items():
        kol = UBAH_KOLOM.get(field, field)
        lama = current.get(kol) if current else None
        if not KDT.nilai_sama(lama, baru):
            out.append({"field": field, "label": UBAH_LABEL.get(field, UBAH_LABEL.get(kol, field)), "lama": lama, "baru": baru})
    return out


@router.patch("/{customer_id}", response_model=CustomerResponse)
async def update_customer(
    request: Request, customer_id: str, body: UpdateCustomerRequest
):
    """
    Update an existing customer.

    Only provided fields will be updated (partial update).
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        # Optimistic concurrency (opt-in If-Match): reject a stale write.
        from ..services.optimistic_concurrency import assert_if_match_row
        await assert_if_match_row(request, "customers", customer_id)

        async with pool.acquire() as conn:
            current, update_data = await _siapkan_ubah_pelanggan(conn, ctx["tenant_id"], customer_id, body)
            if not update_data:
                return {
                    "success": True,
                    "message": "No changes provided",
                    "data": {"id": str(customer_id)},
                }

            updates = []
            params = []
            param_idx = 1

            for field, value in update_data.items():
                updates.append(f"{UBAH_KOLOM.get(field, field)} = ${param_idx}")
                params.append(value)
                param_idx += 1

            updates.append("updated_at = NOW()")
            params.extend([customer_id, ctx["tenant_id"]])

            query = f"""
                UPDATE customers
                SET {", ".join(updates)}
                WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
            """

            async with conn.transaction():
                await conn.execute(query, *params)
                # V428: medan alamat datar dikirim -> cermin ke baris bawaan tagih (transaksi yang SAMA)
                if {"address", "city", "province", "postal_code"} & set(update_data):
                    await _alamat.cermin_dari_datar(conn, ctx["tenant_id"], customer_id, ctx.get("user_id"))

                # Temuan C (TESTER 9 Nov): satu baris riwayat per medan, kalimat penentu bersama KDT.teks_ubah (seragam vendor);
                # nilai lama/baru di old_value/new_value (dulu satu baris "Pelanggan diperbarui" + details "Label: a -> b" mentah).
                perubahan = perubahan_pelanggan(current, update_data)
                if perubahan:
                    user_id = (
                        request.state.user.get("user_id")
                        if hasattr(request.state, "user")
                        else None
                    )
                    user_name = (
                        request.state.user.get("username")
                        or request.state.user.get("email")
                        if hasattr(request.state, "user")
                        else None
                    )

                    for x in perubahan:
                        await conn.execute(
                            """
                            INSERT INTO customer_activities
                            (customer_id, tenant_id, type, description, field_name, old_value, new_value, actor_id, actor_name)
                            VALUES ($1, $2, 'updated', $3, $4, $5, $6, $7, $8)
                        """,
                            customer_id,
                            ctx["tenant_id"],
                            KDT.teks_ubah(x["field"], x["label"], x["baru"]),
                            x["field"],
                            str(x["lama"]) if x["lama"] is not None else "-",
                            str(x["baru"]) if x["baru"] is not None else "-",
                            user_id,
                            user_name,
                        )

                logger.info(f"Customer updated: {customer_id}")

                return {
                    "success": True,
                    "message": "Customer updated successfully",
                    "data": {"id": str(customer_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating customer {customer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update customer")


async def _pratinjau_baca(conn, kerja):
    """Jalankan penentu di transaksi READ ONLY lalu rollback (nol tulis). -> daftar blok; 404 diteruskan (tak ada yang dipratinjau)."""
    bloks = []
    tr = conn.transaction(readonly=True)
    await tr.start()
    try:
        await kerja()
    except HTTPException as e:
        if e.status_code == 404:
            raise
        bloks.append(blok_dari_galat(e))
    finally:
        await tr.rollback()
    return bloks


@router.post("/{customer_id}/edit/preview")
async def preview_update_customer(request: Request, customer_id: UUID, body: dict):
    """Pratinjau UBAH pelanggan (K-B, 9 Nov 2026): penentu SAMA dengan PATCH /{id} (_siapkan_ubah_pelanggan; exclude_unset, null =
    kosongkan; If-Match opt-in), transaksi READ ONLY, nol tulis. 200 {ok, blocks[{code,message,field?}], perubahan[{field,label,lama,baru}],
    catatan[...], payload}. catatan = pesan rename-impact bila nama berubah (KDT.dampak_ganti_nama, satu penentu dengan /rename-impact)."""
    from pydantic import ValidationError
    from ..services.optimistic_concurrency import assert_if_match_row
    ctx = get_user_context(request)
    payload = dict(body or {})
    try:
        ub = UpdateCustomerRequest.model_validate(payload)
    except ValidationError as e:
        return {"success": True, "data": {"ok": False, "blocks": blok_validasi(e), "perubahan": [], "catatan": [], "payload": payload}}
    hasil = {}
    pool = await get_pool()
    async with pool.acquire() as conn:
        async def kerja():
            hasil["cur"], hasil["data"] = await _siapkan_ubah_pelanggan(conn, ctx["tenant_id"], customer_id, ub)
            await assert_if_match_row(request, "customers", customer_id)
        bloks = await _pratinjau_baca(conn, kerja)
        perubahan = [{**x, "lama": KDT.nilai_json(x["lama"]), "baru": KDT.nilai_json(x["baru"])}
                     for x in perubahan_pelanggan(hasil.get("cur"), hasil.get("data") or {})]
        catatan = []
        if any(x["field"] == "name" for x in perubahan):
            dampak = await KDT.dampak_ganti_nama(conn, ctx["tenant_id"], "customer", customer_id)
            if dampak and dampak["pesan"]:
                catatan.append(dampak["pesan"])
    return {"success": True, "data": {"ok": not bloks, "blocks": bloks, "perubahan": perubahan, "catatan": catatan, "payload": payload}}


@router.patch("/{customer_id}/status", response_model=CustomerResponse)
async def set_customer_status(request: Request, customer_id: UUID,
                              status: Literal["active", "inactive"] = Query(..., description="Status baru")):
    """Alias satu bentuk dengan PATCH /vendors/{id}/status (K, 9 Nov 2026): active = PATCH /reactivate, inactive = PATCH /{id}
    {is_active: false}. Nol logika tulis baru -- penulisnya tetap yang lama."""
    if status == "active":
        return await reactivate_customer(request, str(customer_id))
    return await update_customer(request, str(customer_id), UpdateCustomerRequest(is_active=False))


@router.post("/{customer_id}/status/preview")
async def preview_customer_status(request: Request, customer_id: UUID,
                                  status: Literal["active", "inactive"] = Query(..., description="Status baru")):
    """Pratinjau ubah status: aktifkan = _cek_aktifkan_pelanggan (penentu tulis yang SAMA); nonaktifkan tanpa syarat selain ada.
    200 {ok, blocks, rencana{is_active}}; 404 bila pelanggan tak ada."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async def kerja():
            if status == "active":
                await _cek_aktifkan_pelanggan(conn, ctx["tenant_id"], customer_id)
            elif not await conn.fetchval("SELECT 1 FROM customers WHERE id = $1 AND tenant_id = $2", customer_id, ctx["tenant_id"]):
                raise HTTPException(status_code=404, detail="Customer not found")
        bloks = await _pratinjau_baca(conn, kerja)
    return {"success": True, "data": {"ok": not bloks, "blocks": bloks, "rencana": {"is_active": status == "active"}}}


@router.post("/{customer_id}/delete/preview")
async def preview_delete_customer(request: Request, customer_id: UUID):
    """Pratinjau HAPUS: cek_jejak YANG SAMA dengan DELETE (smart_delete), nol tulis. 200 {ok, blocks, rencana{id, nama}}; 404."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await KDT.pratinjau_hapus(conn, ctx["tenant_id"], "customer", customer_id, JEJAK_PELANGGAN)
    if data is None:
        raise HTTPException(status_code=404, detail="Customer not found")
    return {"success": True, "data": data}


# DELETE CUSTOMER (Soft delete - block if customer has transaction history)
# =============================================================================
@router.delete("/{customer_id}", response_model=CustomerResponse)
async def delete_customer(request: Request, customer_id: str):
    """
    Delete a customer. Hard-deletes if no ledger/transaction footprint; else raises 400.
    Iron Law 12: Audit trail immutability preserved via footprint check.
    """
    from ..services.smart_delete import smart_delete

    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                result = await smart_delete(
                    conn,
                    tenant_id=ctx["tenant_id"],
                    entity_id=str(customer_id),
                    table="customers",
                    name_column="nama",
                    ledger_checks=JEJAK_PELANGGAN,
                    extra_exists_filter="",
                )
                return {
                    "success": True,
                    "message": result["message"],
                    "data": {"id": str(customer_id), "name": result["name"]},
                }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting customer {customer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete customer")


async def _cek_aktifkan_pelanggan(conn, tid: str, customer_id):
    """Aturan AKTIFKAN pelanggan (BACA SAJA). Dipakai PATCH /reactivate, PATCH /status?status=active, dan pratinjaunya. -> baris."""
    existing = await conn.fetchrow(
        "SELECT id, nama, nomor_member, is_active, deleted_at FROM customers WHERE id = $1 AND tenant_id = $2",
        customer_id,
        tid,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Customer not found")
    if existing["is_active"] and existing["deleted_at"] is None:
        raise HTTPException(status_code=400, detail="Pelanggan sudah aktif.")
    # 10 Okt (B2): kodenya mungkin sudah dipakai pelanggan lain sejak dihapus (V402 unik parsial)
    await tolak_nomor_dipakai(conn, tid, existing["nomor_member"], kecuali_id=customer_id)
    return existing


@router.patch("/{customer_id}/reactivate", response_model=CustomerResponse)
async def reactivate_customer(request: Request, customer_id: str):
    """
    Reactivate a soft-deleted customer.
    Restores is_active=true and clears deleted_at/deleted_by.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            existing = await _cek_aktifkan_pelanggan(conn, ctx["tenant_id"], customer_id)

            await conn.execute(
                """
                UPDATE customers
                SET is_active = true,
                    deleted_at = NULL,
                    deleted_by = NULL,
                    updated_at = NOW()
                WHERE id = $1 AND tenant_id = $2
                """,
                customer_id,
                ctx["tenant_id"],
            )

            # Log activity
            await conn.execute(
                """INSERT INTO customer_activities (tenant_id, customer_id, type, description, actor_id)
                VALUES ($1, $2, 'reactivated', $3, $4)""",
                ctx["tenant_id"],
                customer_id,
                f"Pelanggan {existing['nama']} diaktifkan kembali",
                str(ctx.get("user_id", "system")),
            )

            logger.info(
                f"Customer reactivated: {customer_id}, name={existing['nama']}, by={ctx.get('user_id', 'unknown')}"
            )

            return {
                "success": True,
                "message": "Pelanggan berhasil diaktifkan kembali",
                "data": {"id": str(customer_id), "name": existing["nama"]},
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error reactivating customer {customer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to reactivate customer")


# =============================================================================
# CUSTOMER OPEN INVOICES (for receive payments)
# =============================================================================


@router.get("/{customer_id}/open-invoices")
async def get_customer_open_invoices(
    request: Request,
    customer_id: str,  # customers.id = UUID ([SQL] 2026-08-09). Tipe str di
    # signature dipertahankan agar tak memaksa cast di pemanggil; validasi bentuk
    # ada di lapisan endpoint. varchar HANYA di credit_notes/customer_deposits.
):
    """
    Get open (unpaid/partially paid) invoices for a customer.
    Used by receive payments to select invoices for allocation.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])

            # Phase 3: Open invoices from compute_customer_ar() DB function (Law 16)
            rows = await conn.fetch(
                """
                SELECT
                    invoice_id as id, invoice_number, invoice_date, due_date,
                    invoice_total as total_amount,
                    outstanding as remaining_amount,
                    CASE WHEN due_date < $3::date THEN true ELSE false END as is_overdue,
                    GREATEST(0, $3::date - due_date) as overdue_days
                FROM compute_customer_ar($1, $2)
                WHERE outstanding > 0 AND invoice_id IS NOT NULL
                ORDER BY due_date ASC, invoice_date ASC
            """,
                ctx["tenant_id"],
                customer_id,
                hari_ini,
            )
            # V314 (26 Sep 2026): baris sintetis 'CREDIT-NOTE' (invoice_id NULL = kredit NK tanpa faktur asal) BUKAN
            # faktur -> tak pernah masuk invoices[] (dulu keluar ber-id "None" -> form terima bayar mengalokasikan ke
            # "None"). Kreditnya dilaporkan terpisah di summary.unapplied_credits (positif, medan TAMBAHAN).
            kredit_nk = await conn.fetchval(
                """SELECT COALESCE(-SUM(outstanding), 0) FROM compute_customer_ar($1, $2)
                   WHERE invoice_id IS NULL AND outstanding < 0""",
                ctx["tenant_id"],
                customer_id,
            )

            # Filter to only invoices with positive remaining. Uang: Decimal jurnal -> JSON bulat int / bersen float
            # (schemas/uang_json, Law 9); dulu int() memotong sen (sisa 274,50 -> 274)
            from decimal import Decimal
            from ..schemas.uang_json import _uang_json as uang
            invoices = [
                {
                    "id": str(row["id"]),
                    "invoice_number": row["invoice_number"],
                    "invoice_date": row["invoice_date"].isoformat(),
                    "due_date": row["due_date"].isoformat(),
                    "total_amount": uang(row["total_amount"]),
                    "paid_amount": uang(row["total_amount"] - row["remaining_amount"]),
                    "remaining_amount": uang(row["remaining_amount"]),
                    "is_overdue": row["is_overdue"],
                    "overdue_days": row["overdue_days"],
                }
                for row in rows
                if row["remaining_amount"] > 0 and row["id"] is not None
            ]

            total_outstanding = uang(sum((r["remaining_amount"] for r in rows if r["remaining_amount"] > 0 and r["id"] is not None), Decimal("0")))
            total_overdue = uang(sum((r["remaining_amount"] for r in rows
                                      if r["remaining_amount"] > 0 and r["id"] is not None and r["is_overdue"]), Decimal("0")))

            return {
                "invoices": invoices,
                "summary": {
                    "total_outstanding": total_outstanding,
                    "total_overdue": total_overdue,
                    "invoice_count": len(invoices),
                    "unapplied_credits": float(kredit_nk or 0),
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting open invoices for customer {customer_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to get open invoices")


# =============================================================================
# CUSTOMER AVAILABLE DEPOSITS (for receive payments)
# =============================================================================


@router.get("/{customer_id}/available-deposits")
async def get_customer_available_deposits(
    request: Request,
    customer_id: str,  # customers.id = UUID ([SQL] 2026-08-09). Tipe str di
    # signature dipertahankan agar tak memaksa cast di pemanggil; validasi bentuk
    # ada di lapisan endpoint. varchar HANYA di credit_notes/customer_deposits.
):
    """
    Get customer deposits with remaining balance.
    Used by receive payments when paying from deposit.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # Get deposits with remaining balance
            rows = await conn.fetch(
                """
                SELECT
                    id, deposit_number, deposit_date,
                    amount, amount_applied, amount_refunded,
                    amount - COALESCE(amount_applied, 0) - COALESCE(amount_refunded, 0) as remaining_amount
                FROM customer_deposits
                WHERE tenant_id = $1
                  AND customer_id::text = $2
                  AND status IN ('posted', 'partial')
                  AND amount > COALESCE(amount_applied, 0) + COALESCE(amount_refunded, 0)
                ORDER BY deposit_date ASC
            """,
                ctx["tenant_id"],
                str(customer_id),
            )

            deposits = [
                {
                    "id": str(row["id"]),
                    "deposit_number": row["deposit_number"],
                    "deposit_date": row["deposit_date"].isoformat(),
                    "amount": row["amount"],
                    "amount_applied": row["amount_applied"] or 0,
                    "amount_refunded": row["amount_refunded"] or 0,
                    "remaining_amount": row["remaining_amount"],
                }
                for row in rows
            ]

            total_available = sum(dep["remaining_amount"] for dep in deposits)

            return {
                "deposits": deposits,
                "total_available": total_available,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting available deposits for customer {customer_id}: {e}",
            exc_info=True,
        )
        raise HTTPException(status_code=500, detail="Failed to get available deposits")


# =============================================================================
# CUSTOMER NEXT CODE (for form auto-generation)
# =============================================================================
# CUSTOMER TRANSACTIONS HISTORY
# =============================================================================


@router.get("/{customer_id}/transactions")
async def get_customer_transactions(
    request: Request,
    customer_id: str,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """Get transaction history for a customer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        offset = (page - 1) * limit
        async with pool.acquire() as conn:
            customer = await conn.fetchrow(
                "SELECT id, nama FROM customers WHERE id = $1 AND tenant_id = $2",
                customer_id,
                ctx["tenant_id"],
            )
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")
            rows = await conn.fetch(
                """
                SELECT * FROM (
                    SELECT id::text, 'sales_invoice' as type, invoice_number as number,
                        invoice_date as date, total_amount as amount, 'Invoice' as description, status
                    FROM sales_invoices WHERE tenant_id = $1 AND customer_id = $2
                    UNION ALL
                    SELECT id::text, 'payment' as type, payment_number as number,
                        payment_date as date, total_amount as amount, 'Payment' as description, status
                    FROM receive_payments WHERE tenant_id = $1 AND customer_id = $2
                ) t ORDER BY date DESC LIMIT $3 OFFSET $4
            """,
                ctx["tenant_id"],
                customer_id,
                limit,
                offset,
            )
            count = await conn.fetchval(
                """
                SELECT COUNT(*) FROM (
                    SELECT id FROM sales_invoices WHERE tenant_id = $1 AND customer_id = $2
                    UNION ALL SELECT id FROM receive_payments WHERE tenant_id = $1 AND customer_id::text = $2
                ) t
            """,
                ctx["tenant_id"],
                customer_id,
            )
            transactions = [
                {
                    "id": row["id"],
                    "type": row["type"],
                    "number": row["number"],
                    "date": row["date"].isoformat() if row["date"] else None,
                    "amount": row["amount"],
                    "description": row["description"],
                    "status": row["status"],
                }
                for row in rows
            ]
            return {
                "transactions": transactions,
                "total": count,
                "page": page,
                "limit": limit,
                "has_more": offset + limit < count,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting transactions: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get transactions")


# =============================================================================
# CUSTOMER CREDIT INFO
# =============================================================================


@router.get("/{customer_id}/credit")
async def get_customer_credit(request: Request, customer_id: str):
    """Get customer's credit limit and usage information."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            customer = await conn.fetchrow(
                "SELECT id, nama, credit_limit FROM customers WHERE id = $1 AND tenant_id = $2",
                customer_id,
                ctx["tenant_id"],
            )
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")
            credit_limit = customer["credit_limit"] or 0
            # Phase 3: AR balance from compute_customer_ar() DB function
            ar_row = await conn.fetchrow(
                """
                SELECT COALESCE(SUM(outstanding), 0) as ar_balance
                FROM compute_customer_ar($1, $2)
            """,
                ctx["tenant_id"],
                customer_id,
            )
            used_credit = int(ar_row["ar_balance"]) if ar_row else 0
            return {
                "credit_limit": credit_limit,
                "used_credit": used_credit,
                "available_credit": max(0, credit_limit - used_credit),
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting credit: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get credit info")


# =============================================================================
# CUSTOMER OPENING BALANCE
# =============================================================================


KODE_SALDO_AWAL_PELANGGAN_SUDAH_ADA = "SALDO_AWAL_PELANGGAN_SUDAH_ADA"


@router.post("/{customer_id}/opening-balance")
async def set_customer_opening_balance(request: Request, customer_id: UUID, body: dict, response: Response = None):
    """B0 (5 Nov 2026; putusan pemilik "saldo awal pelanggan = FAKTUR PEMBUKA", cermin SALDO-AWAL-VENDOR-A + V478). SATU transaksi: draf
    faktur pembuka (sales_invoices.is_opening_balance, 1 baris "Saldo awal piutang", tanpa PPN, tanggal = jatuh tempo = tanggal saldo awal)
    lalu terbit lewat _internal_post_invoice YANG SAMA (cabang PEMBUKA): jurnal INVOICE Dr Piutang / Cr Modal Saldo Awal, tanpa pendapatan/
    SJ/HPP -> masuk compute_ar_rincian/outstanding, bisa dilunasi Terima pembayaran, batal = void faktur. Badan: amount | ar_opening_balance
    (mobile), as_of_date, description | notes; deposit_opening_balance > 0 ditolak berkalimat (tiket terpisah). Idem X-Idempotency-Key
    (CUSTOMER_OB) + lock CUSTOMER_OPENING. Satu faktur pembuka AKTIF per pelanggan (409 + indeks unik V478)."""
    from datetime import date as _date
    from decimal import InvalidOperation
    from pydantic import BaseModel
    from ..services import idem_buat as _ib
    from .sales_invoices import _internal_post_invoice

    class SaldoAwalPelangganIn(BaseModel):
        amount: Decimal
        as_of_date: Optional[_date] = None
        description: Optional[str] = None

    ctx = get_user_context(request)
    try:
        a, b = body.get("amount"), body.get("ar_opening_balance")
        if a is not None and b is not None and Decimal(str(a)) != Decimal(str(b)):
            raise HTTPException(status_code=400, detail="amount dan ar_opening_balance berbeda. Kirim salah satu saja.")
        if Decimal(str(body.get("deposit_opening_balance") or 0)) > 0:
            raise HTTPException(status_code=400, detail="Saldo awal uang muka pelanggan belum didukung di sini. Catat lewat Terima uang muka.")
        tgl = body.get("as_of_date")
        masuk = SaldoAwalPelangganIn(amount=Decimal(str(a if a is not None else (b or 0))),
                                     as_of_date=_date.fromisoformat(tgl) if isinstance(tgl, str) and tgl else None,
                                     description=body.get("description") or body.get("notes"))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Nominal atau tanggal saldo awal tidak sah.")
    if masuk.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be positive")
    pool = await get_pool()
    await _ensure_role_preconditions(pool, ctx["tenant_id"])
    async with pool.acquire() as conn:
        async with conn.transaction():
            kp, sidik, lama = await _ib.mulai(conn, ctx, _ib.kunci_dari(request), "CUSTOMER_OB", masuk, "sales_invoices", "invoice", response)
            if lama is not None:
                return lama
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CUSTOMER_OPENING:{customer_id}")
            customer = await conn.fetchrow("SELECT id, nama FROM customers WHERE id = $1 AND tenant_id = $2", str(customer_id), ctx["tenant_id"])
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")
            ada = await saldo_awal_pelanggan(conn, ctx["tenant_id"], customer["id"])
            if ada:
                raise HTTPException(status_code=409, detail={
                    "code": KODE_SALDO_AWAL_PELANGGAN_SUDAH_ADA,
                    "message": f"Pelanggan ini sudah punya saldo awal {ada}. Batalkan dulu untuk menggantinya."})
            tanggal = masuk.as_of_date or await tanggal_dokumen(conn, ctx["tenant_id"])
            nomor = await conn.fetchval("SELECT generate_sales_invoice_number($1, 'INV')", ctx["tenant_id"])
            invoice_id = await conn.fetchval(
                """INSERT INTO sales_invoices (tenant_id, invoice_number, customer_id, customer_name, invoice_date, due_date, ref_no, notes,
                                               subtotal, tax_rate, tax_amount, total_amount, status, created_by, is_opening_balance)
                   VALUES ($1, $2, $3, $4, $5, $5, 'SALDO AWAL', $6, $7::numeric, 0, 0, $7::numeric, 'draft', $8, true) RETURNING id""",
                ctx["tenant_id"], nomor, customer["id"], customer["nama"], tanggal,
                masuk.description or f"Saldo awal piutang - {customer['nama']}", masuk.amount, str(ctx["user_id"]))
            await conn.execute(
                """INSERT INTO sales_invoice_items (invoice_id, description, quantity, unit_price, discount_percent, discount_amount, tax_rate,
                                                    tax_amount, subtotal, total, line_number, jumlah_baris)
                   VALUES ($1, 'Saldo awal piutang', 1, $2::numeric, 0, 0, 0, 0, $2::numeric, $2::numeric, 1, $2::numeric)""",
                invoice_id, masuk.amount)
            hasil = await _internal_post_invoice(conn, ctx, invoice_id, nomor, masuk.amount)
            await conn.execute("UPDATE customers SET ar_opening_balance = $1, updated_at = NOW() WHERE id = $2 AND tenant_id = $3",
                               masuk.amount, str(customer_id), ctx["tenant_id"])  # tampilan saja, BUKAN sumber angka (Law 1)
            resp = {
                "success": True,
                "message": "Saldo awal pelanggan dicatat sebagai faktur pembuka",
                "data": {"customer_id": str(customer["id"]), "customer_name": customer["nama"], "amount": float(masuk.amount),
                         "as_of_date": tanggal.isoformat(), "invoice_id": str(invoice_id), "invoice_number": nomor,
                         "journal_id": hasil["journal_id"], "journal_number": hasil["journal_number"]},
            }
            return await _ib.simpan(conn, ctx, kp, sidik, "CUSTOMER_OB", resp, invoice_id) if kp else resp


# =============================================================================
# CUSTOMER OPENING BALANCE REVERSAL (O09 fix — Law 26, 31)
# =============================================================================


@router.post("/{customer_id}/opening-balance/reverse")
async def reverse_customer_opening_balance(request: Request, customer_id: UUID):
    """
    Reverse a customer opening balance journal entry.
    Law 26: Max 1 reversal per original journal.
    Law 31: Advisory lock + single transaction + DRAFT->POSTED.
    """
    try:
        import uuid as uuid_module

        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock (same as creation)
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CUSTOMER_OPENING:{str(customer_id)}",
                )

                cid = str(customer_id)

                # Find the existing POSTED OPENING journal
                original = await conn.fetchrow(
                    """SELECT id, journal_number, total_debit, total_credit, description
                    FROM journal_entries
                    WHERE tenant_id = $1 AND source_type = 'OPENING'
                    AND source_id = $2 AND status = 'POSTED'
                    AND reversed_by_id IS NULL""",
                    ctx["tenant_id"],
                    cid,
                )
                if not original:
                    raise HTTPException(
                        status_code=404,
                        detail="Tidak ada saldo awal aktif untuk pelanggan ini.",
                    )

                # Get original journal lines
                original_lines = await conn.fetch(
                    "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id = $1 ORDER BY line_number",
                    original["id"],
                )

                # Generate reversal journal number
                # t10b-3b: tanggal bisnis tenant, bukan UTC
                today = await tanggal_dokumen(conn, ctx["tenant_id"])
                year_month_str = today.strftime("%y%m")
                # Self-healing canonical generator (V176): emits OBR, bumps OBR counter.
                reversal_number = await conn.fetchval(
                    "SELECT get_next_journal_number($1, $2, $3)",
                    ctx["tenant_id"],
                    "OBR",
                    today,
                )

                # Law 20: Create reversal journal as DRAFT
                reversal_id = uuid_module.uuid4()
                trace_id = str(uuid_module.uuid4())

                await conn.execute(
                    """INSERT INTO journal_entries (
                        id, tenant_id, journal_number, journal_date,
                        description, source_type, source_id, trace_id,
                        total_debit, total_credit, status, created_by
                    ) VALUES ($1, $2, $3, $4, $5, 'REVERSAL', $6, $7, $8, $9, 'DRAFT', $10)""",
                    reversal_id,
                    ctx["tenant_id"],
                    reversal_number,
                    today,
                    f"Reversal: {original['description']}",
                    cid,
                    trace_id,
                    original["total_credit"],  # Swap debit/credit totals
                    original["total_debit"],
                    str(ctx["user_id"]),
                )

                # Insert reversed lines (swap debit/credit)
                for idx, line in enumerate(original_lines, 1):
                    await conn.execute(
                        """INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                        VALUES ($1, $2, $3, $4, $5, $6, $7)""",
                        uuid_module.uuid4(),
                        reversal_id,
                        idx,
                        line["account_id"],
                        line["credit"],  # Swap: original credit -> reversal debit
                        line["debit"],  # Swap: original debit -> reversal credit
                        f"Reversal: {line['memo'] or ''}",
                    )

                # Law 20: DRAFT -> POSTED
                await conn.execute(
                    "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                    reversal_id,
                )

                # Law 26: Link original to reversal
                await conn.execute(
                    "UPDATE journal_entries SET reversed_by_id = $1 WHERE id = $2",
                    reversal_id,
                    original["id"],
                )

                # Clear the reference field on customer
                await conn.execute(
                    "UPDATE customers SET ar_opening_balance = NULL, updated_at = NOW() WHERE id = $1 AND tenant_id = $2",
                    cid,
                    ctx["tenant_id"],
                )

                # Log activity
                await conn.execute(
                    """INSERT INTO customer_activities (tenant_id, customer_id, type, description, actor_id)
                    VALUES ($1, $2, 'opening_balance_reversed', $3, $4)""",
                    ctx["tenant_id"],
                    cid,
                    f"Saldo awal piutang dibatalkan (reversal {reversal_number})",
                    str(ctx["user_id"]),
                )

                logger.info(
                    f"Customer OB reversed: {customer_id}, original={original['journal_number']}, reversal={reversal_number}"
                )

                return {
                    "success": True,
                    "message": "Saldo awal piutang berhasil dibatalkan",
                    "data": {
                        "customer_id": str(customer_id),
                        "original_journal": original["journal_number"],
                        "reversal_journal": reversal_number,
                        "reversal_id": str(reversal_id),
                    },
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error reversing opening balance for {customer_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to reverse opening balance")


# =============================================================================
# CUSTOMER MERGE PREVIEW
# =============================================================================


# 14 Sep 2026 unit (3). Daftar tabel ber-referensi pelanggan diturunkan dari information_schema (kolom *customer*id*),
# BUKAN daftar tangan. preview dan eksekusi memakai konstanta YANG SAMA -> yang ditampilkan == yang dipindah.
# Tak dipindah dengan sengaja: customer_activities (riwayat milik pelanggan sumber; aktivitas 'merge' dicatat di sasaran).
# Putusan pemilik: dokumen terbit ikut pindah (hanya customer_id); snapshot customer_name TETAP; tanpa un-merge.
MERGE_TABEL = (
    ("sales_invoices", "customer_id"),
    ("receive_payments", "customer_id"),
    ("credit_notes", "customer_id"),
    ("customer_deposits", "customer_id"),
    ("accounts_receivable", "customer_id"),
    ("sales_orders", "customer_id"),
    ("proformas", "customer_id"),
    ("quotes", "customer_id"),
    # recurring_invoices: tabel dihapus V292 (fitur Faktur Berulang dicabut).
    ("sales_receipts", "customer_id"),
    ("cheques", "customer_id"),
    ("item_serials", "customer_id"),
    ("production_orders", "customer_id"),
    ("table_reservations", "customer_id"),
    ("expenses", "billed_to_customer_id"),
    ("chat_session_state", "active_customer_id"),
)


def _badan_gabung(body) -> dict:
    """Badan BARU {source_customer_id, target_customer_id} (simetri vendor, K-D 9 Nov 2026) -> bentuk lama {target_id, source_ids};
    badan lama {target_id, source_ids[]} diterima apa adanya (sheet lama)."""
    if isinstance(body, dict) and ("source_customer_id" in body or "target_customer_id" in body):
        return {"target_id": body.get("target_customer_id"),
                "source_ids": [body["source_customer_id"]] if body.get("source_customer_id") else []}
    return body if isinstance(body, dict) else {}


def _blok_gabung(konflik: list) -> list:
    """Konflik pemblokir -> blocks bentuk vendor {code, message} (satu sumber dengan `conflicts` lama)."""
    return [{"code": k["type"].upper(), "message": k["message"]} for k in konflik if k["blocking"]]


async def _gabung_pihak(conn, tenant_id: str, body: dict):
    """Validasi penggabungan. Id karangan / bukan uuid / tenant lain -> pesan SAMA."""
    from uuid import UUID as _U

    body = _badan_gabung(body)
    sumber_mentah = body.get("source_ids") or []
    sasaran_mentah = body.get("target_id")
    if not isinstance(sumber_mentah, list) or not sumber_mentah or not sasaran_mentah:
        raise HTTPException(status_code=400, detail="Pilih pelanggan tujuan dan pelanggan yang akan digabung.")
    try:
        sasaran = _U(str(sasaran_mentah).strip())
        sumber = [_U(str(s).strip()) for s in sumber_mentah]
    except (ValueError, AttributeError):
        raise HTTPException(status_code=400, detail="Pelanggan tidak ditemukan")
    if len(set(sumber)) != len(sumber):
        raise HTTPException(status_code=400, detail="Pelanggan yang akan digabung tercantum lebih dari sekali.")
    if sasaran in sumber:
        raise HTTPException(status_code=400, detail="Pelanggan tujuan tidak boleh termasuk pelanggan yang digabung.")
    baris = await conn.fetch(
        "SELECT id, nama, nomor_member, is_active, deleted_at FROM customers WHERE id = ANY($1::uuid[]) AND tenant_id = $2",
        [sasaran, *sumber], tenant_id,
    )
    peta = {r["id"]: r for r in baris}
    if len(peta) != len(sumber) + 1:
        raise HTTPException(status_code=400, detail="Pelanggan tidak ditemukan")
    for cid in [sasaran, *sumber]:
        r = peta[cid]
        if r["deleted_at"] is not None or r["is_active"] is False:
            peran = "tujuan" if cid == sasaran else "yang akan digabung"
            raise HTTPException(status_code=400, detail=f"Pelanggan {peran} ({r['nama']}) sudah nonaktif atau dihapus.")
    return sasaran, sumber, peta


async def _gabung_rincian(conn, tenant_id: str, sasaran, sumber):
    """Cacah per tabel + konflik. Dipakai preview DAN eksekusi (di dalam kunci)."""
    cacah = {}
    for tabel, kolom in MERGE_TABEL:
        cacah[tabel] = await conn.fetchval(
            f"SELECT count(*) FROM {tabel} WHERE tenant_id = $1 AND {kolom} = ANY($2::uuid[])", tenant_id, sumber
        )
    cacah["customer_addresses"] = await _alamat.hitung_pindah_gabung(conn, tenant_id, sumber)  # V428: jadi alamat biasa
    # Kwitansi penjualan selesai/batal dijaga pemicu prevent_sr_modification (menolak UPDATE apa pun). Pagar itu TIDAK
    # dilemahkan: penggabungan ditolak dengan pesan terbaca.
    kwitansi_beku = await conn.fetchval(
        "SELECT count(*) FROM sales_receipts WHERE tenant_id = $1 AND customer_id = ANY($2::uuid[]) AND status IN ('completed', 'void')",
        tenant_id, sumber,
    )
    konflik = []
    if kwitansi_beku:
        konflik.append({"type": "sales_receipt_locked", "count": kwitansi_beku, "blocking": True,
                        "message": f"{kwitansi_beku} kwitansi penjualan sudah selesai/dibatalkan dan tidak bisa dipindah; penggabungan belum bisa dilakukan."})
    return cacah, konflik, kwitansi_beku


@router.post("/merge/preview")
async def preview_customer_merge(request: Request):
    """Pratinjau penggabungan: cacah PER TABEL yang akan dipindah (sama persis dengan eksekusi) + konflik."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        body = await request.json()
        async with pool.acquire() as conn:
            sasaran, sumber, peta = await _gabung_pihak(conn, ctx["tenant_id"], body)
            cacah, konflik, _ = await _gabung_rincian(conn, ctx["tenant_id"], sasaran, sumber)
            pihak = {c: {"id": str(c), "name": peta[c]["nama"], "code": peta[c]["nomor_member"]} for c in [sasaran, *sumber]}
            bloks = _blok_gabung(konflik)
            return {
                "success": True,
                # K-D (9 Nov 2026): bentuk vendor (aditif); `preview` lama tetap untuk sheet lama
                "data": {"ok": not bloks, "source": pihak[sumber[0]], "sources": [pihak[s] for s in sumber], "target": pihak[sasaran],
                         "records_to_move": cacah, "blocks": bloks, "irreversible": True, "rencana": {"ringkas": KDT.ringkas_pindah(cacah)}},
                "preview": {
                    "source_customers": [{"id": str(s), "name": peta[s]["nama"], "code": peta[s]["nomor_member"]} for s in sumber],
                    "target_customer": {"id": str(sasaran), "name": peta[sasaran]["nama"], "code": peta[sasaran]["nomor_member"]},
                    "records_to_move": {**cacah, "invoices": cacah["sales_invoices"]},
                    "conflicts": konflik,
                    "irreversible": True,
                },
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing merge: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to preview merge")


# =============================================================================
# CUSTOMER MERGE EXECUTE
# =============================================================================


@router.post("/merge")
async def merge_customers(request: Request, response: Response = None):
    """Gabungkan pelanggan ke satu pelanggan tujuan. TAK BISA DIBATALKAN (putusan pemilik).
    K-D (9 Nov 2026, simetri vendor): badan baru {source_customer_id, target_customer_id} atau lama {target_id, source_ids}; idem
    CUSTOMER_MERGE (ulang ber-kunci = jawaban pertama); konflik pemblokir -> 409 {code, message}; respons + data{source, target, summary}."""
    try:
        ctx = get_user_context(request)
        if not ctx.get("user_id"):
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        pool = await get_pool()
        body = await request.json()
        async with pool.acquire() as conn:
            async with conn.transaction():
                from ..services import idem_buat
                kp, sidik, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "CUSTOMER_MERGE",
                                                             str(_badan_gabung(body).get("target_id")), lambda: body, response)
                if lama is not None:
                    return lama
                sasaran, sumber, peta = await _gabung_pihak(conn, ctx["tenant_id"], body)
                # Law 13: kunci SEMUA pelanggan terlibat, terurut (anti-deadlock)
                for cid in sorted([sasaran, *sumber], key=str):
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CUSTOMER_MERGE:{cid}")
                sasaran, sumber, peta = await _gabung_pihak(conn, ctx["tenant_id"], body)  # ulang di dalam kunci
                cacah, konflik, kwitansi_beku = await _gabung_rincian(conn, ctx["tenant_id"], sasaran, sumber)
                if _blok_gabung(konflik):
                    b = _blok_gabung(konflik)[0]
                    raise HTTPException(status_code=409, detail={"code": b["code"], "message": b["message"]})

                pindah = {}
                for tabel, kolom in MERGE_TABEL:
                    hasil = await conn.execute(
                        f"UPDATE {tabel} SET {kolom} = $1 WHERE tenant_id = $2 AND {kolom} = ANY($3::uuid[])",
                        sasaran, ctx["tenant_id"], sumber,
                    )
                    pindah[tabel] = int(hasil.split()[-1])
                pindah["customer_addresses"] = await _alamat.pindah_saat_gabung(conn, ctx["tenant_id"], sasaran, sumber)
                if pindah != cacah:
                    # tak mungkin di dalam kunci; bila terjadi, jangan setengah jadi
                    raise HTTPException(status_code=409, detail="Data pelanggan berubah saat digabung; muat ulang pratinjau.")

                await conn.execute(
                    "UPDATE customers SET is_active = false, deleted_at = NOW(), deleted_by = $3 WHERE id = ANY($1::uuid[]) AND tenant_id = $2",
                    sumber, ctx["tenant_id"], str(ctx["user_id"]),
                )
                for cid in sumber:
                    # Temuan C: kalimat seragam vendor (dulu Inggris + UUID); sumber juga mencatat ke mana ia digabung
                    for pid, teks in ((sasaran, f"Pelanggan {peta[cid]['nama']} digabung ke pelanggan ini"),
                                      (cid, f"Digabung ke pelanggan {peta[sasaran]['nama']}")):
                        await conn.execute(
                            """INSERT INTO customer_activities (tenant_id, customer_id, type, description, actor_id)
                            VALUES ($1, $2, 'merge', $3, $4)""",
                            ctx["tenant_id"], pid, teks, ctx["user_id"],
                        )
                    await conn.execute(
                        """INSERT INTO audit_logs (id, "eventType", entity_type, entity_id, entity_number, tenant_id, source, metadata, success, "createdAt")
                           VALUES (gen_random_uuid()::text, 'CUSTOMER_MERGED', 'customer', $1, $2, $3, 'api:customers.merge',
                                   jsonb_build_object('target_id', $4::text, 'target_name', $5::text, 'moved', $6::jsonb,
                                                      'conflicts', $7::jsonb, 'user_id', $8::text), true, now())""",
                        cid, peta[cid]["nama"], ctx["tenant_id"], str(sasaran), peta[sasaran]["nama"],
                        __import__("json").dumps(pindah), __import__("json").dumps(konflik), str(ctx["user_id"]),
                    )
                pihak = lambda c: {"id": str(c), "name": peta[c]["nama"], "code": peta[c]["nomor_member"]}  # noqa: E731
                resp = {
                    "success": True,
                    "message": f"Merged {len(sumber)} customers",
                    "target_id": str(sasaran),
                    "moved": pindah,
                    "conflicts": konflik,
                    "data": {"source": pihak(sumber[0]), "target": pihak(sasaran), "summary": pindah},
                }
                return await idem_buat.simpan(conn, ctx, kp, sidik, "CUSTOMER_MERGE", resp, sasaran) if kp else resp
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error merging: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to merge")


# =============================================================================
# CUSTOMER JOURNAL ENTRIES (Read-only - Law 1: Ledger Supremacy)
# =============================================================================


@router.get("/{customer_id}/journal-entries")
async def get_customer_journal_entries(
    request: Request,
    customer_id: str,
    start_date: Optional[str] = Query(
        None, description="Start date filter (YYYY-MM-DD)"
    ),
    end_date: Optional[str] = Query(None, description="End date filter (YYYY-MM-DD)"),
    source_type: Optional[str] = Query(
        None,
        description="Filter by source type (INVOICE, RECEIVE_PAYMENT, CUSTOMER_DEPOSIT, CREDIT_NOTE)",
    ),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=100),
):
    """
    Get journal entries related to a customer.

    Data comes from journal_entries table (Law 1: Ledger Supremacy).
    Read-only endpoint (Law 2: Journal Immutability).
    Results are deterministic and reproducible (Law 9: Deterministic Reporting).

    Journal entries are linked via:
    - sales_invoices.journal_id (source_type = INVOICE)
    - receive_payments.journal_id (source_type = RECEIVE_PAYMENT)
    - customer_deposits.journal_id (source_type = CUSTOMER_DEPOSIT)
    - credit_notes.journal_id (source_type = CREDIT_NOTE)

    Returns entries sorted by journal_date DESC for deterministic ordering.
    """
    from datetime import datetime

    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Check if customer exists
            customer = await conn.fetchrow(
                "SELECT id, nama FROM customers WHERE id = $1 AND tenant_id = $2",
                customer_id,
                ctx["tenant_id"],
            )
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")

            # Build conditions for filtering
            conditions = ["je.tenant_id = $1", "je.status = 'POSTED'"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            # Date filters
            if start_date:
                try:
                    parsed_start = datetime.strptime(start_date, "%Y-%m-%d").date()
                    conditions.append(f"je.journal_date >= ${param_idx}")
                    params.append(parsed_start)
                    param_idx += 1
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid start_date format. Use YYYY-MM-DD",
                    )

            if end_date:
                try:
                    parsed_end = datetime.strptime(end_date, "%Y-%m-%d").date()
                    conditions.append(f"je.journal_date <= ${param_idx}")
                    params.append(parsed_end)
                    param_idx += 1
                except ValueError:
                    raise HTTPException(
                        status_code=400,
                        detail="Invalid end_date format. Use YYYY-MM-DD",
                    )

            # Source type filter
            if source_type:
                source_type_upper = source_type.upper()
                conditions.append(f"je.source_type = ${param_idx}")
                params.append(source_type_upper)
                param_idx += 1

            where_clause = " AND ".join(conditions)
            offset = (page - 1) * limit
            customer_id_param_idx = param_idx
            limit_param_idx = param_idx + 1
            offset_param_idx = param_idx + 2

            # 13 Sep 2026: satu $n dipakai utk kolom uuid (si/rp) DAN varchar (cd/cn) -> Postgres
            # 'operator does not exist: character varying = uuid' -> 500 utk SETIAP pelanggan (tab
            # transaksi detail pelanggan mati). $n kini dipaksa ::uuid di setiap pemakaian; kolom varchar
            # dibandingkan sbg lower(btrim(kolom)) = ($n::uuid)::text -- tak bergantung tipe pemanggil.
            params.extend([customer_id, limit, offset])

            # Query journal entries linked to this customer through invoices, payments, deposits, credit notes
            query = f"""
                WITH customer_journals AS (
                    -- Sales Invoices
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoices si ON si.journal_id = je.id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    -- Sales Invoice COGS journals
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoices si ON si.cogs_journal_id = je.id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    -- Receive Payments
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN receive_payments rp ON rp.journal_id = je.id
                    WHERE {where_clause}
                      AND rp.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    -- Customer Deposits
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN customer_deposits cd ON cd.journal_id = je.id
                    WHERE {where_clause}
                      AND cd.customer_id::text = (${customer_id_param_idx}::uuid)::text

                    UNION

                    -- Credit Notes
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN credit_notes cn ON cn.journal_id = je.id
                    WHERE {where_clause}
                      AND cn.customer_id::text = (${customer_id_param_idx}::uuid)::text
                    UNION

                    -- Inline Payments (sales_invoice_payments)
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoice_payments sip ON sip.journal_id = je.id
                    INNER JOIN sales_invoices si ON si.id = sip.invoice_id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid
                    UNION
                    -- PAYMENT_RECEIVED orphan journals (description-based fallback)
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    WHERE {where_clause}
                      AND je.source_type = 'PAYMENT_RECEIVED'
                      AND EXISTS(
                          SELECT 1 FROM sales_invoices si2
                          WHERE si2.customer_id = ${customer_id_param_idx}::uuid
                            AND si2.tenant_id = je.tenant_id
                            AND je.description LIKE '%%' || si2.invoice_number || '%%'
                      )
                      AND NOT EXISTS(
                          SELECT 1 FROM receive_payment_allocations rpa2
                          WHERE rpa2.payment_id = je.source_id
                      )
                )
                SELECT
                    je.id,
                    je.journal_date,
                    je.journal_number,
                    je.description,
                    je.source_type,
                    je.total_debit,
                    je.total_credit,
                    je.status,
                    je.created_at
                FROM journal_entries je
                INNER JOIN customer_journals cj ON cj.journal_id = je.id
                ORDER BY je.journal_date DESC, je.created_at DESC
                LIMIT ${limit_param_idx} OFFSET ${offset_param_idx}
            """

            rows = await conn.fetch(query, *params)

            # Get journal lines for each entry
            entries = []
            for row in rows:
                # Fetch lines with account names
                lines_query = """
                    SELECT
                        jl.id,
                        jl.line_number,
                        jl.account_id,
                        coa.name as account_name,
                        coa.account_code,
                        jl.debit,
                        jl.credit,
                        jl.memo
                    FROM journal_lines jl
                    INNER JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE jl.journal_id = $1
                    ORDER BY jl.line_number ASC
                """
                line_rows = await conn.fetch(lines_query, row["id"])

                lines = [
                    {
                        "id": str(lr["id"]),
                        "line_number": lr["line_number"],
                        "account_id": str(lr["account_id"]),
                        "account_name": lr["account_name"],
                        "account_code": lr["account_code"],
                        "debit": int(lr["debit"]) if lr["debit"] else 0,
                        "credit": int(lr["credit"]) if lr["credit"] else 0,
                        "memo": lr["memo"],
                    }
                    for lr in line_rows
                ]

                entries.append(
                    {
                        "id": str(row["id"]),
                        "date": row["journal_date"].isoformat(),
                        "journal_number": row["journal_number"],
                        "description": row["description"],
                        "source_type": row["source_type"],
                        "total_debit": int(row["total_debit"])
                        if row["total_debit"]
                        else 0,
                        "total_credit": int(row["total_credit"])
                        if row["total_credit"]
                        else 0,
                        "status": row["status"],
                        "lines": lines,
                    }
                )

            # Get total count for pagination
            count_query = f"""
                WITH customer_journals AS (
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoices si ON si.journal_id = je.id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoices si ON si.cogs_journal_id = je.id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN receive_payments rp ON rp.journal_id = je.id
                    WHERE {where_clause}
                      AND rp.customer_id = ${customer_id_param_idx}::uuid

                    UNION

                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN customer_deposits cd ON cd.journal_id = je.id
                    WHERE {where_clause}
                      AND cd.customer_id::text = (${customer_id_param_idx}::uuid)::text

                    UNION

                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN credit_notes cn ON cn.journal_id = je.id
                    WHERE {where_clause}
                      AND cn.customer_id::text = (${customer_id_param_idx}::uuid)::text
                    UNION

                    -- Inline Payments (sales_invoice_payments)
                    SELECT DISTINCT je.id as journal_id
                    FROM journal_entries je
                    INNER JOIN sales_invoice_payments sip ON sip.journal_id = je.id
                    INNER JOIN sales_invoices si ON si.id = sip.invoice_id
                    WHERE {where_clause}
                      AND si.customer_id = ${customer_id_param_idx}::uuid
                )
                SELECT COUNT(*) FROM customer_journals
            """
            # Only need params up to customer_id for count query
            count_params = params[:-2]  # Exclude limit and offset
            total = await conn.fetchval(count_query, *count_params)

            return {
                "success": True,
                "data": {
                    "entries": entries,
                    "customer_id": customer_id,
                    "customer_name": customer["nama"],
                    "total": total,
                    "page": page,
                    "limit": limit,
                    "has_more": offset + limit < total,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting customer journal entries {customer_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get journal entries")


# CUSTOMER ACTIVITY HISTORY (Read-only - Law 12: Audit Trail Immutability)
# =============================================================================


@router.get("/{customer_id}/mutasi")
async def get_customer_mutasi(request: Request, customer_id: UUID,
                          dari: Optional[_date] = Query(None, description="baris sebelum tanggal ini masuk saldo_awal"),
                          sampai: Optional[_date] = Query(None, description="batas akhir (inklusif); kosong = semua"),
                          tanpa_batal: bool = Query(True, description="false = jurnal batal + pembaliknya tampil berpasangan"),
                          skip: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=200)):
    """Mutasi piutang per pelanggan (buku besar pembantu; kontrak docs/KONTRAK-kontak-mutasi-20261109.md). Baris = komponen penentu
    saldo yang SAMA (services/kontak_mutasi) -> saldo_akhir tanpa dari/sampai == saldo detail. Baca saja."""
    from ..services import kontak_mutasi as KM
    from ..services.dashboard_izin import boleh_baca
    if dari and sampai and dari > sampai:
        raise HTTPException(status_code=400, detail="Tanggal awal tidak boleh setelah tanggal akhir.")
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await KM.mutasi(conn, ctx["tenant_id"], "customer", customer_id, dari=dari, sampai=sampai, tanpa_batal=tanpa_batal, skip=skip,
                               limit=limit, boleh=lambda m: boleh_baca(request, m))
    if data is None:
        raise HTTPException(status_code=404, detail=KM.JENIS["customer"]["galat"])
    return {"success": True, "data": data}


@router.get("/{customer_id}/history")
async def get_customer_history(request: Request, customer_id: str, limit: int = Query(200, ge=1, le=500)):
    """B4: riwayat bentuk /sales-orders/{id}/history (services/kontak_riwayat, sumber SAMA dengan /activity); dokumen tersaring
    izin BACA pemanggil -> omitted."""
    from ..services.dashboard_izin import boleh_baca
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM customers WHERE id = $1 AND tenant_id = $2", customer_id, ctx["tenant_id"]):
            raise HTTPException(status_code=404, detail="Customer not found")
        data = await KR.riwayat(conn, ctx["tenant_id"], "customer", customer_id, lambda m: boleh_baca(request, m), limit)
    return {"success": True, "data": data}


@router.get("/{customer_id}/activity", response_model=CustomerActivityResponse)
async def get_customer_activity(
    request: Request,
    customer_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    """Get activity log / audit trail for a customer."""
    ctx = get_user_context(request)
    pool = await get_pool()
    conn = None

    try:
        conn = await pool.acquire()

        # Verify customer exists
        customer_exists = await conn.fetchval(
            "SELECT id FROM customers WHERE id = $1 AND tenant_id = $2",
            customer_id,
            ctx["tenant_id"],
        )
        if not customer_exists:
            raise HTTPException(status_code=404, detail="Customer not found")

        # Get total count (including transaction events)
        # B4 (4 Nov 2026): sumber BERSAMA dengan GET /customer_id/history (services/kontak_riwayat)
        rows, total = await KR.baris(conn, "customer", customer_id, ctx["tenant_id"], limit, offset)

        activities = [
            CustomerActivity(
                id=str(row["id"]),
                type=row["type"],
                description=row["description"],
                details=row.get("details"),
                actor_name=row.get("actor_name"),
                timestamp=row["timestamp"].isoformat() if row["timestamp"] else None,
                document_number=row.get("document_number"),
                total=KR.total_aktivitas(row),
                field_name=row.get("field_name"),
                old_value=row.get("old_value"),
                new_value=row.get("new_value"),
            )
            for row in rows
        ]

        return CustomerActivityResponse(
            success=True,
            activities=activities,
            total=total or 0,
            has_more=(offset + limit) < (total or 0),
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting customer activity: {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        if conn:
            await pool.release(conn)

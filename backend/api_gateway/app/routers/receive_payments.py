"""
Receive Payments Router - Penerimaan Pembayaran

Endpoints for managing customer payments for invoices.
Integrates with customer_deposits for deposit payments and overpayments.

Flow:
1. Create receive payment (draft or posted)
2. Allocate to invoice(s)
3. Post to accounting (creates journal entry)
4. Void if needed (creates reversing journal)

Journal Entry on POST (Cash/Bank):
    Dr. Kas/Bank                        total_amount
    Dr. Potongan Penjualan (if any)     discount_amount
        Cr. Piutang Usaha                   allocated_amount
        Cr. Uang Muka Pelanggan (if any)    unapplied_amount

Journal Entry on POST (From Deposit):
    Dr. Uang Muka Pelanggan             total_amount
        Cr. Piutang Usaha                   allocated_amount

Endpoints:
- GET    /receive-payments              - List receive payments
- GET    /receive-payments/summary      - Summary statistics
- GET    /receive-payments/{id}         - Get payment detail
- POST   /receive-payments              - Create payment
- PUT    /receive-payments/{id}         - Update draft payment
- DELETE /receive-payments/{id}         - Delete draft payment
- POST   /receive-payments/{id}/post    - Post to accounting
- POST   /receive-payments/{id}/void    - Void payment (X-Idempotency-Key opsional)
- POST   /receive-payments/{id}/void/preview - Pratinjau void (rollback, nol tulis)
- GET    /receive-payments/{id}/history - Riwayat
"""

from ..services.deposit_jenis import label_deposit  # PELUNASAN-TEKS
from fastapi import APIRouter, Body, HTTPException, Request, Query, Response as _Response
from pydantic import BaseModel, Field
from typing import Optional, Literal
from uuid import UUID
import uuid as uuid_module
import logging
import asyncpg
from datetime import date
from decimal import Decimal

from ..services.jaga_rekonsiliasi import tolak_void_bila_terekonsiliasi
from ..services import nomor_dokumen as NOMOR  # A8 lanjutan: nomor jurnal ikut tanggal dokumen (flag)
from ..services import teks_galat as tg
from ..services.idem_buat import kunci_dari as idem_kunci_dari, mulai_aksi as idem_mulai_aksi, simpan as idem_simpan
from ..services.pihak_helpers import rupiah, segarkan_cache_piutang_faktur, pelanggan_kanonik_tenant

from ..schemas.receive_payments import (
    UnapplyAllocationRequest,
    AllocationInput,
    CreateReceivePaymentRequest,
    ReceivePaymentPreviewRequest,
    ReceivePaymentDetail,
    ReceivePaymentDetailResponse,
    ReceivePaymentListResponse,
    ReceivePaymentResponse,
    ReceivePaymentSummaryResponse,
    UpdateReceivePaymentRequest,
    VoidPaymentRequest,
)
from ..utils.metode_pembayaran import label_metode, label_metode_layar, metode_klien_sah, tentukan_metode
from ..utils.idempotency import (  # Law 14
    _norm_amount,
    build_idempotency_default,
    execute_idempotent,
    get_idempotency_key,
    hash_payload,
    KunciIdempotensiDipakai,
)
from ..services.role_resolver import AccountRole, resolve_account_id_by_role
from ..services.role_precondition import assert_required_roles_for_path
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services.rp_periode import (
    SQL_PER_METODE,
    SQL_RINGKASAN,
    argumen_kueri,
    batas_periode,
    medan_periode,
    rincian_metode,
)
from ..utils.metode_pembayaran import METODE_SAH
from ..services.bank_sync import (
    create_bank_transaction_for_journal,
    create_reversal_bank_transaction,
)

logger = logging.getLogger(__name__)
from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Connection pool

# Fase D2.4: AR_TRADE + CUSTOMER_DEPOSIT_LIABILITY now resolved via
# role_resolver (Law 27). Const dropped; resolver inline at use sites.

# Fase D2-wrap D: REVENUE_SALES_DISCOUNT seeded 5/5 (V157 → 4-10200).
# Hardcoded fallback literal '6-10100' (non-existent) removed; resolver
# inline at use site with handler-level precondition gate.

# Fase D2.4: required role mappings for receive_payments posting path.
RECEIVE_PAYMENTS_REQUIRED_ROLES = [
    AccountRole.AR_TRADE,
    AccountRole.CUSTOMER_DEPOSIT_LIABILITY,
    AccountRole.REVENUE_SALES_DISCOUNT,
]

# Per-tenant once-flag set for precondition audit.
_receive_payments_precondition_checked_tenants: set = set()


async def _ensure_receive_payments_role_preconditions(pool, tenant_id=None):
    """Run role-mapping precondition once per tenant for receive_payments.

    Fails loud (PreconditionFailedError) if any tenant lacks any required
    role mapping. After first successful check the audit is skipped.
    """
    if tenant_id is None:
        # legacy/global fallback (unchanged behavior)
        await assert_required_roles_for_path(
            pool, "receive_payments", RECEIVE_PAYMENTS_REQUIRED_ROLES
        )
        return
    if tenant_id in _receive_payments_precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "receive_payments", RECEIVE_PAYMENTS_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _receive_payments_precondition_checked_tenants.add(tenant_id)


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    """Extract and validate user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Perlu masuk (login).")

    user = request.state.user
    tenant_id = user.get("tenant_id")
    user_id = user.get("user_id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Konteks pengguna tidak sah.")

    return {"tenant_id": tenant_id, "user_id": UUID(user_id) if user_id else None}


# =============================================================================
# LAMPIRAN PENERIMAAN (Unit 1a, 24 Sep 2026)
#
# Penyimpanan: `documents` + `document_attachments`, entity_type='payment' --
# DIPAKAI BERSAMA bill_payments_v2. Karena itu daftar & download di sini
# meng-JOIN `receive_payments` + tenant: id pembayaran keluar tak boleh bisa
# membaca/mengunduh lampiran lewat rute penerimaan (dan sebaliknya).
# `url` = path relatif rute download (stream lewat gateway). Dulu: detail
# mengirim `documents.file_url` mentah (NULL untuk baris s3), daftar memakai
# cadangan `/api/documents/{id}/download` (izin modul tak berlaku di sana).
# =============================================================================
from ..services.storage_service import get_storage_service  # noqa: E402
from ..utils.lampiran_unduh import (  # noqa: E402
    lampiran_tersedia,
    stream_lampiran,
    url_unduh_lampiran,
)

_RP_ATT_MODUL_URL = "receive-payments"

_RP_ATT_SQL_DAFTAR = """
    SELECT d.id, d.file_name, d.file_size, d.file_type AS mime_type,
           d.thumbnail_path AS thumbnail_url,
           d.uploaded_at, da.attachment_type, da.display_order,
           d.storage_type
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    JOIN receive_payments rp ON rp.id = da.entity_id
    WHERE da.entity_type = 'payment'
      AND da.entity_id = $1
      AND rp.tenant_id = $2
      AND da.tenant_id = $2
      AND d.tenant_id = $2
      AND d.deleted_at IS NULL
    ORDER BY da.display_order, d.uploaded_at DESC
"""

_RP_ATT_SQL_UNDUH = """
    SELECT d.file_name, d.file_path, d.file_type, d.storage_type
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    JOIN receive_payments rp ON rp.id = da.entity_id
    WHERE d.id = $1
      AND da.entity_id = $2
      AND da.entity_type = 'payment'
      AND rp.tenant_id = $3
      AND da.tenant_id = $3
      AND d.tenant_id = $3
      AND d.deleted_at IS NULL
"""


def _validasi_uuid_rp(value: str, field_name: str = "id") -> UUID:
    try:
        return UUID(str(value))
    except (ValueError, AttributeError):
        raise HTTPException(
            status_code=400, detail=f"{field_name} harus berupa UUID yang valid"
        )


def _rp_lampiran_ke_respons(rows, payment_id) -> list:
    """Bentuk respons lampiran penerimaan. `payment_id` None (induk bukan
    receive_payments, mis. jalur jurnal-saja) -> url None."""
    return [
        {
            "id": str(r["id"]),
            "file_name": r["file_name"],
            "file_size": r["file_size"],
            "mime_type": r["mime_type"],
            "url": url_unduh_lampiran(_RP_ATT_MODUL_URL, payment_id, r["id"])
            if payment_id is not None
            else None,
            "thumbnail_url": r["thumbnail_url"],
            "uploaded_at": r["uploaded_at"].isoformat()
            if r["uploaded_at"]
            else None,
            "attachment_type": r["attachment_type"],
            # 25 Sep 2026: baris 'local' lama = berkas musnah -> FE label, bukan tautan mati.
            "tersedia": lampiran_tersedia(r["storage_type"]),
        }
        for r in rows
    ]


async def check_period_is_open(conn, tenant_id: str, transaction_date) -> None:
    """Check if the accounting period for the transaction date is open."""
    period = await conn.fetchrow(
        """
        SELECT id, period_name, status FROM fiscal_periods
        WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
        ORDER BY start_date DESC LIMIT 1
        """,
        tenant_id,
        transaction_date,
    )

    if period and period["status"] in ("CLOSED", "LOCKED"):
        period_name = period["period_name"]
        period_status = period["status"].lower()
        raise HTTPException(
            status_code=403,
            detail=tg.periode_tertutup(period_name, period_status),
        )


async def get_invoice_remaining_from_journal(conn, tenant_id: str, invoice_id) -> Decimal:
    """
    Compute invoice remaining balance — delegates to the CANONICAL
    compute_ar_outstanding() (Law 16, single source of truth).

    FIX_P35_ARCANON 2026-06-17 — Layer 2: collapse parallel settlement SQL.
    Previously this function maintained its own per-invoice net-AR CTE (invoice +
    receive-payment + credit-note + deposit-application + reversal + legacy inline
    paths). That duplicated — and could diverge from — compute_ar_outstanding().
    It now reads the canonical per-invoice outstanding directly. Verified byte-equal
    across all observed invoices (incl. partial deposit applications and the legacy
    sales_invoice_payments / orphan-PAYMENT_RECEIVED cases) at migration time.

    compute_ar_outstanding() only emits rows where outstanding != 0, so a missing
    row means fully-settled (0). Returns Decimal (6b, Law 25).
    """
    result = await conn.fetchval(
        """
        SELECT COALESCE(SUM(outstanding), 0)
        FROM compute_ar_outstanding($1)
        WHERE invoice_id = $2
        """,
        tenant_id,
        invoice_id,
    )
    # 6b: Decimal. float() (387d66e0, 14 Sep) membuat create-dengan-alokasi (1278) dan
    # void (invoice_total - journal_remaining) melempar TypeError float-vs-Decimal.
    return Decimal(str(result or 0))


# =============================================================================
# LIST RECEIVE PAYMENTS
# =============================================================================


# === Journal Preview (read-only, for DirectAction confirmation card) ===


@router.post("/preview-journal")
async def preview_journal(request: Request, body: dict = Body(...)):
    """
    Dry-run journal preview for receive payment. Returns debit/credit lines WITHOUT posting.
    Used by DirectAction confirmation card to show accounting impact.
    """
    ctx = get_user_context(request)
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        total_amount = float(body.get("total_amount", 0) or 0)
        bank_account_id = body.get("bank_account_id", "")

        # Resolve bank account CoA (Law 27)
        bank_name = "Bank/Kas"
        bank_code = ""
        if bank_account_id:
            try:
                from uuid import UUID

                ba_row = await conn.fetchrow(
                    """SELECT ba.coa_id, ca.name, ca.account_code
                       FROM bank_accounts ba
                       JOIN chart_of_accounts ca ON ca.id = ba.coa_id AND ca.tenant_id = ba.tenant_id
                       WHERE ba.id = $1::uuid AND ba.tenant_id = $2""",
                    UUID(bank_account_id),
                    ctx["tenant_id"],
                )
                if ba_row:
                    bank_name = ba_row["name"]
                    bank_code = ba_row["account_code"]
            except Exception:
                pass

        # Resolve AR account via role_resolver (Law 27, Fase D2.4)
        ar_name = "Piutang Usaha"
        ar_code = ""
        try:
            ar_account_id = await resolve_account_id_by_role(
                conn, ctx["tenant_id"], AccountRole.AR_TRADE
            )
            ar_row = await conn.fetchrow(
                "SELECT name, account_code FROM chart_of_accounts WHERE id = $1",
                ar_account_id,
            )
            if ar_row:
                ar_name = ar_row["name"]
                ar_code = ar_row["account_code"]
        except Exception:
            pass

        lines = [
            {
                "account_name": bank_name,
                "account_code": bank_code,
                "debit": total_amount,
                "credit": 0,
            },
            {
                "account_name": ar_name,
                "account_code": ar_code,
                "debit": 0,
                "credit": total_amount,
            },
        ]

        return {"journal_lines": lines}


# U8: CTE penerimaan VOIDED (wrapper receive_payments.status='voided'); kolom SAMA dgn posted_items/draft_items + voided_at/void_reason.
_SQL_PENERIMAAN_VOIDED = """
                voided_items AS (
                    SELECT
                        rp.id,
                        rp.payment_number,
                        COALESCE(rp.customer_id::text, '') AS customer_id,
                        rp.customer_name,
                        rp.payment_date,
                        rp.payment_method,
                        rp.source_type,
                        rp.total_amount,
                        COALESCE(rp.allocated_amount, 0) AS allocated_amount,
                        COALESCE(rp.unapplied_amount, 0) AS unapplied_amount,
                        rp.status,
                        rp.created_at,
                        (SELECT COUNT(*) FROM receive_payment_allocations WHERE payment_id = rp.id) AS invoice_count,
                        'RECEIVE_PAYMENT' AS settlement_type,
                        NULL::text AS source_document_type,
                        NULL::text AS source_document_id,
                        NULL::text AS source_document_number,
                        rp.voided_at AS voided_at,
                        rp.void_reason AS void_reason
                    FROM receive_payments rp
                    WHERE rp.tenant_id = $1
                      AND rp.status = 'voided'
                ),"""


def _syarat_cari(search, alias: str, mulai: int) -> tuple:
    """(predikat, [parameter]) ?search= -- SATU sumber untuk daftar (alias `q`) dan /summary?search= (alias `rp`), $mulai = placeholder.
    Tanpa teks -> (None, [])."""
    from ..services.kode_order import sql_cari_so_induk
    if not isinstance(search, str) or not search:
        return None, []
    p = f"${mulai}"
    return (f"({alias}.payment_number ILIKE {p} OR {alias}.customer_name ILIKE {p} OR {alias}.customer_id::text IN (SELECT c.id::text FROM customers c WHERE c.tenant_id = $1 AND c.search_text ILIKE {p}) OR "
            + sql_cari_so_induk("receive_payment", alias, "$1", p) + ")"), [f"%{search}%"]


@router.get("", response_model=ReceivePaymentListResponse)
async def list_receive_payments(
    request: Request,
    status: Optional[Literal["all", "draft", "posted", "voided"]] = Query("all"),
    customer_id: Optional[str] = Query(None),
    payment_method: Optional[str] = Query(None),
    source_type: Optional[Literal["all", "cash", "deposit"]] = Query("all"),
    search: Optional[str] = Query(
        None, description="Search by payment number or customer name"
    ),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    sort_by: Literal[
        "payment_date", "payment_number", "customer_name", "total_amount", "created_at"
    ] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    include_voided: bool = Query(
        False, description="U8: sertakan penerimaan VOIDED (wrapper) di daftar; bawaan false = perilaku lama PERSIS"),
    # 20 Okt 2026 (PENJUALAN-SERAGAM): saring 'penerimaan saja' di SERVER (dulu FE menyaring 100 baris di klien -> total/has_more salah)
    penerimaan_saja: bool = Query(False, description="hanya penerimaan ber-wrapper (settlement_type RECEIVE_PAYMENT); false = bentuk lama"),
    aksi: Optional[Literal["belum_dialokasikan"]] = Query(None),
    with_totals: bool = Query(False),
):
    """
    List receive payments with filters and pagination.

    Law 29: Amounts derived from journal_lines (RECEIVABLE credits).
    LEFT JOIN to receive_payments wrapper for metadata.
    Includes draft payments from wrapper table (no journal yet).
    Excludes reversed journals via reversed_by_id IS NULL.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # ---------------------------------------------------------------
            # Build dynamic WHERE conditions for outer query
            # ---------------------------------------------------------------
            # U8 (5 Okt, GO MASTER): penerimaan VOIDED dulu TAK PERNAH tampil (jurnalnya dibalik -> hilang dari daftar jurnal
            # efektif; daftar kas 35 != summary 40). Aditif: baris voided HANYA bila status=voided atau include_voided=true;
            # tanpa itu SQL + respons sama persis dengan sebelumnya. `is True` (bukan truthy): pemanggil langsung tanpa
            # argumen memegang objek Query() yang truthy.
            incl_void = status == "voided" or include_voided is True
            _x_cols = ",\n                        NULL::timestamptz AS voided_at, NULL::text AS void_reason" if incl_void else ""
            _x_cte = _SQL_PENERIMAAN_VOIDED if incl_void else ""
            _x_union = "\n                    UNION ALL\n                    SELECT * FROM voided_items" if incl_void else ""
            outer_conditions = []
            params: list = [ctx["tenant_id"]]  # $1 = tenant_id (used in CTE)
            param_idx = 2

            # Status filter applied on the unified result
            if status and status != "all":
                outer_conditions.append(f"q.status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if customer_id:
                outer_conditions.append(f"q.customer_id = ${param_idx}")
                params.append(customer_id)
                param_idx += 1

            if payment_method:
                outer_conditions.append(f"q.payment_method = ${param_idx}")
                params.append(payment_method)
                param_idx += 1

            if source_type and source_type != "all":
                outer_conditions.append(f"q.source_type = ${param_idx}")
                params.append(source_type)
                param_idx += 1

            if search:  # predikat di _syarat_cari -- SATU sumber dgn /summary?search=
                _pred_cari, _par_cari = _syarat_cari(search, "q", param_idx)
                outer_conditions.append(_pred_cari)
                params.extend(_par_cari)
                param_idx += 1

            from ..services import penerimaan_daftar as _pd
            _BD = f"CASE WHEN w.id IS NOT NULL AND q.status = 'posted' THEN {_pd.sql_belum('w')} ELSE 0 END"
            _JOIN_W = "\n                LEFT JOIN receive_payments w ON w.id = q.id AND w.tenant_id = $1 AND q.settlement_type = 'RECEIVE_PAYMENT'"
            if penerimaan_saja is True:  # panggilan langsung (uji) = objek Query -> mati
                outer_conditions.append("q.settlement_type = 'RECEIVE_PAYMENT'")
            if aksi == "belum_dialokasikan":
                outer_conditions.append(f"({_BD}) > 0.005")
            _JOIN_HITUNG = _JOIN_W if (aksi == "belum_dialokasikan" or with_totals is True) else ""

            if date_from:
                outer_conditions.append(f"q.payment_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                outer_conditions.append(f"q.payment_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            outer_where = (
                (" AND " + " AND ".join(outer_conditions)) if outer_conditions else ""
            )

            # ---------------------------------------------------------------
            # Sort mapping
            # ---------------------------------------------------------------
            sort_mapping = {
                "payment_date": "q.payment_date",
                "payment_number": "q.payment_number",
                "customer_name": "q.customer_name",
                "total_amount": "q.total_amount",
                "created_at": "q.created_at",
            }
            sort_field = sort_mapping.get(sort_by, "q.created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            # ---------------------------------------------------------------
            # Unified query: journal-derived settlements + draft wrappers
            # ---------------------------------------------------------------
            limit_param = f"${param_idx}"
            params.append(limit)
            param_idx += 1

            offset_param = f"${param_idx}"
            params.append(skip)
            param_idx += 1

            base_query = f"""
                WITH settlements AS (
                    SELECT je.id AS journal_id, je.journal_number, je.journal_date,
                           je.source_id, je.source_type AS je_source_type,
                           je.created_at AS je_created_at,
                           SUM(jl.credit) AS settlement_amount
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE coa.account_type = 'RECEIVABLE' AND jl.credit > 0
                      AND je.status = 'POSTED'
                      AND je.tenant_id = $1
                      AND je.reversed_by_id IS NULL
                      -- PEMBALIK BUKAN PELUNASAN. Membatalkan faktur mengkredit
                      -- Piutang, tapi itu menghapus kewajiban -- tak ada uang
                      -- masuk. Sebelum ini REV-2609-0002..0004 (Rp 1.088.000)
                      -- tampil sebagai penerimaan "bank_transfer". Pola, bukan
                      -- satu nama: jenis pembalik baru tak boleh bocor masuk.
                      AND je.source_type <> 'REVERSAL'
                      AND right(je.source_type, 9) <> '_REVERSAL'
                    GROUP BY je.id, je.journal_number, je.journal_date,
                             je.source_id, je.source_type, je.created_at
                ),
                posted_items AS (
                    SELECT
                        COALESCE(rp.id, s.journal_id) AS id,
                        COALESCE(rp.payment_number, s.journal_number) AS payment_number,
                        COALESCE(rp.customer_id::text, cdep.customer_id::text, cn.customer_id::text, '') AS customer_id,  -- V247: ::text dwi-kompatibel
                        COALESCE(rp.customer_name, cdep.customer_name, cn.customer_name) AS customer_name,
                        COALESCE(rp.payment_date, s.journal_date) AS payment_date,
                        -- TIDAK di-COALESCE lagi: pemakaian uang muka dan nota
                        -- kredit tak punya metode bayar; mengarang
                        -- 'bank_transfer'/'cash' membuat mereka menyamar jadi
                        -- penerimaan kas.
                        rp.payment_method AS payment_method,
                        rp.source_type AS source_type,
                        s.settlement_amount AS total_amount,
                        COALESCE(rp.allocated_amount, s.settlement_amount) AS allocated_amount,
                        COALESCE(rp.unapplied_amount, 0) AS unapplied_amount,
                        COALESCE(rp.status, 'posted') AS status,
                        COALESCE(rp.created_at, s.je_created_at) AS created_at,
                        COALESCE(
                            (SELECT COUNT(*) FROM receive_payment_allocations WHERE payment_id = rp.id),
                            0
                        ) AS invoice_count,
                        CASE WHEN rp.id IS NOT NULL THEN 'RECEIVE_PAYMENT'
                             ELSE s.je_source_type END AS settlement_type,
                        CASE WHEN rp.id IS NULL AND s.je_source_type = 'DEPOSIT_APPLICATION' THEN 'customer_deposit'
                             WHEN rp.id IS NULL AND s.je_source_type = 'CREDIT_NOTE' THEN 'credit_note'
                        END AS source_document_type,
                        CASE WHEN rp.id IS NULL THEN COALESCE(cdep.id::text, cn.id::text) END AS source_document_id,
                        CASE WHEN rp.id IS NULL THEN COALESCE(cdep.deposit_number, cn.credit_note_number) END AS source_document_number{_x_cols}
                    FROM settlements s
                    LEFT JOIN receive_payments rp
                        ON (rp.journal_id = s.journal_id OR rp.id = s.source_id)
                        AND rp.tenant_id = $1
                    LEFT JOIN customer_deposits cdep
                        ON s.je_source_type = 'DEPOSIT_APPLICATION'
                        AND cdep.id::text = s.source_id::text AND cdep.tenant_id = $1
                    LEFT JOIN credit_notes cn
                        ON s.je_source_type = 'CREDIT_NOTE'
                        AND cn.id::text = s.source_id::text AND cn.tenant_id = $1
                ),
                draft_items AS (
                    SELECT
                        rp.id,
                        rp.payment_number,
                        COALESCE(rp.customer_id::text, '') AS customer_id,
                        rp.customer_name,
                        rp.payment_date,
                        rp.payment_method,
                        rp.source_type,
                        rp.total_amount,
                        COALESCE(rp.allocated_amount, 0) AS allocated_amount,
                        COALESCE(rp.unapplied_amount, 0) AS unapplied_amount,
                        rp.status,
                        rp.created_at,
                        (SELECT COUNT(*) FROM receive_payment_allocations WHERE payment_id = rp.id) AS invoice_count,
                        'RECEIVE_PAYMENT' AS settlement_type,
                        NULL::text AS source_document_type,
                        NULL::text AS source_document_id,
                        NULL::text AS source_document_number{_x_cols}
                    FROM receive_payments rp
                    WHERE rp.tenant_id = $1
                      AND rp.status = 'draft'
                ),{_x_cte}
                unified AS (
                    SELECT * FROM posted_items
                    UNION ALL
                    SELECT * FROM draft_items{_x_union}
                )
                SELECT * FROM unified q{_JOIN_HITUNG}
                WHERE TRUE {outer_where}
                ORDER BY {sort_field} {sort_dir}, q.id
                LIMIT {limit_param} OFFSET {offset_param}
            """  # nosec B608

            # Count query (same CTEs, just COUNT)
            count_query = f"""
                WITH settlements AS (
                    SELECT je.id AS journal_id, je.journal_number, je.journal_date,
                           je.source_id, je.source_type AS je_source_type,
                           je.created_at AS je_created_at,
                           SUM(jl.credit) AS settlement_amount
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE coa.account_type = 'RECEIVABLE' AND jl.credit > 0
                      AND je.status = 'POSTED'
                      AND je.tenant_id = $1
                      AND je.reversed_by_id IS NULL
                      -- PEMBALIK BUKAN PELUNASAN. Membatalkan faktur mengkredit
                      -- Piutang, tapi itu menghapus kewajiban -- tak ada uang
                      -- masuk. Sebelum ini REV-2609-0002..0004 (Rp 1.088.000)
                      -- tampil sebagai penerimaan "bank_transfer". Pola, bukan
                      -- satu nama: jenis pembalik baru tak boleh bocor masuk.
                      AND je.source_type <> 'REVERSAL'
                      AND right(je.source_type, 9) <> '_REVERSAL'
                    GROUP BY je.id, je.journal_number, je.journal_date,
                             je.source_id, je.source_type, je.created_at
                ),
                posted_items AS (
                    SELECT
                        COALESCE(rp.id, s.journal_id) AS id,
                        COALESCE(rp.payment_number, s.journal_number) AS payment_number,
                        COALESCE(rp.customer_id::text, cdep.customer_id::text, cn.customer_id::text, '') AS customer_id,  -- V247: ::text dwi-kompatibel
                        COALESCE(rp.customer_name, cdep.customer_name, cn.customer_name) AS customer_name,
                        COALESCE(rp.payment_date, s.journal_date) AS payment_date,
                        -- TIDAK di-COALESCE lagi: pemakaian uang muka dan nota
                        -- kredit tak punya metode bayar; mengarang
                        -- 'bank_transfer'/'cash' membuat mereka menyamar jadi
                        -- penerimaan kas.
                        rp.payment_method AS payment_method,
                        rp.source_type AS source_type,
                        s.settlement_amount AS total_amount,
                        COALESCE(rp.allocated_amount, s.settlement_amount) AS allocated_amount,
                        COALESCE(rp.unapplied_amount, 0) AS unapplied_amount,
                        COALESCE(rp.status, 'posted') AS status,
                        COALESCE(rp.created_at, s.je_created_at) AS created_at,
                        0 AS invoice_count,
                        CASE WHEN rp.id IS NOT NULL THEN 'RECEIVE_PAYMENT'
                             ELSE s.je_source_type END AS settlement_type,
                        CASE WHEN rp.id IS NULL AND s.je_source_type = 'DEPOSIT_APPLICATION' THEN 'customer_deposit'
                             WHEN rp.id IS NULL AND s.je_source_type = 'CREDIT_NOTE' THEN 'credit_note'
                        END AS source_document_type,
                        CASE WHEN rp.id IS NULL THEN COALESCE(cdep.id::text, cn.id::text) END AS source_document_id,
                        CASE WHEN rp.id IS NULL THEN COALESCE(cdep.deposit_number, cn.credit_note_number) END AS source_document_number{_x_cols}
                    FROM settlements s
                    LEFT JOIN receive_payments rp
                        ON (rp.journal_id = s.journal_id OR rp.id = s.source_id)
                        AND rp.tenant_id = $1
                    LEFT JOIN customer_deposits cdep
                        ON s.je_source_type = 'DEPOSIT_APPLICATION'
                        AND cdep.id::text = s.source_id::text AND cdep.tenant_id = $1
                    LEFT JOIN credit_notes cn
                        ON s.je_source_type = 'CREDIT_NOTE'
                        AND cn.id::text = s.source_id::text AND cn.tenant_id = $1
                ),
                draft_items AS (
                    SELECT
                        rp.id,
                        rp.payment_number,
                        COALESCE(rp.customer_id::text, '') AS customer_id,
                        rp.customer_name,
                        rp.payment_date,
                        rp.payment_method,
                        rp.source_type,
                        rp.total_amount,
                        COALESCE(rp.allocated_amount, 0) AS allocated_amount,
                        COALESCE(rp.unapplied_amount, 0) AS unapplied_amount,
                        rp.status,
                        rp.created_at,
                        0 AS invoice_count,
                        'RECEIVE_PAYMENT' AS settlement_type,
                        NULL::text AS source_document_type,
                        NULL::text AS source_document_id,
                        NULL::text AS source_document_number{_x_cols}
                    FROM receive_payments rp
                    WHERE rp.tenant_id = $1
                      AND rp.status = 'draft'
                ),{_x_cte}
                unified AS (
                    SELECT * FROM posted_items
                    UNION ALL
                    SELECT * FROM draft_items{_x_union}
                )
                SELECT COUNT(*) FROM unified q{_JOIN_HITUNG}
                WHERE TRUE {outer_where}
            """  # nosec B608

            # Execute count (pass all params except limit/offset)
            count_params = params[:-2]  # exclude limit and offset
            total = await conn.fetchval(count_query, *count_params)

            # Execute main query
            rows = await conn.fetch(base_query, *params)

            # 20 Okt 2026: belum_dialokasikan/aksi/alokasi_keadaan TURUNAN alokasi aktif (batch halaman), bukan cache wrapper
            _wr = [r["id"] for r in rows if r["settlement_type"] == "RECEIVE_PAYMENT"]
            _ba = await _pd.bruto_dialokasi(conn, ctx["tenant_id"], _wr)
            items = [
                {
                    "id": str(row["id"]),
                    "payment_number": row["payment_number"],
                    "customer_id": str(row["customer_id"])
                    if row["customer_id"]
                    else None,
                    "customer_name": row["customer_name"],
                    "payment_date": row["payment_date"].isoformat()
                    if hasattr(row["payment_date"], "isoformat")
                    else str(row["payment_date"]),
                    "payment_method": row["payment_method"],
                    "method_label": label_metode_layar(row["payment_method"]),
                    "source_type": row["source_type"],
                    "total_amount": row["total_amount"],
                    "allocated_amount": row["allocated_amount"] or 0,
                    "unapplied_amount": row["unapplied_amount"] or 0,
                    "status": row["status"],
                    "invoice_count": row["invoice_count"] or 0,
                    "created_at": row["created_at"].isoformat()
                    if hasattr(row["created_at"], "isoformat")
                    else str(row["created_at"]),
                    "settlement_type": row["settlement_type"],
                    "source_document_type": row["source_document_type"],
                    "source_document_id": row["source_document_id"],
                    "source_document_number": row["source_document_number"],
                    **_pd.dengan_turunan(_pd.alokasi_fakta(row["settlement_type"] == "RECEIVE_PAYMENT", row["status"], *_ba.get(row["id"], (None, None)))),
                }
                for row in rows
            ]

            # documents[]/doc_count = bundel /receive-payments/{id}/documents tanpa rekap (SATU definisi, batch per halaman)
            _kel = await _pd.kelompok_untuk(conn, ctx["tenant_id"], [{"id": i} for i in _wr])
            for it, row in zip(items, rows):
                it["documents"] = _pd.documents_baris(_kel.get(row["id"], []))
                it["doc_count"] = len(it["documents"])

            from ..services.kode_order import tempel_kode as _tempel_kode
            await _tempel_kode(conn, ctx["tenant_id"], "receive_payment", items)
            hasil = {
                "items": items,
                "total": total or 0,
                "has_more": (skip + limit) < (total or 0),
            }
            if with_totals is True:  # agregat atas WHERE yang SAMA dgn COUNT; sum_total tanpa voided (uang tak masuk)
                _tot = await conn.fetchrow(count_query.replace(
                    "SELECT COUNT(*) FROM unified q",
                    f"SELECT COALESCE(SUM(q.total_amount) FILTER (WHERE {SG.sql_berlaku('receive_payment', 'q.status')}), 0) AS st, COALESCE(SUM({_BD}), 0) AS ss FROM unified q", 1),
                    *count_params)
                hasil["sum_total"], hasil["sum_sisa"] = float(_tot["st"] or 0), float(_tot["ss"] or 0)
            if not incl_void:
                return hasil  # bentuk lama PERSIS (response_model lama)
            # U8: koersi angka SAMA dgn response_model (model_dump json), lalu tambah voided_at + void_reason per baris
            from fastapi.responses import JSONResponse
            keluar = ReceivePaymentListResponse(**hasil).model_dump(mode="json")
            for _k in ("sum_total", "sum_sisa"):  # aditif: kunci total hanya bila with_totals (bentuk lama PERSIS bila tidak)
                if keluar.get(_k) is None:
                    keluar.pop(_k, None)
            for it, row in zip(keluar["items"], rows):
                it["voided_at"] = row["voided_at"].isoformat() if row["voided_at"] else None
                it["void_reason"] = row["void_reason"]
            return JSONResponse(keluar)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing receive payments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar penerimaan.")


# =============================================================================
# SUMMARY
# =============================================================================


@router.get("/metode-bayar")
async def metode_bayar_penerimaan(request: Request, bank_account_id: str = Query(..., max_length=36)):
    """Pilihan metode penerimaan untuk akun Kas/Bank terpilih (data server; FE tak menebak). Baca saja; izin = baca penerimaan."""
    from ..utils.metode_pembayaran import daftar_metode, jenis_akun_kas_bank
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, "data": daftar_metode(await jenis_akun_kas_bank(conn, ctx["tenant_id"], bank_account_id))}


@router.get("/summary", response_model=ReceivePaymentSummaryResponse)
async def get_receive_payments_summary(request: Request, search: Optional[str] = Query(None)):
    """Ringkasan penerimaan pembayaran + periode HARI INI / MINGGU INI / BULAN INI.

    amount_today/amount_this_week/amount_this_month (+ count_*) — tanggal BISNIS tenant
    (bukan UTC); minggu = SENIN s/d MINGGU; bulan = kalender; hanya status posted, uang dari
    jurnal (sama dengan total_received). Batas dikirim di `period`. `by_method` = rincian
    per payment_method untuk total + tiap periode (Σ-nya == angka induk). Definisi: services/rp_periode.py.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # Law 16: hitungan dari tabel, uang dari jurnal. Periode HARI INI / MINGGU INI /
            # BULAN INI (25 Sep 2026): tanggal BISNIS tenant, minggu Senin–Minggu — definisi di
            # services/rp_periode.py. Satu kueri.
            batas = batas_periode(await tanggal_dokumen(conn, ctx["tenant_id"]))
            argumen = argumen_kueri(ctx["tenant_id"], batas)
            # 20 Okt 2026 (PENJUALAN-SERAGAM): ?search= membatasi SEMUA hitungan/uang penerimaan ber-wrapper (predikat daftar, _syarat_cari);
            # total_settled_noncash (pelunasan non-kas) tetap seluruh tenant. Tanpa search = konstanta SQL apa adanya.
            from ..services import penerimaan_daftar as _pd
            _cari, _par_cari = _syarat_cari(search, "rp", 7)
            sql_ringkasan = SQL_RINGKASAN + f"  AND {_cari}\n" if _cari else SQL_RINGKASAN
            sql_per_metode = SQL_PER_METODE.replace("    GROUP BY rp.payment_method", f"      AND {_cari}\n    GROUP BY rp.payment_method") if _cari else SQL_PER_METODE
            row = await conn.fetchrow(sql_ringkasan, *argumen, *_par_cari)
            per_metode = await conn.fetch(sql_per_metode, *argumen, *_par_cari)
            belum = await conn.fetchrow(
                f"SELECT COUNT(*) FILTER (WHERE b > 0.005) AS n, COALESCE(SUM(b) FILTER (WHERE b > 0.005), 0) AS v FROM "
                f"(SELECT {_pd.sql_belum('rp')} AS b FROM receive_payments rp WHERE rp.tenant_id = $1 AND rp.status = 'posted'"
                + (f" AND {_cari.replace('$7', '$2')}" if _cari else "") + ") x", ctx["tenant_id"], *_par_cari) or {}

            # PELUNASAN NON-KAS -- supaya ringkasan dan daftar bisa dicocokkan.
            # Daftar (Law 29) memuat setiap kredit Piutang; `total_received`
            # sengaja hanya uang masuk. Sebelum ini selisih ~Rp 22,7 jt antara
            # keduanya tak punya nama. Invarian:
            #   Σ total_amount baris posted di daftar
            #     = total_received + total_settled_noncash
            noncash = await conn.fetchval(
                """
                SELECT COALESCE(SUM(jl.credit), 0)
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE je.tenant_id = $1 AND je.status = 'POSTED'
                  AND je.reversed_by_id IS NULL
                  AND coa.account_type = 'RECEIVABLE' AND jl.credit > 0
                  AND je.source_type <> 'REVERSAL'
                  AND right(je.source_type, 9) <> '_REVERSAL'
                  AND NOT EXISTS (
                      SELECT 1 FROM receive_payments rp
                      WHERE (rp.journal_id = je.id OR rp.id = je.source_id)
                        AND rp.tenant_id = $1)
                """,
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "data": {
                    "total_settled_noncash": float(noncash or 0),
                    "total": row["total"] or 0,
                    "draft_count": row["draft_count"] or 0,
                    "posted_count": row["posted_count"] or 0,
                    "voided_count": row["voided_count"] or 0,
                    "total_received": float(row["total_received"] or 0),
                    "total_allocated": float(row["total_allocated"] or 0),
                    "total_unapplied": float(row["total_unapplied"] or 0),
                    "belum_dialokasikan_count": belum.get("n") or 0,  # pill AKSI (turunan alokasi aktif; = ?aksi=belum_dialokasikan)
                    "belum_dialokasikan_value": float(belum.get("v") or 0),
                    **medan_periode(row, batas),
                    "by_method": rincian_metode(per_metode, METODE_SAH),
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting receive payments summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan.")


# =============================================================================
# GET RECEIVE PAYMENT DETAIL
# =============================================================================


from ..services import penerimaan_daftar as _penerimaan_daftar  # noqa: E402
# paritas detail == baris daftar (21 Okt 2026): detail baris non-wrapper (jurnal) = alokasi 'tanpa' (fungsi SAMA dgn daftar)
_PARITAS_JURNAL = _penerimaan_daftar.alokasi_fakta(False, None, None, None)


@router.get("/{payment_id}", response_model=ReceivePaymentDetailResponse)
async def get_receive_payment(request: Request, payment_id: UUID):
    """Get detailed information for a receive payment."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # Get payment with related data
            payment = await conn.fetchrow(
                """
                SELECT rp.*,
                       sd.deposit_number as source_deposit_number,
                       cd.deposit_number as created_deposit_number
                FROM receive_payments rp
                LEFT JOIN customer_deposits sd ON rp.source_deposit_id = sd.id
                LEFT JOIN customer_deposits cd ON rp.created_deposit_id = cd.id
                WHERE rp.id = $1 AND rp.tenant_id = $2
            """,
                payment_id,
                ctx["tenant_id"],
            )

            if not payment:
                # --- Law 29 fallback: try as journal_entries.id ---
                journal_row = await conn.fetchrow(
                    """
                    SELECT je.id, je.journal_number, je.journal_date, je.description,
                           je.source_type, je.source_id, je.status,
                           je.created_at, je.created_by
                    FROM journal_entries je
                    WHERE je.id = $1 AND je.tenant_id = $2
                      -- Dulu `= 'PAYMENT_RECEIVED'`: nama yang NOL di seluruh
                      -- tabel (DB memakai RECEIVE_PAYMENT). Cadangan ini tak
                      -- pernah bisa cocok, jadi setiap baris non-kas di daftar
                      -- menjawab 404 saat diketuk. Pembalik sengaja TIDAK
                      -- ikut: ia bukan pelunasan, dan tak ada di daftar.
                      AND je.source_type IN ('RECEIVE_PAYMENT', 'DEPOSIT_APPLICATION', 'CREDIT_NOTE')
                    """,
                    payment_id,
                    ctx["tenant_id"],
                )

                if not journal_row:
                    raise HTTPException(
                        status_code=404, detail="Penerimaan pembayaran tidak ditemukan."
                    )

                # Try reverse lookup via source_id
                if journal_row["source_id"]:
                    payment = await conn.fetchrow(
                        """
                        SELECT rp.*,
                               sd.deposit_number as source_deposit_number,
                               cd.deposit_number as created_deposit_number
                        FROM receive_payments rp
                        LEFT JOIN customer_deposits sd ON rp.source_deposit_id = sd.id
                        LEFT JOIN customer_deposits cd ON rp.created_deposit_id = cd.id
                        WHERE rp.id = $1 AND rp.tenant_id = $2
                        """,
                        journal_row["source_id"],
                        ctx["tenant_id"],
                    )

                if not payment:
                    # Journal-only: construct response from journal data
                    settlement_amount = await conn.fetchval(
                        """
                        SELECT COALESCE(SUM(jl.credit), 0)
                        FROM journal_lines jl
                        JOIN chart_of_accounts coa ON coa.id = jl.account_id
                        WHERE jl.journal_id = $1
                          AND coa.account_type = 'RECEIVABLE' AND jl.credit > 0
                        """,
                        journal_row["id"],
                    )

                    # Dokumen asal (uang muka / nota kredit) -- sumber
                    # pelanggan dan nomor dokumen yang sahih.
                    dok_tipe = dok_id = dok_nomor = dok_pelanggan_id = None
                    dok_pelanggan = None
                    if journal_row["source_id"] and journal_row["source_type"] in (
                        "DEPOSIT_APPLICATION",
                        "CREDIT_NOTE",
                    ):
                        if journal_row["source_type"] == "DEPOSIT_APPLICATION":
                            dok = await conn.fetchrow(
                                """SELECT id::text AS id, deposit_number AS nomor,
                                          customer_id, customer_name
                                   FROM customer_deposits
                                   WHERE id::text = $1::text AND tenant_id = $2""",
                                str(journal_row["source_id"]),
                                ctx["tenant_id"],
                            )
                            dok_tipe = "customer_deposit"
                        else:
                            dok = await conn.fetchrow(
                                """SELECT id::text AS id, credit_note_number AS nomor,
                                          customer_id, customer_name
                                   FROM credit_notes
                                   WHERE id::text = $1::text AND tenant_id = $2""",
                                str(journal_row["source_id"]),
                                ctx["tenant_id"],
                            )
                            dok_tipe = "credit_note"
                        if dok:
                            dok_id, dok_nomor = dok["id"], dok["nomor"]
                            dok_pelanggan_id = dok["customer_id"]
                            dok_pelanggan = dok["customer_name"]

                    # Parse customer name from description
                    desc = journal_row["description"] or ""
                    # NULL bila tak diketahui -- dulu karangan 'Settlement'.
                    customer_name = dok_pelanggan
                    for prefix in ([] if customer_name else [
                        "Penerimaan dari ",
                        "Payment received from ",
                        "Receive payment from ",
                        "Pembayaran dari ",
                    ]):
                        if desc.startswith(prefix):
                            customer_name = desc[len(prefix) :]
                            break

                    je_status = (journal_row["status"] or "POSTED").upper()
                    mapped_status = (
                        "posted"
                        if je_status == "POSTED"
                        else "draft"
                        if je_status == "DRAFT"
                        else "voided"
                    )

                    # Fetch attachments for journal-only path
                    jo_attachment_rows = await conn.fetch(
                        """SELECT d.id, d.file_name, d.file_size, d.file_type as mime_type,
                          d.thumbnail_path as thumbnail_url,
                          d.uploaded_at, da.attachment_type, d.storage_type
                   FROM document_attachments da
                   JOIN documents d ON da.document_id = d.id
                   WHERE da.tenant_id = $1 AND da.entity_type = 'payment' AND da.entity_id = $2::uuid
                     AND d.deleted_at IS NULL
                   ORDER BY da.display_order, d.uploaded_at DESC""",
                        ctx["tenant_id"],
                        str(journal_row["id"]),
                    )
                    # Unit 1a: induk jalur ini JURNAL, bukan receive_payments;
                    # rute download penerimaan memverifikasi induk di
                    # receive_payments, jadi url = None (bukan tautan yang
                    # pasti 404, bukan file_url mentah). Diukur 24 Sep: 0 baris.
                    jo_attachments = _rp_lampiran_ke_respons(
                        jo_attachment_rows, None
                    )

                    return {
                        "success": True,
                        "data": {
                            # paritas detail == baris daftar: baris non-wrapper (jurnal) -> alokasi 'tanpa', tanpa dokumen
                            **_PARITAS_JURNAL,
                            "invoice_count": 0, "documents": [], "doc_count": 0,
                            "id": str(journal_row["id"]),
                            "payment_number": journal_row["journal_number"],
                            "customer_id": str(dok_pelanggan_id)
                            if dok_pelanggan_id
                            else None,
                            "customer_name": customer_name,
                            "payment_date": journal_row["journal_date"].isoformat()
                            if journal_row["journal_date"]
                            else None,
                            # Nol karangan: jalur ini BUKAN receive_payments.
                            "payment_method": None,
                            "bank_account_id": None,
                            "bank_account_name": None,
                            "source_type": None,
                            "source_deposit_id": "",
                            "source_deposit_number": "",
                            "total_amount": float(settlement_amount),
                            "allocated_amount": float(settlement_amount),
                            "unapplied_amount": 0,
                            "discount_amount": 0,
                            "discount_account_id": "",
                            "status": mapped_status,
                            "reference_number": "",
                            "notes": desc or None,
                            "journal_id": str(journal_row["id"]),
                            "journal_number": journal_row["journal_number"],
                            "void_journal_id": "",
                            "created_deposit_id": "",
                            "created_deposit_number": "",
                            "allocations": [],
                            "posted_at": journal_row["created_at"].isoformat()
                            if journal_row["created_at"]
                            else None,
                            "posted_by": str(journal_row["created_by"])
                            if journal_row["created_by"]
                            else None,
                            "voided_at": None,
                            "voided_by": None,
                            "void_reason": None,
                            "created_at": journal_row["created_at"].isoformat()
                            if journal_row["created_at"]
                            else None,
                            "updated_at": journal_row["created_at"].isoformat()
                            if journal_row["created_at"]
                            else None,
                            "created_by": str(journal_row["created_by"])
                            if journal_row["created_by"]
                            else None,
                            "is_journal_only": True,
                            "settlement_type": journal_row["source_type"],
                            "source_document_type": dok_tipe,
                            "source_document_id": dok_id,
                            "source_document_number": dok_nomor,
                            "currency_code": "IDR",
                            "exchange_rate": 1,
                            "amount_in_base_currency": float(settlement_amount),
                            "bank_fee_amount": 0,
                            "bank_fee_account_id": "",
                            "check_number": "",
                            "check_due_date": "",
                            "check_bank_name": "",
                            "attachments": jo_attachments,
                            "tags": [],
                        },
                    }

            # Get allocations
            # L3: + status/reversed_at alokasi dan nomor jurnal lepas-nya (alokasi yang dilepas dulu
            # tampil seolah masih berlaku). Semua alokasi, aktif DAN dilepas (riwayat).
            allocations = await conn.fetch(
                """
                SELECT rpa.*, uj.journal_number AS unapply_journal_number
                FROM receive_payment_allocations rpa
                LEFT JOIN journal_entries uj ON uj.id = rpa.unapply_journal_id AND uj.tenant_id = $2
                WHERE rpa.payment_id = $1 AND rpa.tenant_id = $2
                ORDER BY rpa.created_at
            """,
                payment_id,
                ctx["tenant_id"],
            )

            # Fetch attachments
            attachment_rows = await conn.fetch(
                """SELECT d.id, d.file_name, d.file_size, d.file_type as mime_type,
                          d.thumbnail_path as thumbnail_url,
                          d.uploaded_at, da.attachment_type, d.storage_type
                   FROM document_attachments da
                   JOIN documents d ON da.document_id = d.id
                   WHERE da.tenant_id = $1 AND da.entity_type = 'payment' AND da.entity_id = $2::uuid
                     AND d.deleted_at IS NULL
                   ORDER BY da.display_order, d.uploaded_at DESC""",
                ctx["tenant_id"],
                str(payment["id"]),
            )
            attachments = _rp_lampiran_ke_respons(attachment_rows, payment["id"])

            from ..services.kode_order import tempel_kode as _tempel_kode
            _kode = (await _tempel_kode(conn, ctx["tenant_id"], "receive_payment", [{"id": payment["id"]}]))[0]
            _kode.pop("id")
            # paritas detail == baris daftar (21 Okt 2026): fungsi SAMA dgn list_receive_payments (bruto_dialokasi, alokasi_fakta, kelompok_untuk)
            from ..services import penerimaan_daftar as _pd_d
            _ba_d = await _pd_d.bruto_dialokasi(conn, ctx["tenant_id"], [payment["id"]])
            _kel_d = await _pd_d.kelompok_untuk(conn, ctx["tenant_id"], [{"id": payment["id"]}])
            _docs_d = _pd_d.documents_baris(_kel_d.get(payment["id"], []))
            _paritas = {**_pd_d.dengan_turunan(_pd_d.alokasi_fakta(True, payment["status"], *_ba_d.get(payment["id"], (None, None)))),
                        "invoice_count": len(allocations), "documents": _docs_d, "doc_count": len(_docs_d)}
            return {
                "success": True,
                "data": {
                    **_kode,
                    **_paritas,
                    "aksi_tersedia": await aksi_tersedia_rp(conn, ctx, payment["id"]),  # gelombang 3 J1b: satu transaksi READ ONLY
                    "id": str(payment["id"]),
                    "payment_number": payment["payment_number"],
                    "customer_id": str(payment["customer_id"])
                    if payment["customer_id"]
                    else None,
                    "customer_name": payment["customer_name"],
                    "payment_date": payment["payment_date"].isoformat(),
                    "payment_method": payment["payment_method"],
                    "method_label": label_metode_layar(payment["payment_method"]),
                    "bank_account_id": str(payment["bank_account_id"]),
                    "bank_account_name": payment["bank_account_name"],
                    "source_type": payment["source_type"],
                    # Jalur normal = penerimaan sungguhan. Medan yang sama
                    # dengan baris daftar, supaya detail dan daftar tak
                    # berbeda pendapat tentang jenis satu dokumen yang sama.
                    "settlement_type": "RECEIVE_PAYMENT",
                    "source_document_type": None,
                    "source_document_id": None,
                    "source_document_number": None,
                    "source_deposit_id": str(payment["source_deposit_id"])
                    if payment["source_deposit_id"]
                    else None,
                    "source_deposit_number": payment["source_deposit_number"],
                    "total_amount": payment["total_amount"],
                    # koreksi cache 21 Okt: posted wrapper -> turunan alokasi aktif (_paritas); lainnya kolom cache apa adanya
                    "allocated_amount": _paritas.get("allocated_amount", payment["allocated_amount"] or 0),
                    "unapplied_amount": _paritas.get("unapplied_amount", payment["unapplied_amount"] or 0),
                    "discount_amount": payment["discount_amount"] or 0,
                    "discount_account_id": str(payment["discount_account_id"])
                    if payment["discount_account_id"]
                    else None,
                    "status": payment["status"],
                    "reference_number": payment["reference_number"],
                    "notes": payment["notes"],
                    "journal_id": str(payment["journal_id"])
                    if payment["journal_id"]
                    else None,
                    "journal_number": payment["journal_number"],
                    "void_journal_id": str(payment["void_journal_id"])
                    if payment["void_journal_id"]
                    else None,
                    "created_deposit_id": str(payment["created_deposit_id"])
                    if payment["created_deposit_id"]
                    else None,
                    "created_deposit_number": payment["created_deposit_number"],
                    "allocations": [
                        {
                            "id": str(alloc["id"]),
                            "status": "reversed" if alloc["status"] == "reversed" else "active",
                            # turunan TAMPILAN (MASTER 5 Okt): alokasi penerimaan void tetap 'active' di DB (angka
                            # piutang dari jurnal, tak bergantung status ini) -> layar 'voided'; dilepas tetap 'reversed'.
                            "status_detail": ("reversed" if alloc["status"] == "reversed"
                                              else "voided" if payment["status"] in ("void", "voided") else "active"),
                            "reversed_at": alloc["reversed_at"].isoformat() if alloc["reversed_at"] else None,
                            "unapply_journal_number": alloc["unapply_journal_number"],
                            "invoice_id": str(alloc["invoice_id"]),
                            "invoice_number": alloc["invoice_number"],
                            "invoice_amount": alloc["invoice_amount"],
                            "remaining_before": alloc["remaining_before"],
                            "amount_applied": alloc["amount_applied"],
                            "remaining_after": alloc["remaining_after"],
                        }
                        for alloc in allocations
                    ],
                    "posted_at": payment["posted_at"].isoformat()
                    if payment["posted_at"]
                    else None,
                    "posted_by": str(payment["posted_by"])
                    if payment["posted_by"]
                    else None,
                    "voided_at": payment["voided_at"].isoformat()
                    if payment["voided_at"]
                    else None,
                    "voided_by": str(payment["voided_by"])
                    if payment["voided_by"]
                    else None,
                    "void_reason": payment["void_reason"],
                    "created_at": payment["created_at"].isoformat(),
                    "updated_at": payment["updated_at"].isoformat(),
                    "created_by": str(payment["created_by"])
                    if payment["created_by"]
                    else None,
                    "attachments": attachments,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting receive payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat penerimaan.")


# =============================================================================
# CREATE RECEIVE PAYMENT
# =============================================================================


def _sidik_penerimaan(body) -> str:
    """Sidik isi penerimaan untuk kunci klien (C2). Nominal lewat _norm_amount: 100000 dan
    100000.00 = maksud SAMA (Law 14) -> sidik sama; urutan alokasi tak mengubah sidik."""
    d = body.model_dump(mode="json")
    d["total_amount"] = _norm_amount(body.total_amount)
    d["discount_amount"] = _norm_amount(body.discount_amount)
    d["allocations"] = sorted(
        f"{a.invoice_id}:{_norm_amount(a.amount_applied)}" for a in body.allocations
    )
    return hash_payload(d)


def tolak_sumber_deposit():
    """U6 (4 Okt 2026, putusan MASTER 'Opsi A'): penerimaan BERSUMBER uang muka (source_type='deposit') dihentikan.
    Uang muka dipakai lewat jalur resminya, Terapkan uang muka (POST /customer-deposits/{id}/apply, jurnal
    DEPOSIT_APPLICATION per penerapan). Alasan terukur: 0 baris prod, tanpa produsen FE/agen, dan jalur BUAT lamanya
    cacat (satu baris aplikasi per alokasi dgn journal_id yang sama vs UNIQUE uq_cda_journal_id -> 500 bila >=2
    alokasi). Menambah pagar, bukan mencabutnya."""
    raise HTTPException(status_code=422, detail={
        "code": "RP_SUMBER_DEPOSIT_DIHENTIKAN",
        "message": "Pembayaran dari uang muka tidak lewat Penerimaan. Gunakan Terapkan uang muka pada uang muka itu."})


def _kalimat_alokasi_melebihi(diterapkan, sisa) -> str:
    """Kalimat SATU sumber (DRAF-CEK-SISA 2 Nov 2026): buat penerimaan (_periksa_penerimaan) DAN posting draf (_periksa_sisa_draf)."""
    return f"Alokasi {tg.rp(diterapkan)} melebihi sisa tagihan faktur {tg.rp(sisa)}."


async def _periksa_sisa_draf(conn, tid: str, payment_id, kunci: bool) -> list:
    """DRAF-CEK-SISA (2 Nov 2026; putusan LANGSUNG pemilik: periksa ulang & tolak, cegah piutang minus): posting DRAF memeriksa
    ULANG tiap alokasi aktif terhadap sisa faktur SEKARANG (get_invoice_remaining_from_journal -- sumber SAMA dengan validator buat,
    Law 1/16). kunci=True (rute posting): faktur FOR UPDATE seperti buat (Law 13). kunci=False (pratinjau): baca saja.
    -> blok [{code: RP_ALLOCATION_EXCEEDS, message}] (kalimat SAMA dengan buat)."""
    blok = []
    for a in await conn.fetch(
            "SELECT invoice_id, amount_applied FROM receive_payment_allocations WHERE payment_id = $1 AND tenant_id = $2 "
            "AND COALESCE(status, 'active') <> 'reversed' ORDER BY created_at", payment_id, tid):
        if kunci:
            await conn.fetchval("SELECT id FROM sales_invoices WHERE id = $1 AND tenant_id = $2 FOR UPDATE", a["invoice_id"], tid)
        sisa = await get_invoice_remaining_from_journal(conn, tid, a["invoice_id"])
        if a["amount_applied"] > sisa:
            blok.append({"code": "RP_ALLOCATION_EXCEEDS", "message": _kalimat_alokasi_melebihi(a["amount_applied"], sisa)})
    return blok


def _KUNCI(kunci: bool) -> str:
    return " FOR UPDATE" if kunci else ""


async def _periksa_penerimaan(conn, ctx: dict, body: CreateReceivePaymentRequest, kunci: bool = True) -> dict:
    """U-P4b-1 (2 Nov 2026): PEMERIKSAAN buat penerimaan -- dipindah UTUH dari buat_penerimaan (SQL, urutan, galat sama;
    kunci=True = FOR UPDATE persis seperti dulu). Galat pertama -> HTTPException 400 (sama). Dipakai buat_penerimaan
    (kunci=True) DAN pratinjau READ ONLY (kunci=False, tanpa FOR UPDATE). Mengubah body seperti dulu (bank_account_id ->
    CoA, nama terisi). -> nilai yang dipakai penulis."""
    if body.source_type == "deposit":  # U6: sebelum kueri/penulisan apa pun
        tolak_sumber_deposit()
    # Check if accounting period is open (only if not saving as draft)
    if not body.save_as_draft:
        await check_period_is_open(
            conn, ctx["tenant_id"], body.payment_date
        )

    # 12 Des (tiket metode-ikut-akun): metode harus termasuk pilihan JENIS akun terpilih (flag gelap metode_bayar_ikut_akun_v1; mati = perilaku lama)
    from ..utils.metode_pembayaran import periksa_metode_cocok
    _tak = await periksa_metode_cocok(conn, str(ctx["tenant_id"]), body.bank_account_id, body.payment_method) if body.bank_account_id else None
    if _tak:
        raise HTTPException(status_code=400, detail=_tak[1])

    # B1a giro (V522): akun Dr = peran CHEQUE_RECEIVABLE, diselesaikan SERVER (klien tak memilih akun)
    giro = None
    if body.payment_method == "giro":
        from ..services.giro_penerimaan import periksa_giro
        giro = await periksa_giro(conn, str(ctx["tenant_id"]), body, tulis=kunci)
        body.bank_account_id = giro["akun_id"]

    # Validate bank account exists and is asset type
    # Support both CoA UUID and bank_accounts UUID
    bank_account_uuid = UUID(body.bank_account_id)
    bank_account = await conn.fetchrow(
        """
        SELECT id, account_code, name, account_type, is_active, is_header
        FROM chart_of_accounts
        WHERE id = $1 AND tenant_id = $2""" + _KUNCI(kunci) + """
    """,
        bank_account_uuid,
        ctx["tenant_id"],
    )

    dari_coa = bank_account is not None

    # If not found in CoA, try bank_accounts table (frontend sends bank_accounts.id)
    if not bank_account:
        ba_row = await conn.fetchrow(
            """
            SELECT ba.coa_id, ca.id, ca.account_code, ca.name, ca.account_type
            FROM bank_accounts ba
            JOIN chart_of_accounts ca ON ca.id = ba.coa_id AND ca.tenant_id = ba.tenant_id
            WHERE ba.id = $1 AND ba.tenant_id = $2
            """,
            bank_account_uuid,
            ctx["tenant_id"],
        )
        if ba_row:
            bank_account = ba_row
            body.bank_account_id = str(ba_row["coa_id"])

    if not bank_account:
        raise HTTPException(
            status_code=400, detail="Rekening tidak ditemukan."
        )

    if bank_account["account_type"] != "ASSET":
        raise HTTPException(
            status_code=400,
            detail="Rekening harus akun Kas/Bank.",
        )

    # C4 (putusan MASTER 4 Des): id CoA langsung (bukan bank_accounts.id, bukan akun giro hasil server) = akun penampung;
    # flag kasbank_setor_v1 mati = tak ada perubahan perilaku.
    penampung = False
    if dari_coa and giro is None:
        from ..services.kasbank_setor import pagar_terima_ke_penampung
        penampung = await pagar_terima_ke_penampung(conn, str(ctx["tenant_id"]), bank_account)

    # t29-metode-dari-akun: override sah klien, atau turunan jenis akun
    metode = "giro" if giro else await tentukan_metode(
        conn, str(ctx["tenant_id"]), bank_account_uuid, body.payment_method
    )
    if penampung and not metode_klien_sah(body.payment_method):
        metode = "cash"   # penampung (Undeposited Funds) menampung tunai/cek yang belum disetor; klien tetap boleh override

    # Validate customer exists.
    # customers.id = UUID (terverifikasi [SQL] 2026-08-09).
    # uuid: customers.id / sales_invoices / receive_payments.
    # varchar: credit_notes.customer_id / customer_deposits.customer_id.
    customer = await conn.fetchrow(
        """
        SELECT id, nama FROM customers
        WHERE id = $1 AND tenant_id = $2""" + _KUNCI(kunci) + """
    """,
        body.customer_id,
        ctx["tenant_id"],
    )

    if not customer:
        raise HTTPException(status_code=400, detail="Pelanggan tidak ditemukan.")
    # Auto-fill names if not provided
    if not body.customer_name:
        body.customer_name = customer["nama"] or body.customer_id
    if not body.bank_account_name:
        body.bank_account_name = (
            bank_account["name"] or bank_account["account_code"]
        )

    # Validate source deposit if source_type='deposit'
    if body.source_type == "deposit":
        deposit = await conn.fetchrow(
            """
            SELECT id, deposit_number, amount, amount_applied, amount_refunded, status
            FROM customer_deposits
            WHERE id = $1 AND tenant_id = $2 AND customer_id = $3
        """,
            UUID(body.source_deposit_id),
            ctx["tenant_id"],
            body.customer_id,  # FIX_RCV_DEPOSIT_CUSTOMERID: customer_deposits.customer_id is VARCHAR (customers.id), passing UUID() -> asyncpg type-mismatch 500
        )

        if not deposit:
            raise HTTPException(
                status_code=400, detail="Uang muka sumber tidak ditemukan."
            )

        if deposit["status"] not in ("posted", "partial"):
            raise HTTPException(
                status_code=400,
                detail=tg.tak_bisa_status("dp", deposit["status"], "dipakai"),
            )

        deposit_remaining = (
            deposit["amount"]
            - (deposit["amount_applied"] or 0)
            - (deposit["amount_refunded"] or 0)
        )
        if body.total_amount > deposit_remaining:
            raise HTTPException(
                status_code=400,
                detail=f"Jumlah bayar {tg.rp(body.total_amount)} melebihi sisa {(await label_deposit(conn, ctx['tenant_id'], deposit['id'])).lower()} {tg.rp(deposit_remaining)}.",
            )

    # Validate allocations
    total_allocated = 0
    validated_allocations = []

    for alloc in body.allocations:
        invoice = await conn.fetchrow(
            """
            SELECT id, invoice_number, total_amount, status, customer_id
            FROM sales_invoices
            WHERE id = $1 AND tenant_id = $2""" + _KUNCI(kunci) + """
        """,
            UUID(alloc.invoice_id),
            ctx["tenant_id"],
        )

        if not invoice:
            raise HTTPException(
                status_code=400,
                detail="Faktur yang dialokasikan tidak ditemukan.",
            )

        if str(invoice["customer_id"]) != body.customer_id:
            raise HTTPException(
                status_code=400,
                detail=f"Faktur {invoice['invoice_number']} milik pelanggan lain.",
            )

        # Law 16: compute remaining from journal, not amount_paid
        invoice_remaining = await get_invoice_remaining_from_journal(
            conn, ctx["tenant_id"], invoice["id"]
        )
        if alloc.amount_applied > invoice_remaining:
            raise HTTPException(
                status_code=400,
                detail=_kalimat_alokasi_melebihi(alloc.amount_applied, invoice_remaining),
            )

        validated_allocations.append(
            {
                "invoice_id": invoice["id"],
                "invoice_number": invoice["invoice_number"],
                "invoice_amount": invoice["total_amount"],
                "remaining_before": invoice_remaining,
                "amount_applied": alloc.amount_applied,
                "remaining_after": invoice_remaining - alloc.amount_applied,
            }
        )
        total_allocated += alloc.amount_applied

    # Nominal bersen pada presisi 0 DITOLAK, kecuali melunasi sisa lama persis (putusan pemilik 5 Nov 2026; satu pemeriksa uang_presisi)
    from ..services import uang_presisi as UP
    from ..services.galat_berkode import GalatBerkode
    _tolak = UP.tolak_bersen(await UP.presisi_tenant(conn, ctx["tenant_id"]), [body.total_amount, body.discount_amount]
                             + [v["amount_applied"] for v in validated_allocations],
                             [(v["amount_applied"], v["remaining_before"]) for v in validated_allocations])
    if _tolak:
        raise GalatBerkode(422, UP.KODE_NOMINAL_RUPIAH, _tolak)

    # Calculate amounts
    allocated_amount = total_allocated
    # Effective amount after discount
    effective_amount = body.total_amount + body.discount_amount
    unapplied_amount = effective_amount - allocated_amount

    if unapplied_amount < 0:
        raise HTTPException(
            status_code=400,
            detail=f"Total alokasi {tg.rp(allocated_amount)} melebihi jumlah bayar {tg.rp(effective_amount)}.",
        )

    if giro:  # B1a: giro melunasi faktur persis (tanpa lebih bayar -> tolak giro kelak membalik penerimaan utuh)
        from ..services.giro_penerimaan import periksa_alokasi_giro
        periksa_alokasi_giro(validated_allocations, unapplied_amount)

    return {"bank_account": bank_account, "metode": metode, "validated_allocations": validated_allocations,
            "allocated_amount": allocated_amount, "unapplied_amount": unapplied_amount, "effective_amount": effective_amount,
            "giro": giro}


async def buat_penerimaan(conn, ctx: dict, body: CreateReceivePaymentRequest) -> dict:
    """Inti POST /receive-payments (validasi -> INSERT draf + alokasi -> posting bila bukan draf), di
    transaksi PEMANGGIL. SATU-SATUNYA definisi: dipakai rute create (dibungkus idempotency) DAN
    POST /sales-orders/{id}/receive-payment/preview (transaksi SELALU di-ROLLBACK). Galat pertama -> 400.
    Lock domain/idempotency tetap milik pemanggil."""
    _cek = await _periksa_penerimaan(conn, ctx, body)  # U-P4b-1: pemeriksaan satu tempat (SQL & urutan sama)
    bank_account, metode = _cek["bank_account"], _cek["metode"]
    validated_allocations = _cek["validated_allocations"]
    allocated_amount, unapplied_amount = _cek["allocated_amount"], _cek["unapplied_amount"]

    # Generate payment number
    payment_number = await conn.fetchval(
        "SELECT generate_receive_payment_number($1)", ctx["tenant_id"]
    )

    # Insert payment
    payment_id = await conn.fetchval(
        """
        INSERT INTO receive_payments (
            tenant_id, payment_number, customer_id, customer_name,
            payment_date, payment_method, bank_account_id, bank_account_name,
            source_type, source_deposit_id,
            total_amount, allocated_amount, unapplied_amount,
            discount_amount, discount_account_id,
            reference_number, notes, status, created_by, idempotency_key
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, 'draft', $18, $19)
        RETURNING id
    """,
        ctx["tenant_id"],
        payment_number,
        body.customer_id,  # customers.id = UUID ([SQL] 2026-08-09);
        # varchar hanya di credit_notes/customer_deposits
        body.customer_name,
        body.payment_date,
        metode,
        UUID(body.bank_account_id),
        body.bank_account_name,
        body.source_type,
        UUID(body.source_deposit_id) if body.source_deposit_id else None,
        body.total_amount,
        allocated_amount,
        unapplied_amount,
        body.discount_amount,
        UUID(body.discount_account_id)
        if body.discount_account_id
        else None,
        body.reference_number,
        body.notes,
        ctx["user_id"],
        body.idempotency_key,
    )

    # Insert allocations
    for alloc in validated_allocations:
        await conn.execute(
            """
            INSERT INTO receive_payment_allocations (
                tenant_id, payment_id, invoice_id, invoice_number,
                invoice_amount, remaining_before, amount_applied, remaining_after
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
        """,
            ctx["tenant_id"],
            payment_id,
            alloc["invoice_id"],
            alloc["invoice_number"],
            alloc["invoice_amount"],
            alloc["remaining_before"],
            alloc["amount_applied"],
            alloc["remaining_after"],
        )

    logger.info(
        f"Receive payment created: {payment_id}, number={payment_number}"
    )

    result = {
        "success": True,
        "message": "Penerimaan dibuat",
        "data": {
            "id": str(payment_id),
            "payment_number": payment_number,
            "total_amount": body.total_amount,
            "allocated_amount": allocated_amount,
            "unapplied_amount": unapplied_amount,
            "status": "draft",
            "payment_method": metode,  # nilai TERSIMPAN
        },
    }

    # Auto post if not draft
    if not body.save_as_draft:
        post_result = await _post_payment(conn, ctx, payment_id)
        result["data"]["status"] = "posted"
        result["data"]["journal_id"] = post_result.get("journal_id")
        result["message"] = "Penerimaan dibuat dan diposting"
        if _cek.get("giro"):  # B1a: lembar giro (pending) ditautkan ke penerimaan + jurnalnya, transaksi SAMA
            from ..services.giro_penerimaan import catat_lembar_giro
            result["data"]["cheque_id"] = await catat_lembar_giro(
                conn, ctx, body, payment_id, payment_number, post_result.get("journal_id"))

    return result


def _f_rp(v):
    return float(v) if v is not None else None


def _faktur_sesudah_penerimaan(alokasi: list, draf: bool) -> list:
    """MURNI (U-P4b-1) -- faktur SESUDAH penerimaan dari alokasi tervalidasi (_periksa_penerimaan: sisa SEBELUM dari jurnal):
    sisa sesudah = sebelum - alokasi; status = pihak_helpers.status_bayar_faktur (aturan SAMA dengan segarkan_cache_piutang_faktur
    yang dijalankan _post_payment). Draf: tak memengaruhi faktur (sisa tetap, status None)."""
    from ..services.pihak_helpers import status_bayar_faktur
    out = []
    for v in alokasi:
        sisa = Decimal(str(v["remaining_before"])) - Decimal(str(v["amount_applied"]))
        out.append({"invoice_id": str(v["invoice_id"]), "invoice_number": v["invoice_number"],
                    "remaining_before": _f_rp(v["remaining_before"]), "amount_applied": _f_rp(v["amount_applied"]),
                    "remaining_after": _f_rp(v["remaining_before"] if draf else sisa),
                    "status_after": None if draf else status_bayar_faktur(v["invoice_amount"], sisa)[1]})
    return out


async def _perkiraan_nomor_ovp(conn, tid: str) -> str:
    """Nomor uang muka kelebihan bayar BERIKUTNYA (rumus SAMA dengan fungsi DB penomoran 'OVP'; penghitung dibaca, tak dinaikkan)."""
    bl = await conn.fetchrow("SELECT TO_CHAR(tanggal_bisnis($1), 'YYYY-MM') AS ym, TO_CHAR(tanggal_bisnis($1), 'YYMM') AS yymm", tid)
    last = await conn.fetchval("SELECT last_number FROM customer_deposit_sequences WHERE tenant_id = $1 AND year_month = $2",
                               tid, bl["ym"])
    return f"OVP-{bl['yymm']}-{((last or 0) + 1):04d}"


async def rencana_penerimaan_ro(conn, ctx: dict, body: CreateReceivePaymentRequest) -> dict:
    """U-P4b-1 (2 Nov 2026, disetujui MASTER) -- penentu BUAT penerimaan BACA SAJA (tanpa kunci, tanpa tulis): pemeriksaan
    YANG SAMA dengan buat_penerimaan (_periksa_penerimaan kunci=False; galat pertama -> blok, kalimat sama), baris jurnal posting
    dari fungsi MURNI yang SAMA dengan _post_payment, cermin bank (rekening bank-tertaut), faktur sesudah
    (pihak_helpers.status_bayar_faktur), nomor PERKIRAAN dari penghitung tabel (dibaca, tak dinaikkan). Law 1/16 (sisa dari
    jurnal), 9/25 (Decimal), 27 (akun lewat peran), 29 (penyelesaian piutang)."""
    from ..services.role_resolver import AccountRoleUnmappedError
    tid = ctx["tenant_id"]
    body = body.model_copy(deep=True)  # pemeriksaan mengubah body (seperti penulis); salinan supaya pemanggil tak terpengaruh
    hasil = {"blocks": [], "cek": None, "journals": [], "bank_transactions": [], "invoices": [], "payment_number": None,
             "overpayment_deposit_number": None, "payment_method": None, "body": body}
    try:
        cek = await _periksa_penerimaan(conn, ctx, body, kunci=False)
    except HTTPException as e:
        d = e.detail
        hasil["blocks"].append({"code": (getattr(e, "code", None) or (d.get("code") if isinstance(d, dict) and d.get("code") else "RP_REJECTED")),
                                "message": d if isinstance(d, str) else (d.get("message") if isinstance(d, dict) else str(d))})
        return hasil
    hasil["cek"], hasil["payment_method"] = cek, cek["metode"]
    th = await conn.fetchval("SELECT EXTRACT(YEAR FROM tanggal_bisnis($1))::int", tid)
    sq = await conn.fetchrow("SELECT last_number, year FROM receive_payment_sequences WHERE tenant_id = $1", tid)
    nomor = f"RCV-{th}-{((sq['last_number'] + 1) if (sq and sq['year'] == th) else 1):04d}"  # rumus SAMA dengan fungsi DB penomoran RCV (penghitung tabel, dibaca)
    hasil["payment_number"] = nomor
    hasil["invoices"] = _faktur_sesudah_penerimaan(cek["validated_allocations"], body.save_as_draft)
    if body.save_as_draft:
        return hasil  # draf: nol jurnal / bank / uang muka
    try:
        akun_dp = await resolve_account_id_by_role(conn, tid, AccountRole.CUSTOMER_DEPOSIT_LIABILITY)
        akun_ar = await resolve_account_id_by_role(conn, tid, AccountRole.AR_TRADE)
        akun_diskon = None
        if body.discount_amount and body.discount_amount > 0:
            akun_diskon = (UUID(body.discount_account_id) if body.discount_account_id
                           else await resolve_account_id_by_role(conn, tid, AccountRole.REVENUE_SALES_DISCOUNT))
    except AccountRoleUnmappedError as e:
        hasil["blocks"].append({"code": "PERAN_AKUN_BELUM_DIPETAKAN", "message": str(e)})
        return hasil
    p = {"source_type": body.source_type, "bank_account_id": UUID(body.bank_account_id), "total_amount": body.total_amount,
         "discount_amount": body.discount_amount, "allocated_amount": cek["allocated_amount"],
         "unapplied_amount": cek["unapplied_amount"], "payment_number": nomor, "customer_name": body.customer_name}
    baris = (_baris_debit_penerimaan(p, akun_dp) + (_baris_diskon_penerimaan(p, akun_diskon) if akun_diskon else [])
             + _baris_piutang_penerimaan(p, akun_ar) + _baris_kelebihan_penerimaan(p, akun_dp))
    akun = {r["id"]: r for r in await conn.fetch(
        "SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
        tid, list({b["account_id"] for b in baris if b["account_id"]}))}
    hasil["journals"] = [{"journal_number": None, "source_type": "RECEIVE_PAYMENT", "journal_date": body.payment_date.isoformat(),
                          "description": f"Penerimaan Pembayaran {nomor} - {body.customer_name}",
                          "lines": [{"account_code": akun[b["account_id"]]["account_code"] if b["account_id"] in akun else None,
                                     "account_name": akun[b["account_id"]]["name"] if b["account_id"] in akun else None,
                                     "debit": _f_rp(b["debit"]), "credit": _f_rp(b["credit"])} for b in baris]}]
    if body.source_type == "cash":
        ba = await conn.fetchrow("SELECT id, account_name FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2",
                                 UUID(body.bank_account_id), tid)
        if ba:  # == create_bank_transaction_for_journal di _post_payment (deposit, +total_amount)
            hasil["bank_transactions"] = [{"bank_account": ba["account_name"], "amount": _f_rp(body.total_amount),
                                           "transaction_type": "deposit"}]
    if cek["unapplied_amount"] and cek["unapplied_amount"] > 0:
        hasil["overpayment_deposit_number"] = await _perkiraan_nomor_ovp(conn, tid)
    return hasil


async def kolam_faktur(conn, tid: str, body) -> tuple:
    """PRATINJAU (bayar banyak faktur, 4 Nov 2026). invoice_ids -> alokasi tertua-dulu (services/alokasi_tertua; sisa =
    get_invoice_remaining_from_journal = sumber validator _periksa_penerimaan). -> (CreateReceivePaymentRequest TERSELESAIKAN,
    baris urut, galat [(code, pesan)])."""
    from ..services.alokasi_tertua import selesaikan_kolam

    async def muat(ids):
        sah = []
        for i in ids:
            try:
                sah.append(UUID(i))
            except ValueError:
                pass
        rows = {str(r["id"]): r for r in await conn.fetch(
            """SELECT id, invoice_number, customer_id, due_date, invoice_date FROM sales_invoices
               WHERE tenant_id = $1 AND id = ANY($2::uuid[])""", tid, sah)}
        out = {}
        for i in ids:
            r = rows.get(i)
            if not r:  # kalimat == _periksa_penerimaan
                out[i] = {"galat": ("RP_INVOICE_NOT_FOUND", "Faktur yang dialokasikan tidak ditemukan.")}
                continue
            lain = str(r["customer_id"]) != body.customer_id
            out[i] = {"nomor": r["invoice_number"], "jatuh_tempo": r["due_date"], "tanggal": r["invoice_date"],
                      "galat": ("RP_INVOICE_OTHER_CUSTOMER", f"Faktur {r['invoice_number']} milik pelanggan lain.") if lain else None}
        return out

    semua = body.total_amount is None  # "terima semua": batas = sisa kolam + manual; total = batas - potongan
    baris, galat, batas = await selesaikan_kolam(
        [(a.invoice_id, a.amount_applied) for a in body.allocations], body.invoice_ids, muat,
        lambda i: get_invoice_remaining_from_journal(conn, tid, UUID(i)), None if semua else body.total_amount + body.discount_amount)
    total = batas - body.discount_amount if semua else body.total_amount
    if total <= 0:
        return None, baris, galat + [("RP_NOTHING_DUE", "Faktur yang dipilih tidak punya sisa tagihan untuk diterima.")]
    tulis = CreateReceivePaymentRequest(**body.model_dump(exclude={"invoice_ids", "allocations", "total_amount"}), total_amount=total,
                                        allocations=[AllocationInput(invoice_id=b["id"], amount_applied=b["applied"])
                                                     for b in baris if b["applied"] > 0])
    return tulis, baris, galat


@router.post("/preview")
async def preview_create_receive_payment(request: Request, body: ReceivePaymentPreviewRequest):
    """U-P4b-1 (2 Nov 2026): pratinjau BUAT penerimaan -- READ ONLY tanpa kunci, nol tulis; penentu = rencana_penerimaan_ro
    (pemeriksaan + baris jurnal SAMA dengan POST /receive-payments). Bentuk = pola Pembayaran Keluar (POST /bill-payments/preview).
    Nomor = PERKIRAAN (payment_number_estimated: true); nomor final terbit saat simpan."""
    ctx = get_user_context(request)
    pool = await get_pool()
    await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])
    from ..services import alokasi_tertua as AT
    kolam, galat = None, []
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            if body.invoice_ids:
                body, kolam, galat = await kolam_faktur(conn, ctx["tenant_id"], body)
                if body is None:  # "terima semua" tanpa sisa sama sekali
                    return {"success": True, "data": {
                        "payment_id": None, "action": "create", "can_proceed": False,
                        "blocks": [{"code": c, "message": m} for c, m in galat], "notes": AT.catatan_tanpa_sisa(kolam, "RP_TANPA_SISA"),
                        "before": {"exists": False}, "after": {"exists": False}, "journals": [], "bank_transactions": [],
                        "invoices": AT.gabung_baris(kolam, [], "invoice_id", lambda b: {
                            "invoice_id": b["id"], "invoice_number": b["nomor"], "remaining_before": _f_rp(b["remaining"]),
                            "amount_applied": 0.0, "remaining_after": _f_rp(b["remaining"]), "status_after": None}),
                        "overpayment_deposit_number": None, "payment_number": None, "payment_number_estimated": True,
                        "payload": None, "preview": True}}
            r = await rencana_penerimaan_ro(conn, ctx, body)
    blocks = r["blocks"] + [{"code": c, "message": m} for c, m in galat]
    ok = not blocks
    invoices = r["invoices"] if kolam is None else AT.gabung_baris(kolam, r["invoices"], "invoice_id", lambda b: {
        "invoice_id": b["id"], "invoice_number": b["nomor"], "remaining_before": _f_rp(b["remaining"]), "amount_applied": 0.0,
        "remaining_after": _f_rp(b["remaining"]), "status_after": None})
    lebih = r["cek"]["unapplied_amount"] if r["cek"] else 0
    notes = AT.catatan_tanpa_sisa(kolam or [], "RP_TANPA_SISA") + ([AT.catatan_lebih_pelanggan(lebih)] if lebih > 0 else [])
    status = "draft" if body.save_as_draft else "posted"
    return {"success": True, "data": {
        "payment_id": None, "action": "create", "can_proceed": ok,
        "blocks": blocks, "notes": notes,
        "before": {"exists": False},
        "after": ({"exists": True, "status": status, "payment_number": r["payment_number"], "total_amount": _f_rp(body.total_amount),
                   "allocated_amount": _f_rp(r["cek"]["allocated_amount"]), "unapplied_amount": _f_rp(r["cek"]["unapplied_amount"]),
                   "payment_method": r["payment_method"]} if r["cek"] else {"exists": False}),
        "journals": r["journals"] if ok else [],
        "bank_transactions": r["bank_transactions"] if ok else [],
        "invoices": invoices,
        "overpayment_deposit_number": r["overpayment_deposit_number"] if ok else None,
        "payment_number": r["payment_number"], "payment_number_estimated": True,
        "payload": body.model_dump(mode="json", exclude={"invoice_ids"}) if ok else None, "preview": True}}


@router.post("", response_model=ReceivePaymentResponse, status_code=201)
async def create_receive_payment(request: Request, body: CreateReceivePaymentRequest):
    """
    Create a new receive payment.

    If save_as_draft=True, saves as draft without posting.
    If save_as_draft=False (default), posts immediately with journal entry.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

                # Law 13: Advisory lock
                # ── Law 14: kunci idempotency (server-default deterministik) ──
                # Header X-Idempotency-Key MENIMPA default bila klien mengirim.
                # Nominal WAJIB lewat _norm_amount (di build_idempotency_default):
                # f"{x}" bergantung tipe -> int/float/Decimal menghasilkan string
                # berbeda untuk jumlah sama -> dedup gagal DIAM-DIAM.
                idem_key = get_idempotency_key(
                    request,
                    build_idempotency_default(
                        "RCV",
                        [
                            body.customer_id,
                            body.payment_date,
                            body.bank_account_id,
                            _norm_amount(body.total_amount),
                            _norm_amount(getattr(body, "discount_amount", None)),
                        ],
                        [(a.invoice_id, a.amount_applied) for a in body.allocations],
                    ),
                )

                # ── DUA lock, sengaja. LOCK cegah RACE; IDEMPOTENCY cegah DUPLIKAT. ──
                # (1) DOMAIN lock per-customer — LAPIS KEDUA, bukan penjaga utama.
                #     ⚠️ KOREKSI 2026-08-06: pada jalur AP yang setara, uji-merah
                #     membuktikan anti-over-application dijaga oleh row-lock
                #     `FOR UPDATE` atas dokumen + remaining journal-derived, BUKAN
                #     oleh advisory lock ini. Jalur AR belum diuji-merah setara —
                #     perlakukan pembenarannya sebagai BELUM TERBUKTI, bukan fakta.
                #     Dipertahankan: nol biaya, pertahanan berlapis.
                #     Tetap JANGAN diganti idem_key — alokasi berbeda punya kunci
                #     berbeda, jadi idem_key tak pernah menjadi pengganti yang sah
                #     untuk lock domain (LOCK cegah RACE, IDEMPOTENCY cegah DUPLIKAT).
                # (2) IDEM lock per-kunci: men-serialkan request IDENTIK supaya
                #     keduanya tak sama-sama MISS SELECT di execute_idempotent.
                #     INI yang benar-benar diperlukan oleh mekanisme idempotency.
                # URUTAN TETAP: domain dulu, baru idem — sama di bill_payments,
                # supaya tak ada deadlock silang.
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"RECEIVE_PAYMENT_CREATE:{ctx['tenant_id']}:{body.customer_id}",
                )
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"IDEM:{ctx['tenant_id']}:{idem_key}",
                )

                # Law 14: seluruh operasi dibungkus supaya request kedua me-REPLAY
                # hasilnya, bukan menerima error atas sesuatu yang sudah berhasil.
                async def _op():
                    return await buat_penerimaan(conn, ctx, body)

                # C2 (26 Sep 2026): kunci KIRIMAN KLIEN mengikat ISI permintaan -> kunci sama
                # + isi beda = 409 IDEMPOTENCY_KEY_REUSED (seperti uang muka). Kunci default
                # server sudah memuat nominal+alokasi -> tanpa sidik (perilaku lama).
                sidik = _sidik_penerimaan(body) if request.headers.get("X-Idempotency-Key") else None
                try:
                    _res = await execute_idempotent(
                        conn, ctx["tenant_id"], idem_key, "RECEIVE_PAYMENT", _op,
                        payload_hash=sidik,
                        kunci_default=not request.headers.get("X-Idempotency-Key"),
                    )
                except KunciIdempotensiDipakai as e:
                    lama = (e.respons or {}).get("data") or {}
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "code": "IDEMPOTENCY_KEY_REUSED",
                            "message": "Kunci idempotensi sudah dipakai untuk penerimaan lain dengan isi berbeda. "
                                       "Muat ulang formulir untuk mencatat penerimaan baru.",
                            "payment_id": lama.get("id"),
                            "payment_number": lama.get("payment_number"),
                        },
                    )
                return {**_res.data, "was_cached": _res.was_cached}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating receive payment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat penerimaan.")


# =============================================================================
# UPDATE RECEIVE PAYMENT (DRAFT ONLY)
# =============================================================================


@router.put("/{payment_id}", response_model=ReceivePaymentResponse)
async def update_receive_payment(
    request: Request, payment_id: UUID, body: UpdateReceivePaymentRequest
):
    """
    Update a draft receive payment.

    Only draft payments can be updated.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

                # Check payment exists and is draft
                payment = await conn.fetchrow(
                    """
                    SELECT id, status FROM receive_payments
                    WHERE id = $1 AND tenant_id = $2 FOR UPDATE
                """,
                    payment_id,
                    ctx["tenant_id"],
                )

                if not payment:
                    raise HTTPException(
                        status_code=404, detail="Penerimaan pembayaran tidak ditemukan."
                    )

                if payment["status"] != "draft":
                    raise HTTPException(
                        status_code=400, detail="Hanya penerimaan berstatus Draf yang bisa diubah."
                    )

                # Build update data
                update_data = body.model_dump(
                    exclude_unset=True, exclude={"allocations"}
                )
                if update_data.get("source_type") == "deposit" or update_data.get("source_deposit_id"):
                    tolak_sumber_deposit()  # U6: draf pun tak boleh dialihkan ke sumber uang muka
                if update_data.get("customer_id"):  # pelanggan WAJIB milik tenant ini (30 Sep 2026)
                    update_data["customer_id"] = await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], update_data["customer_id"])

                if not update_data and body.allocations is None:
                    return {
                        "success": True,
                        "message": "No changes provided",
                        "data": {"id": str(payment_id)},
                    }

                # t29-metode-dari-akun (PATCH: absen = jangan ubah). null eksplisit,
                # atau akun diganti tanpa metode -> turunkan dari akun (baru/lama).
                if ("payment_method" in update_data and not update_data["payment_method"]) or (
                    "bank_account_id" in update_data and "payment_method" not in update_data
                ):
                    akun = update_data.get("bank_account_id") or await conn.fetchval(
                        "SELECT bank_account_id FROM receive_payments WHERE id = $1",
                        payment_id,
                    )
                    update_data["payment_method"] = await tentukan_metode(
                        conn, str(ctx["tenant_id"]), akun, None
                    )

                # Handle allocations update
                if body.allocations is not None:
                    # Delete existing allocations
                    await conn.execute(
                        "DELETE FROM receive_payment_allocations WHERE payment_id = $1",
                        payment_id,
                    )

                    # Get customer_id for validation
                    customer_id = update_data.get("customer_id")
                    if not customer_id:
                        existing = await conn.fetchrow(
                            "SELECT customer_id FROM receive_payments WHERE id = $1",
                            payment_id,
                        )
                        customer_id = str(existing["customer_id"])

                    # Validate and insert new allocations
                    total_allocated = 0
                    for alloc in body.allocations:
                        invoice = await conn.fetchrow(
                            """
                            SELECT id, invoice_number, total_amount, customer_id
                            FROM sales_invoices
                            WHERE id = $1 AND tenant_id = $2 FOR UPDATE
                        """,
                            UUID(alloc.invoice_id),
                            ctx["tenant_id"],
                        )

                        if not invoice:
                            raise HTTPException(
                                status_code=400,
                                detail="Faktur yang dialokasikan tidak ditemukan.",
                            )

                        if str(invoice["customer_id"]) != customer_id:
                            raise HTTPException(
                                status_code=400,
                                detail="Faktur ini milik pelanggan lain.",
                            )

                        # Law 16: compute remaining from journal, not amount_paid
                        invoice_remaining = await get_invoice_remaining_from_journal(
                            conn, ctx["tenant_id"], invoice["id"]
                        )
                        if alloc.amount_applied > invoice_remaining:
                            raise HTTPException(
                                status_code=400,
                                detail="Alokasi melebihi sisa tagihan faktur.",
                            )

                        await conn.execute(
                            """
                            INSERT INTO receive_payment_allocations (
                                tenant_id, payment_id, invoice_id, invoice_number,
                                invoice_amount, remaining_before, amount_applied, remaining_after
                            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
                        """,
                            ctx["tenant_id"],
                            payment_id,
                            invoice["id"],
                            invoice["invoice_number"],
                            invoice["total_amount"],
                            invoice_remaining,
                            alloc.amount_applied,
                            invoice_remaining - alloc.amount_applied,
                        )
                        total_allocated += alloc.amount_applied

                    update_data["allocated_amount"] = total_allocated

                # Recalculate unapplied if total or allocated changed
                if (
                    "total_amount" in update_data
                    or "allocated_amount" in update_data
                    or "discount_amount" in update_data
                ):
                    current = await conn.fetchrow(
                        "SELECT total_amount, allocated_amount, discount_amount FROM receive_payments WHERE id = $1",
                        payment_id,
                    )
                    total = update_data.get("total_amount", current["total_amount"])
                    discount = update_data.get(
                        "discount_amount", current["discount_amount"] or 0
                    )
                    allocated = update_data.get(
                        "allocated_amount", current["allocated_amount"] or 0
                    )
                    update_data["unapplied_amount"] = (total + discount) - allocated

                # Build update query
                if update_data:
                    updates = []
                    params = []
                    param_idx = 1

                    for field, value in update_data.items():
                        if (
                            field
                            in (
                                "customer_id",
                                "bank_account_id",
                                "discount_account_id",
                                "source_deposit_id",
                            )
                            and value
                        ):
                            updates.append(f"{field} = ${param_idx}")
                            params.append(UUID(value))
                        else:
                            updates.append(f"{field} = ${param_idx}")
                            params.append(value)
                        param_idx += 1

                    params.extend([payment_id, ctx["tenant_id"]])
                    query = f"""
                        UPDATE receive_payments
                        SET {', '.join(updates)}, updated_at = NOW()
                        WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                    """  # nosec B608
                    await conn.execute(query, *params)

                logger.info(f"Receive payment updated: {payment_id}")

                return {
                    "success": True,
                    "message": "Penerimaan diperbarui",
                    "data": {"id": str(payment_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating receive payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memperbarui penerimaan.")


# =============================================================================
# DELETE RECEIVE PAYMENT (DRAFT ONLY)
# =============================================================================


@router.delete("/{payment_id}", response_model=ReceivePaymentResponse)
async def delete_receive_payment(request: Request, payment_id: UUID):
    """
    Delete a draft receive payment.

    Only draft payments can be deleted. Use void for posted payments.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

            # Check payment exists and is draft
            payment = await conn.fetchrow(
                """
                SELECT id, status, payment_number FROM receive_payments
                WHERE id = $1 AND tenant_id = $2 FOR UPDATE
            """,
                payment_id,
                ctx["tenant_id"],
            )

            if not payment:
                raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")

            if payment["status"] != "draft":
                raise HTTPException(status_code=400, detail=KALIMAT_HAPUS_BUKAN_DRAF)

            # Delete (cascade will delete allocations)
            await conn.execute("DELETE FROM receive_payments WHERE id = $1", payment_id)

            logger.info(f"Receive payment deleted: {payment_id}")

            return {
                "success": True,
                "message": "Penerimaan dihapus",
                "data": {
                    "id": str(payment_id),
                    "payment_number": payment["payment_number"],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting receive payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghapus penerimaan.")


async def _pratinjau_draf_penerimaan(conn, ctx: dict, payment_id, aksi: str) -> dict:
    """U-P4b-2 (2 Nov 2026, disetujui MASTER): pratinjau POSTING / HAPUS draf penerimaan -- BACA SAJA tanpa kunci. Penghalang dan
    kalimat SAMA dengan tulis (check_period_is_open, _kalimat_tak_bisa_posting, KALIMAT_HAPUS_BUKAN_DRAF); efek posting dari
    fungsi MURNI yang SAMA dengan _post_payment (_baris_*_penerimaan) + _faktur_sesudah_penerimaan (sisa jurnal SEKARANG)."""
    from ..services.role_resolver import AccountRoleUnmappedError
    tid = ctx["tenant_id"]
    p = await conn.fetchrow("SELECT * FROM receive_payments WHERE id = $1 AND tenant_id = $2", payment_id, tid)
    if not p:
        raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")
    blocks, journals, bank, invoices, ovp = [], [], [], [], None
    before = {"exists": True, "status": p["status"], "payment_number": p["payment_number"], "total_amount": _f_rp(p["total_amount"])}
    if aksi == "delete":
        if p["status"] != "draft":
            blocks.append({"code": "RP_NOT_DRAFT", "message": KALIMAT_HAPUS_BUKAN_DRAF})
        after = {"exists": False} if not blocks else before
    else:
        if p["payment_date"]:
            try:  # == rute /post (Law 5)
                await check_period_is_open(conn, tid, p["payment_date"])
            except HTTPException as e:
                d = e.detail
                blocks.append({"code": "PERIOD_CLOSED", "message": d if isinstance(d, str) else (d.get("message") if isinstance(d, dict) else str(d))})
        if p["status"] != "draft":
            blocks.append({"code": "RP_NOT_DRAFT", "message": _kalimat_tak_bisa_posting(p["status"])})
        else:  # DRAF-CEK-SISA: penentu SAMA dengan rute posting (baca saja)
            blocks.extend(await _periksa_sisa_draf(conn, tid, payment_id, kunci=False))
        if not blocks:
            try:
                akun_dp = await resolve_account_id_by_role(conn, tid, AccountRole.CUSTOMER_DEPOSIT_LIABILITY)
                akun_ar = await resolve_account_id_by_role(conn, tid, AccountRole.AR_TRADE)
                akun_diskon = None
                if p["discount_amount"] and p["discount_amount"] > 0:
                    akun_diskon = p["discount_account_id"] or await resolve_account_id_by_role(conn, tid, AccountRole.REVENUE_SALES_DISCOUNT)
            except AccountRoleUnmappedError as e:
                blocks.append({"code": "PERAN_AKUN_BELUM_DIPETAKAN", "message": str(e)})
        if not blocks:
            baris = (_baris_debit_penerimaan(p, akun_dp) + (_baris_diskon_penerimaan(p, akun_diskon) if akun_diskon else [])
                     + _baris_piutang_penerimaan(p, akun_ar) + _baris_kelebihan_penerimaan(p, akun_dp))
            akun = {r["id"]: r for r in await conn.fetch(
                "SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
                tid, list({b["account_id"] for b in baris if b["account_id"]}))}
            journals = [{"journal_number": None, "source_type": "RECEIVE_PAYMENT", "journal_date": p["payment_date"].isoformat(),
                         "description": f"Penerimaan Pembayaran {p['payment_number']} - {p['customer_name']}",
                         "lines": [{"account_code": akun[b["account_id"]]["account_code"] if b["account_id"] in akun else None,
                                    "account_name": akun[b["account_id"]]["name"] if b["account_id"] in akun else None,
                                    "debit": _f_rp(b["debit"]), "credit": _f_rp(b["credit"])} for b in baris]}]
            if p["source_type"] == "cash" and p["bank_account_id"]:
                ba = await conn.fetchrow("SELECT id, account_name FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2",
                                         p["bank_account_id"], tid)
                if ba:
                    bank = [{"bank_account": ba["account_name"], "amount": _f_rp(p["total_amount"]), "transaction_type": "deposit"}]
            alok = []
            for a in await conn.fetch(
                    """SELECT a.invoice_id, a.invoice_number, a.amount_applied, si.total_amount AS invoice_amount
                       FROM receive_payment_allocations a JOIN sales_invoices si ON si.id = a.invoice_id AND si.tenant_id = $2
                       WHERE a.payment_id = $1 ORDER BY a.created_at""", payment_id, tid):
                alok.append({**dict(a), "remaining_before": await get_invoice_remaining_from_journal(conn, tid, a["invoice_id"])})
            invoices = _faktur_sesudah_penerimaan(alok, False)
            if p["unapplied_amount"] and p["unapplied_amount"] > 0:
                ovp = await _perkiraan_nomor_ovp(conn, tid)
        after = {**before, "status": "posted"} if not blocks else before
    return {"payment_id": str(payment_id), "action": aksi, "can_proceed": not blocks, "blocks": blocks, "before": before,
            "after": after, "journals": journals, "bank_transactions": bank, "invoices": invoices,
            "overpayment_deposit_number": ovp, "preview": True}


async def _baca_draf(request: Request, payment_id, aksi: str) -> dict:
    ctx = get_user_context(request)
    pool = await get_pool()
    await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            return {"success": True, "data": await _pratinjau_draf_penerimaan(conn, ctx, payment_id, aksi)}


@router.post("/{payment_id}/post/preview")
async def preview_post_receive_payment(request: Request, payment_id: UUID):
    """U-P4b-2: pratinjau POSTING draf penerimaan (baca saja; pola Pembayaran Keluar /bill-payments/{id}/post/preview)."""
    return await _baca_draf(request, payment_id, "post")


@router.post("/{payment_id}/delete/preview")
async def preview_delete_receive_payment(request: Request, payment_id: UUID):
    """U-P4b-2: pratinjau HAPUS draf penerimaan (baca saja; kalimat == DELETE)."""
    return await _baca_draf(request, payment_id, "delete")


# =============================================================================
# INTERNAL: POST PAYMENT
# =============================================================================


# L2: kosakata metode receive_payments ({cash, bank_transfer}) != customer_deposits
# ({cash, transfer, check, other}). Terjemahkan di batas saat overpayment membuat uang muka;
# metode tak dikenal -> 400 terbaca, JANGAN lolos ke CHECK (yang jadi 500 + rollback post).
# e_wallet -> other: CHECK deposit tak punya e_wallet (putusan MASTER #29, label saja)
_RP_TO_DEPOSIT_METHOD = {"cash": "cash", "bank_transfer": "transfer", "e_wallet": "other"}


def _deposit_payment_method(rp_method: str) -> str:
    m = _RP_TO_DEPOSIT_METHOD.get((rp_method or "").strip().lower())
    if m is None:
        raise HTTPException(
            status_code=400,
            detail=f"Metode bayar '{rp_method}' tak didukung untuk uang muka dari kelebihan bayar",
        )
    return m


# ---- U-P4b-2 (2 Nov 2026): kalimat penolakan SATU sumber untuk tulis (DELETE, _post_payment) DAN pratinjau draf.
KALIMAT_HAPUS_BUKAN_DRAF = ("Hanya penerimaan berstatus Draf yang bisa dihapus. Penerimaan yang sudah diterima dibatalkan, "
                            "bukan dihapus.")


def _kalimat_tak_bisa_posting(status) -> str:
    return tg.tak_bisa_status("rp", status, "diposting")


def penjaga_posting_rp(payment) -> None:
    """Penjaga status posting penerimaan: _post_payment DAN rute /post SEBELUM _periksa_sisa_draf (putusan MASTER 10 Nov: penerimaan
    non-draf ditolak dengan kalimat status, bukan "Alokasi melebihi sisa"; kelayakan sama)."""
    if payment["status"] != "draft":
        raise HTTPException(
            status_code=400,
            detail=_kalimat_tak_bisa_posting(payment["status"]),
        )


# ---- U-P4b-1 (2 Nov 2026): baris jurnal penerimaan dari fungsi MURNI, dipakai _post_payment DAN pratinjau READ ONLY.
# Teks SQL dipertahankan PERSIS seperti sebelum ekstraksi (bukti setara: urutan SQL + argumen identik dasar vs cabang).
_SQL_BARIS_DEBIT = """
            INSERT INTO journal_lines (
                id, journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, $4, $5, 0, $6)
        """
_SQL_BARIS_DEBIT_DISKON = """
                INSERT INTO journal_lines (
                    id, journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, $5, 0, $6)
            """
_SQL_BARIS_KREDIT = """
            INSERT INTO journal_lines (
                id, journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, $4, 0, $5, $6)
        """


def _baris_debit_penerimaan(p, akun_uang_muka) -> list:
    """Dr Kas/Bank (sumber tunai) ATAU Dr Uang Muka Pelanggan (sumber deposit) sebesar total_amount."""
    if p["source_type"] == "cash":
        return [{"account_id": p["bank_account_id"], "debit": p["total_amount"], "credit": 0,
                 "memo": f"Terima Pembayaran - {p['payment_number']}"}]
    return [{"account_id": akun_uang_muka, "debit": p["total_amount"], "credit": 0,
             "memo": f"Aplikasi Deposit - {p['payment_number']}"}]


def _baris_diskon_penerimaan(p, akun_diskon) -> list:
    """Dr Potongan Penjualan sebesar discount_amount (hanya bila akunnya ada)."""
    if not akun_diskon:
        return []
    return [{"account_id": akun_diskon, "debit": p["discount_amount"], "credit": 0,
             "memo": f"Potongan Penjualan - {p['payment_number']}"}]


def _baris_piutang_penerimaan(p, akun_piutang) -> list:
    """Cr Piutang Usaha sebesar allocated_amount (> 0)."""
    if not (p["allocated_amount"] and p["allocated_amount"] > 0):
        return []
    return [{"account_id": akun_piutang, "debit": 0, "credit": p["allocated_amount"],
             "memo": f"Pelunasan Piutang - {p['customer_name']}"}]


def _baris_kelebihan_penerimaan(p, akun_uang_muka) -> list:
    """Cr Uang Muka Pelanggan sebesar unapplied_amount (> 0) -- kelebihan bayar."""
    if not (p["unapplied_amount"] and p["unapplied_amount"] > 0):
        return []
    return [{"account_id": akun_uang_muka, "debit": 0, "credit": p["unapplied_amount"],
             "memo": f"Uang Muka dari Overpayment - {p['customer_name']}"}]


async def _post_payment(conn, ctx: dict, payment_id: UUID) -> dict:
    """Internal function to post a payment to accounting."""

    # Get payment
    payment = await conn.fetchrow(
        """
        SELECT * FROM receive_payments
        WHERE id = $1 AND tenant_id = $2 FOR UPDATE
    """,
        payment_id,
        ctx["tenant_id"],
    )

    if not payment:
        raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")

    penjaga_posting_rp(payment)

    # Get account IDs
    # Law 27: resolve accounts via resolve_account_id
    deposit_account_id = await resolve_account_id_by_role(
        conn, ctx["tenant_id"], AccountRole.CUSTOMER_DEPOSIT_LIABILITY
    )
    ar_account_id = await resolve_account_id_by_role(
        conn, ctx["tenant_id"], AccountRole.AR_TRADE
    )

    # Create journal entry
    journal_id = uuid_module.uuid4()
    trace_id = uuid_module.uuid4()

    journal_number = await NOMOR.nomor_jurnal(conn, ctx["tenant_id"], "SELECT get_next_journal_number($1, 'RCV')", payment["payment_date"])  # A8 lanjutan

    if not journal_number:
        journal_number = f"JRN-{payment['payment_number']}"

    total_debit = payment["total_amount"] + (payment["discount_amount"] or 0)

    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id, trace_id,
            status, total_debit, total_credit, created_by
        ) VALUES ($1, $2, $3, $4, $5, 'RECEIVE_PAYMENT', $6, $7, 'DRAFT', $8, $8, $9)
    """,
        journal_id,
        ctx["tenant_id"],
        journal_number,
        payment["payment_date"],
        f"Penerimaan Pembayaran {payment['payment_number']} - {payment['customer_name']}",
        payment_id,
        str(trace_id),
        total_debit,
        ctx["user_id"],
    )

    line_number = 1

    # DEBIT side -- U-P4b-1: baris dari fungsi MURNI (SAMA dengan pratinjau); SQL + argumen + urutan = sebelumnya
    for _b in _baris_debit_penerimaan(payment, deposit_account_id):
        await conn.execute(
            _SQL_BARIS_DEBIT,
            uuid_module.uuid4(),
            journal_id,
            line_number,
            _b["account_id"],
            _b["debit"],
            _b["memo"],
        )
        line_number += 1

    # Dr. Discount (if any)
    if payment["discount_amount"] and payment["discount_amount"] > 0:
        discount_account = payment["discount_account_id"]
        if not discount_account:
            # Fase D2-wrap D: role-resolved fallback (V157 seeded 5/5 → 4-10200).
            # Fail-loud: AccountRoleUnmappedError if role missing for tenant
            # — caught by handler-level precondition gate at registration time
            # (RECEIVE_PAYMENTS_REQUIRED_ROLES includes REVENUE_SALES_DISCOUNT).
            discount_account = await resolve_account_id_by_role(
                conn, ctx["tenant_id"], AccountRole.REVENUE_SALES_DISCOUNT
            )

        for _b in _baris_diskon_penerimaan(payment, discount_account):
            await conn.execute(
                _SQL_BARIS_DEBIT_DISKON,
                uuid_module.uuid4(),
                journal_id,
                line_number,
                _b["account_id"],
                _b["debit"],
                _b["memo"],
            )
            line_number += 1

    # CREDIT side
    # Cr. Accounts Receivable (allocated amount)
    for _b in _baris_piutang_penerimaan(payment, ar_account_id):
        await conn.execute(
            _SQL_BARIS_KREDIT,
            uuid_module.uuid4(),
            journal_id,
            line_number,
            _b["account_id"],
            _b["credit"],
            _b["memo"],
        )
        line_number += 1

    # Cr. Customer Deposit (unapplied amount - overpayment)
    created_deposit_id = None
    _kelebihan = _baris_kelebihan_penerimaan(payment, deposit_account_id)
    if _kelebihan:
        _b = _kelebihan[0]
        await conn.execute(
            _SQL_BARIS_KREDIT,
            uuid_module.uuid4(),
            journal_id,
            line_number,
            _b["account_id"],
            _b["credit"],
            _b["memo"],
        )

        # Auto-create customer deposit for overpayment
        deposit_number = await NOMOR.nomor_otomatis(
            conn, ctx["tenant_id"], "SELECT generate_customer_deposit_number($1, 'OVP')", payment["payment_date"]
        )  # A8 lanjutan

        created_deposit_id = await conn.fetchval(
            """
            INSERT INTO customer_deposits (
                tenant_id, deposit_number, customer_id, customer_name,
                amount, deposit_date, payment_method,
                account_id, reference, notes,
                status, posted_at, posted_by, created_by
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'posted', NOW(), $11, $11)
            RETURNING id
        """,
            ctx["tenant_id"],
            deposit_number,
            payment["customer_id"],
            payment["customer_name"],
            payment["unapplied_amount"],
            payment["payment_date"],
            _deposit_payment_method(payment["payment_method"]),  # L2: kosakata deposit
            payment["bank_account_id"],  # account_id: CoA Kas/Bank (FK-terjamin sah via baris Dr RP; atribusi & telusur via receive_payments.created_deposit_id)
            f"Overpayment from {payment['payment_number']}",
            f"Auto-created from overpayment on {payment['payment_number']}",
            ctx["user_id"],
        )

        logger.info(f"Auto-created deposit {deposit_number} from overpayment")

    # Law 20: DRAFT->POSTED after all journal lines are inserted
    await conn.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", journal_id
    )

    # FIX_AR_CACHE_ORDER (2026-06-16): link the wrapper to its journal BEFORE the
    # cache recompute below. compute_ar_outstanding() Path A counts this payment
    # only via receive_payments.journal_id -> journal_entries; the full status
    # UPDATE (journal_id, status='posted', ...) runs later in this function, so
    # without this early link the just-posted payment is invisible to the function
    # and a FULLY-settled invoice gets cached as amount_paid=0 / status='partial'
    # (ledger correct, cache wrong). Idempotent with the later UPDATE.
    await conn.execute(
        "UPDATE receive_payments SET journal_id = $2 WHERE id = $1",
        payment_id,
        journal_id,
    )

    # === ARTIFACT 4: bank_transaction mirror (BankSync Rule 1, R9) ===
    # FIX_R9_RCV_MIRROR (2026-06-20): receive_payments previously created NO
    # bank_transactions row, so a pelunasan that debits a bank-linked CoA left an
    # orphan journal -> BankSync Rule 9 gap (ledger balance drift). Mirror it here,
    # atomically inside the same advisory-locked transaction, using the canonical
    # helper (same pattern as customer_deposits / bill_payments).
    #   - Only when source_type='cash' (the branch that debits Bank/Cash). A
    #     'deposit'-sourced payment debits Customer-Deposit-Liability, no bank move.
    #   - Only when the debited CoA is bank-linked. receive_payments.bank_account_id
    #     is normalized at create-time to the chart_of_accounts.id (see
    #     create_receive_payment), so reverse-lookup the bank_accounts row by coa_id;
    #     a plain cash/petty-cash CoA with no bank_accounts row legitimately has no
    #     mirror.
    #   - Direction: cash IN -> deposit, POSITIVE amount (contrast bill_payment
    #     = payment_made / negative). Amount = total_amount (the Dr Bank line; the
    #     discount line is a separate revenue debit, never bank).
    if payment["source_type"] == "cash" and payment["bank_account_id"]:
        bank_acct = await conn.fetchrow(
            "SELECT id FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2",
            payment["bank_account_id"],
            ctx["tenant_id"],
        )
        if bank_acct:
            await create_bank_transaction_for_journal(
                conn,
                tenant_id=ctx["tenant_id"],
                bank_account_id=bank_acct["id"],
                journal_id=journal_id,
                transaction_date=payment["payment_date"],
                transaction_type="deposit",
                amount=payment["total_amount"],
                reference_type="RECEIVE_PAYMENT",
                reference_id=payment_id,
                reference_number=payment["payment_number"],
                description=f"Penerimaan Pembayaran - {payment['customer_name']}",
                payee_payer=payment["customer_name"],
                created_by=ctx["user_id"],
            )

    # Update invoices - reduce remaining, update status
    allocations = await conn.fetch(
        "SELECT * FROM receive_payment_allocations WHERE payment_id = $1", payment_id
    )

    for alloc in allocations:
        # Status/amount_paid faktur = SATU turunan (services/pihak_helpers.segarkan_cache_piutang_faktur,
        # dari compute_ar_outstanding) untuk SEMUA penulis. Dulu tiap jalur punya aturan sendiri: DP parsial
        # membiarkan 'posted' (25 Sep: 7 faktur grapgrap ber-DP tampil belum dibayar).
        await segarkan_cache_piutang_faktur(conn, ctx["tenant_id"], alloc["invoice_id"])

    # If payment from deposit, reduce deposit balance
    if payment["source_type"] == "deposit" and payment["source_deposit_id"]:
        # Create deposit application record
        await conn.execute(
            """
            INSERT INTO customer_deposit_applications (
                id, tenant_id, deposit_id, invoice_id, invoice_number,
                amount_applied, application_date, journal_id, created_by
            )
            SELECT
                gen_random_uuid(),
                $1,
                $2,
                rpa.invoice_id,
                rpa.invoice_number,
                rpa.amount_applied,
                $3,
                $4,
                $5
            FROM receive_payment_allocations rpa
            WHERE rpa.payment_id = $6
        """,
            ctx["tenant_id"],
            payment["source_deposit_id"],
            payment["payment_date"],
            journal_id,
            ctx["user_id"],
            payment_id,
        )

        # Deposit status will be updated by trigger

    # Update payment status
    await conn.execute(
        """
        UPDATE receive_payments
        SET status = 'posted',
            journal_id = $2,
            journal_number = $3,
            created_deposit_id = $4,
            posted_at = NOW(),
            posted_by = $5,
            updated_at = NOW()
        WHERE id = $1
    """,
        payment_id,
        journal_id,
        journal_number,
        created_deposit_id,
        ctx["user_id"],
    )


    return {
        "journal_id": str(journal_id),
        "journal_number": journal_number,
        "created_deposit_id": str(created_deposit_id) if created_deposit_id else None,
    }


# =============================================================================
# POST RECEIVE PAYMENT TO ACCOUNTING
# =============================================================================


@router.post("/{payment_id}/post", response_model=ReceivePaymentResponse)
async def post_receive_payment(request: Request, payment_id: UUID):
    """
    Post receive payment to accounting.

    Creates journal entry and updates invoice balances.
    If overpayment, auto-creates customer deposit.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"RECEIVE_PAYMENT:{payment_id}",
                )

                # Law 5: Check if accounting period is open
                _rp = await conn.fetchrow(
                    "SELECT payment_date, status FROM receive_payments WHERE id = $1 AND tenant_id = $2",
                    payment_id,
                    ctx["tenant_id"],
                )
                payment_date = _rp["payment_date"] if _rp else None
                if payment_date:
                    await check_period_is_open(conn, ctx["tenant_id"], payment_date)
                if _rp:  # urutan == pratinjau (_pratinjau_draf_penerimaan): periode -> status -> sisa draf
                    penjaga_posting_rp(_rp)

                # DRAF-CEK-SISA (putusan pemilik 2 Nov): alokasi draf diperiksa ULANG terhadap sisa faktur sekarang
                _blok_sisa = await _periksa_sisa_draf(conn, ctx["tenant_id"], payment_id, kunci=True)
                if _blok_sisa:
                    raise HTTPException(status_code=400, detail=_blok_sisa[0]["message"])

                result = await _post_payment(conn, ctx, payment_id)

                logger.info(
                    f"Receive payment posted: {payment_id}, journal={result['journal_id']}"
                )

                return {
                    "success": True,
                    "message": "Penerimaan diposting",
                    "data": {
                        "id": str(payment_id),
                        "journal_id": result["journal_id"],
                        "journal_number": result["journal_number"],
                        "created_deposit_id": result.get("created_deposit_id"),
                        "status": "posted",
                    },
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting receive payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memposting penerimaan.")


# =============================================================================
# VOID RECEIVE PAYMENT
# =============================================================================


# =============================================================================
# LEPAS PEMBAYARAN (V299) -- unapply ONE allocation of a posted receive payment from its invoice.
# Journal = NEW entries only (Law 2): Dr Piutang Usaha / Cr Uang Muka Pelanggan, source_type
# RECEIVE_PAYMENT_UNAPPLY, source_id = the INVOICE (Law 29/30). compute_ar_outstanding Branch 4 counts it
# as a negative credit on that invoice (outstanding restored -> the invoice becomes voidable). The freed
# credit becomes a dedicated customer deposit (LPS-...) -- re-apply it through the EXISTING deposit
# /apply path. Idempotent: a second unapply of the same allocation answers "sudah dilepas", no journal.
# =============================================================================
@router.post(
    "/{payment_id}/allocations/{allocation_id}/unapply",
    response_model=ReceivePaymentResponse,
)
async def unapply_receive_payment_allocation(
    request: Request,
    payment_id: UUID,
    allocation_id: UUID,
    body: Optional[UnapplyAllocationRequest] = None,
):
    ctx = get_user_context(request)
    if not ctx.get("user_id"):
        raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
    reason = (body.reason.strip() if body and body.reason else None) or None
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            # Law 13: the same payment lock as void (void and unapply never interleave), then the allocation
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"RECEIVE_PAYMENT_VOID:{payment_id}")
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"RECEIVE_PAYMENT_UNAPPLY:{allocation_id}")
            alloc = await conn.fetchrow(
                """
                SELECT rpa.*, rp.status AS rp_status, rp.payment_number, rp.customer_id AS rp_customer_id,
                       rp.customer_name AS rp_customer_name, rp.discount_amount, rp.journal_id AS rp_journal_id,
                       rp.payment_method, rp.bank_account_id
                FROM receive_payment_allocations rpa
                JOIN receive_payments rp ON rp.id = rpa.payment_id
                WHERE rpa.id = $1 AND rpa.payment_id = $2 AND rpa.tenant_id = $3 AND rp.tenant_id = $3
                FOR UPDATE OF rpa
                """,
                allocation_id, payment_id, ctx["tenant_id"],
            )
            if not alloc:
                raise HTTPException(status_code=404, detail="Alokasi pembayaran tidak ditemukan")
            if alloc["status"] == "reversed":
                dep_no = await conn.fetchval("SELECT deposit_number FROM customer_deposits WHERE id = $1", alloc["unapply_deposit_id"])
                return {
                    "success": True,
                    "message": f"Pembayaran {alloc['payment_number']} sudah dilepas dari faktur {alloc['invoice_number']}.",
                    "data": {
                        "already": True,
                        "allocation_id": str(allocation_id),
                        "unapply_journal_id": str(alloc["unapply_journal_id"]) if alloc["unapply_journal_id"] else None,
                        "deposit_id": str(alloc["unapply_deposit_id"]) if alloc["unapply_deposit_id"] else None,
                        "deposit_number": dep_no,
                    },
                }
            if alloc["rp_status"] != "posted" or not alloc["rp_journal_id"]:
                raise HTTPException(status_code=409, detail=f"Pembayaran {alloc['payment_number']} tidak terposting; hanya pembayaran terposting yang bisa dilepas.")
            if (alloc["discount_amount"] or 0) > 0:
                raise HTTPException(status_code=409, detail=f"Pembayaran {alloc['payment_number']} memakai potongan pelunasan; lepas pembayaran berpotongan belum tersedia.")
            inv = await conn.fetchrow(
                "SELECT id, invoice_number, status, total_amount FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                alloc["invoice_id"], ctx["tenant_id"],
            )
            if not inv or inv["status"] in ("void", "draft"):
                raise HTTPException(status_code=409, detail="Faktur alokasi ini tidak aktif; tidak ada yang bisa dilepas.")
            # Law 5: the unapply journal is dated today
            today = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
            per = await conn.fetchrow(
                "SELECT period_name, status FROM fiscal_periods WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1",
                ctx["tenant_id"], today,
            )
            if per and per["status"] in ("CLOSED", "LOCKED"):
                raise HTTPException(status_code=409, detail=f"Periode {per['period_name']} sudah ditutup; lepas pembayaran dicatat hari ini dan tidak bisa masuk periode tertutup.")
            # The allocation's CURRENT credited share on the ledger -- the SAME formula as
            # compute_ar_outstanding Branch 1 -- so the unapply cancels exactly what was credited.
            share = await conn.fetchval(
                """
                WITH pb AS (
                    SELECT COALESCE(SUM(jl.credit), 0) AS ar_credit
                    FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE je.id = $1 AND je.status = 'POSTED' AND je.reversed_by_id IS NULL
                      AND coa.account_type = 'RECEIVABLE' AND jl.credit > 0
                ),
                a AS (
                    SELECT rpa.id,
                           CASE WHEN SUM(rpa.amount_applied) OVER () > 0
                                THEN ROUND((SELECT ar_credit FROM pb) * rpa.amount_applied / SUM(rpa.amount_applied) OVER (), 2)
                                ELSE 0 END AS bagian,
                           ROW_NUMBER() OVER (ORDER BY rpa.id DESC) AS urut
                    FROM receive_payment_allocations rpa WHERE rpa.payment_id = $2
                ),
                b AS (SELECT a.*, SUM(a.bagian) OVER () AS jumlah FROM a)
                SELECT b.bagian + CASE WHEN b.urut = 1 AND b.jumlah > 0 THEN (SELECT ar_credit FROM pb) - b.jumlah ELSE 0 END
                FROM b WHERE b.id = $3
                """,
                alloc["rp_journal_id"], payment_id, allocation_id,
            )
            share = Decimal(str(share or 0))
            if share <= 0:
                raise HTTPException(status_code=409, detail="Alokasi ini tidak punya pelunasan tercatat di jurnal; tidak ada yang bisa dilepas.")
            ar_account_id = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.AR_TRADE)
            deposit_account_id = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.CUSTOMER_DEPOSIT_LIABILITY)
            # the freed credit: a dedicated customer deposit (re-appliable via the existing deposit /apply)
            dep_no = await conn.fetchval("SELECT generate_customer_deposit_number($1, 'LPS')", ctx["tenant_id"])
            _note = f"Lepas pembayaran {alloc['payment_number']} dari faktur {inv['invoice_number']}" + (f": {reason}" if reason else "")
            dep_id = await conn.fetchval(
                """
                INSERT INTO customer_deposits (
                    tenant_id, deposit_number, customer_id, customer_name,
                    amount, deposit_date, payment_method,
                    account_id, reference, notes,
                    status, posted_at, posted_by, created_by
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 'posted', NOW(), $11, $11)
                RETURNING id
                """,
                ctx["tenant_id"], dep_no, alloc["rp_customer_id"], alloc["rp_customer_name"],
                share, today, _deposit_payment_method(alloc["payment_method"]),
                alloc["bank_account_id"], f"Lepas dari {alloc['payment_number']}", _note, ctx["user_id"],
            )
            journal_id = uuid_module.uuid4()
            # L2 (c) C1: jurnal lepas bernomor SAMA dengan uang muka LPS yang ia lahirkan -- satu ruang
            # nama. Dulu jurnal memakai urutan jurnal 'LPS' sendiri sementara uang muka memakai
            # penghitung uang muka: "LPS-2609-0001" = jurnal, "LPS-2609-0078" = uang mukanya; pencarian
            # nomor jurnal tak menemukan uang muka apa pun. Nomor jurnal unik per tenant
            # (uq_je_tenant_number): bila nomor itu SUDAH dipakai jurnal lain (mis. jurnal lama dari
            # urutan 'LPS'), pakai urutan 'LPJ' -- dicek dulu, bukan ditangkap (pelanggaran unik
            # membatalkan transaksi).
            # PREMIS RAS (tanpa kunci tenant-lebar): tak ada penulis lain nomor jurnal LPS-/DEP-;
            # diuji tests/unit/test_nomor_jurnal_satu_ruang.py pada tiap merge.
            journal_number = dep_no
            if await conn.fetchval(
                "SELECT 1 FROM journal_entries WHERE tenant_id = $1 AND journal_number = $2",
                ctx["tenant_id"], dep_no,
            ):
                journal_number = (
                    await conn.fetchval("SELECT get_next_journal_number($1, 'LPJ')", ctx["tenant_id"])
                    or f"LPJ-{alloc['payment_number']}"
                )
            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, tenant_id, journal_number, journal_date,
                    description, source_type, source_id, trace_id,
                    status, total_debit, total_credit, created_by
                ) VALUES ($1, $2, $3, $4, $5, 'RECEIVE_PAYMENT_UNAPPLY', $6, $7, 'DRAFT', $8, $8, $9)
                """,
                journal_id, ctx["tenant_id"], journal_number, today,
                f"Lepas Pembayaran {alloc['payment_number']} dari {inv['invoice_number']} - {alloc['rp_customer_name']}",
                alloc["invoice_id"], str(uuid_module.uuid4()), share, ctx["user_id"],
            )
            for n, (acct, dr, cr, memo) in enumerate((
                (ar_account_id, share, Decimal("0"), f"Lepas pelunasan {inv['invoice_number']}"),
                (deposit_account_id, Decimal("0"), share, f"Kredit pelanggan {dep_no} (lepas {alloc['payment_number']})"),
            ), 1):
                await conn.execute(
                    "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                    uuid_module.uuid4(), journal_id, n, acct, dr, cr, memo,
                )
            # Law 20: DRAFT -> POSTED after all lines
            await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", journal_id)
            await conn.execute(
                """
                UPDATE receive_payment_allocations
                SET status = 'reversed', reversed_at = NOW(), reversed_by = $2,
                    unapply_journal_id = $3, unapply_deposit_id = $4, unapply_reason = $5
                WHERE id = $1
                """,
                allocation_id, ctx["user_id"], journal_id, dep_id, reason,
            )
            # caches (Law 21, write-side only): invoice amount_paid/status from the canonical outstanding
            outstanding = await get_invoice_remaining_from_journal(conn, ctx["tenant_id"], alloc["invoice_id"])
            # Status/amount_paid faktur = SATU turunan (services/pihak_helpers.segarkan_cache_piutang_faktur,
            # dari compute_ar_outstanding) untuk SEMUA penulis. Dulu tiap jalur punya aturan sendiri: DP parsial
            # membiarkan 'posted' (25 Sep: 7 faktur grapgrap ber-DP tampil belum dibayar).
            await segarkan_cache_piutang_faktur(conn, ctx["tenant_id"], alloc["invoice_id"])
            new_status = await conn.fetchval("SELECT status FROM sales_invoices WHERE id = $1", alloc["invoice_id"])
            # server figures for the screen: the customer's available credit (same derivation as the deposit list)
            from .customer_deposits import compute_deposit_remaining_many
            _deps = await conn.fetch(
                "SELECT id FROM customer_deposits WHERE tenant_id = $1 AND customer_id = $2 AND status IN ('posted', 'partial')",
                ctx["tenant_id"], alloc["rp_customer_id"],
            )
            _saldo = await compute_deposit_remaining_many(conn, ctx["tenant_id"], [d["id"] for d in _deps])
            customer_credit = sum((v for v in _saldo.values() if v > 0), Decimal("0"))
    logger.info(f"Lepas pembayaran {alloc['payment_number']} dari {inv['invoice_number']}: {share} -> {dep_no}")
    return {
        "success": True,
        "message": f"Pembayaran {alloc['payment_number']} dilepas dari faktur {inv['invoice_number']}. Kredit {rupiah(share)} menjadi uang muka {dep_no}.",
        "data": {
            "already": False,
            "allocation_id": str(allocation_id),
            "invoice_id": str(alloc["invoice_id"]),
            "invoice_number": inv["invoice_number"],
            "amount": float(share),
            "unapply_journal_id": str(journal_id),
            "unapply_journal_number": journal_number,
            "deposit_id": str(dep_id),
            "deposit_number": dep_no,
            "invoice_remaining": float(max(Decimal("0"), outstanding)),
            "invoice_status": new_status,
            "customer_credit_balance": float(customer_credit),
        },
    }


# =============================================================================
# VOID — satu definisi (penentu + penulis), dipakai POST /{id}/void dan /{id}/void/preview (U3b, 4 Okt 2026)
# =============================================================================


def _blok_void(code: str, status: int, message: str, detail=None) -> dict:
    """Penghalang: `detail` = isi HTTPException PERSIS yang dinaikkan rute void lama (galat lama tak berubah)."""
    return {"code": code, "status": status, "message": message, "detail": detail if detail is not None else message}


def _teks_galat(d) -> str:
    return d if isinstance(d, str) else str((d or {}).get("message") or d)


def _f_void(v):
    return float(v) if v is not None else None


class PratinjauVoidPembayaranRequest(BaseModel):
    void_reason: Optional[str] = Field(None, max_length=500)  # opsional DI PRATINJAU: "alasan wajib" tampil sebagai blok


def _faktur_sesudah_void(sebelum: dict, alokasi) -> dict:
    """MURNI (U-P4a) -- keadaan faktur SESUDAH void dari keadaan sebelum (compute_ar_outstanding) + alokasi AKTIF: sisa naik
    sebesar alokasi; status = pihak_helpers.status_bayar_faktur (aturan SAMA dengan segarkan_cache_piutang_faktur penulis).
    Alokasi yang sudah DILEPAS tak disentuh (efeknya dikembalikan saat lepas); faktur draf/void tak disentuh penulis."""
    from ..services.pihak_helpers import status_bayar_faktur
    sesudah = {}
    for a in alokasi:
        k = str(a["invoice_id"])
        sb = sebelum.get(k)
        if a["status"] == "reversed" or not sb or sb["status"] in ("draft", "void"):
            continue
        out = Decimal(str(sb["outstanding"] or 0)) + Decimal(str(a["amount_applied"] or 0))
        sesudah[k] = {"invoice_number": sb["invoice_number"], "outstanding": out, "status": status_bayar_faktur(sb["total_amount"], out)[1]}
    for k, sb in sebelum.items():
        sesudah.setdefault(k, sb)
    return sesudah


def _baris_balik(baris) -> list:
    """MURNI (U-P4a 2 Nov 2026) -- baris jurnal PEMBALIK dari baris jurnal asli: debit<->kredit ditukar, memo "Reversal - …".
    SATU sumber untuk penulis void (jurnal pembayaran + jurnal lepas LPS) DAN pratinjau void READ ONLY."""
    return [{"account_id": ln["account_id"], "debit": ln["credit"], "credit": ln["debit"],
             "memo": f"Reversal - {ln['memo'] or ''}"} for ln in baris]


async def _rencana_void_pembayaran(conn, ctx, payment_id, reason, wajib_alasan: bool = False, kunci: bool = True,
                                   giro_cair_dibalik: bool = False) -> dict:
    """SEMUA penghalang void (urutan = galat rute lama). 404 dinaikkan langsung. Nol tulisan.
    kunci=True (penulis /void): pemanggil WAJIB sudah memegang RECEIVE_PAYMENT_VOID:{id}; baris dikunci FOR UPDATE + DEPOSIT:{id}.
    kunci=False (pratinjau, U-P4a): baca saja tanpa kunci apa pun (transaksi READ ONLY)."""
    tid = ctx["tenant_id"]
    blocks = []
    if wajib_alasan and not (reason or "").strip():
        blocks.append(_blok_void("VOID_REASON_REQUIRED", 422, "Alasan pembatalan wajib diisi"))
    try:
        await tolak_void_bila_terekonsiliasi(conn, ctx["tenant_id"], payment_id)  # rekon bank: 409 sebelum tulisan
    except HTTPException as e:
        blocks.append(_blok_void("BANK_RECONCILED", e.status_code, _teks_galat(e.detail), e.detail))
    # Law 5: periode tanggal bisnis HARI INI (tanggal jurnal pembalik) harus terbuka
    hari_ini = await tanggal_dokumen(conn, tid)  # t10-tanggal-bisnis
    try:
        await check_period_is_open(conn, tid, hari_ini)
    except HTTPException as e:
        blocks.append(_blok_void("PERIOD_CLOSED", e.status_code, _teks_galat(e.detail), e.detail))
    payment = await conn.fetchrow(
        "SELECT * FROM receive_payments WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""), payment_id, tid
    )
    if not payment:
        raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")
    lepas, uang_muka, sumber_dep, orig_bt, alokasi = [], None, None, None, []
    if payment["status"] == "voided":
        blocks.append(_blok_void("RP_ALREADY_VOIDED", 400, "Penerimaan ini sudah dibatalkan."))
    elif payment["status"] == "draft":
        blocks.append(_blok_void("RP_IS_DRAFT", 400, "Penerimaan berstatus Draf tidak dibatalkan — hapus saja."))
    else:
        # B1b: giro yang sudah cair tak boleh dibatalkan lewat penerimaan. B1d-a: jalur TOLAK menulis pembalik cair lebih dulu
        # (giro_cair_dibalik=True HANYA dari routers/cheques tolak) sehingga Giro Diterima kembali sebelum void.
        if payment.get("payment_method") == "giro" and not giro_cair_dibalik:
            from ..services.giro_aksi import blok_void_penerimaan_giro
            _bg = await blok_void_penerimaan_giro(conn, tid, payment_id)
            if _bg:
                blocks.append(_blok_void(_bg["code"], _bg["status"], _bg["detail"]))
        # V299 Lepas Pembayaran: alokasi yang sudah DILEPAS punya jurnal lepas + uang muka LPS.
        lepas = await conn.fetch(
            """
            SELECT rpa.id, rpa.unapply_journal_id, rpa.unapply_deposit_id, cd.deposit_number
            FROM receive_payment_allocations rpa
            JOIN customer_deposits cd ON cd.id = rpa.unapply_deposit_id
            WHERE rpa.payment_id = $1 AND rpa.tenant_id = $2 AND rpa.status = 'reversed'
              AND rpa.unapply_journal_id IS NOT NULL AND is_effective_journal(rpa.unapply_journal_id)
            """,
            payment_id, tid,
        )
        # Law 13: penulis uang muka (apply/refund/void) memakai kunci DEPOSIT:{id}; cek "sudah dipakai" di bawah WAJIB
        # dibaca di bawah kunci itu juga, kalau tidak pemakaian bisa commit di antara cek dan pembatalan.
        # Urutan tetap: VOID (pemanggil) -> DEPOSIT terurut. Tak ada jalur lain yang mengambil DEPOSIT lalu VOID.
        dep_ids = sorted({str(x) for x in ([payment["created_deposit_id"]] if payment["created_deposit_id"] else [])}
                         | {str(r["unapply_deposit_id"]) for r in lepas})
        for did in (dep_ids if kunci else []):
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"DEPOSIT:{did}")
        # Option B: uang muka overpay yang SUDAH dipakai/dikembalikan tak boleh divoid lewat void RP.
        if payment["created_deposit_id"]:
            uang_muka = await conn.fetchrow(
                "SELECT deposit_number, amount, amount_applied, amount_refunded "
                "FROM customer_deposits WHERE id = $1 AND tenant_id = $2",
                payment["created_deposit_id"], tid,
            )
            if uang_muka and ((uang_muka["amount_applied"] or 0) > 0 or (uang_muka["amount_refunded"] or 0) > 0):
                blocks.append(_blok_void(
                    "RP_OVERPAY_DEPOSIT_USED", 400,
                    f"Uang muka {uang_muka['deposit_number']} dari kelebihan bayar ini "
                    "sudah dipakai/dikembalikan. Batalkan pemakaian/pengembalian uang muka "
                    "itu dulu sebelum membatalkan pembayaran."))
        if lepas:
            from .customer_deposits import compute_deposit_remaining_many
            _sisa_lps = await compute_deposit_remaining_many(conn, tid, [r["unapply_deposit_id"] for r in lepas])
            for _r in lepas:
                _amt_lps = await conn.fetchval(
                    "SELECT COALESCE(SUM(credit), 0) FROM journal_lines WHERE journal_id = $1", _r["unapply_journal_id"])
                if _sisa_lps[str(_r["unapply_deposit_id"])] < Decimal(str(_amt_lps)):
                    blocks.append(_blok_void(
                        "RP_UNAPPLY_CREDIT_USED", 400,
                        f"Kredit {_r['deposit_number']} dari lepas pembayaran ini sudah dipakai/dikembalikan. "
                        "Batalkan pemakaian/pengembalian itu dulu sebelum membatalkan pembayaran."))
        if payment["source_type"] == "deposit" and payment["source_deposit_id"]:
            sumber_dep = await conn.fetchrow(
                "SELECT deposit_number FROM customer_deposits WHERE id = $1 AND tenant_id = $2",
                payment["source_deposit_id"], tid)
        alokasi = await conn.fetch(
            """SELECT invoice_id, invoice_number, amount_applied, status
               FROM receive_payment_allocations WHERE payment_id = $1 AND tenant_id = $2 ORDER BY created_at""",
            payment_id, tid)
        if payment["journal_id"]:
            orig_bt = await conn.fetchrow(
                """SELECT bt.id, bt.bank_account_id, bt.amount, bt.transaction_type, ba.account_name FROM bank_transactions bt
                   LEFT JOIN bank_accounts ba ON ba.id = bt.bank_account_id
                   WHERE bt.journal_id = $1 AND bt.tenant_id = $2 ORDER BY bt.created_at ASC LIMIT 1""",
                payment["journal_id"], tid)
    return {"blocks": blocks, "payment": payment, "lepas": lepas, "uang_muka": uang_muka, "sumber_dep": sumber_dep,
            "orig_bt": orig_bt, "alokasi": alokasi, "hari_ini": hari_ini}


async def _tulis_void_pembayaran(conn, ctx, payment_id, reason: str, r: dict, lewati_lembar_giro: bool = False) -> dict:
    """PENULIS void (isi lama dipindah utuh). Di transaksi PEMANGGIL; satu-satunya penulis untuk /void dan pratinjau."""
    payment, _lepas, hari_ini = r["payment"], r["lepas"], r["hari_ini"]
    # Create reversal journal
    void_journal_id = uuid_module.uuid4()

    if payment["journal_id"]:
        # Get original journal lines
        original_lines = await conn.fetch(
            """
            SELECT * FROM journal_lines WHERE journal_id = $1
        """,
            payment["journal_id"],
        )

        journal_number = (
            await conn.fetchval(
                "SELECT get_next_journal_number($1, 'VD')", ctx["tenant_id"]
            )
            or f"VD-{payment['payment_number']}"
        )

        # Get original total
        original_journal = await conn.fetchrow(
            "SELECT total_debit FROM journal_entries WHERE id = $1",
            payment["journal_id"],
        )

        # Create reversal header
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, reversal_of_id,
                status, total_debit, total_credit, created_by
            ) VALUES ($1, $2, $3, $9, $4, 'RECEIVE_PAYMENT', $5, $6, 'DRAFT', $7, $7, $8)
        """,
            void_journal_id,
            ctx["tenant_id"],
            journal_number,
            f"Void {payment['payment_number']} - {payment['customer_name']} - {reason}",
            payment_id,
            payment["journal_id"],
            original_journal["total_debit"],
            ctx["user_id"],
            hari_ini,  # t10-tanggal-bisnis
        )

        # Create reversed lines (swap debit/credit) -- _baris_balik = SATU sumber dengan pratinjau (U-P4a)
        for idx, line in enumerate(_baris_balik(original_lines), 1):
            await conn.execute(
                """
                INSERT INTO journal_lines (
                    id, journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
                uuid_module.uuid4(),
                void_journal_id,
                idx,
                line["account_id"],
                line["debit"],
                line["credit"],
                line["memo"],
            )

        # Law 20: DRAFT->POSTED after all reversal journal lines are inserted
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            void_journal_id,
        )
        # Mark original journal as reversed -- Law 2: keep the
        # original POSTED + reversed_by_id/reversed_at (NEVER flip to
        # VOID: that excludes it from the POSTED ledger sum and breaks
        # BankSync R9 against the negating bank mirror, and collides on
        # chain_sequence). Matches customer_deposits / sales_invoices
        # void. is_effective_journal() drops it via reversed_by_id.
        await conn.execute(
            """
            UPDATE journal_entries
            SET reversed_by_id = $2, reversed_at = NOW()
            WHERE id = $1
        """,
            payment["journal_id"],
            void_journal_id,
        )

        # === Bank mirror reversal (BankSync Rule 3, R9) ===
        # FIX_R9_RCV_MIRROR: if the original post created a bank_txn
        # (cash pelunasan on a bank-linked CoA), the void MUST create a
        # negating mirror linked to the reversal journal, else the void
        # re-introduces an R9 gap. Locate the original by journal_id
        # (reliable); canonical helper inserts the negating mirror.
        orig_bank_txn = await conn.fetchrow(
            """
            SELECT id FROM bank_transactions
            WHERE journal_id = $1 AND tenant_id = $2
            ORDER BY created_at ASC
            LIMIT 1
            """,
            payment["journal_id"],
            ctx["tenant_id"],
        )
        if orig_bank_txn:
            await create_reversal_bank_transaction(
                conn,
                tenant_id=ctx["tenant_id"],
                original_bank_transaction_id=orig_bank_txn["id"],
                reversal_journal_id=void_journal_id,
                created_by=ctx["user_id"],
                description_prefix="[VOID]",
            )

    # V299: reverse each still-effective unapply journal (new entries, Law 2) and void its LPS deposit
    for _r in _lepas:
        _rev = uuid_module.uuid4()
        _orig = await conn.fetchrow("SELECT source_id, total_debit FROM journal_entries WHERE id = $1", _r["unapply_journal_id"])
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, reversal_of_id,
                status, total_debit, total_credit, created_by
            ) VALUES ($1, $2, $3, $9, $4, 'RECEIVE_PAYMENT_UNAPPLY', $5, $6, 'DRAFT', $7, $7, $8)
            """,
            _rev, ctx["tenant_id"],
            (await conn.fetchval("SELECT get_next_journal_number($1, 'VD')", ctx["tenant_id"])) or f"VD-LPS-{payment['payment_number']}",
            f"Void {payment['payment_number']}: batal lepas pembayaran ({_r['deposit_number']})",
            _orig["source_id"], _r["unapply_journal_id"], _orig["total_debit"], ctx["user_id"],
            hari_ini,  # t10-tanggal-bisnis
        )
        for _i, _ln in enumerate(_baris_balik(await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", _r["unapply_journal_id"])), 1):
            await conn.execute(
                "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1, $2, $3, $4, $5, $6, $7)",
                uuid_module.uuid4(), _rev, _i, _ln["account_id"], _ln["debit"], _ln["credit"], _ln["memo"],
            )
        await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", _rev)
        await conn.execute("UPDATE journal_entries SET reversed_by_id = $2, reversed_at = NOW() WHERE id = $1", _r["unapply_journal_id"], _rev)
        await conn.execute(
            "UPDATE customer_deposits SET status = 'void', voided_at = NOW(), voided_reason = $2 WHERE id = $1",
            _r["unapply_deposit_id"], f"Pembayaran {payment['payment_number']} dibatalkan",
        )

    # Restore invoice balances
    allocations = await conn.fetch(
        "SELECT * FROM receive_payment_allocations WHERE payment_id = $1",
        payment_id,
    )

    for alloc in allocations:
        # V299: a DILEPAS allocation already gave its effect back at unapply time (cache included);
        # its invoice may even be void by now -- never rewrite it here.
        if alloc["status"] == "reversed":
            continue
        # Status/amount_paid faktur = SATU turunan (services/pihak_helpers.segarkan_cache_piutang_faktur,
        # dari compute_ar_outstanding) untuk SEMUA penulis. Dulu tiap jalur punya aturan sendiri: DP parsial
        # membiarkan 'posted' (25 Sep: 7 faktur grapgrap ber-DP tampil belum dibayar).
        await segarkan_cache_piutang_faktur(conn, ctx["tenant_id"], alloc["invoice_id"])

    # Void auto-created deposit if exists
    if payment["created_deposit_id"]:
        await conn.execute(
            """
            UPDATE customer_deposits
            SET status = 'void',
                voided_at = NOW(),
                voided_by = $2,
                voided_reason = $3,
                updated_at = NOW()
            WHERE id = $1
        """,
            payment["created_deposit_id"],
            ctx["user_id"],
            f"Payment {payment['payment_number']} voided",
        )

    # Restore source deposit if paid from deposit
    if payment["source_type"] == "deposit" and payment["source_deposit_id"]:
        # U6: APPEND-ONLY (dulu DELETE -> riwayat DITERAPKAN+DILEPAS lenyap). Cabang ini DEFENSIF: pembuatan baru ditolak
        # (tolak_sumber_deposit) dan prod punya 0 baris; ia tetap benar bila data warisan muncul. Tanpa jurnal baru: jurnal
        # pembalik = jurnal void penerimaan ini (void_journal_id). Idempoten (hanya baris 'active'), tenant eksplisit.
        await conn.execute(
            """
            UPDATE customer_deposit_applications
            SET status = 'reversed', reversed_by_id = $3, reversed_at = NOW()
            WHERE deposit_id = $1 AND journal_id = $2 AND tenant_id = $4 AND status = 'active'
        """,
            payment["source_deposit_id"],
            payment["journal_id"],
            void_journal_id,
            ctx["tenant_id"],
        )
        # Deposit status/cache diturunkan ulang oleh trigger (baris reversed dikecualikan)

    # Update payment status
    await conn.execute(
        """
        UPDATE receive_payments
        SET status = 'voided',
            void_journal_id = $2,
            voided_at = NOW(),
            voided_by = $3,
            void_reason = $4,
            updated_at = NOW()
        WHERE id = $1
    """,
        payment_id,
        void_journal_id,
        ctx["user_id"],
        reason,
    )

    if payment.get("payment_method") == "giro" and not lewati_lembar_giro:  # B1b: lembar giro pending ikut batal; tolak giro melewatinya (riwayat pending->bounced) (tolak menimpanya jadi bounced)
        from ..services.giro_aksi import batalkan_lembar_bila_void
        await batalkan_lembar_bila_void(conn, ctx["tenant_id"], payment_id)

    logger.info(f"Receive payment voided: {payment_id}")

    return {
        "success": True,
        "message": "Penerimaan dibatalkan",
        "data": {
            "id": str(payment_id),
            "void_journal_id": str(void_journal_id),
            "status": "voided",
        },
    }


@router.post("/{payment_id}/void", response_model=ReceivePaymentResponse)
async def void_receive_payment(
    request: Request, payment_id: UUID, body: VoidPaymentRequest, response: _Response = None
):
    """
    Void a posted receive payment.

    Creates reversing journal entry.
    Restores invoice balances.
    Voids any auto-created deposit from overpayment.
    Restores source deposit balance if paid from deposit.
    Aturan = _rencana_void_pembayaran, penulis = _tulis_void_pembayaran (dipakai juga /void/preview);
    penghalang pertama -> galat lama. X-Idempotency-Key opsional (pola W0): retry sesudah balasan hilang =
    respons pertama (bukan 400 'already voided'); kunci sama + isi beda -> 409.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
                kp, sd, lama = await idem_mulai_aksi(
                    conn, ctx, idem_kunci_dari(request), "RECEIVE_PAYMENT_VOID", payment_id,
                    {"payment_id": str(payment_id), "void_reason": body.void_reason}, response)
                if lama is not None:
                    return lama

                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"RECEIVE_PAYMENT_VOID:{payment_id}",
                )
                r = await _rencana_void_pembayaran(conn, ctx, payment_id, body.void_reason)
                if r["blocks"]:
                    b = r["blocks"][0]
                    raise HTTPException(status_code=b["status"], detail=b["detail"])
                hasil = await _tulis_void_pembayaran(conn, ctx, payment_id, body.void_reason, r)
                return await idem_simpan(conn, ctx, kp, sd, "RECEIVE_PAYMENT_VOID", hasil, payment_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding receive payment {payment_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan penerimaan.")


async def _keadaan_faktur(conn, tid: str, ids: list) -> dict:
    """status + sisa tagih (compute_ar_outstanding, dibaca SEKALI) per faktur; tanpa baris = sisa 0."""
    if not ids:
        return {}
    rows = await conn.fetch(
        """WITH o AS (SELECT invoice_id, SUM(outstanding) AS outstanding FROM compute_ar_outstanding($1) GROUP BY invoice_id)
           SELECT si.id, si.invoice_number, si.total_amount, si.status, COALESCE(o.outstanding, 0) AS outstanding
           FROM sales_invoices si LEFT JOIN o ON o.invoice_id = si.id
           WHERE si.tenant_id = $1 AND si.id = ANY($2::uuid[])""",
        tid, ids)
    return {str(x["id"]): x for x in rows}


@router.post("/{payment_id}/void/preview")
async def preview_void_receive_payment(
    request: Request, payment_id: UUID, body: Optional[PratinjauVoidPembayaranRequest] = None
):
    """PRATINJAU void pembayaran -- U-P4a (2 Nov 2026, disetujui MASTER): transaksi READ ONLY TANPA kunci, penulis TIDAK
    dijalankan. Penentu = _rencana_void_pembayaran(kunci=False) (urutan + kalimat blok == /void); efek dihitung dari fungsi
    MURNI yang SAMA dengan penulis: _baris_balik (jurnal pembalik + jurnal lepas LPS), pihak_helpers.status_bayar_faktur
    (status faktur sesudah, == segarkan_cache_piutang_faktur), cermin bank = -nominal asli (== helper pembalik bank penulis).
    Respons: kunci LAMA tetap persis (can_void, journal_lines, invoices_reopened, bank_reversal, …) + kunci pola Pembayaran
    Keluar (action, can_proceed, before/after, journals[], bank_transactions[], invoices, payload)."""
    from ..services.bank_sync import JENIS_PEMBALIK
    ctx = get_user_context(request)
    if not ctx["user_id"]:
        raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
    alasan = ((body.void_reason if body else None) or "").strip() or None
    tid = ctx["tenant_id"]
    pool = await get_pool()
    await _ensure_receive_payments_role_preconditions(pool, tid)
    jurnal = []
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tid)
            r = await _rencana_void_pembayaran(conn, ctx, payment_id, alasan, wajib_alasan=True, kunci=False)
            p = r["payment"]
            ids = [a["invoice_id"] for a in r["alokasi"] if a["status"] != "reversed"]
            sebelum = await _keadaan_faktur(conn, tid, ids)
            sesudah = sebelum
            if not r["blocks"]:
                async def _balik(jid, source_type, deskripsi):
                    asli = await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", jid)
                    akun = {x["id"]: x for x in await conn.fetch(
                        "SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
                        tid, list({ln["account_id"] for ln in asli}))} if asli else {}
                    nomor = await conn.fetchval("SELECT journal_number FROM journal_entries WHERE id = $1 AND tenant_id = $2", jid, tid)
                    return {"journal_number": None, "source_type": source_type, "description": deskripsi,
                            "journal_date": r["hari_ini"].isoformat(), "reversal_of": nomor,
                            "lines": [{"account_code": akun[b["account_id"]]["account_code"] if b["account_id"] in akun else None,
                                       "account_name": akun[b["account_id"]]["name"] if b["account_id"] in akun else None,
                                       "debit": _f_void(b["debit"]), "credit": _f_void(b["credit"])} for b in _baris_balik(asli)]}
                if p["journal_id"]:
                    jurnal.append(await _balik(p["journal_id"], "RECEIVE_PAYMENT",
                                               f"Void {p['payment_number']} - {p['customer_name']} - {alasan}"))
                for x in r["lepas"]:
                    jurnal.append(await _balik(x["unapply_journal_id"], "RECEIVE_PAYMENT_UNAPPLY",
                                               f"Void {p['payment_number']}: batal lepas pembayaran ({x['deposit_number']})"))
                sesudah = _faktur_sesudah_void(sebelum, r["alokasi"])
    ok, bt = not r["blocks"], r["orig_bt"]
    terbuka = []
    for a in r["alokasi"]:
        if a["status"] == "reversed":
            continue  # sudah dilepas: efeknya sudah dikembalikan saat lepas, void tak menyentuhnya
        k = str(a["invoice_id"])
        sb, sa = sebelum.get(k), sesudah.get(k)
        terbuka.append({
            "invoice_id": k,
            "invoice_number": (sb["invoice_number"] if sb else a["invoice_number"]),
            "amount_applied": _f_void(a["amount_applied"]),
            "status_before": sb["status"] if sb else None,
            "status_after": sa["status"] if sa else None,
            "outstanding_before": _f_void(sb["outstanding"]) if sb else None,
            "outstanding_after": _f_void(sa["outstanding"]) if sa else None,
        })
    um = r["uang_muka"]
    baris_utama = jurnal[0]["lines"] if (jurnal and p["journal_id"]) else []
    bank_balik = ({"bank_account_id": str(bt["bank_account_id"]), "bank_account_name": bt["account_name"],
                   "amount": _f_void(-bt["amount"])} if bt else None)  # bentuk lama (tanpa syarat blok, seperti dulu)
    sebelum_p = {"exists": True, "status": p["status"], "payment_number": p["payment_number"], "total_amount": _f_void(p["total_amount"])}
    return {"success": True, "data": {
        # ---- kunci LAMA (tetap persis; FE Penjualan membacanya) ----
        "payment_id": str(p["id"]),
        "payment_number": p["payment_number"],
        "customer_name": p["customer_name"],
        "total_amount": _f_void(p["total_amount"]),
        "payment_date": p["payment_date"].isoformat() if p["payment_date"] else None,
        "status": p["status"],
        "can_void": ok,
        "blocks": [{"code": b["code"], "message": b["message"]} for b in r["blocks"]],
        "reversal_date": r["hari_ini"].isoformat(),
        "journal_lines": baris_utama,
        "invoices_reopened": terbuka,
        "overpay_deposit": ({"deposit_number": um["deposit_number"], "amount": _f_void(um["amount"])} if um else None),
        "unapply_deposits": [{"deposit_number": x["deposit_number"]} for x in r["lepas"]],
        "source_deposit": ({"deposit_number": r["sumber_dep"]["deposit_number"]} if r["sumber_dep"] else None),
        "bank_reversal": bank_balik,
        "preview": True,
        # ---- kunci pola Pembayaran Keluar (U-P4a, aditif) ----
        "action": "void",
        "can_proceed": ok,
        "before": sebelum_p,
        "after": {**sebelum_p, "status": "voided"} if ok else sebelum_p,
        "journals": jurnal,
        "bank_transactions": ([{"bank_account": bt["account_name"], "amount": _f_void(-bt["amount"]),
                                "transaction_type": JENIS_PEMBALIK.get(bt["transaction_type"], "adjustment")}]
                              if (bt and ok) else []),
        "invoices": terbuka,
        "payload": {"void_reason": alasan},
    }}


@router.get("/{payment_id}/history")
async def get_receive_payment_history(request: Request, payment_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Riwayat pembayaran, bentuk SAMA dengan GET /sales-orders/{id}/history (services/so_riwayat.riwayat_pembayaran):
    {events[{at (zona tenant), jenis, ringkas, aktor{id,nama}|null, dokumen, sumber}], total, omitted}, terbaru dulu."""
    ctx = get_user_context(request)
    from ..services.dashboard_izin import boleh_baca
    from ..services.so_riwayat import riwayat_pembayaran
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_pembayaran(conn, ctx["tenant_id"], payment_id, lambda m: boleh_baca(request, m), limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{payment_id}/journal-entries")
async def get_receive_payment_journal_entries(request: Request, payment_id: str):
    """
    Tab: Journal Entries - Get journal entries linked to this receive payment.
    Returns both the posting journal and void/reversal journal if any.
    """
    try:
        try:
            uuid_module.UUID(payment_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Penerimaan pembayaran tidak ditemukan.")

        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            payment = await conn.fetchrow(
                """
                SELECT id, payment_number, journal_id, void_journal_id, status
                FROM receive_payments
                WHERE id = $1::uuid AND tenant_id = $2
                """,
                payment_id,
                ctx["tenant_id"],
            )

            if not payment:
                # Law 29 fallback: check if payment_id IS a journal_entries.id
                je_exists = await conn.fetchval(
                    "SELECT id FROM journal_entries WHERE id = $1::uuid AND tenant_id = $2",
                    payment_id,
                    ctx["tenant_id"],
                )
                if not je_exists:
                    raise HTTPException(
                        status_code=404, detail="Penerimaan pembayaran tidak ditemukan."
                    )
                # Use payment_id directly as journal_id
                journal_ids = [je_exists]
            else:
                journal_ids = []
                if payment["journal_id"]:
                    journal_ids.append(payment["journal_id"])
                if payment["void_journal_id"]:
                    journal_ids.append(payment["void_journal_id"])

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
                SELECT je.id, je.journal_number, je.journal_date, je.description,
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
                        "debit": float(line["debit"] or 0),
                        "credit": float(line["credit"] or 0),
                        "memo": line["memo"] or "",
                    }
                    for line in lines
                ]

                journal_debit = float(journal["total_debit"] or 0)
                journal_credit = float(journal["total_credit"] or 0)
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
            f"Error getting receive payment journal entries: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal memuat jurnal.")


@router.get("/{payment_id}/attachments")
async def list_payment_attachments(request: Request, payment_id: str):
    """List attachments for a payment via document_attachments table."""
    pid = _validasi_uuid_rp(payment_id, "payment_id")
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            rows = await conn.fetch(_RP_ATT_SQL_DAFTAR, pid, tenant_id)
    return {"success": True, "data": _rp_lampiran_ke_respons(rows, pid)}


@router.get("/{payment_id}/attachments/{attachment_id}/download")
async def download_payment_attachment(
    request: Request, payment_id: UUID, attachment_id: UUID
):
    """Stream satu lampiran penerimaan lewat gateway (Unit 1a).

    Izin: pola READ `receive_payment` (sama dengan GET .../attachments).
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
                _RP_ATT_SQL_UNDUH, attachment_id, payment_id, tenant_id
            )
    if not row:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")

    return stream_lampiran(row, get_storage_service())


# =============================================================================
# GENERATE PDF — Bukti Penerimaan / Kwitansi (Pelunasan Faktur)
# =============================================================================
from io import BytesIO as _BytesIO
from fastapi.responses import StreamingResponse as _StreamingResponse
from ..services.pdf_service import get_pdf_service as _get_pdf_service




# ---------------------------------------------------------------------------
# PDF untuk baris daftar ber-id JURNAL (24 Sep 2026). Setara cadangan detail:
# jurnal RECEIVE_PAYMENT -> pembayaran asalnya (kwitansi biasa); jurnal
# DEPOSIT_APPLICATION -> "Bukti Penerapan Uang Muka", CREDIT_NOTE -> "Bukti Nota
# Kredit" (judul JUJUR: tak ada uang baru diterima, jadi BUKAN kwitansi; tanpa
# metode/akun bank).
# Pagar tenant sama dengan cadangan detail: je.tenant_id + dokumen asal
# tenant_id, predikat eksplisit (gateway = BYPASSRLS).
# ---------------------------------------------------------------------------
PENANDA_PDF_PENERAPAN = "pdf-bukti-penerapan-dari-jurnal"

_PENERAPAN = {
    "DEPOSIT_APPLICATION": {
        "sql_dok": """SELECT deposit_number AS nomor, customer_name, NULL::text AS faktur_asal
                      FROM customer_deposits WHERE id::text = $1::text AND tenant_id = $2""",
        "sql_faktur": """SELECT invoice_number FROM customer_deposit_applications
                         WHERE journal_id = $1 AND tenant_id = $2 ORDER BY created_at""",
        "label": {
            "title": "Bukti Penerapan Uang Muka",
            "subtitle": "Tanpa penerimaan uang baru",
            "number_label": "No. Penerapan",
            "amount_label": "Jumlah Diterapkan",
            "source_label": "Dari Uang Muka",
        },
    },
    # Jurnal CREDIT_NOTE di daftar Penerimaan = jurnal PENERBITAN nota kredit
    # (diukur 24 Sep: 0 baris credit_note_applications ber-journal_id itu),
    # bukan penerapan -> "Bukti Nota Kredit"; faktur = original_invoice_number.
    "CREDIT_NOTE": {
        "sql_dok": """SELECT credit_note_number AS nomor, customer_name,
                             original_invoice_number AS faktur_asal
                      FROM credit_notes WHERE id::text = $1::text AND tenant_id = $2""",
        "sql_faktur": """SELECT invoice_number FROM credit_note_applications
                         WHERE journal_id = $1 AND tenant_id = $2 ORDER BY created_at""",
        "label": {
            "title": "Bukti Nota Kredit",
            "subtitle": "Pengurangan piutang, tanpa penerimaan uang",
            "number_label": "No. Bukti",
            "amount_label": "Jumlah Dikreditkan",
            "source_label": "Nota Kredit",
        },
    },
}


async def _pdf_dari_jurnal(conn, payment_id: str, tenant_id: str):
    """(pay, None) untuk jurnal RECEIVE_PAYMENT yang punya pembayaran asal;
    (None, receipt_data) untuk jurnal penerapan; (None, None) = 404."""
    try:
        jid = uuid_module.UUID(payment_id)
    except ValueError:
        return None, None
    je = await conn.fetchrow(
        """SELECT je.id, je.journal_number, je.journal_date, je.description,
                  je.source_type, je.source_id, je.status
           FROM journal_entries je
           WHERE je.id = $1 AND je.tenant_id = $2
             AND je.source_type IN ('RECEIVE_PAYMENT', 'DEPOSIT_APPLICATION', 'CREDIT_NOTE')""",
        jid,
        tenant_id,
    )
    if not je:
        return None, None
    if je["source_type"] == "RECEIVE_PAYMENT":
        if not je["source_id"]:
            return None, None
        pay = await conn.fetchrow(
            "SELECT * FROM receive_payments WHERE id = $1 AND tenant_id = $2",
            je["source_id"],
            tenant_id,
        )
        return pay, None
    cfg = _PENERAPAN[je["source_type"]]
    dok = None
    if je["source_id"]:
        dok = await conn.fetchrow(cfg["sql_dok"], str(je["source_id"]), tenant_id)
    # Jumlah = sama dengan detail: kredit akun RECEIVABLE jurnal ini.
    jumlah = await conn.fetchval(
        """SELECT COALESCE(SUM(jl.credit), 0)
           FROM journal_lines jl
           JOIN chart_of_accounts coa ON coa.id = jl.account_id
           WHERE jl.journal_id = $1 AND coa.account_type = 'RECEIVABLE' AND jl.credit > 0""",
        je["id"],
    )
    faktur = [r["invoice_number"] for r in await conn.fetch(cfg["sql_faktur"], je["id"], tenant_id)
              if r["invoice_number"]]
    if not faktur and dok and dok["faktur_asal"]:
        faktur = [dok["faktur_asal"]]
    status = (je["status"] or "POSTED").upper()
    _amt = Decimal(str(jumlah or 0))
    return None, {
        "status": "posted" if status == "POSTED" else "draft" if status == "DRAFT" else "void",
        "voided_at": None,
        "void_reason": None,
        "receipt_number": je["journal_number"],
        "receipt_date": je["journal_date"].isoformat() if je["journal_date"] else None,
        "payer_name": dok["customer_name"] if dok else None,
        "amount": _amt,
        "method": None,
        "bank_name": None,
        "purpose_label": "Faktur",
        "purpose_ref": ", ".join(faktur) or None,
        "remaining": None,
        "notes": je["description"],
        # label jujur (templat kwitansi: default = teks kwitansi lama)
        **cfg["label"],
        "party_label": "Pelanggan",
        "signature_label": "Hormat kami,",
        "hide_method": True,
        "source_ref": dok["nomor"] if dok else None,
    }


async def muat_pdf_kwitansi_penerimaan(conn, ctx, payment_id: str) -> dict:
    """Konteks PDF kwitansi penerimaan (P3 SO-dokumen: SATU sumber untuk /pdf DAN render HTML/dokumen).
    Dipindah VERBATIM dari get_receive_payment_pdf. -> {receipt_data, tenant_info, payment_id}."""
    pay = await conn.fetchrow(
        "SELECT * FROM receive_payments WHERE id = $1 AND tenant_id = $2",
        uuid_module.UUID(payment_id),
        ctx["tenant_id"],
    )
    receipt_data = None
    if not pay:
        # Setara jalur cadangan DETAIL (Law 29): daftar Penerimaan
        # memuat baris ber-id JURNAL. Tanpa ini detail 200 tapi PDF 404
        # (bug pemilik grapgrap DA-2609-0026, 24 Sep 2026: 38 DA + 2 CN).
        pay, receipt_data = await _pdf_dari_jurnal(conn, payment_id, ctx["tenant_id"])
        if pay is None and receipt_data is None:
            raise HTTPException(status_code=404, detail="Penerimaan pembayaran tidak ditemukan.")
        if pay is not None:
            payment_id = str(pay["id"])  # jurnal RECEIVE_PAYMENT -> pembayaran asalnya

    if receipt_data is None:
        # Bank account name: prefer stored column, fallback to join
        bank_name = pay["bank_account_name"]
        if not bank_name and pay["bank_account_id"]:
            bank_row = await conn.fetchrow(
                # bank_accounts.id (jalur faktur lama) ATAU CoA id (inti create)
                """SELECT account_name, bank_name FROM bank_accounts
                   WHERE tenant_id = $2 AND (id = $1 OR coa_id = $1)
                   ORDER BY (id = $1) DESC LIMIT 1""",
                pay["bank_account_id"], ctx["tenant_id"],
            )
            if bank_row:
                bank_name = bank_row["account_name"] or bank_row["bank_name"]

        # Linked invoice(s) + remaining from allocations
        allocs = await conn.fetch(
            """
            SELECT invoice_number, remaining_after
            FROM receive_payment_allocations
            WHERE payment_id = $1
            ORDER BY created_at
            """,
            uuid_module.UUID(payment_id),
        )
        invoice_number = None
        remaining = None
        if allocs:
            _nums = [a["invoice_number"] for a in allocs if a["invoice_number"]]
            if _nums:
                invoice_number = ", ".join(_nums)
            if len(allocs) == 1 and allocs[0]["remaining_after"] is not None:
                remaining = Decimal(str(allocs[0]["remaining_after"]))

        _amt = Decimal(str(pay["total_amount"] or 0))
        method_label = label_metode(pay["payment_method"])
        receipt_number = pay["payment_number"] or pay["reference_number"]

        receipt_data = {
            # status + voided_at/void_reason -> tanda DIBATALKAN di kwitansi pembayaran yang void
            "status": pay["status"],
            "voided_at": pay["voided_at"],
            "void_reason": pay["void_reason"],
            "receipt_number": receipt_number,
            "receipt_date": pay["payment_date"].isoformat()
            if pay["payment_date"] else None,
            "payer_name": pay["customer_name"],
            "amount": _amt,
            "method": method_label,
            "bank_name": bank_name,
            "purpose_label": "Pelunasan Faktur",
            "purpose_ref": invoice_number,
            "remaining": remaining,
            "remaining_label": "Sisa faktur",
            "notes": pay["notes"],
        }

    # Kop = muat_kop SATU sumber (nama/alamat/telepon/NPWP/logo)
    from ..services.rekap_pesanan import muat_kop
    tenant_info = await muat_kop(conn, ctx["tenant_id"])
    # 12 Okt 2026 (putusan pemilik, pola SAP/NetSuite/Accurate): No. SPK/kode order = nomor INTERNAL produksi, TIDAK dicetak di dokumen konsumen.
    return {"receipt_data": receipt_data, "tenant_info": tenant_info, "payment_id": payment_id}


@router.get("/{payment_id}/pdf")
async def get_receive_payment_pdf(
    request: Request,
    payment_id: str,
    format: Literal["url", "inline"] = Query(
        "inline",
        description="Response format: 'inline' returns PDF bytes",
    ),
):
    """Generate Bukti Penerimaan (Kwitansi) PDF for a receive payment (Pelunasan Faktur)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            _m = await muat_pdf_kwitansi_penerimaan(conn, ctx, payment_id)
        receipt_data, tenant_info, payment_id = _m["receipt_data"], _m["tenant_info"], _m["payment_id"]

        pdf_service = _get_pdf_service()
        pdf_bytes = pdf_service.generate_receipt_pdf(receipt_data, tenant_info)

        num = receipt_data.get("receipt_number") or str(payment_id)[:8]
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        filename = sanitize_filename(num) + ".pdf"

        return _StreamingResponse(
            _BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={
                "Content-Disposition": pdf_content_disposition(num),
                "Cache-Control": "no-store",
            },
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating receive payment receipt PDF: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat PDF kwitansi.")


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL PENERIMAAN PEMBAYARAN (gelombang 3 J1b, kontrak KONTRAK-jualbeli-aksi-standar-so §2/§5/§6/§8; kunci = KUNCI-aksi-detail-per-modul
# §6, hanya jenis tulis/tulis·kilat, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail);
# isian wajib (alasan, nominal, rekening, tujuan) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_RP = ("rpposting", "rphapus", "batal")


async def aksi_tersedia_rp(conn, ctx: dict, payment_id) -> dict:
    """{kunci: {tersedia, alasan}} detail penerimaan. Pemanggil TIDAK di dalam transaksi."""
    from ..services import aksi_detail as AD

    async def rpposting(c):
        return AD.alasan_blok((await _pratinjau_draf_penerimaan(c, ctx, payment_id, "post"))["blocks"], None)

    async def rphapus(c):
        return AD.alasan_blok((await _pratinjau_draf_penerimaan(c, ctx, payment_id, "delete"))["blocks"], None)

    async def batal(c):  # alasan = isian (wajib_alasan=False)
        return AD.alasan_blok((await _rencana_void_pembayaran(c, ctx, payment_id, None, kunci=False))["blocks"], None)

    fn = {"rpposting": rpposting, "rphapus": rphapus, "batal": batal}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_RP])

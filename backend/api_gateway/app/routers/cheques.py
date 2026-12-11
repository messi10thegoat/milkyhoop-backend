"""
Cheque Management Router - Manajemen Giro/Cek Mundur

Endpoints for managing post-dated cheques received from customers or issued to vendors.
HAS JOURNAL ENTRIES - See journal mappings in comments.

Account Codes:
- 1-10600: Giro Diterima (Cheques Receivable - Asset)
- 2-10500: Giro Diberikan (Cheques Payable - Liability)

Endpoints:
# Cheque CRUD
- GET    /cheques                           - List all cheques
- GET    /cheques/{id}                      - Detail with history
- POST   /cheques/receive                   - Record received cheque
- POST   /cheques/issue                     - Record issued cheque
- PATCH  /cheques/{id}                      - Update (pending only)
- DELETE /cheques/{id}                      - Delete (pending only)

# Status Changes
- POST   /cheques/{id}/deposit              - Deposit to bank
- POST   /cheques/{id}/clear                - Mark as cleared
- POST   /cheques/{id}/bounce               - Mark as bounced
- POST   /cheques/{id}/cancel               - Cancel cheque
- POST   /cheques/{id}/replace              - Replace bounced cheque

# Queries
- GET    /cheques/pending                   - Pending cheques
- GET    /cheques/due-today                 - Due for deposit today
- GET    /cheques/upcoming                  - Upcoming (next 30 days)
- GET    /cheques/bounced                   - Bounced cheques
- GET    /cheques/by-customer/{id}          - Customer's cheques
- GET    /cheques/by-vendor/{id}            - Vendor's cheques

# Reports
- GET    /cheques/summary                   - Summary by status
- GET    /cheques/aging                     - Aging of pending cheques
"""

from fastapi import Depends, APIRouter, HTTPException, Request, Query
from ..services.pihak_helpers import pelanggan_kanonik_tenant  # pelanggan WAJIB satu tenant (30 Sep)
from ..utils.tanggal_tenant import tanggal_dokumen
from typing import Optional, Literal
from uuid import UUID
import logging
import re
import asyncpg
from datetime import date
import uuid as uuid_module
from decimal import Decimal

from ..schemas.cheques import (
    ReceiveChequeRequest,
    IssueChequeRequest,
    UpdateChequeRequest,
    DepositChequeRequest,
    ClearChequeRequest,
    BounceChequeRequest,
    CancelChequeRequest,
    ChequeListResponse,
    ChequeDetailResponse,
    ChequeSummaryResponse,
    ChequeAgingResponse,
    ChequeActionResponse,
    ChequeResponse,
)
from ..services.resolve_account import resolve_account_id  # Law 27
from ..services.teks_giro_anggaran import uang_text
from ..services import giro_teks as _GT

logger = logging.getLogger(__name__)

router = APIRouter()

# Connection pool

# Account codes — resolved via resolve_account_id (Law 27)
CHEQUES_RECEIVABLE = "1-10600"  # Giro Diterima
CHEQUES_PAYABLE = "2-10500"  # Giro Diberikan
AR_ACCOUNT = "1-10300"  # Piutang Usaha
AP_ACCOUNT = "2-10100"  # Hutang Usaha
OTHER_INCOME = "4-20100"  # Pendapatan Lain-lain


_NAMA_GIRO = re.compile(r"\b(giro|cek|cheque)\b", re.IGNORECASE)


async def _akun_giro(conn, tenant_id: str, jenis: str) -> str:
    """PENGAMAN (BE3 2 Des 2026, GO MASTER): kode tetap 1-10600/2-10500 di CoA seed = Persediaan / Uang Muka Pelanggan, BUKAN akun giro.
    Fail-closed: akun hasil resolve harus bertipe benar (ASSET utk giro diterima, LIABILITY utk giro diberikan) DAN bernama giro/cek;
    bila tidak -> 409 GIRO_AKUN_BELUM_DIATUR, nol jurnal. Tanpa aturan uang baru; B1 penuh (account_roles giro) menunggu putusan pemilik."""
    from ..services.galat_berkode import GalatBerkode
    kode, tipe = (CHEQUES_RECEIVABLE, "ASSET") if jenis == "received" else (CHEQUES_PAYABLE, "LIABILITY")
    r = await conn.fetchrow("SELECT id, account_type, name FROM chart_of_accounts WHERE tenant_id = $1 AND account_code = $2 AND is_active = true",
                            tenant_id, kode)
    if not r or str(r["account_type"] or "").upper() != tipe or not _NAMA_GIRO.search(r["name"] or ""):
        raise GalatBerkode(409, "GIRO_AKUN_BELUM_DIATUR",
                           "Akun giro belum diatur di Daftar Akun. Transaksi giro dinonaktifkan sementara agar tidak tercatat ke akun yang salah.")
    return str(r["id"])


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


async def check_period_is_open(conn, tenant_id: str, journal_date: date):
    """Law 5: Validate fiscal period is open before journal creation."""
    period = await conn.fetchrow(
        """
        SELECT id, status FROM fiscal_periods
        WHERE tenant_id = $1 AND start_date <= $2 AND end_date >= $2
    """,
        tenant_id,
        journal_date,
    )
    if not period:
        raise HTTPException(
            status_code=400, detail="Tidak ada periode akuntansi untuk tanggal ini"
        )
    if period["status"] != "OPEN":
        raise HTTPException(status_code=400, detail="Periode akuntansi sudah ditutup")


async def create_journal_entry(
    conn,
    tenant_id: str,
    journal_date: date,
    memo: str,
    source_type: str,
    source_id: UUID,
    lines: list,
    created_by: UUID,
    reversal_of_id: UUID = None,
) -> UUID:
    """
    Create a journal entry with lines using DRAFT->POSTED pattern (Law 20).
    Column names: journal_number, journal_date, memo (Law 20 compliance).
    """
    # Law 5: Check period is open
    await check_period_is_open(conn, tenant_id, journal_date)

    journal_id = uuid_module.uuid4()
    trace_id = uuid_module.uuid4()

    total_amount = sum(Decimal(str(line["debit"])) for line in lines)

    # Generate journal number
    journal_number = await conn.fetchval(
        """
        SELECT 'CHQ-' || TO_CHAR($1::date, 'YYMM') || '-' ||
               LPAD(COALESCE(
                   (SELECT COUNT(*) + 1 FROM journal_entries
                    WHERE tenant_id = $2 AND journal_number LIKE 'CHQ-' || TO_CHAR($1::date, 'YYMM') || '%'),
                   1
               )::TEXT, 4, '0')
    """,
        journal_date,
        tenant_id,
    )

    # Step 1: INSERT as DRAFT (Law 20)
    if reversal_of_id:
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date, description,
                source_type, source_id, trace_id,
                total_debit, total_credit, status, reversal_of_id, created_by
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9, 'DRAFT', $10, $11)
        """,
            journal_id,
            tenant_id,
            journal_number,
            journal_date,
            memo,
            source_type,
            source_id,
            str(trace_id),
            total_amount,
            reversal_of_id,
            created_by,
        )
    else:
        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date, description,
                source_type, source_id, trace_id,
                total_debit, total_credit, status, created_by
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $9, 'DRAFT', $10)
        """,
            journal_id,
            tenant_id,
            journal_number,
            journal_date,
            memo,
            source_type,
            source_id,
            str(trace_id),
            total_amount,
            created_by,
        )

    # Step 2: INSERT journal_lines
    for idx, line in enumerate(lines, 1):
        await conn.execute(
            """
            INSERT INTO journal_lines (
                id, journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
            uuid_module.uuid4(),
            journal_id,
            idx,
            line["account_id"],
            Decimal(str(line["debit"])),
            Decimal(str(line["credit"])),
            line.get("memo", ""),
        )

    # Step 3: UPDATE to POSTED (Law 20)
    await conn.execute(
        """
        UPDATE journal_entries SET status = 'POSTED', updated_at = NOW() WHERE id = $1
    """,
        journal_id,
    )

    return journal_id


async def create_reversal_journal(
    conn,
    tenant_id: str,
    original_journal_id: UUID,
    reversal_date: date,
    memo: str,
    source_type: str,
    source_id: UUID,
    created_by: UUID,
) -> UUID:
    """
    Law 2: Create a reversal journal instead of DELETE.
    Swaps debit/credit from original lines.
    """
    # Get original journal lines
    original_lines = await conn.fetch(
        """
        SELECT account_id, debit, credit, memo FROM journal_lines
        WHERE journal_id = $1
    """,
        original_journal_id,
    )

    if not original_lines:
        raise HTTPException(
            status_code=400, detail="Original journal has no lines to reverse"
        )

    # Swap debit/credit for reversal
    reversed_lines = [
        {
            "account_id": line["account_id"],
            "debit": line["credit"],
            "credit": line["debit"],
            "memo": f"Reversal: {line['memo']}" if line["memo"] else "Reversal",
        }
        for line in original_lines
    ]

    reversal_journal_id = await create_journal_entry(
        conn,
        tenant_id,
        reversal_date,
        memo,
        source_type,
        source_id,
        reversed_lines,
        created_by,
        reversal_of_id=original_journal_id,
    )

    # Link the original journal to its reversal
    await conn.execute(
        """
        UPDATE journal_entries SET reversed_by_id = $1 WHERE id = $2
    """,
        reversal_journal_id,
        original_journal_id,
    )

    return reversal_journal_id


# =============================================================================
# LIST CHEQUES
# =============================================================================


@router.get("", response_model=ChequeListResponse)
async def list_cheques(
    request: Request,
    cheque_type: Optional[Literal["received", "issued"]] = Query(None),
    status: Optional[
        Literal["pending", "deposited", "cleared", "bounced", "cancelled", "replaced"]
    ] = Query(None),
    from_date: Optional[date] = Query(None),
    to_date: Optional[date] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
):
    """List all cheques with filters."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            conditions = ["tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if cheque_type:
                conditions.append(f"cheque_type = ${param_idx}")
                params.append(cheque_type)
                param_idx += 1

            if status:
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if from_date:
                conditions.append(f"cheque_date >= ${param_idx}")
                params.append(from_date)
                param_idx += 1

            if to_date:
                conditions.append(f"cheque_date <= ${param_idx}")
                params.append(to_date)
                param_idx += 1

            if search:
                conditions.append(
                    f"(cheque_number ILIKE ${param_idx} OR party_name ILIKE ${param_idx})"
                )
                params.append(f"%{search}%")
                param_idx += 1

            where_clause = " AND ".join(conditions)

            count_query = f"SELECT COUNT(*) FROM cheques WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)

            # 12 Des (MASTER): sisa hari dari TANGGAL BISNIS tenant (bukan CURRENT_DATE UTC) -> tempo_text daftar == detail
            params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
            idx_hari = param_idx
            param_idx += 1

            query = f"""
                SELECT id, cheque_number, cheque_date, bank_name, cheque_type, received_date, issued_date,
                       amount, party_name, status, reference_number,
                       (cheque_date - ${idx_hari}::date) as days_until_due
                FROM cheques
                WHERE {where_clause}
                ORDER BY cheque_date ASC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = [
                {
                    "id": str(row["id"]),
                    "cheque_number": row["cheque_number"],
                    "cheque_date": row["cheque_date"],
                    "bank_name": row["bank_name"],
                    "cheque_type": row["cheque_type"],
                    "amount": row["amount"],
                    "amount_text": uang_text(row["amount"]),
                    **_GT.teks_giro(row),       # #3: status_text/tipe_text/cheque_date_text/tempo_text (aditif)
                    "party_name": row["party_name"],
                    "status": row["status"],
                    "reference_number": row["reference_number"],
                    "days_until_due": row["days_until_due"],
                    "received_date": row["received_date"],  # Giro r2: kolom 'Tgl. diterima'
                    "issued_date": row["issued_date"],
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing cheques: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list cheques")


@router.get("/pending", response_model=ChequeListResponse)
async def list_pending_cheques(
    request: Request,
    cheque_type: Optional[Literal["received", "issued"]] = Query(None),
):
    """List pending cheques."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            conditions = ["tenant_id = $1", "status = 'pending'"]
            params = [ctx["tenant_id"]]

            if cheque_type:
                conditions.append("cheque_type = $2")
                params.append(cheque_type)

            where_clause = " AND ".join(conditions)
            params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))      # tanggal bisnis tenant (bukan CURRENT_DATE UTC)
            idx_hari = len(params)

            rows = await conn.fetch(
                f"""
                SELECT id, cheque_number, cheque_date, bank_name, cheque_type,
                       amount, party_name, status, reference_number,
                       (cheque_date - ${idx_hari}::date) as days_until_due
                FROM cheques
                WHERE {where_clause}
                ORDER BY cheque_date ASC
            """,
                *params,
            )

            return {
                "items": [
                    {
                        "id": str(row["id"]),
                        "cheque_number": row["cheque_number"],
                        "cheque_date": row["cheque_date"],
                        "bank_name": row["bank_name"],
                        "cheque_type": row["cheque_type"],
                        "amount": row["amount"],
                        "party_name": row["party_name"],
                        "status": row["status"],
                        "reference_number": row["reference_number"],
                        "days_until_due": row["days_until_due"],
                        **_GT.teks_giro(row),
                    }
                    for row in rows
                ],
                "total": len(rows),
                "has_more": False,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing pending cheques: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list pending cheques")


@router.get("/due-today")
async def list_due_today(request: Request, cheque_type: Optional[Literal["received", "issued"]] = Query(None)):
    """G33: giro MENUNGGU yang jatuh tempo HARI INI (tanggal bisnis tenant). Baca saja; teks tampil dari server."""
    from ..services import giro_laporan as GL
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        rows = await conn.fetch(GL.SQL_HARI_INI, ctx["tenant_id"], hari, cheque_type)
        return {"success": True, **GL.daftar(rows, hari, await presisi_tenant(conn, ctx["tenant_id"]))}


@router.get("/upcoming")
async def list_upcoming_cheques(
    request: Request,
    days: int = Query(30, ge=1, le=365),
    cheque_type: Optional[Literal["received", "issued"]] = Query(None),
):
    """G33: giro MENUNGGU yang jatuh tempo dalam `days` hari ke depan (mulai besok). Baca saja."""
    from ..services import giro_laporan as GL
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        rows = await conn.fetch(GL.SQL_AKAN, ctx["tenant_id"], hari, cheque_type, days)
        return {"success": True, "days": days, **GL.daftar(rows, hari, await presisi_tenant(conn, ctx["tenant_id"]))}


@router.get("/bounced")
async def list_bounced_cheques(request: Request):
    """List bounced cheques."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT id, cheque_number, cheque_date, bank_name, cheque_type,
                       amount, party_name, bounce_reason, bounce_charges,
                       bounced_date, replacement_cheque_id
                FROM cheques
                WHERE tenant_id = $1 AND status = 'bounced'
                ORDER BY bounced_date DESC
            """,
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "data": [
                    {
                        "id": str(row["id"]),
                        "cheque_number": row["cheque_number"],
                        "cheque_date": row["cheque_date"],
                        "bank_name": row["bank_name"],
                        "cheque_type": row["cheque_type"],
                        "amount": row["amount"],
                        "party_name": row["party_name"],
                        "bounce_reason": row["bounce_reason"],
                        "bounce_charges": row["bounce_charges"],
                        "bounced_date": row["bounced_date"],
                        "replacement_cheque_id": str(row["replacement_cheque_id"])
                        if row["replacement_cheque_id"]
                        else None,
                    }
                    for row in rows
                ],
                "count": len(rows),
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing bounced cheques: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list bounced cheques")


@router.get("/by-customer/{customer_id}")
async def list_customer_cheques(request: Request, customer_id: UUID, status: Optional[Literal["pending", "deposited", "cleared", "bounced", "cancelled", "replaced"]] = Query(None)):
    """G33: semua giro satu customer (saringan status opsional), terbaru dulu. Pagar tenant: pihak harus milik tenant."""
    from ..services import giro_laporan as GL
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM customers WHERE id = $1 AND tenant_id = $2", customer_id, ctx["tenant_id"]):
            raise HTTPException(status_code=404, detail="Customer not found")
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        rows = await conn.fetch(GL.SQL_PIHAK.format(kolom="customer_id"), ctx["tenant_id"], customer_id, status)
        return {"success": True, **GL.daftar(rows, hari, await presisi_tenant(conn, ctx["tenant_id"]))}


@router.get("/by-vendor/{vendor_id}")
async def list_vendor_cheques(request: Request, vendor_id: UUID, status: Optional[Literal["pending", "deposited", "cleared", "bounced", "cancelled", "replaced"]] = Query(None)):
    """G33: semua giro satu vendor (saringan status opsional), terbaru dulu. Pagar tenant: pihak harus milik tenant."""
    from ..services import giro_laporan as GL
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT 1 FROM vendors WHERE id = $1 AND tenant_id = $2", vendor_id, ctx["tenant_id"]):
            raise HTTPException(status_code=404, detail="Vendor not found")
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        rows = await conn.fetch(GL.SQL_PIHAK.format(kolom="vendor_id"), ctx["tenant_id"], vendor_id, status)
        return {"success": True, **GL.daftar(rows, hari, await presisi_tenant(conn, ctx["tenant_id"]))}


@router.get("/summary", response_model=ChequeSummaryResponse)
async def get_cheque_summary(request: Request):
    """Get cheque summary by status."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM get_cheque_summary($1)
            """,
                ctx["tenant_id"],
            )

            summary = {
                "received_pending": 0,
                "received_pending_amount": 0,
                "received_deposited": 0,
                "received_deposited_amount": 0,
                "issued_pending": 0,
                "issued_pending_amount": 0,
                "bounced_count": 0,
                "bounced_amount": 0,
                "due_today_count": 0,
                "due_today_amount": 0,
            }

            for row in rows:
                if row["cheque_type"] == "received" and row["status"] == "pending":
                    summary["received_pending"] = row["count"]
                    summary["received_pending_amount"] = row["total_amount"]
                elif row["cheque_type"] == "received" and row["status"] == "deposited":
                    summary["received_deposited"] = row["count"]
                    summary["received_deposited_amount"] = row["total_amount"]
                elif row["cheque_type"] == "issued" and row["status"] == "pending":
                    summary["issued_pending"] = row["count"]
                    summary["issued_pending_amount"] = row["total_amount"]
                elif row["status"] == "bounced":
                    summary["bounced_count"] += row["count"]
                    summary["bounced_amount"] += row["total_amount"]

            # Get due today
            due_today = await conn.fetch(
                """
                SELECT COUNT(*) as count, COALESCE(SUM(amount), 0) as total
                FROM cheques
                WHERE tenant_id = $1 AND status = 'pending' AND cheque_date <= $2::date
            """,
                ctx["tenant_id"],
                await tanggal_dokumen(conn, ctx["tenant_id"]),      # 12 Des: tanggal bisnis tenant (bukan CURRENT_DATE UTC) = konsisten dgn daftar
            )

            if due_today:
                summary["due_today_count"] = due_today[0]["count"]
                summary["due_today_amount"] = due_today[0]["total"]

            return {"success": True, "data": summary}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting cheque summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get cheque summary")

@router.get("/aging", response_model=ChequeAgingResponse)
async def get_cheque_aging(request: Request, cheque_type: Literal["received", "issued"] = Query("received")):
    """G33: umur giro MENUNGGU terhadap tanggal jatuh tempo (belum jatuh tempo / lewat 1-30 / 31-60 / 61-90 / >90 hari). Baca saja."""
    from ..services import giro_laporan as GL
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        rows = await conn.fetch(GL.SQL_UMUR, ctx["tenant_id"], cheque_type)
        return {"success": True, "data": GL.susun_umur(rows, hari, await presisi_tenant(conn, ctx["tenant_id"])), "cheque_type": cheque_type}


@router.get("/{cheque_id}", response_model=ChequeDetailResponse)
async def get_cheque(request: Request, cheque_id: UUID):
    """Get cheque detail with history."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT c.*,
                       cu.nama as customer_name,
                       v.name as vendor_name,
                       ba.account_name as bank_account_name
                FROM cheques c
                LEFT JOIN customers cu ON c.customer_id = cu.id
                LEFT JOIN vendors v ON c.vendor_id = v.id
                LEFT JOIN bank_accounts ba ON c.bank_account_id = ba.id
                WHERE c.id = $1 AND c.tenant_id = $2
            """,
                cheque_id,
                ctx["tenant_id"],
            )

            if not row:
                raise HTTPException(status_code=404, detail="Cheque not found")

            # Get status history
            history = await conn.fetch(
                """
                SELECT id, old_status, new_status, changed_at, changed_by, notes, journal_id
                FROM cheque_status_history
                WHERE cheque_id = $1
                ORDER BY changed_at DESC
            """,
                cheque_id,
            )

            # B1b: penerimaan asal + aksi dihitung server (lembar lama / flag mati -> [])
            from ..services import giro_aksi as _GA
            from ..services.giro_penerimaan import FLAG as _FLAG_GIRO
            from ..services.tenant_features import fitur_aktif as _fitur
            _pen = await _GA.info_penerimaan(conn, ctx["tenant_id"], row)
            _bk = await _GA.info_pembayaran_keluar(conn, ctx["tenant_id"], row)  # B1c giro keluar
            _asal = _pen or _bk
            _aksi = _GA.aksi_tersedia(row, _asal["payment_method"],
                                      _FLAG_GIRO in await _fitur(conn, ctx["tenant_id"])) if _asal else {}

            return {
                "success": True,
                "data": {
                    "amount_text": uang_text(row["amount"]),
                    **_GT.teks_giro({**dict(row), "days_until_due": _GT.hari_tempo(row["cheque_date"], await tanggal_dokumen(conn, ctx["tenant_id"]))}),  # #3 detail: tempo dari tanggal bisnis tenant
                    "bounce_charges_text": uang_text(row["bounce_charges"]) if row["bounce_charges"] else None,
                    "aksi_tersedia": _aksi,
                    "penerimaan": _pen,
                    "pembayaran_keluar": _bk,
                    "id": str(row["id"]),
                    "cheque_number": row["cheque_number"],
                    "cheque_date": row["cheque_date"],
                    "bank_name": row["bank_name"],
                    "bank_branch": row["bank_branch"],
                    "cheque_type": row["cheque_type"],
                    "amount": row["amount"],
                    "customer_id": str(row["customer_id"])
                    if row["customer_id"]
                    else None,
                    "customer_name": row["customer_name"],
                    "vendor_id": str(row["vendor_id"]) if row["vendor_id"] else None,
                    "vendor_name": row["vendor_name"],
                    "party_name": row["party_name"],
                    "bank_account_id": str(row["bank_account_id"])
                    if row["bank_account_id"]
                    else None,
                    "bank_account_name": row["bank_account_name"],
                    "reference_type": row["reference_type"],
                    "reference_id": str(row["reference_id"])
                    if row["reference_id"]
                    else None,
                    "reference_number": row["reference_number"],
                    "status": row["status"],
                    "received_date": row["received_date"],
                    "issued_date": row["issued_date"],
                    "deposited_date": row["deposited_date"],
                    "cleared_date": row["cleared_date"],
                    "bounced_date": row["bounced_date"],
                    "receipt_journal_id": str(row["receipt_journal_id"])
                    if row["receipt_journal_id"]
                    else None,
                    "deposit_journal_id": str(row["deposit_journal_id"])
                    if row["deposit_journal_id"]
                    else None,
                    "clear_journal_id": str(row["clear_journal_id"])
                    if row["clear_journal_id"]
                    else None,
                    "bounce_journal_id": str(row["bounce_journal_id"])
                    if row["bounce_journal_id"]
                    else None,
                    "replacement_cheque_id": str(row["replacement_cheque_id"])
                    if row["replacement_cheque_id"]
                    else None,
                    "bounce_charges": row["bounce_charges"],
                    "bounce_reason": row["bounce_reason"],
                    "notes": row["notes"],
                    "created_at": row["created_at"].isoformat(),
                    "updated_at": row["updated_at"].isoformat(),
                    "created_by": str(row["created_by"]) if row["created_by"] else None,
                    "history": [
                        {
                            "id": str(h["id"]),
                            "old_status": h["old_status"],
                            "new_status": h["new_status"],
                            "changed_at": h["changed_at"],
                            "changed_by": str(h["changed_by"])
                            if h["changed_by"]
                            else None,
                            "notes": h["notes"],
                            "journal_id": str(h["journal_id"])
                            if h["journal_id"]
                            else None,
                        }
                        for h in history
                    ],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get cheque")


# =============================================================================
# RECEIVE CHEQUE (from Customer)
# =============================================================================


@router.post("/receive", response_model=ChequeActionResponse, status_code=201)
async def receive_cheque(request: Request, body: ReceiveChequeRequest):
    """
    Record a received cheque from customer.

    Journal Entry:
    Dr. Giro Diterima (1-10600)          amount
        Cr. Piutang Usaha (1-10300)          amount
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CHEQUE_RECEIVE:{body.cheque_number}:{ctx['tenant_id']}",
                )

                # Ensure cheque accounts exist
                await conn.execute("SELECT seed_cheque_accounts($1)", ctx["tenant_id"])

                # Law 27: resolve_account_id
                cheques_receivable_id = await _akun_giro(conn, ctx["tenant_id"], "received")
                ar_account_id = await resolve_account_id(
                    conn, ctx["tenant_id"], AR_ACCOUNT
                )

                # Pelanggan WAJIB milik tenant ini (30 Sep 2026)
                await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], body.customer_id)

                # Create cheque
                cheque_id = uuid_module.uuid4()

                await conn.execute(
                    """
                    INSERT INTO cheques (
                        id, tenant_id, cheque_number, cheque_date, bank_name, bank_branch,
                        cheque_type, amount, customer_id, party_name,
                        reference_type, reference_id, reference_number,
                        received_date, status, notes, created_by
                    ) VALUES ($1, $2, $3, $4, $5, $6, 'received', $7, $8, $9, $10, $11, $12, $13, 'pending', $14, $15)
                """,
                    cheque_id,
                    ctx["tenant_id"],
                    body.cheque_number,
                    body.cheque_date,
                    body.bank_name,
                    body.bank_branch,
                    body.amount,
                    body.customer_id,
                    body.party_name,
                    body.reference_type,
                    body.reference_id,
                    body.reference_number,
                    body.received_date,
                    body.notes,
                    ctx["user_id"],
                )

                # Create journal entry (Law 5 + Law 20 enforced inside helper)
                # Dr. Giro Diterima, Cr. Piutang Usaha
                journal_id = await create_journal_entry(
                    conn,
                    ctx["tenant_id"],
                    body.received_date,
                    f"Giro Diterima - {body.cheque_number} dari {body.party_name}",
                    "CHEQUE_RECEIVED",
                    cheque_id,
                    [
                        {
                            "account_id": cheques_receivable_id,
                            "debit": body.amount,
                            "credit": 0,
                            "memo": f"Giro {body.cheque_number}",
                        },
                        {
                            "account_id": ar_account_id,
                            "debit": 0,
                            "credit": body.amount,
                            "memo": f"Pembayaran {body.party_name}",
                        },
                    ],
                    ctx["user_id"],
                )

                # Update cheque with journal reference
                await conn.execute(
                    """
                    UPDATE cheques SET receipt_journal_id = $1 WHERE id = $2
                """,
                    journal_id,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque received successfully",
                    "data": {
                        "id": str(cheque_id),
                        "cheque_number": body.cheque_number,
                        "status": "pending",
                        "receipt_journal_id": str(journal_id),
                    },
                }

    except HTTPException:
        raise
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=400, detail="Cheque number already exists")
    except Exception as e:
        logger.error(f"Error receiving cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to receive cheque")


# =============================================================================
# ISSUE CHEQUE (to Vendor)
# =============================================================================


@router.post("/issue", response_model=ChequeActionResponse, status_code=201)
async def issue_cheque(request: Request, body: IssueChequeRequest):
    """
    Record an issued cheque to vendor.

    Journal Entry:
    Dr. Hutang Usaha (2-10100)           amount
        Cr. Giro Diberikan (2-10500)         amount
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CHEQUE_ISSUE:{body.cheque_number}:{ctx['tenant_id']}",
                )

                # Ensure cheque accounts exist
                await conn.execute("SELECT seed_cheque_accounts($1)", ctx["tenant_id"])

                # Law 27: resolve_account_id
                cheques_payable_id = await _akun_giro(conn, ctx["tenant_id"], "issued")
                ap_account_id = await resolve_account_id(
                    conn, ctx["tenant_id"], AP_ACCOUNT
                )

                # Create cheque
                cheque_id = uuid_module.uuid4()

                await conn.execute(
                    """
                    INSERT INTO cheques (
                        id, tenant_id, cheque_number, cheque_date, bank_name, bank_branch,
                        cheque_type, amount, vendor_id, party_name, bank_account_id,
                        reference_type, reference_id, reference_number,
                        issued_date, status, notes, created_by
                    ) VALUES ($1, $2, $3, $4, $5, $6, 'issued', $7, $8, $9, $10, $11, $12, $13, $14, 'pending', $15, $16)
                """,
                    cheque_id,
                    ctx["tenant_id"],
                    body.cheque_number,
                    body.cheque_date,
                    body.bank_name,
                    body.bank_branch,
                    body.amount,
                    body.vendor_id,
                    body.party_name,
                    body.bank_account_id,
                    body.reference_type,
                    body.reference_id,
                    body.reference_number,
                    body.issued_date,
                    body.notes,
                    ctx["user_id"],
                )

                # Create journal entry (Law 5 + Law 20 enforced inside helper)
                # Dr. Hutang Usaha, Cr. Giro Diberikan
                journal_id = await create_journal_entry(
                    conn,
                    ctx["tenant_id"],
                    body.issued_date,
                    f"Giro Diberikan - {body.cheque_number} ke {body.party_name}",
                    "CHEQUE_ISSUED",
                    cheque_id,
                    [
                        {
                            "account_id": ap_account_id,
                            "debit": body.amount,
                            "credit": 0,
                            "memo": f"Pembayaran ke {body.party_name}",
                        },
                        {
                            "account_id": cheques_payable_id,
                            "debit": 0,
                            "credit": body.amount,
                            "memo": f"Giro {body.cheque_number}",
                        },
                    ],
                    ctx["user_id"],
                )

                # Update cheque with journal reference
                await conn.execute(
                    """
                    UPDATE cheques SET receipt_journal_id = $1 WHERE id = $2
                """,
                    journal_id,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque issued successfully",
                    "data": {
                        "id": str(cheque_id),
                        "cheque_number": body.cheque_number,
                        "status": "pending",
                        "receipt_journal_id": str(journal_id),
                    },
                }

    except HTTPException:
        raise
    except asyncpg.UniqueViolationError:
        raise HTTPException(status_code=400, detail="Cheque number already exists")
    except Exception as e:
        logger.error(f"Error issuing cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to issue cheque")


# =============================================================================
# DEPOSIT CHEQUE
# =============================================================================


@router.post("/{cheque_id}/deposit", response_model=ChequeActionResponse)
async def deposit_cheque(request: Request, cheque_id: UUID, body: DepositChequeRequest):
    """
    Deposit a received cheque to bank.

    Journal Entry:
    Dr. Bank (from bank_accounts.coa_id)  amount
        Cr. Giro Diterima (1-10600)          amount

    BankSync Rule 1: Journal + bank_transaction created atomically.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CHEQUE_DEPOSIT:{cheque_id}",
                )

                # Get cheque
                cheque = await conn.fetchrow(
                    """
                    SELECT * FROM cheques
                    WHERE id = $1 AND tenant_id = $2 AND status = 'pending' AND cheque_type = 'received'
                """,
                    cheque_id,
                    ctx["tenant_id"],
                )

                if not cheque:
                    raise HTTPException(
                        status_code=404, detail="Pending received cheque not found"
                    )

                # Get bank account's COA (BankSync Rule 1: use bank_accounts.coa_id)
                bank_account = await conn.fetchrow(
                    """
                    SELECT id, coa_id, account_name FROM bank_accounts WHERE id = $1 AND tenant_id = $2
                """,
                    body.bank_account_id,
                    ctx["tenant_id"],
                )

                if not bank_account:
                    raise HTTPException(
                        status_code=400, detail="Bank account not found"
                    )

                # Law 27: resolve_account_id
                cheques_receivable_id = await _akun_giro(conn, ctx["tenant_id"], "received")

                # Create journal entry (Law 5 + Law 20 enforced inside helper)
                # Dr. Bank, Cr. Giro Diterima
                journal_id = await create_journal_entry(
                    conn,
                    ctx["tenant_id"],
                    body.deposited_date,
                    f"Setoran Giro - {cheque['cheque_number']}",
                    "CHEQUE_DEPOSIT",
                    cheque_id,
                    [
                        {
                            "account_id": bank_account["coa_id"],
                            "debit": cheque["amount"],
                            "credit": 0,
                            "memo": f"Setoran Giro {cheque['cheque_number']}",
                        },
                        {
                            "account_id": cheques_receivable_id,
                            "debit": 0,
                            "credit": cheque["amount"],
                            "memo": f"Giro {cheque['cheque_number']}",
                        },
                    ],
                    ctx["user_id"],
                )

                # BankSync Rule 1: Create bank_transaction atomically with journal
                bank_tx_id = uuid_module.uuid4()
                await conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        id, tenant_id, bank_account_id, transaction_date, amount,
                        transaction_type, description, reference_number,
                        journal_id, source_type, source_id, created_by
                    ) VALUES ($1, $2, $3, $4, $5, 'deposit', $6, $7, $8, 'CHEQUE_DEPOSIT', $9, $10)
                """,
                    bank_tx_id,
                    ctx["tenant_id"],
                    body.bank_account_id,
                    body.deposited_date,
                    cheque["amount"],
                    f"Setoran Giro {cheque['cheque_number']}",
                    cheque["cheque_number"],
                    journal_id,
                    cheque_id,
                    ctx["user_id"],
                )

                # Update cheque
                await conn.execute(
                    """
                    UPDATE cheques
                    SET status = 'deposited', deposited_date = $1, deposit_journal_id = $2,
                        bank_account_id = $3, updated_at = NOW()
                    WHERE id = $4
                """,
                    body.deposited_date,
                    journal_id,
                    body.bank_account_id,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque deposited",
                    "data": {
                        "status": "deposited",
                        "deposit_journal_id": str(journal_id),
                    },
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error depositing cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to deposit cheque")


# =============================================================================
# CLEAR CHEQUE
# =============================================================================


@router.post("/{cheque_id}/clear", response_model=ChequeActionResponse)
async def clear_cheque(request: Request, cheque_id: UUID, body: ClearChequeRequest):
    """Mark a cheque as cleared."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Get cheque
                cheque = await conn.fetchrow(
                    """
                    SELECT * FROM cheques
                    WHERE id = $1 AND tenant_id = $2 AND status = 'deposited'
                """,
                    cheque_id,
                    ctx["tenant_id"],
                )

                if not cheque:
                    raise HTTPException(
                        status_code=404, detail="Deposited cheque not found"
                    )

                await _akun_giro(conn, ctx["tenant_id"], cheque["cheque_type"])  # PENGAMAN giro (fail-closed)

                # Update cheque (no additional journal for simple flow)
                await conn.execute(
                    """
                    UPDATE cheques
                    SET status = 'cleared', cleared_date = $1, updated_at = NOW()
                    WHERE id = $2
                """,
                    body.cleared_date,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque cleared",
                    "data": {"status": "cleared"},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error clearing cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to clear cheque")


# =============================================================================
# BOUNCE CHEQUE
# =============================================================================


@router.post("/{cheque_id}/bounce", response_model=ChequeActionResponse)
async def bounce_cheque(request: Request, cheque_id: UUID, body: BounceChequeRequest):
    """
    Mark a cheque as bounced and reverse entries.

    Journal Entries (for received cheque):
    1. Reverse deposit:
       Dr. Giro Diterima (1-10600)          amount
           Cr. Bank (1-10200)                   amount

    2. Reinstate AR:
       Dr. Piutang Usaha (1-10300)          amount
           Cr. Giro Diterima (1-10600)          amount

    3. Bounce charges (if any):
       Dr. Piutang Usaha (1-10300)          bounce_charges
           Cr. Pendapatan Lain (4-20100)        bounce_charges
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CHEQUE_BOUNCE:{cheque_id}",
                )

                # Get cheque
                cheque = await conn.fetchrow(
                    """
                    SELECT c.*, ba.coa_id as bank_coa_id
                    FROM cheques c
                    LEFT JOIN bank_accounts ba ON c.bank_account_id = ba.id
                    WHERE c.id = $1 AND c.tenant_id = $2 AND c.status IN ('deposited', 'pending')
                """,
                    cheque_id,
                    ctx["tenant_id"],
                )

                if not cheque:
                    raise HTTPException(
                        status_code=404, detail="Cheque not found or invalid status"
                    )

                journal_ids = []

                await _akun_giro(conn, ctx["tenant_id"], cheque["cheque_type"])  # PENGAMAN giro (fail-closed)

                if cheque["cheque_type"] == "received":
                    # Law 27: resolve_account_id
                    cheques_receivable_id = await _akun_giro(conn, ctx["tenant_id"], "received")
                    ar_account_id = await resolve_account_id(
                        conn, ctx["tenant_id"], AR_ACCOUNT
                    )

                    # If deposited, reverse the deposit first
                    if cheque["status"] == "deposited" and cheque["bank_coa_id"]:
                        journal_id = await create_journal_entry(
                            conn,
                            ctx["tenant_id"],
                            body.bounced_date,
                            f"Reversal Setoran Giro Tolak - {cheque['cheque_number']}",
                            "CHEQUE_BOUNCE_REVERSAL",
                            cheque_id,
                            [
                                {
                                    "account_id": cheques_receivable_id,
                                    "debit": cheque["amount"],
                                    "credit": 0,
                                    "memo": "Reversal setoran giro tolak",
                                },
                                {
                                    "account_id": cheque["bank_coa_id"],
                                    "debit": 0,
                                    "credit": cheque["amount"],
                                    "memo": "Reversal setoran giro tolak",
                                },
                            ],
                            ctx["user_id"],
                        )
                        journal_ids.append(journal_id)

                    # Reinstate AR
                    journal_id = await create_journal_entry(
                        conn,
                        ctx["tenant_id"],
                        body.bounced_date,
                        f"Pemulihan Piutang - Giro Tolak {cheque['cheque_number']}",
                        "CHEQUE_BOUNCE_AR",
                        cheque_id,
                        [
                            {
                                "account_id": ar_account_id,
                                "debit": cheque["amount"],
                                "credit": 0,
                                "memo": f"Giro tolak {cheque['cheque_number']}",
                            },
                            {
                                "account_id": cheques_receivable_id,
                                "debit": 0,
                                "credit": cheque["amount"],
                                "memo": f"Giro tolak {cheque['cheque_number']}",
                            },
                        ],
                        ctx["user_id"],
                    )
                    journal_ids.append(journal_id)

                    # Bounce charges
                    if body.bounce_charges and body.bounce_charges > 0:
                        other_income_id = await resolve_account_id(
                            conn, ctx["tenant_id"], OTHER_INCOME
                        )
                        journal_id = await create_journal_entry(
                            conn,
                            ctx["tenant_id"],
                            body.bounced_date,
                            f"Biaya Giro Tolak - {cheque['cheque_number']}",
                            "CHEQUE_BOUNCE_CHARGES",
                            cheque_id,
                            [
                                {
                                    "account_id": ar_account_id,
                                    "debit": body.bounce_charges,
                                    "credit": 0,
                                    "memo": "Biaya giro tolak",
                                },
                                {
                                    "account_id": other_income_id,
                                    "debit": 0,
                                    "credit": body.bounce_charges,
                                    "memo": "Pendapatan biaya giro tolak",
                                },
                            ],
                            ctx["user_id"],
                        )
                        journal_ids.append(journal_id)

                # Update cheque
                await conn.execute(
                    """
                    UPDATE cheques
                    SET status = 'bounced', bounced_date = $1, bounce_reason = $2,
                        bounce_charges = $3, bounce_journal_id = $4, updated_at = NOW()
                    WHERE id = $5
                """,
                    body.bounced_date,
                    body.bounce_reason,
                    body.bounce_charges,
                    journal_ids[-1] if journal_ids else None,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque marked as bounced",
                    "data": {
                        "status": "bounced",
                        "bounce_journal_id": str(journal_ids[-1])
                        if journal_ids
                        else None,
                    },
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error bouncing cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to bounce cheque")


# =============================================================================
# CANCEL CHEQUE
# =============================================================================


@router.post("/{cheque_id}/cancel", response_model=ChequeActionResponse)
async def cancel_cheque(request: Request, cheque_id: UUID, body: CancelChequeRequest):
    """
    Cancel a pending cheque.

    Law 2: Creates reversal journal instead of DELETE. Posted journals are IMMUTABLE.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"CHEQUE_CANCEL:{cheque_id}",
                )

                cheque = await conn.fetchrow(
                    """
                    SELECT * FROM cheques
                    WHERE id = $1 AND tenant_id = $2 AND status = 'pending'
                """,
                    cheque_id,
                    ctx["tenant_id"],
                )

                if not cheque:
                    raise HTTPException(
                        status_code=404, detail="Pending cheque not found"
                    )

                await _akun_giro(conn, ctx["tenant_id"], cheque["cheque_type"])  # PENGAMAN giro (fail-closed)

                # Law 2: Create reversal journal instead of DELETE
                if cheque["receipt_journal_id"]:
                    await create_reversal_journal(
                        conn,
                        ctx["tenant_id"],
                        cheque["receipt_journal_id"],
                        await tanggal_dokumen(conn, ctx["tenant_id"]),  # t10-tanggal-bisnis
                        f"Pembatalan Giro - {cheque['cheque_number']}",
                        "CHEQUE_CANCEL",
                        cheque_id,
                        ctx["user_id"],
                    )

                # Update cheque
                await conn.execute(
                    """
                    UPDATE cheques
                    SET status = 'cancelled', notes = COALESCE(notes, '') || ' | Cancelled: ' || $1, updated_at = NOW()
                    WHERE id = $2
                """,
                    body.reason,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque cancelled",
                    "data": {"status": "cancelled"},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error cancelling cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to cancel cheque")


# =============================================================================
# REPORTS
# =============================================================================




# =============================================================================
# UPDATE & DELETE (pending only)
# =============================================================================


@router.patch("/{cheque_id}", response_model=ChequeResponse)
async def update_cheque(request: Request, cheque_id: UUID, body: UpdateChequeRequest):
    """Update a pending cheque."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            existing = await conn.fetchrow(
                """
                SELECT id FROM cheques
                WHERE id = $1 AND tenant_id = $2 AND status = 'pending'
            """,
                cheque_id,
                ctx["tenant_id"],
            )

            if not existing:
                raise HTTPException(status_code=404, detail="Pending cheque not found")

            updates = []
            params = []
            param_idx = 1

            if body.cheque_date is not None:
                updates.append(f"cheque_date = ${param_idx}")
                params.append(body.cheque_date)
                param_idx += 1

            if body.bank_name is not None:
                updates.append(f"bank_name = ${param_idx}")
                params.append(body.bank_name)
                param_idx += 1

            if body.bank_branch is not None:
                updates.append(f"bank_branch = ${param_idx}")
                params.append(body.bank_branch)
                param_idx += 1

            if body.party_name is not None:
                updates.append(f"party_name = ${param_idx}")
                params.append(body.party_name)
                param_idx += 1

            if body.notes is not None:
                updates.append(f"notes = ${param_idx}")
                params.append(body.notes)
                param_idx += 1

            if not updates:
                return {"success": True, "message": "No changes", "data": None}

            updates.append("updated_at = NOW()")
            params.extend([cheque_id, ctx["tenant_id"]])

            await conn.execute(
                f"""
                UPDATE cheques SET {", ".join(updates)}
                WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
            """,
                *params,
            )

            return {
                "success": True,
                "message": "Cheque updated",
                "data": {"id": str(cheque_id)},
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update cheque")


@router.delete("/{cheque_id}", response_model=ChequeResponse)
async def delete_cheque(request: Request, cheque_id: UUID):
    """
    Delete a pending cheque.

    Law 2: Creates reversal journal instead of deleting journal entries.
    Posted journals are IMMUTABLE — no DELETE allowed.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                cheque = await conn.fetchrow(
                    """
                    SELECT * FROM cheques
                    WHERE id = $1 AND tenant_id = $2 AND status = 'pending'
                """,
                    cheque_id,
                    ctx["tenant_id"],
                )

                if not cheque:
                    raise HTTPException(
                        status_code=404, detail="Pending cheque not found"
                    )

                # Law 2: Create reversal journal instead of DELETE
                if cheque["receipt_journal_id"]:
                    await create_reversal_journal(
                        conn,
                        ctx["tenant_id"],
                        cheque["receipt_journal_id"],
                        await tanggal_dokumen(conn, ctx["tenant_id"]),  # t10-tanggal-bisnis
                        f"Reversal - Hapus Giro {cheque['cheque_number']}",
                        "CHEQUE_DELETE",
                        cheque_id,
                        ctx["user_id"],
                    )

                # Soft-delete cheque (mark as cancelled instead of hard DELETE)
                await conn.execute(
                    """
                    UPDATE cheques
                    SET status = 'cancelled', notes = COALESCE(notes, '') || ' | Deleted', updated_at = NOW()
                    WHERE id = $1
                """,
                    cheque_id,
                )

                return {
                    "success": True,
                    "message": "Cheque deleted",
                    "data": {"id": str(cheque_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting cheque: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete cheque")


# =============================================================================
# B1b GIRO PENERIMAAN: CAIRKAN / TOLAK (+ pratinjau). Lembar B1a saja; jalur lama di atas tetap terkunci 409.
# =============================================================================

from ..schemas.cheques import CairkanGiroRequest, GiroPratinjauResponse, TolakGiroRequest  # noqa: E402
from ..services import giro_aksi as GA  # noqa: E402


async def _wajib_flag_giro(conn, tid: str):
    from ..services.galat_berkode import GalatBerkode
    from ..services.giro_penerimaan import FLAG
    from ..services.tenant_features import fitur_aktif
    if FLAG not in await fitur_aktif(conn, tid):
        raise GalatBerkode(409, "GIRO_BELUM_AKTIF", "Aksi giro belum diaktifkan untuk usaha ini.")


def _naikkan_blok(blocks: list):
    from ..services.galat_berkode import GalatBerkode
    if blocks:
        b = blocks[0]
        raise GalatBerkode(b["status"], b["code"], b["detail"])


async def _nama_akun(conn, tid: str, ids: list) -> dict:
    rows = await conn.fetch("SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])",
                            tid, [i for i in ids if i])
    return {r["id"]: r for r in rows}


def _f(v):
    return float(v) if v is not None else None


async def _pratinjau_cair(conn, ctx, cheque_id, body):
    r = await GA.rencana_cair(conn, ctx, cheque_id, body.bank_account_id, body.tanggal, kunci=False)
    ok = not r["blocks"]
    akun = await _nama_akun(conn, ctx["tenant_id"], [b["account_id"] for b in r["baris"]]) if ok else {}
    c = r["cheque"]
    _j = GA.jenis_cair(r.get("keluar", False))  # B1c: giro keluar -> CHEQUE_ISSUED + mutasi keluar
    return {"action": "cairkan", "can_proceed": ok, "blocks": r["blocks"], "peringatan": GA.peringatan_cair(c, body.tanggal),
            "before": {"status": c["status"]}, "after": {"status": "cleared" if ok else c["status"]},
            "journals": [{"source_type": _j["source"], "journal_date": body.tanggal.isoformat(),
                          "lines": [{"account_code": akun[b["account_id"]]["account_code"], "account_name": akun[b["account_id"]]["name"],
                                     "debit": _f(b["debit"]), "credit": _f(b["credit"])} for b in r["baris"]]}] if ok else [],
            "bank_transactions": [{"bank_account": r["bank"]["account_name"], "amount": _f(_j["tanda"] * c["amount"]),
                                   "transaction_type": _j["bt_type"]}] if ok else [],
            "payload": {"bank_account_id": str(body.bank_account_id), "tanggal": body.tanggal.isoformat()}}


@router.post("/{cheque_id}/cairkan/preview", response_model=GiroPratinjauResponse)
async def preview_cairkan_giro(request: Request, cheque_id: UUID, body: CairkanGiroRequest):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await _wajib_flag_giro(conn, ctx["tenant_id"])
            return await _pratinjau_cair(conn, ctx, cheque_id, body)


@router.post("/{cheque_id}/cairkan")
async def cairkan_giro(request: Request, cheque_id: UUID, body: CairkanGiroRequest):
    """Dr Bank / Cr Giro Diterima + mutasi bank, giro -> cleared. Penentu = GA.rencana_cair (sama dengan pratinjau)."""
    from ..services.bank_sync import create_bank_transaction_for_journal
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _wajib_flag_giro(conn, ctx["tenant_id"])
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CHEQUE_CAIR:{cheque_id}")
            r = await GA.rencana_cair(conn, ctx, cheque_id, body.bank_account_id, body.tanggal, kunci=True)
            _naikkan_blok(r["blocks"])
            data = await GA.tulis_cair(conn, ctx, r, create_journal_entry, create_bank_transaction_for_journal)
            return {"success": True, "message": "Giro dicairkan", "data": data}


async def _rencana_tolak_lengkap(conn, ctx, cheque_id, alasan, kunci: bool):
    from . import receive_payments as RP
    r = await GA.rencana_tolak(conn, ctx, cheque_id, alasan, kunci=kunci)
    rv = None
    if r.get("keluar"):  # B1d-b: giro keluar cair ditolak -> void pembayaran pemasok asal (penentu SAMA dgn /bill-payments/{id}/void)
        if not r["blocks"]:
            from ..services import bayar_keluar_rencana as BKR
            rv = await BKR.rencana_batal_bayar(conn, ctx["tenant_id"], r["pembayaran_keluar"]["id"], pratinjau=True,
                                               giro_cair_dibalik=True)
            r["blocks"] = [{"code": b["code"], "status": b["status"], "detail": b["message"]} for b in rv["blocks"]]
        return r, rv
    if not r["blocks"]:
        rv = await RP._rencana_void_pembayaran(conn, ctx, r["penerimaan"]["id"], r["alasan"], wajib_alasan=True, kunci=kunci,
                                               giro_cair_dibalik=r["balik_cair"] is not None)
        r["blocks"] = [{"code": b["code"], "status": b["status"], "detail": b["message"]} for b in rv["blocks"]]
    return r, rv


@router.post("/{cheque_id}/tolak/preview", response_model=GiroPratinjauResponse)
async def preview_tolak_giro(request: Request, cheque_id: UUID, body: TolakGiroRequest):
    from . import receive_payments as RP
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction(readonly=True):
            await _wajib_flag_giro(conn, ctx["tenant_id"])
            r, rv = await _rencana_tolak_lengkap(conn, ctx, cheque_id, body.alasan, kunci=False)
            ok, c = not r["blocks"], r["cheque"]
            jurnal, faktur = [], []
            if r.get("keluar"):
                return await _pratinjau_tolak_keluar(conn, ctx, r, rv, ok, body)
            if ok:
                asli = await conn.fetch("SELECT * FROM journal_lines WHERE journal_id = $1 ORDER BY line_number", r["penerimaan"]["journal_id"])
                balik = RP._baris_balik(asli)
                akun = await _nama_akun(conn, ctx["tenant_id"], [b["account_id"] for b in balik])
                jurnal = [{"source_type": "RECEIVE_PAYMENT", "journal_date": rv["hari_ini"].isoformat(),
                           "lines": [{"account_code": akun[b["account_id"]]["account_code"] if b["account_id"] in akun else None,
                                      "account_name": akun[b["account_id"]]["name"] if b["account_id"] in akun else None,
                                      "debit": _f(b["debit"]), "credit": _f(b["credit"])} for b in balik]}]
                faktur = [{"invoice_number": a["invoice_number"], "amount_reopened": _f(a["amount_applied"])}
                          for a in rv["alokasi"] if a["status"] != "reversed"]
            bank_tx = []
            bc = r.get("balik_cair")
            if ok and bc:  # B1d-a: pengembalian bank tampil LEBIH DULU (urutan tulis sama)
                akun = await _nama_akun(conn, ctx["tenant_id"], [b["account_id"] for b in bc["baris"]])
                jurnal.insert(0, {"source_type": "CHEQUE_BOUNCE_REVERSAL", "journal_date": rv["hari_ini"].isoformat(),
                                  "lines": [{"account_code": akun[b["account_id"]]["account_code"], "account_name": akun[b["account_id"]]["name"],
                                             "debit": _f(b["debit"]), "credit": _f(b["credit"])} for b in bc["baris"]]})
                bank_tx = [{"bank_account": bc["bank"]["account_name"], "amount": _f(-bc["nominal"]), "transaction_type": "payment_made"}]
            return {"action": "tolak", "can_proceed": ok, "blocks": r["blocks"],
                    "before": {"status": c["status"]}, "after": {"status": "bounced" if ok else c["status"]},
                    "journals": jurnal, "bank_transactions": bank_tx, "invoices_reopened": faktur,
                    "payload": {"alasan": (body.alasan or "").strip()}}


async def _pratinjau_tolak_keluar(conn, ctx, r, rv, ok, body) -> dict:
    """B1d-b: urutan SAMA dengan tulis: pengembalian bank (Dr Bank / Cr Giro Diberikan) lalu jurnal void pembayaran asal."""
    c, jurnal, bank_tx, tagihan = r["cheque"], [], [], []
    if ok:
        bc, hari = r["balik_cair"], rv["hari_ini"].isoformat()
        balik = [{"account_id": b["account_id"], "debit": b["credit"], "credit": b["debit"]} for b in rv["baris_asli"]]  # tukar D/K
        akun = await _nama_akun(conn, ctx["tenant_id"], [b["account_id"] for b in bc["baris"] + balik])
        def _baris(bs):
            return [{"account_code": akun[b["account_id"]]["account_code"] if b["account_id"] in akun else None,
                     "account_name": akun[b["account_id"]]["name"] if b["account_id"] in akun else None,
                     "debit": _f(b["debit"]), "credit": _f(b["credit"])} for b in bs]
        jurnal = [{"source_type": "CHEQUE_BOUNCE_REVERSAL", "journal_date": hari, "lines": _baris(bc["baris"])},
                  {"source_type": "BILL_PAYMENT", "journal_date": hari, "lines": _baris(balik)}]
        bank_tx = [{"bank_account": bc["bank"]["account_name"], "amount": _f(bc["nominal"]), "transaction_type": "deposit"}]
        tagihan = [{"bill_number": a["bill_number"], "amount_reopened": _f(a["amount_applied"])} for a in rv["alokasi"]]
    return {"action": "tolak", "can_proceed": ok, "blocks": r["blocks"],
            "before": {"status": c["status"]}, "after": {"status": "bounced" if ok else c["status"]},
            "journals": jurnal, "bank_transactions": bank_tx, "invoices_reopened": tagihan,
            "payload": {"alasan": (body.alasan or "").strip()}}


async def _tolak_keluar(conn, ctx, cheque_id, body) -> dict:
    """B1d-b penulis, satu transaksi: kunci BILL_PAYMENT_VOID:{bp} (SAMA dgn /bill-payments/{id}/void) -> pengembalian bank ->
    void pembayaran asal (penulis yang ADA) -> lembar bounced."""
    from ..services import bayar_keluar_rencana as BKR
    from ..services.bank_sync import create_bank_transaction_for_journal
    from . import bill_payments as BP
    r = await GA.rencana_tolak(conn, ctx, cheque_id, body.alasan, kunci=True)
    _naikkan_blok(r["blocks"])
    pid = str(r["pembayaran_keluar"]["id"])
    rv = await BKR.rencana_batal_bayar(conn, ctx["tenant_id"], pid, giro_cair_dibalik=True)  # tulis: blok pertama dilempar
    jbc = await GA.tulis_balik_cair(conn, ctx, r["cheque"], r["balik_cair"], rv["hari_ini"], create_journal_entry,
                                    create_bank_transaction_for_journal)
    vj = await BP._tulis_batal_bayar(conn, ctx, pid, rv, f"Giro {r['cheque']['cheque_number']} ditolak: {r['alasan']}")
    await GA.tandai_tolak(conn, r["cheque"], r["alasan"], rv["hari_ini"], vj, jurnal_balik_cair=jbc, user_id=ctx.get("user_id"))
    return {"success": True, "message": "Giro ditolak; pembayaran dibatalkan",
            "data": {"id": str(cheque_id), "status": "bounced", "payment_void": {"id": pid, "void_journal_id": str(vj)},
                     "bank_return_journal_id": str(jbc)}}


@router.post("/{cheque_id}/tolak")
async def tolak_giro(request: Request, cheque_id: UUID, body: TolakGiroRequest):
    """Batalkan penerimaan asal lewat penulis void yang ADA (faktur terbuka lagi), giro -> bounced."""
    from . import receive_payments as RP
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _wajib_flag_giro(conn, ctx["tenant_id"])
            lr = await conn.fetchrow("SELECT reference_id, cheque_type FROM cheques WHERE id = $1 AND tenant_id = $2",
                                     cheque_id, ctx["tenant_id"])
            ref, keluar = (lr["reference_id"], lr["cheque_type"] == "issued") if lr else (None, False)
            if ref:  # kunci SAMA dengan /receive-payments|bill-payments/{id}/void, diambil sebelum baca terkunci
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                                   f"BILL_PAYMENT_VOID:{ref}" if keluar else f"RECEIVE_PAYMENT_VOID:{ref}")
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CHEQUE_TOLAK:{cheque_id}")
            await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"CHEQUE_CAIR:{cheque_id}")  # B1d-a: tak berpacu dgn cairkan
            if keluar:
                return await _tolak_keluar(conn, ctx, cheque_id, body)
            r, rv = await _rencana_tolak_lengkap(conn, ctx, cheque_id, body.alasan, kunci=True)
            _naikkan_blok(r["blocks"])
            jbc = None
            if r["balik_cair"]:  # B1d-a: pengembalian bank DULU (Giro Diterima kembali), baru void penerimaan
                from ..services.bank_sync import create_bank_transaction_for_journal
                jbc = await GA.tulis_balik_cair(conn, ctx, r["cheque"], r["balik_cair"], rv["hari_ini"], create_journal_entry,
                                                create_bank_transaction_for_journal)
            hasil = await RP._tulis_void_pembayaran(conn, ctx, r["penerimaan"]["id"], r["alasan"], rv, lewati_lembar_giro=True)
            await GA.tandai_tolak(conn, r["cheque"], r["alasan"], rv["hari_ini"], UUID(hasil["data"]["void_journal_id"]),
                                  jurnal_balik_cair=jbc, user_id=ctx.get("user_id"))
            return {"success": True, "message": "Giro ditolak; penerimaan dibatalkan",
                    "data": {"id": str(cheque_id), "status": "bounced", "payment_void": hasil["data"],
                             "bank_return_journal_id": str(jbc) if jbc else None}}

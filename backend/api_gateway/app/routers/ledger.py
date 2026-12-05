"""
General Ledger Router - Read-Only Ledger Views

Endpoints for viewing account ledgers and balances.
All operations are read-only - ledger is populated via journals.
"""

from fastapi import APIRouter, HTTPException, Request, Query
from typing import Optional
from uuid import UUID
import logging
import asyncpg
from datetime import date
from decimal import Decimal

from ..utils.tanggal_tenant import tanggal_dokumen
from ..schemas.ledger import (
    LedgerEntryResponse,
    AccountInfoResponse,
    AccountLedgerResponse,
    AccountBalanceResponse,
    LedgerAccountSummary,
    LedgerListResponse,
    LedgerSummaryResponse,
    TypeSummary,
)

logger = logging.getLogger(__name__)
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

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

    return {"tenant_id": tenant_id}


# =============================================================================
# LIST ALL ACCOUNTS WITH BALANCES
# =============================================================================
@router.get("", response_model=LedgerListResponse)
async def list_ledger_accounts(
    request: Request,
    as_of_date: Optional[date] = Query(
        None, description="Balance as of date (default: today)"
    ),
    account_type: Optional[str] = Query(
        None, description="Filter by type: ASSET, LIABILITY, etc."
    ),
    include_zero: bool = Query(False, description="Include accounts with zero balance"),
):
    """List all accounts with their current balances."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"])
            )

            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            if not as_of_date:
                as_of_date = await tanggal_dokumen(conn, ctx["tenant_id"])

            conditions = ["coa.tenant_id = $1", "coa.is_active = TRUE"]
            params = [ctx["tenant_id"], as_of_date]
            param_idx = 3

            if account_type:
                conditions.append(f"coa.account_type = ${param_idx}")
                params.append(account_type.upper())
                param_idx += 1

            where_clause = " AND ".join(conditions)

            having_clause = ""
            if not include_zero:
                having_clause = "AND (COALESCE(bal.total_debit, 0) != 0 OR COALESCE(bal.total_credit, 0) != 0)"

            # Query uses parameterized placeholders ($1, $2, etc.) - safe from SQL injection
            query = f"""
                SELECT
                    coa.id,
                    coa.account_code as code,
                    coa.name,
                    coa.account_type,
                    coa.normal_balance,
                    COALESCE(bal.total_debit, 0) as debit_balance,
                    COALESCE(bal.total_credit, 0) as credit_balance,
                    CASE
                        WHEN coa.normal_balance = 'DEBIT'
                        THEN COALESCE(bal.total_debit, 0) - COALESCE(bal.total_credit, 0)
                        ELSE COALESCE(bal.total_credit, 0) - COALESCE(bal.total_debit, 0)
                    END as net_balance,
                    COALESCE(bal.tx_count, 0) as transaction_count
                FROM chart_of_accounts coa
                LEFT JOIN (
                    SELECT jl.account_id,
                           SUM(jl.debit) as total_debit,
                           SUM(jl.credit) as total_credit,
                           COUNT(*) as tx_count
                    FROM journal_lines jl
                    INNER JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE je.status = 'POSTED'
                      AND je.tenant_id = $1
                      AND je.journal_date <= $2
                    GROUP BY jl.account_id
                ) bal ON bal.account_id = coa.id
                WHERE {where_clause}
                {having_clause}
                ORDER BY coa.account_code
            """  # nosec B608

            rows = await conn.fetch(query, *params)

            accounts = [
                LedgerAccountSummary(
                    id=str(row["id"]),
                    code=row["code"],
                    name=row["name"],
                    account_type=row["account_type"],
                    normal_balance=row["normal_balance"],
                    debit_balance=row["debit_balance"],
                    credit_balance=row["credit_balance"],
                    net_balance=row["net_balance"],
                    transaction_count=row["transaction_count"],
                )
                for row in rows
            ]

            return LedgerListResponse(data=accounts, as_of_date=as_of_date)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"List ledger accounts error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list ledger accounts")


# =============================================================================
# GET LEDGER SUMMARY (must be before /{account_id} to avoid route conflict)
# =============================================================================
@router.get("/summary", response_model=LedgerSummaryResponse)
async def get_ledger_summary(
    request: Request,
    as_of_date: Optional[date] = Query(None),
):
    """Get summary of ledger balances by account type."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"])
            )

            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            if not as_of_date:
                as_of_date = await tanggal_dokumen(conn, ctx["tenant_id"])

            rows = await conn.fetch(
                """
                SELECT
                    coa.account_type,
                    COUNT(DISTINCT coa.id) as account_count,
                    COALESCE(SUM(bal.total_debit), 0) as total_debit,
                    COALESCE(SUM(bal.total_credit), 0) as total_credit
                FROM chart_of_accounts coa
                LEFT JOIN (
                    SELECT jl.account_id,
                           SUM(jl.debit) as total_debit,
                           SUM(jl.credit) as total_credit
                    FROM journal_lines jl
                    INNER JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE je.status = 'POSTED'
                      AND je.tenant_id = $1
                      AND je.journal_date <= $2
                    GROUP BY jl.account_id
                ) bal ON bal.account_id = coa.id
                WHERE coa.tenant_id = $1 AND coa.is_active = TRUE
                GROUP BY coa.account_type
            """,
                ctx["tenant_id"],
                as_of_date,
            )

            by_type = {}
            totals = {
                "ASSET": 0,
                "RECEIVABLE": 0,
                "LIABILITY": 0,
                "PAYABLE": 0,
                "EQUITY": 0,
                "REVENUE": 0,
                "OTHER_INCOME": 0,
                "INCOME": 0,
                "COGS": 0,
                "EXPENSE": 0,
                "OTHER_EXPENSE": 0,
            }

            for row in rows:
                account_type = row["account_type"]
                total_debit = row["total_debit"] or Decimal("0")
                total_credit = row["total_credit"] or Decimal("0")

                # Calculate balance based on normal balance
                if account_type in (
                    "ASSET",
                    "RECEIVABLE",
                    "EXPENSE",
                    "COGS",
                    "OTHER_EXPENSE",
                ):
                    balance = total_debit - total_credit
                else:
                    balance = total_credit - total_debit

                by_type[account_type] = TypeSummary(
                    total_debit=total_debit,
                    total_credit=total_credit,
                    balance=balance,
                    account_count=row["account_count"],
                )
                if account_type in totals:
                    totals[account_type] = balance

            # Accounting equation check: Assets = Liabilities + Equity
            total_assets = totals["ASSET"] + totals["RECEIVABLE"]
            total_liabilities = totals["LIABILITY"] + totals["PAYABLE"]
            total_revenue = (
                totals.get("REVENUE", 0)
                + totals.get("OTHER_INCOME", 0)
                + totals.get("INCOME", 0)
            )
            total_expenses = (
                totals.get("EXPENSE", 0)
                + totals.get("COGS", 0)
                + totals.get("OTHER_EXPENSE", 0)
            )
            is_balanced = total_assets == (
                total_liabilities + totals["EQUITY"] + total_revenue - total_expenses
            )

            return LedgerSummaryResponse(
                data={
                    "by_type": by_type,
                    "total_assets": total_assets,
                    "total_liabilities": total_liabilities,
                    "total_equity": totals["EQUITY"],
                    "total_revenue": total_revenue,
                    "total_expenses": total_expenses,
                    "is_balanced": is_balanced,
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get ledger summary error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get ledger summary")


# =============================================================================
# GET ACCOUNT LEDGER
# =============================================================================
@router.get("/{account_id}/export")
async def ekspor_buku_besar(
    request: Request,
    account_id: UUID,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    format: str = Query("xlsx"),
):
    """Ekspor xlsx/csv Buku Besar SATU akun; loader SAMA dgn GET /api/ledger/{account_id} (halaman digabung) -> berkas == layar.
    Flag gelap ekspor_laporan_akuntansi_v1. Baca saja. Izin = pola ^/api/ledger GET yang sudah ada (tanpa ubah peta)."""
    from fastapi.responses import Response
    from ..services import ekspor_laporan_akuntansi as ELA
    from ..services import ekspor_laporan_persediaan as ELP
    from ..services.galat_berkode import GalatBerkode
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", ctx["tenant_id"], ELA.FLAG):
            raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Ekspor laporan akuntansi belum diaktifkan untuk usaha ini.")
        presisi = await presisi_tenant(conn, ctx["tenant_id"])
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
    hal = (await get_account_ledger(request, account_id, start_date=start_date, end_date=end_date, page=1, limit=200, offset=0)).data
    if hal["total_count"] > ELP.MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {ELP.MAKS_BARIS} baris per ekspor; persempit periode."})
    d = dict(hal, entries=list(hal["entries"]))
    while hal["has_more"]:
        hal = (await get_account_ledger(request, account_id, start_date=start_date, end_date=end_date, page=1, limit=200, offset=len(d["entries"]))).data
        d["entries"] += hal["entries"]
    kolom, baris, bawah = ELA.tabel_buku_besar(d, presisi)
    if format == "csv":
        isi, mt = ELP.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = ELP.bangun_xlsx("buku-besar", kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=laporan-buku-besar-{d['account'].code}-{(end_date or hari).isoformat()}.{format}",
                                                           "X-Ekspor-Jumlah": str(len(d["entries"]))})


@router.get("/{account_id}", response_model=AccountLedgerResponse)
async def get_account_ledger(
    request: Request,
    account_id: UUID,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    offset: Optional[int] = Query(None, ge=0, description="Bila diisi, menang atas `page` (kontrak FE)"),
):
    """Get detailed ledger for a single account with running balance."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"])
            )

            # Get account info
            account = await conn.fetchrow(
                """
                SELECT id, account_code, name, account_type, normal_balance
                FROM chart_of_accounts
                WHERE id = $1 AND tenant_id = $2
            """,
                account_id,
                ctx["tenant_id"],
            )

            if not account:
                raise HTTPException(status_code=404, detail="Account not found")

            # Calculate opening balance (before start_date)
            opening_balance = Decimal("0")
            if start_date:
                ob_row = await conn.fetchrow(
                    """
                    SELECT
                        COALESCE(SUM(jl.debit), 0) as total_debit,
                        COALESCE(SUM(jl.credit), 0) as total_credit
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE jl.account_id = $1
                      AND je.tenant_id = $2
                      AND je.status = 'POSTED'
                      AND je.journal_date < $3
                """,
                    account_id,
                    ctx["tenant_id"],
                    start_date,
                )

                if account["normal_balance"] == "DEBIT":
                    opening_balance = (ob_row["total_debit"] or 0) - (
                        ob_row["total_credit"] or 0
                    )
                else:
                    opening_balance = (ob_row["total_credit"] or 0) - (
                        ob_row["total_debit"] or 0
                    )

            # Build query for entries
            conditions = [
                "jl.account_id = $1",
                "je.tenant_id = $2",
                "je.status = 'POSTED'",
            ]
            params = [account_id, ctx["tenant_id"]]
            param_idx = 3

            if start_date:
                conditions.append(f"je.journal_date >= ${param_idx}")
                params.append(start_date)
                param_idx += 1

            if end_date:
                conditions.append(f"je.journal_date <= ${param_idx}")
                params.append(end_date)
                param_idx += 1

            where_clause = " AND ".join(conditions)
            # LEDGER-HALAMAN (26 Sep 2026): dulu total_debit/total_credit/closing_balance dijumlah dari
            # HALAMAN INI saja (LIMIT 50) dan running_balance halaman >1 mulai lagi dari opening_balance;
            # `offset` dari FE diabaikan (selalu halaman 1). Kini: total dari agregat SELURUH filter,
            # saldo berjalan = jendela kumulatif atas SELURUH filter lalu dipotong halaman; urutan
            # deterministik (tie-break je.id, jl.id) supaya LIMIT/OFFSET tak melompati/mengulang baris.
            eff_offset = offset if isinstance(offset, int) else (page - 1) * limit
            sign = Decimal("1") if account["normal_balance"] == "DEBIT" else Decimal("-1")

            agg = await conn.fetchrow(
                f"""
                SELECT COALESCE(SUM(jl.debit), 0) AS total_debit,
                       COALESCE(SUM(jl.credit), 0) AS total_credit,
                       COUNT(*) AS total_count
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE {where_clause}
            """,  # nosec B608 - where_clause hanya placeholder $N
                *params,
            )
            total_debit = agg["total_debit"] or Decimal("0")
            total_credit = agg["total_credit"] or Decimal("0")
            total_count = int(agg["total_count"] or 0)

            # Query uses parameterized placeholders ($1, $2, etc.) - safe from SQL injection
            entries_query = f"""
                SELECT * FROM (
                    SELECT
                        je.journal_date as date,
                        je.journal_number,
                        je.id as journal_id,
                        je.description,
                        jl.debit,
                        jl.credit,
                        je.source_type,
                        je.created_at AS _urut_created,
                        jl.id AS _urut_line,
                        SUM(COALESCE(jl.debit, 0) - COALESCE(jl.credit, 0)) OVER (
                            ORDER BY je.journal_date, je.created_at, je.id, jl.id
                            ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
                        ) AS kumulatif_dc
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE {where_clause}
                ) x
                ORDER BY x.date, x._urut_created, x.journal_id, x._urut_line
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """  # nosec B608

            rows = await conn.fetch(entries_query, *params, limit, eff_offset)

            entries = []
            for row in rows:
                debit = row["debit"] or Decimal("0")
                credit = row["credit"] or Decimal("0")
                running_balance = opening_balance + sign * (row["kumulatif_dc"] or Decimal("0"))
                entries.append(
                    LedgerEntryResponse(
                        date=row["date"],
                        journal_number=row["journal_number"],
                        journal_id=str(row["journal_id"]),
                        description=row["description"],
                        debit=debit,
                        credit=credit,
                        running_balance=running_balance,
                        source_type=row["source_type"].lower()
                        if row["source_type"]
                        else "manual",
                    )
                )

            closing_balance = opening_balance + sign * (total_debit - total_credit)

            return AccountLedgerResponse(
                data={
                    "account": AccountInfoResponse(
                        id=str(account["id"]),
                        code=account["account_code"],
                        name=account["name"],
                        account_type=account["account_type"],
                        normal_balance=account["normal_balance"],
                    ),
                    "opening_balance": opening_balance,
                    "entries": entries,
                    "total_debit": total_debit,
                    "total_credit": total_credit,
                    "closing_balance": closing_balance,
                    "net_movement": total_debit - total_credit,
                    "total_count": total_count,
                    "offset": eff_offset,
                    "limit": limit,
                    "has_more": eff_offset + len(entries) < total_count,
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get account ledger error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get account ledger")


# =============================================================================
# GET ACCOUNT BALANCE
# =============================================================================
@router.get("/{account_id}/balance", response_model=AccountBalanceResponse)
async def get_account_balance(
    request: Request,
    account_id: UUID,
    as_of_date: Optional[date] = Query(None),
):
    """Get point-in-time balance for an account."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"])
            )

            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            if not as_of_date:
                as_of_date = await tanggal_dokumen(conn, ctx["tenant_id"])

            row = await conn.fetchrow(
                """
                SELECT
                    coa.id,
                    coa.account_code,
                    coa.name,
                    coa.normal_balance,
                    COALESCE(bal.total_debit, 0) as debit_balance,
                    COALESCE(bal.total_credit, 0) as credit_balance
                FROM chart_of_accounts coa
                LEFT JOIN (
                    SELECT jl.account_id,
                           SUM(jl.debit) as total_debit,
                           SUM(jl.credit) as total_credit
                    FROM journal_lines jl
                    INNER JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE je.status = 'POSTED'
                      AND je.tenant_id = $2
                      AND je.journal_date <= $3
                    GROUP BY jl.account_id
                ) bal ON bal.account_id = coa.id
                WHERE coa.id = $1 AND coa.tenant_id = $2
            """,
                account_id,
                ctx["tenant_id"],
                as_of_date,
            )

            if not row:
                raise HTTPException(status_code=404, detail="Account not found")

            if row["normal_balance"] == "DEBIT":
                net_balance = row["debit_balance"] - row["credit_balance"]
            else:
                net_balance = row["credit_balance"] - row["debit_balance"]

            return AccountBalanceResponse(
                data={
                    "account_id": str(row["id"]),
                    "account_code": row["account_code"],
                    "account_name": row["name"],
                    "as_of_date": as_of_date,
                    "debit_balance": row["debit_balance"],
                    "credit_balance": row["credit_balance"],
                    "net_balance": net_balance,
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get account balance error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get account balance")


# =============================================================================
# GET ACCOUNT TRANSACTIONS (Alias for GET /{account_id})
# =============================================================================
@router.get("/{account_id}/transactions", response_model=AccountLedgerResponse)
async def get_account_transactions(
    request: Request,
    account_id: UUID,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
    offset: Optional[int] = Query(None, ge=0),
):
    """Get transactions for an account (alias for GET /{account_id})."""
    return await get_account_ledger(
        request=request,
        account_id=account_id,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
        offset=offset,
    )

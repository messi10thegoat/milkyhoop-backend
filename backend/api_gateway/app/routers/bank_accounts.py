"""
Bank Accounts Router - Rekening Bank Management

Endpoints for managing bank accounts and viewing transactions.
Bank accounts are linked to Chart of Accounts for proper accounting integration.

Endpoints:
- GET    /bank-accounts                    - List all bank accounts
- GET    /bank-accounts/{id}               - Get bank account detail
- GET    /bank-accounts/{id}/transactions  - Transaction history
- GET    /bank-accounts/{id}/balance       - Balance info
- POST   /bank-accounts                    - Create bank account
- PATCH  /bank-accounts/{id}               - Update bank account
- DELETE /bank-accounts/{id}               - Soft delete (is_active=false)
- POST   /bank-accounts/{id}/adjust        - Manual balance adjustment
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from typing import Optional, Literal
from uuid import UUID
import logging
import asyncpg
from datetime import date
import uuid as uuid_module
from zoneinfo import ZoneInfo
from datetime import datetime as _dt
from ..services import kasbank_mutasi_ringkas as KMR
from ..services import saldo_rekening as SR
from ..services import kasbank_void_bisa as KVB
from ..services import kasbank_sumber_dok as KSD
from ..services.teks_giro_anggaran import uang_text
from ..services import kasbank_teks_kontrak as KTK  # #4/#5/#7 teks tampil kontrak K&B
from decimal import Decimal

from ..services import teks_galat as tg
from ..services import kasbank_daftar as KD
from ..services import kasbank_aksi_daftar as KAD
from ..services import bankfeed_daftar as BFD       # BF-1e: perlu_ditinjau per rekening
from ..services import kasbank_ringkas as KR
from ..services import kasbank_riwayat as KRW
from ..services import kasbank_tulis as KT
from ..services import pagar_adjustment as PA  # T27
from ..services import kasbank_rekening as KR2
from ..services import kasbank_tautkan_akun as TK
from ..services import idem_buat
from ..utils.tanggal_tenant import tanggal_dokumen
from ..schemas.bank_accounts import (
    CreateManualTransactionRequest,
    CreateBankAccountRequest,
    UpdateBankAccountRequest,
    AdjustBalanceRequest,
    BankAccountResponse,
    BankAccountDetailResponse,
    BankAccountListResponse,
    BankTransactionListResponse,
    BankAccountBalanceResponse,
    MutasiTerakhirResponse,
)
from ..services.role_resolver import (
    AccountRole,
    AccountRoleUnmappedError,
    resolve_account_id_by_role,
)

from ..services import akses_rekening as AR  # B5 (V521)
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
    user_id = user.get("user_id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

    return {"tenant_id": tenant_id, "user_id": UUID(user_id) if user_id else None}


# =============================================================================
# LIST BANK ACCOUNTS
# =============================================================================


@router.get("", response_model=BankAccountListResponse)
async def list_bank_accounts(
    request: Request,
    is_active: Optional[bool] = Query(None),
    account_type: Optional[
        Literal["bank", "cash", "petty_cash", "e_wallet", "credit_card"]
    ] = Query(None),
    search: Optional[str] = Query(None, description="Search by name or account number"),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    sort_by: Literal["account_name", "current_balance", "created_at"] = Query(
        "account_name"
    ),
    sort_order: Literal["asc", "desc"] = Query("asc"),
    aksi: Optional[Literal["saldo_minus", "nonaktif"]] = Query(None, description="Kunci standar SO (services/kasbank_daftar)"),
    with_totals: bool = Query(False, description="sum_saldo (non-kartu) + sum_kewajiban_kartu baris terfilter"),
):
    """List bank accounts with filters and pagination (+ ?aksi=, with_totals, saldo/position_text/aksi per baris).
    Bawaan = SEMUA rekening (aktif + nonaktif); halaman baru kirim ?is_active=true (kontrak §8)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Build query conditions
            conditions = ["ba.tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if is_active is not None:
                conditions.append(f"ba.is_active = ${param_idx}")
                params.append(is_active)
                param_idx += 1

            izin_rek = await AR.izin_aktif(conn, ctx["tenant_id"])   # B5: rekening yang boleh (None = semua)
            if izin_rek is not None:
                conditions.append(f"ba.id::text = ANY(${param_idx}::text[])")
                params.append(list(izin_rek))
                param_idx += 1

            if account_type:
                conditions.append(f"ba.account_type = ${param_idx}")
                params.append(account_type)
                param_idx += 1

            if search:
                words = search.strip().split()
                if len(words) == 1:
                    conditions.append(
                        f"(ba.account_name ILIKE ${param_idx} OR ba.account_number ILIKE ${param_idx} OR ba.bank_name ILIKE ${param_idx})"
                    )
                    params.append(f"%{words[0]}%")
                    param_idx += 1
                else:
                    word_conds = []
                    for word in words:
                        word_conds.append(
                            f"(ba.account_name ILIKE ${param_idx} OR ba.account_number ILIKE ${param_idx} OR ba.bank_name ILIKE ${param_idx})"
                        )
                        params.append(f"%{word}%")
                        param_idx += 1
                    conditions.append(f"({' AND '.join(word_conds)})")

            if aksi in KD.SEMUA_KUNCI_REKENING:
                conditions.append(KD.sql_aksi_rekening(aksi))

            where_clause = " AND ".join(conditions)

            # Sort
            valid_sorts = {
                "account_name": "ba.account_name",
                "current_balance": "lb.ledger_balance",  # Law 21: journal-derived balance
                "created_at": "ba.created_at",
            }
            sort_field = valid_sorts.get(sort_by, "ba.account_name")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            # Count total
            count_query = f"SELECT COUNT(*) FROM bank_accounts ba WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            jumlah = {}
            if with_totals is True:  # Query() default = objek truthy saat dipanggil langsung -> `is True`
                r = await conn.fetchrow(
                    f"SELECT COALESCE(SUM(x.saldo) FILTER (WHERE x.account_type <> '{KD.TIPE_KARTU}'), 0) AS s, "
                    f"COALESCE(-SUM(x.saldo) FILTER (WHERE x.account_type = '{KD.TIPE_KARTU}'), 0) AS k "
                    f"FROM (SELECT ba.account_type, {KD.sql_saldo('ba')} AS saldo FROM bank_accounts ba WHERE {where_clause}) x", *params)
                jumlah = {"sum_saldo": KD.rp(r["s"]), "sum_kewajiban_kartu": KD.rp(r["k"]), "sum_saldo_text": tg.rp(r["s"]), "sum_kewajiban_kartu_text": tg.rp(r["k"])}

            # Get items with CoA info
            query = f"""
                SELECT ba.id, ba.account_name, ba.account_number, ba.bank_name,
                       ba.account_holder_name,
                       ba.account_type, ba.currency, ba.coa_id,
                       ba.is_active, ba.is_default, ba.created_at,
                       coa.account_code as coa_code, coa.name as coa_name,
                       COALESCE(lb.ledger_balance, 0) as ledger_balance  -- Law 21: journal-derived balance
                FROM bank_accounts ba
                LEFT JOIN chart_of_accounts coa ON ba.coa_id = coa.id
                {SR.lateral_saldo_buku('$1')}
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)
            perlu = await BFD.perlu_ditinjau_per_rekening(conn, ctx["tenant_id"], [r["id"] for r in rows])       # BF-1e: SATU GROUP BY per halaman

            items = [
                {
                    "id": str(row["id"]),
                    "account_name": row["account_name"],
                    "account_number": row["account_number"],
                    "bank_name": row["bank_name"],
                    "account_holder_name": row["account_holder_name"],
                    "account_type": row["account_type"],
                    "currency": row["currency"],  # BUG-015: dulu tak di-SELECT -> kolom Mata uang kosong di daftar
                    "coa_id": str(row["coa_id"]),
                    "coa_code": row["coa_code"],
                    "coa_name": row["coa_name"],
                    "current_balance": float(
                        row["ledger_balance"] or 0
                    ),  # Law 21: journal-derived
                    "ledger_balance": float(row["ledger_balance"] or 0),
                    "is_active": row["is_active"],
                    "is_default": row["is_default"],
                    "created_at": row["created_at"].isoformat(),
                    "saldo": KD.rp(row["ledger_balance"]),
                    "jumlah_text": tg.rp(row["ledger_balance"]),
                    "saldo_text": tg.rp(row["ledger_balance"]),  # #5: bertanda ("Rp -5.000"); sama dgn jumlah_text
                    "account_type_text": KD.tipe_text(row["account_type"]),
                    "position_text": KD.position_text_rekening(row["is_active"], row["account_type"], row["ledger_balance"], row["is_default"]),
                    "aksi": (KD.aksi_semua_rekening(row["is_active"], row["account_type"], row["ledger_balance"]) or [None])[0],
                    "aksi_semua": KD.aksi_semua_rekening(row["is_active"], row["account_type"], row["ledger_balance"]),
                    "perlu_ditinjau": perlu.get(str(row["id"]), 0),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total, **jumlah}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing bank accounts: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list bank accounts")


# =============================================================================
# GET BANK ACCOUNT DETAIL
# BANK ACCOUNT DROPDOWN
# =============================================================================


@router.get("/dropdown")
async def get_bank_accounts_dropdown(request: Request):
    """Get bank accounts for dropdown/select components."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                f"""
                SELECT ba.id, ba.account_name, ba.account_number, ba.bank_name,
                       ba.account_holder_name,
                       COALESCE(lb.ledger_balance, 0) as ledger_balance,
                       ba.currency
                FROM bank_accounts ba
                {SR.lateral_saldo_buku('$1')}
                WHERE ba.tenant_id = $1 AND ba.is_active = true
                ORDER BY ba.account_name ASC
            """,
                ctx["tenant_id"],
            )

            rows = AR.saring_baris(rows, await AR.izin_aktif(conn, ctx["tenant_id"]))   # B5
            accounts = [
                {
                    "id": str(row["id"]),
                    "name": row["account_name"],
                    "account_number": row["account_number"],
                    "bank_name": row["bank_name"],
                    "account_holder_name": row["account_holder_name"],
                    "balance": float(
                        row["ledger_balance"] or 0
                    ),  # Law 21: journal-derived
                    "currency": row["currency"] or "IDR",
                }
                for row in rows
            ]

            return {"accounts": accounts}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting dropdown: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get accounts")


# =============================================================================


# Kas & Bank ringkas (ui-pusat U6 fase 1, BACA saja). WAJIB di atas /{bank_account_id}: rute terdaftar duluan menang.
SQL_BUKAN_SALDO_AWAL = ("(transaction_type IS DISTINCT FROM 'opening' AND COALESCE(origin_type, '') "
                        "NOT IN ('OPENING', 'OPENING_BALANCE'))")


@router.get("/summary")
async def ringkasan_kas_bank(request: Request):
    """B1: saldo per akun dari jurnal (Law 1/16) + total; services/kasbank_ringkas. + {k}_count standar SO = predikat SAMA dgn ?aksi=
    daftar rekening (services/kasbank_daftar)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        baris = await conn.fetch(KR.SQL_RINGKASAN, ctx["tenant_id"])
        izin_rek = await AR.izin_aktif(conn, ctx["tenant_id"])   # B5: ringkasan & hitungan hanya rekening yang boleh
        baris = AR.saring_baris(baris, izin_rek)
        k = await conn.fetchrow("SELECT " + ", ".join(f"COUNT(*) FILTER (WHERE {KD.sql_aksi_rekening(x)}) AS {x}_count"
                                                       for x in KD.SEMUA_KUNCI_REKENING)
                                + " FROM bank_accounts ba WHERE ba.tenant_id = $1" + AR.saring(izin_rek, "ba.id", 2),
                                ctx["tenant_id"], *([list(izin_rek)] if izin_rek is not None else []))
        data = KR.ringkasan(baris, await tanggal_dokumen(conn, ctx["tenant_id"]))
        halaman = await KAD.halaman_nyala(conn, ctx["tenant_id"])
    aksi = await KAD.aksi_daftar(request.state.user, halaman)
    return {"success": True, "data": {**data, **{f"{x}_count": int(k[f"{x}_count"]) for x in KD.SEMUA_KUNCI_REKENING},
                                      "aksi_tersedia": aksi}}


@router.get("/tanpa-rekening")
async def akun_kas_bank_tanpa_rekening(request: Request):
    """C0 (flag gelap kasbank_akun_yatim_v1): akun CoA Kas/Bank tanpa baris rekening, baca saja (saldo = jurnal efektif). Flag mati = daftar kosong, aktif=false."""
    from ..services import kasbank_yatim as KY

    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, **await KY.daftar(conn, ctx["tenant_id"])}


@router.get("/transactions/recent", response_model=MutasiTerakhirResponse)
async def mutasi_terakhir_kas_bank(request: Request, limit: int = Query(10, ge=1, le=100), tanpa_batal: bool = Query(False)):
    """B2: mutasi terakhir semua akun kas/bank dari baris jurnal POSTED; services/kasbank_ringkas.
    tanpa_batal=true (ROW q): tanpa baris dibatalkan + pembaliknya, disaring SEBELUM limit."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        izin_rek = await AR.izin_aktif(conn, ctx["tenant_id"])   # B5: mutasi hanya rekening yang boleh (ambil lebih, saring, potong)
        baris = await conn.fetch(KR.SQL_MUTASI_TANPA_BATAL if tanpa_batal else KR.SQL_MUTASI, ctx["tenant_id"], limit if izin_rek is None else 500)
        baris = AR.saring_baris(baris, izin_rek, "bank_account_id")[:limit]
    return {"success": True, "data": {"items": KR.mutasi(baris)}}


@router.get("/{bank_account_id}", response_model=BankAccountDetailResponse)
async def get_bank_account(request: Request, bank_account_id: UUID):
    """Get detailed information for a bank account."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            query = f"""
                SELECT ba.*, coa.account_code as coa_code, coa.name as coa_name,
                       COALESCE(lb.ledger_balance, 0) as ledger_balance
                FROM bank_accounts ba
                LEFT JOIN chart_of_accounts coa ON ba.coa_id = coa.id
                {SR.lateral_saldo_buku('$2')}
                WHERE ba.id = $1 AND ba.tenant_id = $2
            """
            row = await conn.fetchrow(query, bank_account_id, ctx["tenant_id"])

            if not row:
                raise HTTPException(status_code=404, detail="Bank account not found")

            # Get transaction count for this bank account
            # Count real transactions (exclude opening balance)
            transaction_count = await conn.fetchval(
                """
                SELECT COUNT(*) FROM bank_transactions
                WHERE bank_account_id = $1 AND tenant_id = $2
                AND transaction_type != 'opening'
            """,
                bank_account_id,
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "data": {
                    "id": str(row["id"]),
                    "account_name": row["account_name"],
                    "account_number": row["account_number"],
                    "bank_name": row["bank_name"],
                    "bank_branch": row["bank_branch"],
                    # V239. Dicetak di blok pembayaran faktur.
                    "bank_address": row["bank_address"],
                    "swift_code": row["swift_code"],
                    "account_holder_name": row["account_holder_name"],   # V329
                    "account_type": row["account_type"],
                    "currency": row["currency"],
                    "coa_id": str(row["coa_id"]),
                    "coa_code": row["coa_code"],
                    "coa_name": row["coa_name"],
                    "opening_balance": row["opening_balance"] or 0,
                    "current_balance": float(
                        row["ledger_balance"] or 0
                    ),  # Law 21: journal-derived
                    "ledger_balance": float(row["ledger_balance"] or 0),
                    "last_reconciled_balance": row["last_reconciled_balance"] or 0,
                    "last_reconciled_date": row["last_reconciled_date"].isoformat()
                    if row["last_reconciled_date"]
                    else None,
                    "is_active": row["is_active"],
                    "is_default": row["is_default"],
                    "notes": row["notes"],
                    "created_at": row["created_at"].isoformat(),
                    "updated_at": row["updated_at"].isoformat(),
                    "created_by": str(row["created_by"]) if row["created_by"] else None,
                    "transaction_count": transaction_count,
                    "position_text": KD.position_text_rekening(row["is_active"], row["account_type"], row["ledger_balance"],
                                                               row["is_default"]),
                    "opening_balance_text": tg.rp(row["opening_balance"] or 0),
                    "saldo_text": tg.rp(row["ledger_balance"]),
                    "status_text": KD.status_text_rekening(row["is_active"], row["is_default"]),
                    "account_type_text": KD.tipe_text(row["account_type"]),
                    "aksi_tersedia": await KD.aksi_tersedia_rekening(conn, ctx["tenant_id"], row),
                    "hitung_fisik_terakhir": await KD.hitung_fisik_terakhir(conn, ctx["tenant_id"], row),
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting bank account {bank_account_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get bank account")


# =============================================================================
# CREATE BANK ACCOUNT
# =============================================================================


@router.post("/preview")
async def preview_create_bank_account(request: Request, body: CreateBankAccountRequest):
    """Pratinjau BUAT rekening: penentu SAMA dengan POST "" (KR2.rencana_buat_rekening), READ ONLY (nol tulisan; CoA otomatis direncanakan)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KR2.pratinjau(await get_pool(), tid, lambda c: KR2.rencana_buat_rekening(c, tid, body, True), body.model_dump(mode="json"))


@router.post("", response_model=BankAccountResponse, status_code=201)
async def create_bank_account(request: Request, body: CreateBankAccountRequest, response: Response = None):
    """
    Create a new bank account. Penentu BERSAMA dengan /preview (services/kasbank_rekening.rencana_buat_rekening).

    CoA handling:
    - If coa_id is provided: Use existing CoA (validated for correct type)
    - If coa_id is NOT provided: Auto-create CoA under appropriate parent (rencana yang sama dengan pratinjau):
      - bank/cash/petty_cash/e_wallet → 1-10200 Bank (ASSET)
      - credit_card → 2-10600 Hutang Kartu Kredit (LIABILITY)

    If opening_balance > 0, creates opening balance journal entry:
    - Dr. Bank Account (coa_id), Cr. Opening Balance Equity (for assets)
    - Dr. Opening Balance Equity, Cr. Credit Card (coa_id) (for credit cards)
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14: X-Idempotency-Key opsional (tap kedua = rekening yang SAMA, bukan rekening kedua; lock != dedup)
                _kp, _sd, _lama = await idem_buat.mulai(conn, ctx, idem_buat.kunci_dari(request), "BANK_CREATE", body,
                                                        "bank_accounts", "bank_account", response)
                if _lama is not None:
                    return _lama

                # Law 13: Advisory lock for bank account creation
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"BANK_CREATE:{ctx['tenant_id']}:{body.account_name}",
                )

                _tautan = bool(body.coa_id) and await TK.aktif(conn, ctx["tenant_id"])  # B0c (flag gelap): tautkan akun yang sudah ada
                if _tautan:  # Law 13: dua tautan bersamaan ke akun yang sama = satu lolos, satunya 400 bersih
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", TK.kunci_kunci(ctx["tenant_id"], body.coa_id))

                _r = await KR2.rencana_buat_rekening(conn, ctx["tenant_id"], body, pratinjau=False)
                coa = _r["coa"]
                coa_id = coa["id"] or await KR2.tulis_coa(conn, ctx["tenant_id"], coa)
                coa_code = coa["account_code"]

                # Handle is_default - only one default allowed
                if body.is_default:
                    await conn.execute(
                        """
                        UPDATE bank_accounts
                        SET is_default = false, updated_at = NOW()
                        WHERE tenant_id = $1 AND is_default = true
                    """,
                        ctx["tenant_id"],
                    )

                # Create bank account
                # Law 21: current_balance column retained but deprecated. Balance computed from journal.
                bank_account_id = uuid_module.uuid4()

                await conn.execute(
                    """
                    INSERT INTO bank_accounts (
                        id, tenant_id, account_name, account_number, bank_name, bank_branch,
                        bank_address,
                        swift_code, coa_id, opening_balance, current_balance,  -- Law 21: current_balance column retained but deprecated. Balance computed from journal.
                        account_type, currency, is_default, notes, created_by, account_holder_name
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, 0, $11, $12, $13, $14, $15, $16)
                """,
                    bank_account_id,
                    ctx["tenant_id"],
                    body.account_name,
                    body.account_number,
                    body.bank_name,
                    body.bank_branch,
                    body.bank_address,
                    body.swift_code,
                    coa_id,
                    body.opening_balance,
                    body.account_type,
                    body.currency,
                    body.is_default,
                    body.notes,
                    ctx["user_id"],
                    (body.account_holder_name or "").strip() or None,   # V329
                )

                if _tautan and not coa.get("baru"):
                    await TK.catat_tautan(conn, ctx["tenant_id"], ctx["user_id"], bank_account_id, coa, body.account_name)

                journal_id = None

                # Saldo awal > 0: baris jurnal = rencana (pratinjau menampilkan baris yang sama)
                if _r["baris"]:
                    journal_id = uuid_module.uuid4()
                    trace_id = uuid_module.uuid4()
                    opening_date = _r["tanggal"]  # t10-tanggal-bisnis (rencana: opening_date atau tanggal bisnis tenant)
                    journal_number = f"OB-BA-{str(bank_account_id)[:8]}"

                    await conn.execute(
                        """
                        INSERT INTO journal_entries (
                            id, tenant_id, journal_number, journal_date,
                            description, source_type, source_id, trace_id,
                            status, total_debit, total_credit, created_by
                        ) VALUES ($1, $2, $3, $4, $5, 'BANK_OPENING_BALANCE', $6, $7, 'DRAFT', $8, $8, $9)
                    """,
                        journal_id,
                        ctx["tenant_id"],
                        journal_number,
                        opening_date,
                        f"Opening Balance - {body.account_name}",
                        bank_account_id,
                        str(trace_id),
                        int(body.opening_balance),
                        ctx["user_id"],
                    )

                    for _n, (_akun, _debit, _kredit, _memo) in enumerate(_r["baris"], 1):
                        await conn.execute(
                            "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                            uuid_module.uuid4(), journal_id, _n, coa_id if _akun == "COA_BARU" else _akun, _debit, _kredit, _memo,
                        )

                    # Law 20: DRAFT→POSTED for hash chain
                    await conn.execute(
                        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                        journal_id,
                    )

                    # Create opening bank transaction
                    # Note: Trigger now handles balance update atomically (V076)
                    # For opening balance, running_balance will be set by trigger
                    await conn.execute(
                        """
                        INSERT INTO bank_transactions (
                            id, tenant_id, bank_account_id, transaction_date, transaction_type,
                            amount, running_balance, reference_type, reference_id,
                            description, journal_id, created_by
                        ) VALUES ($1, $2, $3, $4, 'opening', $5, 0, 'opening_balance', $6, $7, $8, $9)
                    """,
                        uuid_module.uuid4(),
                        ctx["tenant_id"],
                        bank_account_id,
                        opening_date,
                        body.opening_balance,
                        bank_account_id,
                        f"Saldo Awal - {body.account_name}",
                        journal_id,
                        ctx["user_id"],
                    )

                logger.info(
                    f"Bank account created: {bank_account_id}, coa_code={coa_code}"
                )

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_CREATE", {
                    "success": True,
                    "message": "Bank account created successfully",
                    "data": {
                        "id": str(bank_account_id),
                        "account_name": body.account_name,
                        "coa_id": str(coa_id),
                        "coa_code": coa_code,
                        "account_type": body.account_type,
                        "opening_balance": body.opening_balance,
                        "journal_id": str(journal_id) if journal_id else None,
                    },
                }, bank_account_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating bank account: {e}", exc_info=True)
        raise HTTPException(status_code=400, detail="Gagal membuat akun kas/bank.")


# =============================================================================
# UPDATE BANK ACCOUNT
# =============================================================================


@router.patch("/{bank_account_id}/preview")
async def preview_update_bank_account(request: Request, bank_account_id: UUID, body: UpdateBankAccountRequest):
    """Pratinjau UBAH / nonaktifkan / aktifkan rekening: penentu SAMA dengan PATCH; READ ONLY. catatan perubahan + peringatan (bukan blok)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KR2.pratinjau(await get_pool(), tid, lambda c: KR2.rencana_ubah_rekening(c, tid, bank_account_id, body, True),
                               body.model_dump(mode="json", exclude_unset=True))


@router.patch("/{bank_account_id}", response_model=BankAccountResponse)
async def update_bank_account(
    request: Request, bank_account_id: UUID, body: UpdateBankAccountRequest
):
    """Update a bank account."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        # Optimistic concurrency (opt-in If-Match): reject a stale write.
        from ..services.optimistic_concurrency import assert_if_match_row
        await assert_if_match_row(request, "bank_accounts", bank_account_id)

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock for bank account deletion
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"BANK_DELETE:{bank_account_id}",
                )

                # Penentu BERSAMA dengan PATCH /{id}/preview: 404, nama kosong 422, nama dipakai, tipe ke/dari kartu kredit, CoA tak konsisten
                _r = await KR2.rencana_ubah_rekening(conn, ctx["tenant_id"], bank_account_id, body, pratinjau=False)
                ba = _r["ba"]

                # Build update
                updates = []
                params = []
                param_idx = 1

                # KONTRAK PATCH: absen = jangan ubah; null ATAU "" = KOSONGKAN.
                #
                # Sebelumnya semua medan memakai `is not None`, artinya null
                # TIDAK PERNAH mengosongkan. Dan FE mengirim
                # `bank_name: formData.bank_name || null` di SETIAP simpan --
                # jadi pengguna yang mengosongkan nama bank lalu menyimpan
                # tidak mengubah apa pun, diam-diam. Ini bukan sekadar
                # keseragaman kontrak; ia menutup kegagalan senyap.
                #
                # `account_name` SENGAJA dikecualikan: kolomnya NOT NULL, jadi
                # mengosongkannya akan melahirkan galat basis data, bukan pesan
                # yang bisa dibaca pengguna. Ia ditolak 422 di bawah.
                _dikirim = body.model_fields_set

                def _bersih(_nama):
                    _v = getattr(body, _nama)
                    if isinstance(_v, str):
                        _v = _v.strip() or None
                    return _v

                if body.account_name is not None:  # kosong (422) / dipakai (400) sudah ditolak penentu
                    updates.append(f"account_name = ${param_idx}")
                    params.append(body.account_name)
                    param_idx += 1

                if "account_number" in _dikirim:
                    updates.append(f"account_number = ${param_idx}")
                    params.append(_bersih("account_number"))
                    param_idx += 1

                if "bank_name" in _dikirim:
                    updates.append(f"bank_name = ${param_idx}")
                    params.append(_bersih("bank_name"))
                    param_idx += 1

                if "bank_branch" in _dikirim:
                    updates.append(f"bank_branch = ${param_idx}")
                    params.append(_bersih("bank_branch"))
                    param_idx += 1
                if "bank_address" in _dikirim:
                    updates.append(f"bank_address = ${param_idx}")
                    params.append(_bersih("bank_address"))
                    param_idx += 1

                if "swift_code" in _dikirim:
                    updates.append(f"swift_code = ${param_idx}")
                    params.append(_bersih("swift_code"))
                    param_idx += 1

                if "account_holder_name" in _dikirim:   # V329; kosong -> NULL (cetak tanpa "a.n.")
                    updates.append(f"account_holder_name = ${param_idx}")
                    params.append(_bersih("account_holder_name"))
                    param_idx += 1

                # account_type: LABEL-only (tak sentuh jurnal/CoA). Larang transisi ke/dari
                # credit_card -> butuh ganti tipe CoA LIABILITY<->ASSET yang Law 18 blokir bila
                # sudah ada jurnal. Selain itu (cash/petty_cash/bank/e_wallet) semuanya ASSET.
                if "account_type" in _dikirim and body.account_type is not None:  # ke/dari kartu kredit & CoA: ditolak penentu
                    updates.append(f"account_type = ${param_idx}")
                    params.append(body.account_type)
                    param_idx += 1

                if body.is_active is not None:
                    updates.append(f"is_active = ${param_idx}")
                    params.append(body.is_active)
                    param_idx += 1

                if body.is_default is not None:
                    if body.is_default:
                        # Clear other defaults first
                        await conn.execute(
                            """
                            UPDATE bank_accounts
                            SET is_default = false, updated_at = NOW()
                            WHERE tenant_id = $1 AND is_default = true AND id != $2
                        """,
                            ctx["tenant_id"],
                            bank_account_id,
                        )
                    updates.append(f"is_default = ${param_idx}")
                    params.append(body.is_default)
                    param_idx += 1

                if "notes" in _dikirim:
                    updates.append(f"notes = ${param_idx}")
                    params.append(_bersih("notes"))
                    param_idx += 1

                if not updates:
                    return {
                        "success": True,
                        "message": "No changes provided",
                        "data": {"id": str(bank_account_id)},
                    }

                updates.append("updated_at = NOW()")
                params.extend([bank_account_id, ctx["tenant_id"]])

                query = f"""
                    UPDATE bank_accounts
                    SET {", ".join(updates)}
                    WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                """
                await conn.execute(query, *params)

                logger.info(f"Bank account updated: {bank_account_id}")

                return {
                    "success": True,
                    "message": "Bank account updated successfully",
                    "data": {"id": str(bank_account_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error updating bank account {bank_account_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to update bank account")


# =============================================================================
# DELETE (SOFT) BANK ACCOUNT
# =============================================================================


@router.post("/{bank_account_id}/delete/preview")
async def preview_delete_bank_account(request: Request, bank_account_id: UUID):
    """Pratinjau HAPUS rekening: akibat permanen | nonaktifkan, kalimat jujur; penentu SAMA dengan DELETE dan aksi_tersedia.hapus; READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KR2.pratinjau(await get_pool(), tid, lambda c: KR2.rencana_hapus_rekening(c, tid, bank_account_id, True), {})


@router.delete("/{bank_account_id}", response_model=BankAccountResponse)
async def delete_bank_account(request: Request, bank_account_id: UUID):
    """
    Delete a bank account.

    - If account has 0 transactions: HARD DELETE (removes bank_account and related CoA)
    - If account has transactions: SOFT DELETE (sets is_active = false)
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Penentu BERSAMA dengan /delete/preview dan aksi_tersedia.hapus (KR2.rencana_hapus_rekening -> KD.alasan_hapus_rekening):
                # 404; nonaktif+bermutasi 400; CoA dipakai jurnal saldo awal/POSTED -> 400 REKENING_BERSALDO_AWAL (dulu 500 + rollback; putusan A)
                _r = await KR2.rencana_hapus_rekening(conn, ctx["tenant_id"], bank_account_id, pratinjau=False)
                ba = _r["ba"]

                tx_count = _r["mutasi"]

                if tx_count > 0:
                    # Soft delete only - account has transaction history

                    await conn.execute(
                        """
                        UPDATE bank_accounts
                        SET is_active = false, is_default = false, updated_at = NOW()
                        WHERE id = $1
                    """,
                        bank_account_id,
                    )

                    logger.info(
                        f"Bank account soft deleted (has {tx_count} transactions): {bank_account_id}"
                    )

                    return {
                        "success": True,
                        "message": f"Bank account deactivated (has {tx_count} transactions)",
                        "data": {
                            "id": str(bank_account_id),
                            "is_active": False,
                            "hard_deleted": False,
                        },
                    }
                else:
                    # HARD DELETE - no real transactions, safe to permanently remove
                    coa_id = ba["coa_id"]
                    account_name = ba["account_name"]

                    # Delete opening balance journal lines first (FK to journal_entries)
                    await conn.execute(
                        """
                        DELETE FROM journal_lines
                        WHERE journal_id IN (
                            SELECT id FROM journal_entries
                            WHERE source_type = 'OPENING'
                            AND source_id = $1
                            AND tenant_id = $2
                        )
                    """,
                        bank_account_id,
                        ctx["tenant_id"],
                    )

                    # Delete opening balance journal entries
                    await conn.execute(
                        """
                        DELETE FROM journal_entries
                        WHERE source_type = 'OPENING'
                        AND source_id = $1
                        AND tenant_id = $2
                    """,
                        bank_account_id,
                        ctx["tenant_id"],
                    )

                    # Delete opening balance bank transactions
                    await conn.execute(
                        """
                        DELETE FROM bank_transactions
                        WHERE bank_account_id = $1
                        AND tenant_id = $2
                        AND transaction_type = 'opening'
                    """,
                        bank_account_id,
                        ctx["tenant_id"],
                    )

                    # Delete reconciliation data (FK cascade: adjustments/matches/lines → sessions → bank_accounts)
                    recon_session_ids = [
                        r["id"]
                        for r in await conn.fetch(
                            "SELECT id FROM reconciliation_sessions WHERE account_id = $1 AND tenant_id = $2",
                            bank_account_id,
                            ctx["tenant_id"],
                        )
                    ]
                    if recon_session_ids:
                        await conn.execute(
                            "DELETE FROM reconciliation_adjustments WHERE session_id = ANY($1::uuid[])",
                            recon_session_ids,
                        )
                        await conn.execute(
                            "DELETE FROM reconciliation_matches WHERE session_id = ANY($1::uuid[])",
                            recon_session_ids,
                        )
                        await conn.execute(
                            "DELETE FROM bank_statement_lines_v2 WHERE session_id = ANY($1::uuid[])",
                            recon_session_ids,
                        )
                        await conn.execute(
                            "DELETE FROM reconciliation_sessions WHERE account_id = $1 AND tenant_id = $2",
                            bank_account_id,
                            ctx["tenant_id"],
                        )

                    # Delete the bank account (references coa_id)
                    await conn.execute(
                        """
                        DELETE FROM bank_accounts
                        WHERE id = $1 AND tenant_id = $2
                    """,
                        bank_account_id,
                        ctx["tenant_id"],
                    )

                    # Delete the related CoA entry
                    if coa_id:
                        await conn.execute(
                            """
                            DELETE FROM chart_of_accounts
                            WHERE id = $1 AND tenant_id = $2
                        """,
                            coa_id,
                            ctx["tenant_id"],
                        )

                    logger.info(
                        f"Bank account hard deleted with opening balance cleanup: {bank_account_id}, CoA: {coa_id}"
                    )

                    return {
                        "success": True,
                        "message": f"Bank account '{account_name}' permanently deleted",
                        "data": {"id": str(bank_account_id), "hard_deleted": True},
                    }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error deleting bank account {bank_account_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to delete bank account")


# =============================================================================
# GET TRANSACTIONS
# =============================================================================


_LABEL_TIPE = {"deposit": "Setoran", "withdrawal": "Penarikan", "transfer_in": "Transfer Masuk", "transfer_out": "Transfer Keluar",
               # BUG-353: tipe bank_transactions lain (CHECK) -> teks Indonesia dari server, bukan nilai mentah
               "payment_received": "Pembayaran Diterima", "payment_made": "Pembayaran Keluar", "adjustment": "Penyesuaian Saldo",
               "opening": "Saldo Awal", "fee": "Biaya Bank", "interest": "Bunga", "charge": "Biaya"}


def _keterangan_mutasi(row):
    """Keterangan TAMPILAN: baris Biaya = "Biaya EXP-… · <vendor>" (teks asli di DB tak diubah)."""
    t = KR.teks_keterangan(row["description"])
    pihak = (row["payee_payer"] or "").strip()
    if t and str(row["reference_type"] or "").lower() == "expense" and pihak and pihak != "Expense" and pihak not in t:
        return f"{t} · {pihak}"
    return t


def _penanda_mutasi(row) -> dict:
    """Kontrak mutasi lama (23 Nov 2026): source, journal_id, is_void_reversal (baris pembalik batal), label_sumber (teks server)."""
    jurnal = row.get("source") == "jurnal_lawan"
    ref = row["reference_number"] or ""
    pembalik = (not jurnal) and (str(row["description"] or "").startswith("[VOID]")
                                 or row["reference_type"] == "transfer_void" or ref.startswith("VOID-"))
    label = ("Jurnal" if jurnal else "Pembalik batal" if pembalik else "Biaya" if str(row["reference_type"] or "").lower() == "expense"
             else _LABEL_TIPE.get(row["transaction_type"], row["transaction_type"]))
    return {"source": "jurnal_lawan" if jurnal else "bank_transaction",
            "journal_id": str(row["journal_id"]) if row.get("journal_id") else None,
            "is_void_reversal": pembalik, "label_sumber": label}


@router.get(
    "/{bank_account_id}/transactions", response_model=BankTransactionListResponse
)
async def get_bank_transactions(
    request: Request,
    bank_account_id: UUID,
    transaction_type: Optional[str] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    is_reconciled: Optional[bool] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=200),
    tanpa_batal: bool = Query(False),
    direction: Optional[str] = Query(None, description="in|out (A2): saringan arah; absen/all = semua"),
    period: Optional[str] = Query(None, description="7d|30d|3m|all (A2): periode relatif; date_from eksplisit menang"),
):
    """Get transaction history for a bank account. tanpa_batal=true (BUG-141): tanpa baris dibatalkan + pembaliknya (KR.sql_bt_tanpa_batal,
    satu definisi dgn /transactions/recent), di COUNT dan daftar; saldo berjalan dihitung sesudah saring (pasangan net nol)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Verify bank account exists and get coa_id for journal lookups
            ba = await conn.fetchrow(
                """
                SELECT id, coa_id FROM bank_accounts
                WHERE id = $1 AND tenant_id = $2
            """,
                bank_account_id,
                ctx["tenant_id"],
            )

            if not ba:
                raise HTTPException(status_code=404, detail="Bank account not found")

            coa_id = ba["coa_id"]

            # A2: saringan arah + periode (dulu dikirim FE tapi diabaikan diam-diam); date_from eksplisit menang atas period
            try:
                arah = KMR.cek_arah(direction if isinstance(direction, str) else None)
                if date_from is None and isinstance(period, str):
                    date_from = KMR.periode_dari(period, _dt.now(ZoneInfo("Asia/Jakarta")).date())
            except ValueError as e:
                raise HTTPException(status_code=400, detail=str(e))
            # A2: saldo pembuka = saldo efektif akun SEBELUM date_from (sumber sama dgn /balance) -> kolom Saldo = saldo rekening sebenarnya
            saldo_awal = Decimal(0)
            if date_from:
                saldo_awal = await conn.fetchval(
                    """SELECT COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                       WHERE jl.account_id = $1 AND je.tenant_id = $2 AND is_effective_journal(je.id) AND je.journal_date < $3""",
                    coa_id, ctx["tenant_id"], date_from)

            # Build query
            conditions = ["bt.bank_account_id = $1"]
            params = [bank_account_id]
            param_idx = 2

            if transaction_type:
                conditions.append(f"bt.transaction_type = ${param_idx}")
                params.append(transaction_type)
                param_idx += 1

            # Fix 1 (23 Nov): jurnal POSTED pada CoA rekening tanpa baris bank_transactions di rekening ini (mis. Uang Keluar rekening lain
            # dgn akun lawan CoA kas ini) ikut Mutasi supaya saldo akhir = Σ jurnal (Law 1). Saringan tipe/rekon/tanpa_batal = hanya baris bt.
            jl_conds = []
            jurnal_ikut = is_reconciled is None and (not transaction_type or transaction_type == "jurnal_lawan")

            if date_from:
                jl_conds.append(f"je.journal_date >= ${param_idx}")
                conditions.append(f"bt.transaction_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                jl_conds.append(f"je.journal_date <= ${param_idx}")
                conditions.append(f"bt.transaction_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            if is_reconciled is not None:
                conditions.append(f"bt.is_reconciled = ${param_idx}")
                params.append(is_reconciled)
                param_idx += 1

            if tanpa_batal is True:  # panggilan langsung (uji) tanpa argumen = objek Query -> mati
                conditions.append(KR.sql_bt_tanpa_batal("bt", f"${param_idx}"))
                params.append(ctx["tenant_id"])
                param_idx += 1

            where_clause = " AND ".join(conditions)

            # Law 1: Journal-derived amounts via LEFT JOIN to journal_lines
            # If bt.journal_id exists, use journal-derived amount; otherwise fallback to bt.amount
            # Running balance computed as window function over journal-derived amounts
            coa_param = f"${param_idx}"
            params.append(coa_id)
            param_idx += 1
            tenant_param = f"${param_idx}"
            params.append(ctx["tenant_id"])
            param_idx += 1

            jl_where = " AND ".join(jl_conds + [
                f"jl.account_id = {coa_param}", "is_effective_journal(je.id)", f"je.tenant_id = {tenant_param}",
                "NOT EXISTS (SELECT 1 FROM bank_transactions bx WHERE bx.journal_id = je.id AND bx.bank_account_id = $1)"])
            jurnal_sql = f"""
                    UNION ALL
                    SELECT je.id, je.journal_date, 'jurnal_lawan'::varchar, SUM(jl.debit - jl.credit)::numeric,
                           je.description::text, NULL::varchar, NULL::varchar, NULL::uuid, NULL::varchar,
                           NULL::uuid, NULL::timestamptz, NULL::text,
                           false, je.created_at, NULL::varchar, 'POSTED'::varchar,
                           je.journal_number::text, je.source_type::text,
                           NULL::varchar, NULL::varchar, NULL::varchar, NULL::varchar,
                           'jurnal_lawan'::text, je.id
                    FROM journal_lines jl JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE {jl_where}
                    GROUP BY je.id, je.journal_date, je.description, je.created_at, je.journal_number, je.source_type""" if jurnal_ikut else ""
            cte_sql = f"""
                WITH txn_data AS (
                    SELECT bt.id, bt.transaction_date, bt.transaction_type,
                           -- Law 1: prefer journal-derived amount, fallback for unreconciled imports
                           CASE WHEN bt.journal_id IS NOT NULL AND jl.journal_id IS NOT NULL
                               THEN COALESCE(jl.debit, 0) - COALESCE(jl.credit, 0)
                               ELSE bt.amount
                           END as amount,
                           COALESCE(NULLIF(btrim(trf.notes), ''), bt.description) AS description,  -- BUG-083: keterangan transfer
                           bt.payee_payer, bt.reference_type, bt.reference_id, bt.reference_number,
                           bt.voided_by, bt.voided_at, bt.void_reason,  -- ROW (n): FE BUG-116 void transfer + jejak batal
                           bt.is_reconciled, bt.created_at, bt.source_module, bt.status,
                           je.journal_number AS journal_number,
                           je.source_type AS origin_type,
                           -- Enrich: customer name from sales_invoices via reference_id
                           si.invoice_number AS related_invoice_number,
                           c.nama AS customer_name,
                           -- Enrich: vendor name from bills via reference_id
                           b.invoice_number AS related_bill_number,
                           v.name AS vendor_name,
                           'bank_transaction'::text AS source, bt.journal_id AS journal_id
                    FROM bank_transactions bt
                    LEFT JOIN bank_accounts ba_coa ON ba_coa.id = bt.bank_account_id
                    LEFT JOIN journal_lines jl ON jl.journal_id = bt.journal_id AND jl.account_id = {coa_param}
                    LEFT JOIN journal_entries je ON je.id = bt.journal_id AND je.tenant_id = {tenant_param} AND je.status = 'POSTED'
                    LEFT JOIN sales_invoices si ON bt.reference_type = 'invoice' AND si.id = bt.reference_id
                    LEFT JOIN customers c ON si.customer_id = c.id
                    LEFT JOIN bills b ON bt.reference_type = 'bill' AND b.id = bt.reference_id
                    LEFT JOIN vendors v ON b.vendor_id = v.id
                    LEFT JOIN bank_transfers trf ON bt.reference_type = 'transfer' AND trf.id = bt.reference_id AND trf.tenant_id = {tenant_param}
                    WHERE {where_clause}{jurnal_sql}
                )"""
            _w_arah = (" WHERE " + KMR.sql_arah(arah)) if arah else ""
            total = await conn.fetchval(cte_sql + " SELECT COUNT(*) FROM txn_data" + _w_arah, *params)
            # tiket MASTER 3 Des: hitungan mutasi TANPA baris saldo awal (ala Accurate "59 mutasi"); total tetap = jumlah baris
            transaction_count = await conn.fetchval(cte_sql + " SELECT COUNT(*) FROM txn_data WHERE " + SQL_BUKAN_SALDO_AWAL
                                                    + ((" AND " + KMR.sql_arah(arah)) if arah else ""), *params)
            # A2: ringkasan periode atas SELURUH baris periode (tanpa saringan arah supaya kartu atas stabil; ikut saringan lain)
            # Ikut Accurate/QBO (putusan pemilik 2 Des 20:15): baris saldo awal rekening dijumlah ke saldo_awal, BUKAN masuk/keluar,
            # juga bila periode memuat tanggal opening. running_balance & saldo akhir tetap (Law 1).
            _rk = await conn.fetchrow(
                cte_sql + " SELECT COALESCE(SUM(amount) FILTER (WHERE amount > 0 AND " + SQL_BUKAN_SALDO_AWAL + "), 0) AS masuk,"
                " COALESCE(SUM(amount) FILTER (WHERE amount < 0 AND " + SQL_BUKAN_SALDO_AWAL + "), 0) AS keluar,"
                " COALESCE(SUM(amount) FILTER (WHERE NOT " + SQL_BUKAN_SALDO_AWAL + "), 0) AS awal_dalam FROM txn_data", *params)
            ringkas = KMR.ringkasan(Decimal(str(saldo_awal or 0)) + Decimal(str(_rk.get("awal_dalam") or 0)), _rk.get("masuk"), _rk.get("keluar"))
            # saldo berjalan dihitung atas SEMUA baris (sebelum saringan arah) mulai dari saldo pembuka; saringan arah hanya menyaring tampilan
            saldo_param = f"${param_idx}"
            params.append(saldo_awal)
            param_idx += 1
            query = cte_sql + f"""
                SELECT * FROM (
                    SELECT *,
                        {saldo_param}::numeric + SUM(amount) OVER (ORDER BY transaction_date ASC, created_at ASC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) as running_balance
                    FROM txn_data
                ) _x{_w_arah}
                ORDER BY transaction_date DESC, created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)
            _bisa = await KVB.hitung(conn, ctx["tenant_id"], [r["id"] for r in rows if r.get("source") != "jurnal_lawan"])

            _sumber = await KSD.hitung(conn, ctx["tenant_id"], rows)

            items = [
                {
                    "id": str(row["id"]),
                    "transaction_date": row["transaction_date"].isoformat(),
                    "transaction_date_text": KTK.tgl(row["transaction_date"]),  # #7
                    "transaction_type": row["transaction_type"],
                    "amount": row["amount"],
                    "running_balance": row["running_balance"],
                    "amount_text": uang_text(row["amount"]),
                    "running_balance_text": uang_text(row["running_balance"]),
                    "description": _keterangan_mutasi(row),
                    "payee_payer": row["payee_payer"],
                    "reference_type": row["reference_type"],
                    "reference_id": str(row["reference_id"]) if row["reference_id"] else None,
                    "reference_number": row["reference_number"],
                    "is_reconciled": row["is_reconciled"],
                    "created_at": row["created_at"].isoformat(),
                    "source_module": row.get("source_module"),
                    "status": row.get("status"),
                    "customer_name": row.get("customer_name"),
                    "vendor_name": row.get("vendor_name"),
                    "related_invoice_number": row.get("related_invoice_number"),
                    "related_bill_number": row.get("related_bill_number"),
                    "journal_number": row.get("journal_number"),
                    "origin_type": row.get("origin_type"),
                    "voided_by": str(row["voided_by"]) if row["voided_by"] else None,
                    "voided_at": row["voided_at"].isoformat() if row["voided_at"] else None,
                    "void_reason": row["void_reason"],
                    **_bisa.get(str(row["id"]), KVB.putusan({"asal_sah": False, "ada_jurnal": False})),
                    **_penanda_mutasi(row),
                    "dokumen_sumber": _sumber.get(str(row["id"])),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total, "summary": ringkas,
                    "transaction_count": transaction_count}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error getting transactions for {bank_account_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to get transactions")


# =============================================================================
# GET BALANCE INFO
# =============================================================================


@router.get("/{bank_account_id}/history")
async def get_bank_account_history(request: Request, bank_account_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Kas&Bank standar SO: riwayat rekening (dibuat · saldo awal · penyesuaian), bentuk SAMA dgn modul lain (services/kasbank_riwayat).
    Perubahan data rekening tidak diaudit hari ini -> tidak tampil."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await KRW.riwayat_rekening(conn, ctx["tenant_id"], bank_account_id, limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Rekening tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{bank_account_id}/balance", response_model=BankAccountBalanceResponse)
async def get_bank_balance(request: Request, bank_account_id: UUID,
                           as_of: Optional[date] = Query(None, description="G2: saldo per tanggal (jurnal efektif s.d. tanggal itu); kosong = saldo kini")):
    """Get balance information for a bank account. as_of (opsional): saldo/total/tanggal terakhir dihitung dari jurnal bertanggal <= as_of (tanggal jurnal, bukan tanggal input)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Get bank account
            ba = await conn.fetchrow(
                f"""
                SELECT ba.id, ba.account_name, ba.opening_balance,
                       COALESCE(lb.ledger_balance, 0) as ledger_balance  -- Law 21: journal-derived balance
                FROM bank_accounts ba
                {SR.lateral_saldo_buku('$2', per_tanggal_param='$3')}
                WHERE ba.id = $1 AND ba.tenant_id = $2
            """,
                bank_account_id,
                ctx["tenant_id"],
                as_of,
            )

            if not ba:
                raise HTTPException(status_code=404, detail="Bank account not found")

            # Law 1: Journal-derived deposits/withdrawals from journal_lines
            journal_stats = await conn.fetchrow(
                """
                SELECT
                    COALESCE(SUM(jl.debit), 0) as total_deposits,
                    COALESCE(SUM(jl.credit), 0) as total_withdrawals,
                    COUNT(*) as journal_txn_count,
                    MAX(je.journal_date) as last_journal_date
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE jl.account_id = (SELECT coa_id FROM bank_accounts WHERE id = $1 AND tenant_id = $2)
                    AND je.tenant_id = $2 AND is_effective_journal(je.id)
                    AND je.reversed_by_id IS NULL
                    AND ($3::date IS NULL OR je.journal_date <= $3::date)
            """,
                bank_account_id,
                ctx["tenant_id"],
                as_of,
            )

            # Keep bank_transactions stats for reconciliation counts only
            recon_stats = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) as transaction_count,
                    COUNT(*) FILTER (WHERE is_reconciled = false) as unreconciled_count
                FROM bank_transactions
                WHERE bank_account_id = $1
            """,
                bank_account_id,
            )

            return {
                "success": True,
                "data": {
                    "id": str(ba["id"]),
                    "account_name": ba["account_name"],
                    "opening_balance": ba["opening_balance"] or 0,
                    "current_balance": float(
                        ba["ledger_balance"] or 0
                    ),  # Law 21: journal-derived
                    "ledger_balance": float(ba["ledger_balance"] or 0),
                    "total_deposits": float(
                        journal_stats["total_deposits"] or 0
                    ),  # Law 1: journal-derived
                    "total_withdrawals": float(
                        journal_stats["total_withdrawals"] or 0
                    ),  # Law 1: journal-derived
                    "transaction_count": recon_stats["transaction_count"] or 0,
                    "unreconciled_count": recon_stats["unreconciled_count"] or 0,
                    "last_transaction_date": journal_stats[
                        "last_journal_date"
                    ].isoformat()
                    if journal_stats["last_journal_date"]
                    else None,
                    "as_of": as_of.isoformat() if as_of else None,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting balance for {bank_account_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get balance")


# =============================================================================
# MANUAL ADJUSTMENT
# =============================================================================


@router.post("/{bank_account_id}/adjust/preview")
async def preview_adjust_bank_balance(request: Request, bank_account_id: UUID, body: AdjustBalanceRequest):
    """B8 pratinjau hitung fisik/penyesuaian: penentu SAMA dengan /adjust, READ ONLY (nol tulisan)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KT.pratinjau(await get_pool(), tid, lambda c: KT.rencana_hitung_fisik(c, tid, bank_account_id, body, True),
                              body.model_dump(mode="json"))


@router.post("/{bank_account_id}/adjust", response_model=BankAccountResponse)
async def adjust_bank_balance(
    request: Request, bank_account_id: UUID, body: AdjustBalanceRequest, response: Response = None
):
    """
    Make a manual balance adjustment.

    Creates journal entry:
    - If positive: Dr. Bank Account, Cr. Adjustment Income
    - If negative: Dr. Adjustment Expense, Cr. Bank Account
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        # E-tiket 20 Sep: RE-ENABLED with role-based P&L contra (was 400 since 15 Sep,
        # when the old net-zero same-account path was disabled).
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # B8 Law 14: X-Idempotency-Key opsional (lock != dedup)
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "BANK_ADJUST",
                                                             bank_account_id, lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama

                # Law 13: Advisory lock for balance adjustment
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"BANK_ADJUST:{bank_account_id}",
                )

                # B8: penentu BERSAMA dengan /adjust/preview; jumlah_fisik (hitung fisik) -> selisih dihitung server
                _r = await KT.rencana_hitung_fisik(conn, ctx["tenant_id"], bank_account_id, body, pratinjau=False)
                ba = _r["akun"]
                adjustment = _r["selisih"]
                new_balance = float(_r["saldo"][0]["sesudah"])
                adj_acct_id = _r["akun_penyesuaian"]
                await PA.jaga(conn, ctx["tenant_id"], body.adjustment_date)  # T27 (flag kasbank_pagar_adjustment_v1)

                # Create journal entry
                journal_id = uuid_module.uuid4()
                trace_id = uuid_module.uuid4()
                journal_number = f"ADJ-BA-{uuid_module.uuid4().hex[:8].upper()}"

                await conn.execute(
                    """
                    INSERT INTO journal_entries (
                        id, tenant_id, journal_number, journal_date,
                        description, source_type, source_id, trace_id,
                        status, total_debit, total_credit, created_by
                    ) VALUES ($1, $2, $3, $4, $5, 'ADJUSTMENT', $6, $7, 'DRAFT', $8, $8, $9)
                """,
                    journal_id,
                    ctx["tenant_id"],
                    journal_number,
                    body.adjustment_date,
                    f"Bank Adjustment - {ba['account_name']}: {body.reason}",
                    bank_account_id,
                    str(trace_id),
                    abs(adjustment),
                    ctx["user_id"],
                )

                # Rekening di satu sisi, akun peran penyesuaian di sisi lain (penentu == pratinjau; never net-zero same account)
                for _n, (_akun, _debit, _kredit, _memo) in enumerate(_r["baris"], 1):
                    await conn.execute(
                        "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                        uuid_module.uuid4(), journal_id, _n, _akun, _debit, _kredit, _memo,
                    )

                # Law 20: DRAFT→POSTED for hash chain
                await conn.execute(
                    "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                    journal_id,
                )

                # Create bank transaction (trigger will update balance)
                await conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        id, tenant_id, bank_account_id, transaction_date, transaction_type,
                        amount, running_balance, reference_type, reference_id,
                        description, journal_id, created_by
                    ) VALUES ($1, $2, $3, $4, 'adjustment', $5, $6, 'adjustment', $7, $8, $9, $10)
                """,
                    uuid_module.uuid4(),
                    ctx["tenant_id"],
                    bank_account_id,
                    body.adjustment_date,
                    adjustment,
                    new_balance,
                    bank_account_id,
                    body.reason,
                    journal_id,
                    ctx["user_id"],
                )

                logger.info(
                    f"Bank account adjusted: {bank_account_id}, amount={adjustment}"
                )

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_ADJUST", {
                    "success": True,
                    "message": "Bank account balance adjusted",
                    "data": {
                        "id": str(bank_account_id),
                        "adjustment_amount": float(adjustment),
                        "new_balance": new_balance,
                        "journal_id": str(journal_id),
                    },
                }, journal_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error adjusting bank account {bank_account_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Failed to adjust bank account")


# =============================================================================
# BANK ACCOUNT TRANSACTIONS
# =============================================================================


@router.get("/{bank_account_id}/statement")
async def get_bank_account_statement(
    request: Request,
    bank_account_id: str,
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
):
    """Get a statement-style report for a bank account.

    Law 1: All amounts derived from journal_lines via the bank account's coa_id.
    """
    # Parse date strings to date objects
    from datetime import datetime

    start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
    end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            # Get bank account with coa_id for journal lookups
            account = await conn.fetchrow(
                "SELECT id, account_name, coa_id FROM bank_accounts WHERE id = $1 AND tenant_id = $2",
                bank_account_id,
                ctx["tenant_id"],
            )
            if not account:
                raise HTTPException(status_code=404, detail="Bank account not found")

            coa_id = account["coa_id"]

            # Law 1: Opening balance from journal_lines (all POSTED entries before start_date)
            opening = await conn.fetchval(
                """
                SELECT COALESCE(SUM(jl.debit) - SUM(jl.credit), 0)
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE jl.account_id = $1
                    AND je.tenant_id = $2
                    AND is_effective_journal(je.id)
                    AND je.journal_date < $3
                    AND je.reversed_by_id IS NULL
            """,
                coa_id,
                ctx["tenant_id"],
                start_dt,
            )

            # Law 1: Transactions in period from journal_lines
            # debit = deposit (money in), credit = withdrawal (money out) for asset accounts
            # Net amount = debit - credit (positive = deposit, negative = withdrawal)
            rows = await conn.fetch(
                """
                SELECT je.id::text, je.source_type as type, je.description,
                    je.journal_date as date, je.source_id,
                    COALESCE(jl.debit, 0) as deposit,
                    COALESCE(jl.credit, 0) as withdrawal,
                    COALESCE(jl.debit, 0) - COALESCE(jl.credit, 0) as amount
                FROM journal_entries je
                JOIN journal_lines jl ON jl.journal_id = je.id
                WHERE jl.account_id = $1
                    AND je.tenant_id = $2
                    AND is_effective_journal(je.id)
                    AND je.journal_date BETWEEN $3 AND $4
                    AND je.reversed_by_id IS NULL
                ORDER BY je.journal_date ASC, je.created_at ASC
            """,
                coa_id,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            transactions = []
            running_balance = float(opening or 0)
            for row in rows:
                amount = float(row["amount"])
                running_balance += amount
                transactions.append(
                    {
                        "id": row["id"],
                        "type": row["type"] or "journal",
                        "reference": row["type"] or "",
                        "date": row["date"].isoformat() if row["date"] else None,
                        "amount": amount,
                        "description": row["description"] or "",
                        "running_balance": running_balance,
                    }
                )

            total_deposits = sum(t["amount"] for t in transactions if t["amount"] > 0)
            total_withdrawals = sum(
                abs(t["amount"]) for t in transactions if t["amount"] < 0
            )

            return {
                "account_name": account["account_name"],
                "start_date": start_date,
                "end_date": end_date,
                "opening_balance": float(opening or 0),
                "closing_balance": running_balance,
                "total_deposits": total_deposits,
                "total_withdrawals": total_withdrawals,
                "transactions": transactions,
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting statement: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get statement")


@router.get("/{bank_account_id}/statement/export")
async def export_bank_account_statement(
    request: Request,
    bank_account_id: str,
    start_date: str = Query(..., description="YYYY-MM-DD"),
    end_date: str = Query(..., description="YYYY-MM-DD"),
    format: str = Query("xlsx", description="xlsx atau csv"),
):
    """G1: ekspor Buku Kas/Statement rekening (parameter SAMA dgn GET /statement). Baca saja; X-Ekspor-Jumlah; 422 TERLALU_BANYAK >20000."""
    from fastapi.responses import Response
    from ..services import ekspor_kasbank as EK
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    d = await get_bank_account_statement(request, bank_account_id, start_date=start_date, end_date=end_date)
    if len(d["transactions"]) > EK.MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {EK.MAKS_BARIS} baris per ekspor; persempit periode."})
    pool = await get_pool()
    async with pool.acquire() as conn:
        presisi = await presisi_tenant(conn, get_user_context(request)["tenant_id"])
    kolom, baris, bawah = EK.tabel_statement(d, presisi)
    if format == "csv":
        isi, mt = EK.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = EK.bangun_xlsx("buku-kas", kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=buku-kas-{end_date}.{format}", "X-Ekspor-Jumlah": str(len(baris))})


async def _laporan_arus(request: Request, arah: str, mode: str, per: str, date_from: date, date_to: date, bank_account_id):
    """L1: Penerimaan/Pembayaran per Bank (jurnal efektif akun rekening; READ ONLY). Satu penentu untuk JSON dan ekspor."""
    from ..services import kasbank_laporan_arus as KLA
    if arah not in ("in", "out") or mode not in ("ringkasan", "rincian") or per not in ("none", "bulan"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "arah: in|out; mode: ringkasan|rincian; per: none|bulan."})
    if date_to < date_from:
        raise HTTPException(status_code=422, detail={"code": "PERIODE_TIDAK_SAH", "message": "date_to tidak boleh sebelum date_from.", "field": "date_to"})
    tid = get_user_context(request)["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(KLA.SQL, tid, bank_account_id, date_from, date_to, KLA.ARGS_SALDO_AWAL)
    lap = KLA.susun(arah, mode, rows, per)
    lap["periode"] = {"date_from": str(date_from), "date_to": str(date_to)}
    return lap


@router.get("/laporan/arus-per-bank")
async def laporan_arus_per_bank(request: Request, date_from: date = Query(...), date_to: date = Query(...),
                                arah: str = Query("in", description="in = Penerimaan, out = Pembayaran"),
                                mode: str = Query("ringkasan", description="ringkasan | rincian"),
                                per: str = Query("none", description="none | bulan (hanya ringkasan)"),
                                bank_account_id: Optional[UUID] = Query(None)):
    """L1 (Accurate: Ringkasan/Rincian Penerimaan/Pembayaran per Bank). Baca saja, jurnal efektif; saldo awal tak dihitung."""
    return {"success": True, "data": await _laporan_arus(request, arah, mode, per, date_from, date_to, bank_account_id)}


@router.get("/laporan/arus-per-bank/export")
async def laporan_arus_per_bank_export(request: Request, date_from: date = Query(...), date_to: date = Query(...),
                                       arah: str = Query("in"), mode: str = Query("ringkasan"), format: str = Query("xlsx"),
                                       bank_account_id: Optional[UUID] = Query(None)):
    """L1 ekspor xlsx|csv (parameter SAMA; X-Ekspor-Jumlah; 422 TERLALU_BANYAK >20000 baris)."""
    from fastapi.responses import Response
    from ..services import ekspor_kasbank as EK
    from ..services import kasbank_laporan_arus as KLA
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    lap = await _laporan_arus(request, arah, mode, "none", date_from, date_to, bank_account_id)
    pool = await get_pool()
    async with pool.acquire() as conn:
        presisi = await presisi_tenant(conn, get_user_context(request)["tenant_id"])
    kolom, baris, bawah = KLA.tabel(lap, presisi)
    if len(baris) > EK.MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {EK.MAKS_BARIS} baris per ekspor; persempit periode."})
    if format == "csv":
        isi, mt = EK.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = EK.bangun_xlsx("arus-per-bank", kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=arus-per-bank-{arah}-{date_to}.{format}", "X-Ekspor-Jumlah": str(len(baris))})


async def _ekspor_laporan(request: Request, format: str, nama: str, nama_berkas: str, kolom, baris, bawah):
    from ..services import ekspor_kasbank as EK
    return EK.respons_ekspor(format, nama, nama_berkas, kolom, baris, bawah)


def _cek_format(format: str):
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})


@router.get("/laporan/arus-per-dokumen")
async def laporan_arus_per_dokumen(request: Request, date_from: date = Query(...), date_to: date = Query(...), arah: str = Query("in"),
                                   bank_account_id: Optional[UUID] = Query(None)):
    """L2 (Accurate: Ringkasan Daftar Penerimaan/Pembayaran): rekap per jenis dokumen sumber; total == L1 ringkasan. Baca saja."""
    from ..services import kasbank_laporan_arus as KLA
    tid = get_user_context(request)["tenant_id"]
    await _laporan_arus(request, arah, "ringkasan", "none", date_from, date_to, bank_account_id)  # validasi masukan SAMA dgn L1
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(KLA.SQL, tid, bank_account_id, date_from, date_to, KLA.ARGS_SALDO_AWAL)
    lap = KLA.susun_per_sumber(arah, rows)
    lap["periode"] = {"date_from": str(date_from), "date_to": str(date_to)}
    return {"success": True, "data": lap}


@router.get("/laporan/arus-per-dokumen/export")
async def laporan_arus_per_dokumen_export(request: Request, date_from: date = Query(...), date_to: date = Query(...), arah: str = Query("in"),
                                          format: str = Query("xlsx"), bank_account_id: Optional[UUID] = Query(None)):
    from ..services import kasbank_laporan_arus as KLA
    from ..services.uang_presisi import presisi_tenant
    _cek_format(format)
    lap = (await laporan_arus_per_dokumen(request, date_from, date_to, arah, bank_account_id))["data"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        presisi = await presisi_tenant(conn, get_user_context(request)["tenant_id"])
    kolom, baris, bawah = KLA.tabel_per_sumber(lap, presisi)
    return await _ekspor_laporan(request, format, "daftar-per-dokumen", f"daftar-per-dokumen-{arah}-{date_to}", kolom, baris, bawah)


@router.get("/laporan/beban-pembayaran")
async def laporan_beban_pembayaran(request: Request, date_from: date = Query(...), date_to: date = Query(...), mode: str = Query("ringkasan"),
                                   bank_account_id: Optional[UUID] = Query(None)):
    """L3 (Accurate: Rincian Beban Pembayaran): pembayaran keluar dari rekening per akun beban (EXPENSE/COGS/OTHER_EXPENSE). Baca saja, jurnal efektif."""
    from ..services import kasbank_laporan_arus as KLA
    if mode not in ("ringkasan", "rincian") or date_to < date_from:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "mode: ringkasan|rincian; date_to tidak boleh sebelum date_from."})
    tid = get_user_context(request)["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(KLA.SQL_BEBAN, tid, bank_account_id, date_from, date_to, KLA.ARGS_SALDO_AWAL, KLA.TIPE_BEBAN)
    lap = KLA.susun_beban(mode, rows)
    lap["periode"] = {"date_from": str(date_from), "date_to": str(date_to)}
    return {"success": True, "data": lap}


@router.get("/laporan/beban-pembayaran/export")
async def laporan_beban_pembayaran_export(request: Request, date_from: date = Query(...), date_to: date = Query(...), mode: str = Query("ringkasan"),
                                          format: str = Query("xlsx"), bank_account_id: Optional[UUID] = Query(None)):
    from ..services import kasbank_laporan_arus as KLA
    from ..services.uang_presisi import presisi_tenant
    _cek_format(format)
    lap = (await laporan_beban_pembayaran(request, date_from, date_to, mode, bank_account_id))["data"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        presisi = await presisi_tenant(conn, get_user_context(request)["tenant_id"])
    kolom, baris, bawah = KLA.tabel_beban(lap, presisi)
    return await _ekspor_laporan(request, format, "beban-pembayaran", f"beban-pembayaran-{date_to}", kolom, baris, bawah)


@router.get("/laporan/arus-kas-per-akun")
async def laporan_arus_kas_per_akun(request: Request, date_from: date = Query(...), date_to: date = Query(...), bank_account_id: Optional[UUID] = Query(None)):
    """#14 (Accurate: Arus Kas per Akun): kas masuk/keluar per akun lawan (bebas kategori PSAK), jurnal efektif; baca saja."""
    from ..services import kasbank_laporan_arus as KLA
    if date_to < date_from:
        raise HTTPException(status_code=422, detail={"code": "PERIODE_TIDAK_SAH", "message": "date_to tidak boleh sebelum date_from.", "field": "date_to"})
    tid = get_user_context(request)["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        rows = await conn.fetch(KLA.SQL_PER_AKUN, tid, bank_account_id, date_from, date_to, KLA.ARGS_SALDO_AWAL)
    lap = KLA.susun_per_akun(rows)
    lap["periode"] = {"date_from": str(date_from), "date_to": str(date_to)}
    return {"success": True, "data": lap}


@router.get("/laporan/arus-kas-per-akun/export")
async def laporan_arus_kas_per_akun_export(request: Request, date_from: date = Query(...), date_to: date = Query(...), format: str = Query("xlsx"),
                                           bank_account_id: Optional[UUID] = Query(None)):
    from ..services import kasbank_laporan_arus as KLA
    from ..services.uang_presisi import presisi_tenant
    _cek_format(format)
    lap = (await laporan_arus_kas_per_akun(request, date_from, date_to, bank_account_id))["data"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        presisi = await presisi_tenant(conn, get_user_context(request)["tenant_id"])
    kolom, baris, bawah = KLA.tabel_per_akun(lap, presisi)
    return await _ekspor_laporan(request, format, "arus-kas-per-akun", f"arus-kas-per-akun-{date_to}", kolom, baris, bawah)


# =============================================================================


# =============================================================================
# CREATE MANUAL TRANSACTION (Uang Masuk / Uang Keluar)
# =============================================================================


@router.post("/{bank_account_id}/transactions/preview")
async def preview_manual_transaction(request: Request, bank_account_id: UUID, body: CreateManualTransactionRequest):
    """B8 pratinjau Uang Masuk/Keluar: penentu SAMA dengan POST /transactions (KAS_MINUS = tawarkan hitung fisik), READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KT.pratinjau(await get_pool(), tid, lambda c: KT.rencana_tx_manual(c, tid, bank_account_id, body, True),
                              body.model_dump(mode="json"))


@router.post("/{bank_account_id}/transactions")
async def create_manual_transaction(
    request: Request,
    bank_account_id: UUID,
    body: CreateManualTransactionRequest,
    response: Response = None,
):
    """
    Create manual bank transaction (Uang Masuk / Uang Keluar).

    BankSync Rule 1: journal (DRAFT→POSTED) + bank_transaction atomic in 1 DB transaction.
    Law 13: Advisory lock BANK_TX_MANUAL:{bank_account_id} acquired first.
    Law 20: DRAFT→POSTED pattern (triggers hash chain).
    Law 27: Bank CoA resolved from bank_accounts.coa_id.
    Law 29: Rejects RECEIVABLE/PAYABLE contra — route to correct module.
    BankSync Rule 10: origin_type = 'MANUAL'.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # B8 Law 14: X-Idempotency-Key opsional -> tap kedua = jawaban tersimpan, bukan jurnal kedua (lock != dedup)
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "BANK_TX_MANUAL",
                                                             bank_account_id, lambda: body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama

                # Law 13: Advisory lock — FIRST before any reads/writes
                await KT.kunci_tx_manual(conn, bank_account_id)

                # B8: penentu BERSAMA dengan /transactions/preview (services/kasbank_tulis); tulis = blok pertama dilempar
                _r = await KT.rencana_tx_manual(conn, ctx["tenant_id"], bank_account_id, body, pratinjau=False)
                # C6b (flag kasbank_persetujuan_v1 + workflow aktif 'bank_transaction' yang memuat nilai): TAHAN permintaan (payload), tanpa jurnal/bank_transactions
                from ..services import kasbank_persetujuan as KP
                _wf = await KP.butuh(conn, ctx["tenant_id"], _r.get("jumlah", body.amount), KP.TIPE_TX)
                if _wf is not None:
                    _ap = await KP.ajukan_tx(conn, ctx, bank_account_id, body, _r.get("jumlah", body.amount), _wf)
                    return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TX_MANUAL", {
                        "success": True,
                        "message": "Diajukan untuk persetujuan; jurnal dibuat setelah disetujui",
                        "data": {"id": _ap["pending_id"], "status": "menunggu_persetujuan", "direction": body.direction,
                                 "amount": _r.get("jumlah", body.amount), "transaction_date": body.transaction_date.isoformat(),
                                 "description": body.description, "approval": _ap},
                    }, uuid_module.UUID(_ap["pending_id"]))
                # BF-1c2: penulis hasil ekstraksi (services/kasbank_tulis.tulis_tx_manual) -- SQL dan urutannya sama dgn handler lama
                _t = await KT.tulis_tx_manual(conn, ctx, bank_account_id, body, _r)
                bank_txn_id, journal_id, journal_number = _t["bank_txn_id"], _t["journal_id"], _t["journal_number"]
                amount = _r.get("jumlah", body.amount)

                logger.info(
                    f"Manual transaction created: {bank_txn_id}, "
                    f"direction={body.direction}, amount={amount}, "
                    f"account={bank_account_id}"
                )

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TX_MANUAL", {
                    "success": True,
                    "data": {
                        "id": str(bank_txn_id),
                        "journal_id": str(journal_id),
                        "journal_number": journal_number,
                        "direction": body.direction,
                        "amount": amount,
                        "transaction_date": body.transaction_date.isoformat(),
                        "description": body.description,
                    },
                }, bank_txn_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating manual transaction: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=str(e))


# ── C6b: permintaan Uang Masuk/Keluar yang tertahan persetujuan (tabel bank_transaction_pending, V526) ──
# ── BUG-508 (flag kasbank_draf_v1): Uang Masuk/Keluar "Simpan sebagai Draf" — tanpa jurnal sampai diposting (services/kasbank_draf) ──
@router.post("/{bank_account_id}/drafts")
async def create_draft_transaction(request: Request, bank_account_id: UUID, body: CreateManualTransactionRequest, response: Response = None):
    from ..services import kasbank_draf as KD
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "BANK_TX_DRAFT",
                                                         bank_account_id, lambda: body.model_dump(mode="json"), response)
            if _lama is not None:
                return _lama
            d = await KD.simpan(conn, ctx, bank_account_id, body)
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TX_DRAFT", {"success": True, "data": d}, uuid_module.UUID(d["id"]))


@router.get("/{bank_account_id}/drafts")
async def list_draft_transactions(request: Request, bank_account_id: UUID, status: Optional[str] = None):
    from ..services import kasbank_draf as KD
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
        return {"success": True, "data": await KD.daftar(conn, ctx["tenant_id"], bank_account_id, status)}


@router.post("/{bank_account_id}/drafts/{draft_id}/post")
async def post_draft_transaction(request: Request, bank_account_id: UUID, draft_id: UUID):
    from ..services import kasbank_draf as KD
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            return {"success": True, "data": await KD.posting(conn, ctx, bank_account_id, draft_id)}


@router.delete("/{bank_account_id}/drafts/{draft_id}")
async def discard_draft_transaction(request: Request, bank_account_id: UUID, draft_id: UUID):
    from ..services import kasbank_draf as KD
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            return {"success": True, "data": await KD.buang(conn, ctx, bank_account_id, draft_id)}


@router.get("/{bank_account_id}/pending-transactions")
async def list_pending_transactions(request: Request, bank_account_id: UUID, status: Optional[str] = None):
    """Daftar permintaan tertahan rekening ini + status persetujuan terakhirnya (menunggu|diposting|dibuang)."""
    from ..services import kasbank_persetujuan as KP
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
        await AR.wajib(conn, ctx["tenant_id"], [bank_account_id])   # B5: daftar pengajuan ikut akses rekening (BUG-508 unit)
        rows = await conn.fetch(KP.SQL_TUNDA_DAFTAR, ctx["tenant_id"], bank_account_id, status)
    return {"success": True, "data": [
        {"id": str(r["id"]), "nomor": r["nomor"], "direction": r["direction"], "transaction_date": r["transaction_date"].isoformat(), "transaction_date_text": KTK.tgl(r["transaction_date"]),
         "amount": float(r["amount"]), "description": r["description"], "status": r["status"],
         "approval_status": r["approval_status"], "approval_level": r["current_level"],
         "approval_request_id": str(r["request_id"]) if r["request_id"] else None,
         "bank_transaction_id": str(r["bank_transaction_id"]) if r["bank_transaction_id"] else None,
         "created_at": r["created_at"].isoformat()} for r in rows]}


@router.post("/{bank_account_id}/pending-transactions/{pending_id}/post")
async def post_pending_transaction(request: Request, bank_account_id: UUID, pending_id: UUID):
    """Ulangi posting permintaan yang SUDAH disetujui penuh tetapi posting otomatisnya gagal pagar (kas minus, periode, kunci rekon)."""
    from ..services import kasbank_persetujuan as KP
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            t = await KP.posting_ulang_tx(conn, ctx, pending_id)
    return {"success": True, "data": {"bank_transaction_id": str(t["bank_txn_id"]), "journal_id": str(t["journal_id"]),
                                       "journal_number": t["journal_number"]}}


@router.delete("/{bank_account_id}/pending-transactions/{pending_id}")
async def discard_pending_transaction(request: Request, bank_account_id: UUID, pending_id: UUID):
    """Buang permintaan tertahan yang tidak sedang menunggu persetujuan (ditolak, atau disetujui tapi gagal posting)."""
    from ..services import kasbank_persetujuan as KP
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            return {"success": True, "data": await KP.buang_tx(conn, ctx, pending_id)}

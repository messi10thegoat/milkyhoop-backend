"""
Bank Transfers Router - Transfer Antar Bank

Endpoints for managing inter-bank transfers with optional transfer fees.

Flow:
1. Create draft transfer
2. Post to accounting (creates journal entry + 2 bank transactions)
3. Void if needed (creates reversal)

Endpoints:
- GET    /bank-transfers              - List transfers
- GET    /bank-transfers/summary      - Summary statistics
- GET    /bank-transfers/{id}         - Detail
- POST   /bank-transfers              - Create draft
- PATCH  /bank-transfers/{id}         - Update draft
- DELETE /bank-transfers/{id}         - Delete draft
- POST   /bank-transfers/{id}/post    - Post transfer
- POST   /bank-transfers/{id}/void    - Void with reversal
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from typing import Optional, Literal
from uuid import UUID
import logging
import asyncpg
from datetime import date
import uuid as uuid_module

from ..services import nomor_dokumen as NOMOR
from ..services import kasbank_teks_kontrak as KTK  # #4/#5/#7 teks tampil kontrak K&B
from ..services.bayar_keluar_rencana import Blok
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services import kasbank_daftar as KD
from ..services import teks_galat as tg
from ..services import kasbank_riwayat as KRW
from ..services import kasbank_tulis as KT
from ..services import nomor_jurnal as NJ
from ..services import idem_buat
from ..schemas.bank_transfers import (
    CreateBankTransferRequest,
    UpdateBankTransferRequest,
    VoidBankTransferRequest,
    BankTransferResponse,
    BankTransferDetailResponse,
    BankTransferListResponse,
    BankTransferSummaryResponse,
)
from ..services.role_resolver import AccountRole, resolve_account_id_by_role
from ..services.role_precondition import assert_required_roles_for_path

logger = logging.getLogger(__name__)
router = APIRouter()

# Connection pool

# V165 Pre-Fase 6 Kas & Bank: literal BANK_FEE_ACCOUNT = "5-20950" (non-existent
# code in any tenant — would crash on first transfer with fee) flipped to
# runtime role resolution. BANK_FEE -> 5-20850 Biaya Administrasi Bank (V165).
BANK_TRANSFERS_REQUIRED_ROLES = [
    AccountRole.BANK_FEE,
]

# Per-tenant precondition cache.
# FIX_ROLE_PRECOND_PER_TENANT (2026-06-16): scope the audit to the ACTING
# tenant so one misconfigured tenant cannot fail-loud-block posting for all.
_bank_transfers_precondition_checked_tenants: set = set()


async def _ensure_bank_transfers_role_preconditions(pool, tenant_id=None):
    """Run role-mapping precondition for the ACTING tenant on bank transfers.

    With tenant_id=None falls back to the legacy all-tenant audit.
    """
    if tenant_id is None:
        await assert_required_roles_for_path(
            pool, "bank_transfers", BANK_TRANSFERS_REQUIRED_ROLES
        )
        return
    if tenant_id in _bank_transfers_precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "bank_transfers", BANK_TRANSFERS_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _bank_transfers_precondition_checked_tenants.add(tenant_id)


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
# LIST BANK TRANSFERS
# =============================================================================


def _syarat_cari(search, idx: int) -> tuple:
    """?search= daftar DAN /summary: tiap kata cocok nomor transfer ATAU nama rekening asal/tujuan (EXISTS: hitung & Σ tanpa join ikut).
    -> (predikat atau "", parameter, idx berikut)."""
    kata = search.strip().split() if isinstance(search, str) else []
    syarat = [f"(bt.transfer_number ILIKE ${n} OR EXISTS (SELECT 1 FROM bank_accounts rc WHERE rc.tenant_id = bt.tenant_id "
              f"AND rc.id IN (bt.from_bank_id, bt.to_bank_id) AND rc.account_name ILIKE ${n}))" for n in range(idx, idx + len(kata))]
    return (f"({' AND '.join(syarat)})" if syarat else ""), [f"%{k}%" for k in kata], idx + len(kata)


@router.get("", response_model=BankTransferListResponse)
async def list_bank_transfers(
    request: Request,
    status: Optional[Literal["all", "draft", "posted", "void"]] = Query("all"),
    from_bank_id: Optional[str] = Query(None),
    to_bank_id: Optional[str] = Query(None),
    search: Optional[str] = Query(None, description="Search by transfer number"),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    sort_by: Literal[
        "transfer_date", "transfer_number", "amount", "created_at"
    ] = Query("created_at"),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    aksi: Optional[Literal["draf", "bulan_ini"]] = Query(None, description="Kunci standar SO (services/kasbank_daftar)"),
    with_totals: bool = Query(False, description="sum_total/sum_biaya baris terfilter tanpa void"),
):
    """List bank transfers with filters and pagination (+ ?aksi=, with_totals, position_text/aksi/documents per baris)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Build query conditions
            conditions = ["bt.tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if status and status != "all":
                conditions.append(f"bt.status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if from_bank_id:
                conditions.append(f"bt.from_bank_id = ${param_idx}")
                params.append(UUID(from_bank_id))
                param_idx += 1

            if to_bank_id:
                conditions.append(f"bt.to_bank_id = ${param_idx}")
                params.append(UUID(to_bank_id))
                param_idx += 1

            cari, par_cari, param_idx = _syarat_cari(search, param_idx)
            if cari:
                conditions.append(cari)
                params.extend(par_cari)

            if date_from:
                conditions.append(f"bt.transfer_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                conditions.append(f"bt.transfer_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            if aksi in KD.SEMUA_KUNCI_TRANSFER:
                predikat = KD.sql_aksi_transfer(aksi, f"${param_idx}")
                conditions.append(predikat)
                if f"${param_idx}" in predikat:  # hanya kunci bertanggal (bulan_ini) yang memakai placeholder tanggal bisnis
                    params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
                    param_idx += 1

            where_clause = " AND ".join(conditions)

            # Sort
            valid_sorts = {
                "transfer_date": "bt.transfer_date",
                "transfer_number": "bt.transfer_number",
                "amount": "bt.amount",
                "created_at": "bt.created_at",
            }
            sort_field = valid_sorts.get(sort_by, "bt.created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"

            # Count total
            count_query = f"SELECT COUNT(*) FROM bank_transfers bt WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            jumlah = {}
            if with_totals is True:  # Query() default = objek truthy saat dipanggil langsung -> `is True`
                r = await conn.fetchrow(f"SELECT COALESCE(SUM(bt.amount), 0) AS s, COALESCE(SUM(bt.fee_amount), 0) AS f "
                                        f"FROM bank_transfers bt WHERE {where_clause} AND bt.status <> 'void'", *params)
                jumlah = {"sum_total": KD.rp(r["s"]), "sum_biaya": KD.rp(r["f"]), "sum_total_text": tg.rp(r["s"]), "sum_biaya_text": tg.rp(r["f"])}

            # Unit 1 BE4: kolom V538 hanya disentuh bila flag nyala (flag mati = SQL & respons sama persis)
            _flag_biaya = await KT.biaya_transfer_aktif(conn, ctx["tenant_id"])
            # Get items with bank info
            query = f"""
                SELECT {'bt.dibebankan_ke, ' if _flag_biaya else ''}bt.id, bt.transfer_number, bt.from_bank_id, bt.to_bank_id,
                       bt.amount, bt.fee_amount, bt.total_amount,
                       bt.transfer_date, bt.status, bt.ref_no, bt.created_at, bt.journal_id,
                       fb.account_name as from_bank_name,
                       tb.account_name as to_bank_name
                FROM bank_transfers bt
                LEFT JOIN bank_accounts fb ON bt.from_bank_id = fb.id
                LEFT JOIN bank_accounts tb ON bt.to_bank_id = tb.id
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = [
                {
                    "id": str(row["id"]),
                    "transfer_number": row["transfer_number"],
                    "from_bank_id": str(row["from_bank_id"]),
                    "from_bank_name": row["from_bank_name"],
                    "to_bank_id": str(row["to_bank_id"]),
                    "to_bank_name": row["to_bank_name"],
                    "amount": row["amount"],
                    "fee_amount": row["fee_amount"] or 0,
                    "total_amount": row["total_amount"],
                    "transfer_date": row["transfer_date"].isoformat(),
                    "transfer_date_text": KTK.tgl(row["transfer_date"]),  # #7
                    "status": row["status"],
                    "ref_no": row["ref_no"],
                    "created_at": row["created_at"].isoformat(),
                    "position_text": KD.position_text_transfer(row["status"], row["from_bank_name"], row["to_bank_name"]),
                    **KD.teks_baris_transfer(row["status"], row["amount"], row["fee_amount"], row["total_amount"], row["from_bank_name"], row["to_bank_name"]),
                    **(KD.teks_dibebankan(row["dibebankan_ke"]) if _flag_biaya else {}),
                    "aksi": (KD.aksi_semua_transfer(row["status"]) or [None])[0],
                    "aksi_semua": KD.aksi_semua_transfer(row["status"]),
                    "documents": KD.documents_baris_transfer(row["status"], row["journal_id"]),
                    "doc_count": len(KD.documents_baris_transfer(row["status"], row["journal_id"])),
                }
                for row in rows
            ]

            return {"items": items, "total": total, "has_more": (skip + limit) < total, **jumlah}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing bank transfers: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list bank transfers")


# =============================================================================
# SUMMARY
# =============================================================================


@router.get("/summary", response_model=BankTransferSummaryResponse)
async def get_bank_transfers_summary(request: Request, search: Optional[str] = Query(None)):
    """Get summary statistics for bank transfers. + {k}_count/_value standar SO = predikat SAMA dgn ?aksi= daftar (kasbank_daftar)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            query = """
                SELECT
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE status = 'draft') as draft_count,
                    COUNT(*) FILTER (WHERE status = 'posted') as posted_count,
                    COUNT(*) FILTER (WHERE status = 'void') as void_count,
                    COALESCE(SUM(amount) FILTER (WHERE status = 'posted'), 0) as total_transferred,
                    COALESCE(SUM(fee_amount) FILTER (WHERE status = 'posted'), 0) as total_fees
                FROM bank_transfers
                WHERE tenant_id = $1
            """
            row = await conn.fetchrow(query, ctx["tenant_id"])
            cari, par_cari, _ = _syarat_cari(search, 3)  # predikat cari SAMA dgn daftar
            cari = f" AND {cari}" if cari else ""
            k_aksi = await conn.fetchrow(
                "SELECT " + ", ".join(
                    f"COUNT(*) FILTER (WHERE {KD.sql_aksi_transfer(k, '$2')}) AS {k}_count, "
                    f"COALESCE(SUM(bt.amount) FILTER (WHERE {KD.sql_aksi_transfer(k, '$2')}), 0) AS {k}_value"
                    for k in KD.SEMUA_KUNCI_TRANSFER)
                + f" FROM bank_transfers bt WHERE bt.tenant_id = $1{cari}",
                ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]), *par_cari)

            return {
                "success": True,
                "data": {
                    "total": row["total"] or 0,
                    "draft_count": row["draft_count"] or 0,
                    "posted_count": row["posted_count"] or 0,
                    "void_count": row["void_count"] or 0,
                    "total_transferred": int(row["total_transferred"] or 0),
                    "total_fees": int(row["total_fees"] or 0),
                    "total_transferred_text": tg.rp(row["total_transferred"] or 0),
                    "total_fees_text": tg.rp(row["total_fees"] or 0),
                    **{f"{k}_value_text": tg.rp(k_aksi[f"{k}_value"]) for k in KD.SEMUA_KUNCI_TRANSFER},
                    **{f"{k}_count": int(k_aksi[f"{k}_count"]) for k in KD.SEMUA_KUNCI_TRANSFER},
                    **{f"{k}_value": KD.rp(k_aksi[f"{k}_value"]) for k in KD.SEMUA_KUNCI_TRANSFER},
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bank transfers summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get summary")


# =============================================================================
# GET BANK TRANSFER DETAIL
# =============================================================================


@router.get("/{transfer_id}", response_model=BankTransferDetailResponse)
async def get_bank_transfer(request: Request, transfer_id: UUID):
    """Get detailed information for a bank transfer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Get transfer with bank info
            query = """
                SELECT bt.*,
                       fb.account_name as from_account_name, fb.account_number as from_account_number,
                       fb.bank_name as from_bank_name,
                       (SELECT COALESCE(SUM(jl.debit)-SUM(jl.credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=fb.coa_id AND je.status='POSTED' AND je.tenant_id=bt.tenant_id) as from_balance,
                       tb.account_name as to_account_name, tb.account_number as to_account_number,
                       tb.bank_name as to_bank_name,
                       (SELECT COALESCE(SUM(jl.debit)-SUM(jl.credit),0) FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id WHERE jl.account_id=tb.coa_id AND je.status='POSTED' AND je.tenant_id=bt.tenant_id) as to_balance,
                       fa.account_code as fee_account_code, fa.name as fee_account_name,
                       je.journal_number
                FROM bank_transfers bt
                LEFT JOIN bank_accounts fb ON bt.from_bank_id = fb.id
                LEFT JOIN bank_accounts tb ON bt.to_bank_id = tb.id
                LEFT JOIN chart_of_accounts fa ON bt.fee_account_id = fa.id
                LEFT JOIN journal_entries je ON bt.journal_id = je.id
                WHERE bt.id = $1 AND bt.tenant_id = $2
            """
            row = await conn.fetchrow(query, transfer_id, ctx["tenant_id"])

            if not row:
                raise HTTPException(status_code=404, detail="Bank transfer not found")

            return {
                "success": True,
                "data": {
                    "id": str(row["id"]),
                    "transfer_number": row["transfer_number"],
                    "from_bank": {
                        "id": str(row["from_bank_id"]),
                        "account_name": row["from_account_name"],
                        "account_number": row["from_account_number"],
                        "bank_name": row["from_bank_name"],
                        "current_balance": row["from_balance"] or 0,
                        "current_balance_text": tg.rp(row["from_balance"] or 0),
                    },
                    "to_bank": {
                        "id": str(row["to_bank_id"]),
                        "account_name": row["to_account_name"],
                        "account_number": row["to_account_number"],
                        "bank_name": row["to_bank_name"],
                        "current_balance": row["to_balance"] or 0,
                        "current_balance_text": tg.rp(row["to_balance"] or 0),
                    },
                    "amount": row["amount"],
                    "fee_amount": row["fee_amount"] or 0,
                    "total_amount": row["total_amount"],
                    "dibebankan_ke": row.get("dibebankan_ke") or "pengirim",  # V538 (NULL/kolom belum ada = transfer lama = pengirim)
                    "fee_account_id": str(row["fee_account_id"])
                    if row["fee_account_id"]
                    else None,
                    "fee_account_code": row["fee_account_code"],
                    "fee_account_name": row["fee_account_name"],
                    "status": row["status"],
                    "transfer_date": row["transfer_date"].isoformat(),
                    "transfer_date_text": KTK.tgl(row["transfer_date"]),  # #7
                    "ref_no": row["ref_no"],
                    "notes": row["notes"],
                    "journal_id": str(row["journal_id"]) if row["journal_id"] else None,
                    "journal_number": row["journal_number"],
                    "from_transaction_id": str(row["from_transaction_id"])
                    if row["from_transaction_id"]
                    else None,
                    "to_transaction_id": str(row["to_transaction_id"])
                    if row["to_transaction_id"]
                    else None,
                    "posted_at": row["posted_at"].isoformat()
                    if row["posted_at"]
                    else None,
                    "posted_by": str(row["posted_by"]) if row["posted_by"] else None,
                    "voided_at": row["voided_at"].isoformat()
                    if row["voided_at"]
                    else None,
                    "voided_reason": row["voided_reason"],
                    "created_at": row["created_at"].isoformat(),
                    "updated_at": row["updated_at"].isoformat(),
                    "created_by": str(row["created_by"]) if row["created_by"] else None,
                    "position_text": KD.position_text_transfer(row["status"], row["from_account_name"], row["to_account_name"]),
                    "aksi_tersedia": await KD.aksi_tersedia_transfer(conn, ctx["tenant_id"], row),
                    # A11 BE4: teks uang/label dari SERVER (angka PERSIS kolom yang sama dgn medan numerik; biaya 0/null = "Rp 0")
                    "amount_text": tg.rp(row["amount"] or 0),
                    "fee_amount_text": tg.rp(row["fee_amount"] or 0),
                    "total_amount_text": tg.rp(row["total_amount"] or 0),
                    "status_text": KD.STATUS_TEKS_TRANSFER.get(row["status"], row["status"]),
                    "dibebankan_teks": KD.teks_dibebankan(row.get("dibebankan_ke"))["dibebankan_teks"],
                    "rute_text": f"{row['from_account_name'] or '—'} → {row['to_account_name'] or '—'}",
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting bank transfer {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get bank transfer")


# =============================================================================
# CREATE BANK TRANSFER
# =============================================================================


@router.post("/preview")
async def preview_create_bank_transfer(request: Request, body: CreateBankTransferRequest):
    """B8 pratinjau transfer: penentu SAMA dengan POST /bank-transfers (+posting bila auto_post), READ ONLY (nol tulisan)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KT.pratinjau(await get_pool(), tid, lambda c: KT.rencana_buat_transfer(c, tid, body, True), body.model_dump(mode="json"))


@router.post("", response_model=BankTransferResponse, status_code=201)
async def create_bank_transfer(request: Request, body: CreateBankTransferRequest, response: Response = None):
    """
    Create a new bank transfer (draft).

    If auto_post=True, immediately posts to accounting.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # B8 Law 14: X-Idempotency-Key opsional (tap kedua = transfer yang SAMA, bukan transfer kedua)
                _kp, _sd, _lama = await idem_buat.mulai(conn, ctx, idem_buat.kunci_dari(request), "BANK_TRANSFER_CREATE", body,
                                                        "bank_transfers", "transfer", response)
                if _lama is not None:
                    return _lama

                # B8: penentu BERSAMA dengan /bank-transfers/preview (asal/tujuan; + posting bila auto_post)
                await KT.rencana_buat_transfer(conn, ctx["tenant_id"], body, pratinjau=False)

                # BF-1c3: inti hasil ekstraksi (buat_transfer_core) -- nomor, INSERT draf, posting bila auto_post; SQL sama dgn handler lama
                from ..services import kasbank_persetujuan as KP  # C6a: di atas ambang workflow -> draf + pengajuan (tanpa posting)
                _wf = await KP.butuh(conn, ctx["tenant_id"], body.amount) if body.auto_post else None
                _t = await buat_transfer_core(conn, ctx, body.model_copy(update={"auto_post": False}) if _wf else body)
                transfer_id, transfer_number = _t["transfer_id"], _t["transfer_number"]

                logger.info(
                    f"Bank transfer created: {transfer_id}, number={transfer_number}"
                )

                result = {
                    "success": True,
                    "message": "Bank transfer created successfully",
                    "data": {
                        "id": str(transfer_id),
                        "transfer_number": transfer_number,
                        "status": "draft",
                    },
                }

                if _wf:
                    result["data"]["approval"] = await KP.ajukan(conn, ctx, transfer_id, transfer_number, body.amount, _wf)
                    result["message"] = "Bank transfer created and submitted for approval"
                # Auto-post if requested
                elif body.auto_post:
                    result["data"].update(_t["post"])
                    result["data"]["status"] = "posted"
                    result["message"] = "Bank transfer created and posted"

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TRANSFER_CREATE", result, transfer_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating bank transfer: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create bank transfer")


# =============================================================================
# UPDATE BANK TRANSFER
# =============================================================================


@router.post("/{transfer_id}/submit-approval")
async def submit_bank_transfer_approval(request: Request, transfer_id: UUID):
    """C6a: ajukan persetujuan utk transfer DRAF yang melewati ambang workflow (flag kasbank_persetujuan_v1)."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                from ..services import kasbank_persetujuan as KP
                t = await conn.fetchrow(
                    "SELECT id, transfer_number, amount, status FROM bank_transfers WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                    transfer_id, ctx["tenant_id"])
                if not t:
                    raise HTTPException(status_code=404, detail="Transfer tidak ditemukan di usaha ini.")
                if t["status"] != "draft":
                    raise HTTPException(status_code=400, detail={"code": "TRANSFER_BUKAN_DRAF", "message": f"Transfer berstatus '{t['status']}' tidak bisa diajukan."})
                wf = await KP.butuh(conn, ctx["tenant_id"], t["amount"])
                if wf is None:
                    KP._tolak("TIDAK_PERLU_PERSETUJUAN", 400)
                return {"success": True, "message": "Pengajuan persetujuan dibuat",
                        "data": {"id": str(transfer_id), "status": "draft",
                                 "approval": await KP.ajukan(conn, ctx, transfer_id, t["transfer_number"], t["amount"], wf)}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error submitting bank transfer approval {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to submit approval")


@router.patch("/{transfer_id}", response_model=BankTransferResponse)
async def update_bank_transfer(
    request: Request, transfer_id: UUID, body: UpdateBankTransferRequest
):
    """Update a draft bank transfer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Get existing transfer
                bt = await conn.fetchrow(
                    """
                    SELECT * FROM bank_transfers
                    WHERE id = $1 AND tenant_id = $2
                """,
                    transfer_id,
                    ctx["tenant_id"],
                )

                if not bt:
                    raise HTTPException(
                        status_code=404, detail="Bank transfer not found"
                    )

                if bt["status"] != "draft":
                    raise HTTPException(
                        status_code=400, detail="Only draft transfers can be updated"
                    )
                if bt.get("dibebankan_ke") == "tujuan" and (body.amount is not None or body.fee_amount is not None):
                    # amount tersimpan = NETO (jumlah - biaya); mengubah salah satu tanpa penentu akan menggeser jurnal. Hapus draf lalu buat ulang.
                    raise HTTPException(
                        status_code=400, detail="Draf dibebankan ke tujuan: jumlah/biaya tidak bisa diubah, hapus draf dan buat ulang"
                    )

                # Build update
                updates = []
                params = []
                param_idx = 1

                if body.from_bank_id is not None:
                    # Validate bank
                    exists = await conn.fetchval(
                        """
                        SELECT id FROM bank_accounts
                        WHERE id = $1 AND tenant_id = $2 AND is_active = true
                    """,
                        UUID(body.from_bank_id),
                        ctx["tenant_id"],
                    )
                    if not exists:
                        raise HTTPException(
                            status_code=400,
                            detail="Source bank account not found or inactive",
                        )
                    updates.append(f"from_bank_id = ${param_idx}")
                    params.append(UUID(body.from_bank_id))
                    param_idx += 1

                if body.to_bank_id is not None:
                    exists = await conn.fetchval(
                        """
                        SELECT id FROM bank_accounts
                        WHERE id = $1 AND tenant_id = $2 AND is_active = true
                    """,
                        UUID(body.to_bank_id),
                        ctx["tenant_id"],
                    )
                    if not exists:
                        raise HTTPException(
                            status_code=400,
                            detail="Destination bank account not found or inactive",
                        )
                    updates.append(f"to_bank_id = ${param_idx}")
                    params.append(UUID(body.to_bank_id))
                    param_idx += 1

                if body.amount is not None:
                    updates.append(f"amount = ${param_idx}")
                    params.append(body.amount)
                    param_idx += 1

                if body.fee_amount is not None:
                    updates.append(f"fee_amount = ${param_idx}")
                    params.append(body.fee_amount)
                    param_idx += 1

                if body.transfer_date is not None:
                    updates.append(f"transfer_date = ${param_idx}")
                    params.append(body.transfer_date)
                    param_idx += 1

                if body.ref_no is not None:
                    updates.append(f"ref_no = ${param_idx}")
                    params.append(body.ref_no)
                    param_idx += 1

                if body.notes is not None:
                    updates.append(f"notes = ${param_idx}")
                    params.append(body.notes)
                    param_idx += 1

                if not updates:
                    return {
                        "success": True,
                        "message": "No changes provided",
                        "data": {"id": str(transfer_id)},
                    }

                # Recalculate total_amount
                new_amount = body.amount if body.amount is not None else bt["amount"]
                new_fee = (
                    body.fee_amount
                    if body.fee_amount is not None
                    else (bt["fee_amount"] or 0)
                )
                updates.append(f"total_amount = ${param_idx}")
                params.append(new_amount + new_fee)
                param_idx += 1

                updates.append("updated_at = NOW()")
                params.extend([transfer_id, ctx["tenant_id"]])

                query = f"""
                    UPDATE bank_transfers
                    SET {", ".join(updates)}
                    WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                """
                await conn.execute(query, *params)

                logger.info(f"Bank transfer updated: {transfer_id}")

                return {
                    "success": True,
                    "message": "Bank transfer updated successfully",
                    "data": {"id": str(transfer_id)},
                }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating bank transfer {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update bank transfer")


# =============================================================================
# DELETE BANK TRANSFER
# =============================================================================


@router.delete("/{transfer_id}", response_model=BankTransferResponse)
async def delete_bank_transfer(request: Request, transfer_id: UUID):
    """Delete a draft bank transfer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            bt = await conn.fetchrow(
                """
                SELECT id, transfer_number, status FROM bank_transfers
                WHERE id = $1 AND tenant_id = $2
            """,
                transfer_id,
                ctx["tenant_id"],
            )

            if not bt:
                raise HTTPException(status_code=404, detail="Bank transfer not found")

            if bt["status"] != "draft":
                raise HTTPException(
                    status_code=400,
                    detail="Only draft transfers can be deleted. Use void for posted.",
                )

            await conn.execute("DELETE FROM bank_transfers WHERE id = $1", transfer_id)

            logger.info(f"Bank transfer deleted: {transfer_id}")

            return {
                "success": True,
                "message": "Bank transfer deleted",
                "data": {
                    "id": str(transfer_id),
                    "transfer_number": bt["transfer_number"],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting bank transfer {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete bank transfer")


# =============================================================================
# POST BANK TRANSFER
# =============================================================================


async def _post_transfer(conn, ctx: dict, transfer_id: UUID) -> dict:
    """Internal function to post a transfer. Returns journal info."""
    # Law 13: Advisory lock for transfer posting
    await conn.fetchval(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"BANK_TRANSFER_CREATE:{transfer_id}",
    )

    from ..services import kasbank_persetujuan as KP  # C6a: pagar persetujuan di SATU pintu posting (create+auto_post, /post, bankfeed)
    await KP.pagar_posting(conn, ctx["tenant_id"], transfer_id, await conn.fetchval(
        "SELECT amount FROM bank_transfers WHERE id = $1 AND tenant_id = $2", transfer_id, ctx["tenant_id"]))

    # Lock source bank account row to prevent TOCTOU race condition
    from_bank_id = await conn.fetchval(
        """
        SELECT from_bank_id FROM bank_transfers
        WHERE id = $1 AND tenant_id = $2
    """,
        transfer_id,
        ctx["tenant_id"],
    )
    if from_bank_id:
        await conn.fetchrow(
            "SELECT id FROM bank_accounts WHERE id = $1 FOR UPDATE", from_bank_id
        )

    # B8: baris + penentu posting BERSAMA dengan /{id}/post/preview (services/kasbank_tulis)
    bt = await conn.fetchrow(KT.SQL_TRANSFER_POSTING, transfer_id, ctx["tenant_id"])
    if not bt:
        raise HTTPException(status_code=404, detail="Bank transfer not found")
    _r = await KT.rencana_posting_transfer(conn, ctx["tenant_id"], bt, KT.Blok(False))
    fee_account_id = str(_r["akun_biaya"]) if _r["akun_biaya"] else None

    # Create journal entry
    journal_id = uuid_module.uuid4()
    trace_id = uuid_module.uuid4()
    # BUG-083: dulu f"TRF-{transfer_number}" -> TRF-TRF-2611-0002. Pola ND/NK/PK: jurnal bernomor dokumennya (cadangan seri TRFJ).
    journal_number = await NJ.nomor_jurnal_dokumen(conn, ctx["tenant_id"], bt["transfer_number"], "TRFJ")

    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id, trace_id,
            status, total_debit, total_credit, created_by
        ) VALUES ($1, $2, $3, $4, $5, 'BANK_TRANSFER', $6, $7, 'DRAFT', $8, $8, $9)
    """,
        journal_id,
        ctx["tenant_id"],
        journal_number,
        bt["transfer_date"],
        f"Transfer {bt['transfer_number']} - {bt['from_name']} ke {bt['to_name']}",
        transfer_id,
        str(trace_id),
        bt["total_amount"],
        ctx["user_id"],
    )

    # Baris jurnal dari penentu (== pratinjau): Dr tujuan, Dr biaya transfer bila ada, Cr asal
    for _n, (_akun, _debit, _kredit, _memo) in enumerate(_r["baris"], 1):
        await conn.execute(
            "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
            uuid_module.uuid4(), journal_id, _n, _akun, _debit, _kredit, _memo,
        )

    # Law 20: DRAFT->POSTED for hash chain
    await conn.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
        journal_id,
    )

    # Create bank transactions
    # Source bank (outgoing)
    from_new_balance = bt["from_balance"] - bt["total_amount"]
    from_tx_id = uuid_module.uuid4()

    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, reference_type, reference_id, reference_number,
            description, payee_payer, journal_id, created_by
        ) VALUES ($1, $2, $3, $4, 'transfer_out', $5, $6, 'transfer', $7, $8, $9, $10, $11, $12)
    """,
        from_tx_id,
        ctx["tenant_id"],
        bt["from_bank_id"],
        bt["transfer_date"],
        -bt["total_amount"],  # Negative for outgoing
        from_new_balance,
        transfer_id,
        bt["transfer_number"],
        KT.keterangan_transfer(bt, "keluar"),
        bt["to_name"],
        journal_id,
        ctx["user_id"],
    )

    # Destination bank (incoming)
    to_balance = await conn.fetchval(
        """SELECT COALESCE(SUM(jl.debit)-SUM(jl.credit),0)
        FROM journal_lines jl
        JOIN journal_entries je ON je.id=jl.journal_id
        WHERE jl.account_id=(SELECT coa_id FROM bank_accounts WHERE id=$1)
        AND je.status='POSTED'""",
        bt["to_bank_id"],
    )
    to_new_balance = (to_balance or 0) + bt["amount"]
    to_tx_id = uuid_module.uuid4()

    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, reference_type, reference_id, reference_number,
            description, payee_payer, journal_id, created_by
        ) VALUES ($1, $2, $3, $4, 'transfer_in', $5, $6, 'transfer', $7, $8, $9, $10, $11, $12)
    """,
        to_tx_id,
        ctx["tenant_id"],
        bt["to_bank_id"],
        bt["transfer_date"],
        bt["amount"],  # Positive for incoming (no fee)
        to_new_balance,
        transfer_id,
        bt["transfer_number"],
        KT.keterangan_transfer(bt, "masuk"),
        bt["from_name"],
        journal_id,
        ctx["user_id"],
    )

    # Update transfer status
    await conn.execute(
        """
        UPDATE bank_transfers
        SET status = 'posted', journal_id = $2, fee_account_id = $3,
            from_transaction_id = $4, to_transaction_id = $5,
            posted_at = NOW(), posted_by = $6, updated_at = NOW()
        WHERE id = $1
    """,
        transfer_id,
        journal_id,
        fee_account_id,
        from_tx_id,
        to_tx_id,
        ctx["user_id"],
    )

    logger.info(f"Bank transfer posted: {transfer_id}, journal={journal_id}")

    return {
        "journal_id": str(journal_id),
        "journal_number": journal_number,
        "from_transaction_id": str(from_tx_id),
        "to_transaction_id": str(to_tx_id),
    }


@router.post("/{transfer_id}/post/preview")
async def preview_post_bank_transfer(request: Request, transfer_id: UUID):
    """B8 pratinjau posting transfer: baris + penentu SAMA dengan /{id}/post, READ ONLY."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KT.pratinjau(await get_pool(), tid, lambda c: KT.rencana_posting_transfer_id(c, tid, transfer_id), {"transfer_id": str(transfer_id)})


@router.post("/{transfer_id}/post", response_model=BankTransferResponse)
async def post_bank_transfer(request: Request, transfer_id: UUID, response: Response = None):
    """
    Post bank transfer to accounting.

    Creates journal entry:
    - Dr. Bank Tujuan (destination coa)       amount
    - Dr. Biaya Transfer (if fee > 0)         fee_amount
    - Cr. Bank Asal (source coa)              total_amount

    Also creates bank_transactions for both accounts.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_bank_transfers_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # B8 Law 14: X-Idempotency-Key opsional
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "BANK_TRANSFER_POST",
                                                             transfer_id, {}, response)
                if _lama is not None:
                    return _lama
                result = await _post_transfer(conn, ctx, transfer_id)

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TRANSFER_POST", {
                    "success": True,
                    "message": "Bank transfer posted to accounting",
                    "data": {"id": str(transfer_id), "status": "posted", **result},
                }, transfer_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting bank transfer {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to post bank transfer")


# =============================================================================
# VOID BANK TRANSFER
# =============================================================================


@router.post("/{transfer_id}/void/preview")
async def preview_void_bank_transfer(request: Request, transfer_id: UUID, body: VoidBankTransferRequest):
    """Kas&Bank standar SO: pratinjau batal transfer -- penentu SAMA dengan /{id}/void (KT.rencana_void_transfer), READ ONLY.
    Draf -> catatan "akan dihapus"; posted -> jurnal pembalik + saldo asal/tujuan (minus = isyarat K3, bukan blok)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    return await KT.pratinjau(await get_pool(), tid, lambda c: KT.rencana_void_transfer(c, tid, transfer_id, body.reason, Blok(True)),
                              body.model_dump(mode="json"))


@router.post("/{transfer_id}/void", response_model=BankTransferResponse)
async def void_bank_transfer(
    request: Request, transfer_id: UUID, body: VoidBankTransferRequest, response: Response = None
):
    """
    Void a posted bank transfer (draf -> dihapus).

    Penentu BERSAMA dengan /{id}/void/preview (KT.rencana_void_transfer): rekonsiliasi, sudah batal, periode tanggal transfer +
    hari ini (403 PERIODE_TERTUTUP seperti jalur lain; dulu 400), saldo dibaca bersaring tenant; galat BERKODE.
    Creates reversal journal entry and reversal bank transactions. X-Idempotency-Key opsional (BANK_TRANSFER_VOID).
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 13: Advisory lock for transfer void
                await kunci_void_transfer(conn, transfer_id)
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "BANK_TRANSFER_VOID", transfer_id,
                                                             {"reason": body.reason}, response)
                if _lama is not None:
                    return _lama
                r = await KT.rencana_void_transfer(conn, ctx["tenant_id"], transfer_id, body.reason, Blok(False), kunci=True)
                bt = r["t"]

                if r["hapus_draf"]:
                    # Just delete draft
                    await conn.execute(
                        "DELETE FROM bank_transfers WHERE id = $1 AND tenant_id = $2", transfer_id, ctx["tenant_id"]
                    )
                    return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TRANSFER_VOID", {
                        "success": True,
                        "message": "Draft transfer deleted",
                        "data": {"id": str(transfer_id)},
                    }, transfer_id)

                # BF-1c3: inti hasil ekstraksi (void_transfer_core)
                _v = await void_transfer_core(conn, ctx, transfer_id, body.reason, r)
                reversal_journal_id = _v["reversal_journal_id"]

                logger.info(f"Bank transfer voided: {transfer_id}")

                return await idem_buat.simpan(conn, ctx, _kp, _sd, "BANK_TRANSFER_VOID", {
                    "success": True,
                    "message": "Bank transfer voided successfully",
                    "data": {
                        "id": str(transfer_id),
                        "status": "void",
                        "reversal_journal_id": str(reversal_journal_id),
                    },
                }, transfer_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding bank transfer {transfer_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to void bank transfer")


async def buat_transfer_core(conn, ctx: dict, body) -> dict:
    """INTI buat transfer (BF-1c3, hasil ekstraksi dari handler; SQL dan urutan sama): nomor -> INSERT draf -> posting bila auto_post. Di transaksi PEMANGGIL;
    penentu (KT.rencana_buat_transfer) dan idempotency milik pemanggil. -> {transfer_id, transfer_number, post (hasil _post_transfer | None)}."""
    # Unit 1 BE4: SATU penentu angka (flag kasbank_biaya_transfer_v1; field kosong = rumus lama persis)
    _h = await KT.hitung_transfer(conn, ctx["tenant_id"], body, KT.Blok(False))
    total_amount = _h["total_amount"]

    # Generate transfer number
    transfer_number = await NOMOR.nomor_otomatis(
        conn, ctx["tenant_id"], "SELECT generate_bank_transfer_number($1, 'TRF')", NOMOR.medan(body, "transfer_date")
    )

    # Create transfer
    transfer_id = uuid_module.uuid4()

    await conn.execute(
        """
        INSERT INTO bank_transfers (
            id, tenant_id, transfer_number, from_bank_id, to_bank_id,
            amount, fee_amount, total_amount, transfer_date,
            ref_no, notes, status, created_by
        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'draft', $12)
    """,
        transfer_id,
        ctx["tenant_id"],
        transfer_number,
        UUID(body.from_bank_id),
        UUID(body.to_bank_id),
        _h["amount"],
        _h["fee_amount"],
        total_amount,
        body.transfer_date,
        body.ref_no,
        body.notes,
        ctx["user_id"],
    )
    if _h["dibebankan_ke"] is not None:  # kolom V538 hanya disentuh bila flag nyala + diisi (flag mati: tanpa ketergantungan migrasi)
        await conn.execute("UPDATE bank_transfers SET dibebankan_ke = $2, fee_account_id = $3 WHERE id = $1", transfer_id, _h["dibebankan_ke"], _h["fee_account_id"])
    post = await _post_transfer(conn, ctx, transfer_id) if body.auto_post else None
    return {"transfer_id": transfer_id, "transfer_number": transfer_number, "post": post}


async def kunci_void_transfer(conn, transfer_id) -> None:
    """Law 13: kunci advisory per transfer untuk void, PERTAMA (sama dengan handler void lama)."""
    await conn.fetchval("SELECT pg_advisory_xact_lock(hashtext($1))", f"BANK_TRANSFER_VOID:{transfer_id}")


async def void_transfer_core(conn, ctx: dict, transfer_id, reason, r: dict) -> dict:
    """INTI void transfer (BF-1c3, hasil ekstraksi; SQL dan urutan sama dgn handler lama): jurnal PEMBALIK (DRAFT -> baris dari penentu -> POSTED), asli ditandai
    reversed_by_id (Law 2), dua bank_transactions pembalik, baris asli VOIDED, status transfer void. `r` = KT.rencana_void_transfer (bukan draf). -> {reversal_journal_id}."""
    bt = r["t"]
    # Create reversal journal
    reversal_journal_id = uuid_module.uuid4()
    reversal_number = f"RV-{bt['transfer_number']}"
    hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id, reversal_of_id,
            status, total_debit, total_credit, created_by
        ) VALUES ($1, $2, $3, $9, $4, 'BANK_TRANSFER', $5, $6, 'DRAFT', $7, $7, $8)
    """,
        reversal_journal_id,
        ctx["tenant_id"],
        reversal_number,
        f"Void Transfer {bt['transfer_number']} - {reason}",
        transfer_id,
        bt["journal_id"],
        bt["total_amount"],
        ctx["user_id"],
        hari_ini,  # t10-tanggal-bisnis
    )

    # Baris pembalik dari penentu (== pratinjau): debit/kredit ditukar
    for idx, (_akun, _debit, _kredit, _memo) in enumerate(r["baris"], 1):
        await conn.execute(
            """
            INSERT INTO journal_lines (
                id, journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, $4, $5, $6, $7)
        """,
            uuid_module.uuid4(), reversal_journal_id, idx, _akun, _debit, _kredit, _memo,
        )

    # Law 20: DRAFT->POSTED for hash chain
    await conn.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
        reversal_journal_id,
    )

    # Mark original journal as reversed
    await conn.execute(
        """
        UPDATE journal_entries
        SET reversed_by_id = $2, reversed_at = NOW()  -- Law 2: status asli TETAP POSTED (lihat backend/docs/TEMUAN-rantai-nomor-ganda-20260912.md)
        WHERE id = $1
    """,
        bt["journal_id"],
        reversal_journal_id,
    )

    # Create reversal bank transactions (saldo sesudah == pratinjau r["saldo"]: asal, tujuan; dibaca bersaring tenant)
    saldo_asal, saldo_tujuan = r["saldo"]
    # Reverse source bank (get money back)
    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, reference_type, reference_id, reference_number,
            description, journal_id, created_by
        ) VALUES ($1, $2, $3, $11, 'transfer_in', $4, $5, 'transfer_void', $6, $7, $8, $9, $10)
    """,
        uuid_module.uuid4(),
        ctx["tenant_id"],
        bt["from_bank_id"],
        bt["total_amount"],  # Positive (money back)
        saldo_asal["sesudah"],
        transfer_id,
        f"VOID-{bt['transfer_number']}",
        f"Void transfer - {reason}",
        reversal_journal_id,
        ctx["user_id"],
        hari_ini,  # t10-tanggal-bisnis
    )

    # Reverse destination bank (money out)
    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date, transaction_type,
            amount, running_balance, reference_type, reference_id, reference_number,
            description, journal_id, created_by
        ) VALUES ($1, $2, $3, $11, 'transfer_out', $4, $5, 'transfer_void', $6, $7, $8, $9, $10)
    """,
        uuid_module.uuid4(),
        ctx["tenant_id"],
        bt["to_bank_id"],
        -bt["amount"],  # Negative (money out)
        saldo_tujuan["sesudah"],
        transfer_id,
        f"VOID-{bt['transfer_number']}",
        f"Void transfer - {reason}",
        reversal_journal_id,
        ctx["user_id"],
        hari_ini,  # t10-tanggal-bisnis
    )

    # BUG-116: reference_type 'transfer' = yang ditulis posting (dulu 'bank_transfer' -> 0 baris); ROW (n): + aktor + alasan
    await KT.tandai_baris_void(conn, ctx["tenant_id"], ctx["user_id"], reason, referensi=("transfer", transfer_id))

    # Update transfer status
    await conn.execute(
        """
        UPDATE bank_transfers
        SET status = 'void', voided_at = NOW(), voided_by = $2,
            voided_reason = $3, updated_at = NOW()
        WHERE id = $1 AND tenant_id = $4
    """,
        transfer_id,
        ctx["user_id"],
        reason,
        ctx["tenant_id"],
    )
    return {"reversal_journal_id": reversal_journal_id}


@router.get("/{transfer_id}/history")
async def get_bank_transfer_history(request: Request, transfer_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Kas&Bank standar SO: riwayat satu transfer, bentuk SAMA dgn /sales-orders/{id}/history (services/kasbank_riwayat)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await KRW.riwayat_transfer(conn, ctx["tenant_id"], transfer_id, limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Transfer tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{transfer_id}/documents")
async def get_bank_transfer_documents(request: Request, transfer_id: UUID):
    """Kas&Bank standar SO: bundel dokumen {anchor, default, groups} -- transfer · jurnal (+pembalik) · mutasi bank."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await KRW.dokumen_transfer(conn, ctx["tenant_id"], transfer_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Transfer tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{transfer_id}/journal-entries")
async def get_bank_transfer_journal_entries(request: Request, transfer_id: str):
    """
    Tab: Journal Entries - Get journal entries linked to this bank transfer.
    Includes the original posting journal and any reversal journal.
    """
    try:
        try:
            uuid_module.UUID(transfer_id)
        except (ValueError, TypeError):
            raise HTTPException(status_code=400, detail="Invalid transfer_id format")

        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            transfer = await conn.fetchrow(
                """
                SELECT id, transfer_number, journal_id, status
                FROM bank_transfers
                WHERE id = $1::uuid AND tenant_id = $2
                """,
                transfer_id,
                ctx["tenant_id"],
            )

            if not transfer:
                raise HTTPException(status_code=404, detail="Bank transfer not found")

            journal_ids = []
            if transfer["journal_id"]:
                journal_ids.append(transfer["journal_id"])
                reversal = await conn.fetchrow(
                    """
                    SELECT reversed_by_id FROM journal_entries
                    WHERE id = $1 AND reversed_by_id IS NOT NULL
                    """,
                    transfer["journal_id"],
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
                        "debit": int(line["debit"] or 0),
                        "credit": int(line["credit"] or 0),
                        "memo": line["memo"] or "",
                    }
                    for line in lines
                ]

                journal_debit = int(journal["total_debit"] or 0)
                journal_credit = int(journal["total_credit"] or 0)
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
        logger.error(f"Error getting bank transfer journal entries: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get journal entries")

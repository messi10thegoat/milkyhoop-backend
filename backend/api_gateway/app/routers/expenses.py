"""
Expenses Router - Biaya & Pengeluaran Management

Endpoints for managing expenses with auto journal posting.
Supports single and itemized expenses with PPh withholding.
"""

from fastapi import APIRouter, Body, HTTPException, Request, Query, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field
from typing import Optional, Literal, Dict, Any
from uuid import UUID
from datetime import date
from decimal import Decimal
import logging
import asyncpg

from ..services import teks_galat as tg
from ..services import kasbank_tulis as KT
from ..services import biaya_daftar as BD
from ..services import biaya_ppn_baris as _BP
from ..services import idem_buat
from ..services import audit_dokumen as _ad_biaya  # BUG-187: nama event audit ubah draf Biaya
from ..services.galat_berkode import GalatBerkode
from ..utils.idempotency import ambil_replay_klien, hash_payload, kunci_idempotensi_klien, simpan_replay_klien
from ..utils.tanggal_tenant import tanggal_dokumen
from ..schemas.expenses import (
    CreateExpenseRequest,
    SalinExpenseRequest,
    UpdateExpenseRequest,
    VoidExpenseRequest,
    ExpenseListResponse,
    ExpenseDetailResponse,
    CreateExpenseResponse,
    UpdateExpenseResponse,
    DeleteExpenseResponse,
    VoidExpenseResponse,
    ExpenseSummaryResponse,
    CalculateExpenseResponse,
    ExpenseAutocompleteResponse,
    ExpenseDocumentsResponse,
    ExpenseHistoryResponse,
    VoidExpensePreviewRequest,
)
from ..services.jaga_rekonsiliasi import tolak_void_bila_terekonsiliasi
from ..services.rekening_bawaan import paid_through_bawaan
from ..services.role_resolver import (
    AccountRole,
    resolve_account_id_by_role,
    resolve_account_id_by_role_if_pkp,
)
from ..services.role_precondition import assert_required_roles_for_path
from ..services.storage_service import get_storage_service
from ..utils.lampiran_unduh import stream_lampiran, url_lampiran_dokumen

# Unit 1b (lampiran-1b-unduh-lewat-gateway): lampiran beban = baris
# `documents` yang tertaut lewat document_attachments entity_type='expense'
# (tabel expense_attachments ada tapi 0 baris & tanpa penulis). `id`
# lampiran di respons = documents.id (sama dengan yang dipakai DELETE).
_EXP_ATT_MODUL_URL = "expenses"

# B8a: SATU kueri daftar lampiran beban (GET /{id}/attachments + detail + hub); tenant eksplisit di da+d.
_EXP_ATT_SQL_DAFTAR = """
    SELECT d.id, d.file_name, d.file_size, d.file_type AS mime_type,
           d.width, d.height, d.file_url, d.storage_type,
           d.uploaded_at, da.display_order
    FROM document_attachments da
    JOIN documents d ON da.document_id = d.id
    WHERE da.entity_type = 'expense' AND da.entity_id = $1
      AND da.tenant_id = $2 AND d.tenant_id = $2
      AND d.deleted_at IS NULL
    ORDER BY da.display_order, d.uploaded_at
"""

# Pagar rute download: dokumen HARUS tertaut ke beban INI, bebannya milik
# tenant JWT (predikat eksplisit -- gateway memakai peran BYPASSRLS), dan
# dokumennya belum dihapus. Tak cocok -> 0 baris -> 404. Baris local -> 404
# oleh stream_lampiran (disk lokal sengaja tak dibaca).
_EXP_ATT_SQL_UNDUH = """
    SELECT d.file_name, d.file_path, d.file_type, d.storage_type
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    JOIN expenses e ON e.id = da.entity_id
    WHERE d.id = $1
      AND da.entity_id = $2
      AND da.entity_type = 'expense'
      AND e.tenant_id = $3
      AND da.tenant_id = $3
      AND d.tenant_id = $3
      AND d.deleted_at IS NULL
"""


# Kuota & `tersedia` (unit kuota-lampiran-beban, 24 Sep 2026): sesudah
# recreate 23 Sep baris documents storage_type='local' = berkas MATI (rute
# download -> 404; disk lokal sengaja tak dibaca). Sejak U1 unggahan baru =
# 's3'. Kuota lampiran beban hanya menghitung lampiran TERSEDIA supaya baris
# mati tidak memakan jatah saat pemilik mengunggah ulang nota.
_EXP_ATT_MAKS = 5


def _exp_lampiran_tersedia(storage_type, deleted_at=None) -> bool:
    """Lampiran beban bisa diunduh: tersimpan di storage objek (s3) dan
    dokumennya belum dihapus. BUKAN cek keberadaan objek di minio per baris."""
    return storage_type == "s3" and deleted_at is None


def _exp_lampiran_ke_respons(rows, expense_id) -> list:
    """Bentuk respons lampiran beban (medan sama seperti sebelumnya).

    url: semua baris -> rute download beban (lihat url_lampiran_dokumen;
    Unit U1 menghapus cabang local berkas-chat). Dulu `documents.file_url` mentah (NULL untuk
    semua baris s3). thumbnail_url dulu = documents.thumbnail_path, yaitu
    KUNCI storage (bukan URL) -> kini None; medannya tetap ada.
    """
    out = []
    for r in rows:
        d = dict(r)
        storage_type = d.pop("storage_type", None)
        file_url = d.pop("file_url", None)
        d["url"] = url_lampiran_dokumen(
            _EXP_ATT_MODUL_URL, expense_id, d["id"], storage_type, file_url
        )
        d["thumbnail_url"] = None
        d["tersedia"] = _exp_lampiran_tersedia(storage_type)
        out.append(d)
    return out

import uuid as _uuid_post  # noqa: E402  (dipakai post_expense)
from types import SimpleNamespace  # noqa: E402

logger = logging.getLogger(__name__)
from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Fase D2.1: required role mappings for expenses posting path.
# VAT_INPUT is PKP-gated (toggle via resolve_account_id_by_role_if_pkp).
# WHT_PPH_PAYABLE replaces the previous hardcoded 2-10300 (which was VAT_OUTPUT
# interim and never WHT in production; latent bug fix).
# CASH_GENERAL + AP_TRADE are listed for forward-compat and parity with the
# D1 deferred precondition contract; current expense path always uses
# user-picked paid_through bank, so CASH_GENERAL is a fallback (not yet
# wired here) and AP_TRADE is reserved for future credit-expense work.
EXPENSE_REQUIRED_ROLES = [
    AccountRole.VAT_INPUT,
    AccountRole.CASH_GENERAL,
    AccountRole.AP_TRADE,
]

# One-time precondition check flag.
_precondition_checked_tenants: set = set()


async def _ensure_role_preconditions(pool, tenant_id=None):
    """Run role-mapping precondition once per process for expenses.

    Fails loud (PreconditionFailedError) if any tenant lacks any required
    role mapping. After first successful check the audit is skipped.
    """
    if tenant_id is None:
        # legacy/global fallback (unchanged behavior)
        await assert_required_roles_for_path(pool, "expenses", EXPENSE_REQUIRED_ROLES)
        return
    if tenant_id in _precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "expenses", EXPENSE_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _precondition_checked_tenants.add(tenant_id)


# Connection pool (initialized on first request)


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


# =============================================================================
# HEALTH CHECK
# =============================================================================


# === Journal Preview (read-only, for DirectAction confirmation card) ===


@router.post("/preview-journal")
async def preview_journal(request: Request, body: dict = Body(...)):
    """
    Dry-run journal preview for expense. Returns debit/credit lines WITHOUT posting.
    Used by DirectAction confirmation card to show accounting impact.
    """
    ctx = get_user_context(request)
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        amount = float(body.get("amount", 0) or 0)
        tax_rate = float(body.get("tax_rate", 0) or 0)
        paid_through_id = body.get("paid_through_id", "")
        account_id = body.get("account_id", "")

        subtotal = amount
        tax_amount = subtotal * tax_rate / 100.0 if tax_rate else 0

        lines = []

        # Dr. Expense account
        expense_name = "Beban"
        expense_code = ""
        if account_id:
            try:
                from uuid import UUID

                row = await conn.fetchrow(
                    "SELECT name, account_code FROM chart_of_accounts WHERE id = $1::uuid AND tenant_id = $2",
                    UUID(account_id),
                    ctx["tenant_id"],
                )
                if row:
                    expense_name = row["name"]
                    expense_code = row["account_code"]
            except Exception:
                pass
        from ..services import tagihan_aksi as TA
        vat_input_id = await resolve_account_id_by_role_if_pkp(conn, ctx["tenant_id"], AccountRole.VAT_INPUT) if tax_amount > 0 else None
        dasar, _kapital = TA.dasar_tagihan(Decimal(str(subtotal)) + Decimal(str(tax_amount)), Decimal(str(tax_amount)), vat_input_id)
        lines.append(
            {
                "account_name": expense_name,
                "account_code": expense_code,
                "debit": float(dasar),  # non-PKP: termasuk PPN (== penulis)
                "credit": 0,
            }
        )

        # Dr. PPN Masukan -- PKP saja (non-PKP: dikapitalisasi ke beban, == create_expense_journal)
        if tax_amount > 0:
            if vat_input_id is not None:
                ppn_row = await conn.fetchrow(
                    "SELECT name, account_code FROM chart_of_accounts "
                    "WHERE id = $1 AND tenant_id = $2",
                    vat_input_id,
                    ctx["tenant_id"],
                )
                lines.append(
                    {
                        "account_name": ppn_row["name"] if ppn_row else "PPN Masukan",
                        "account_code": ppn_row["account_code"] if ppn_row else "",
                        "debit": tax_amount,
                        "credit": 0,
                    }
                )

        # Cr. Bank/Kas
        bank_name = "Bank/Kas"
        bank_code = ""
        if paid_through_id:
            try:
                from uuid import UUID

                ba_row = await conn.fetchrow(
                    """SELECT ba.coa_id, ca.name, ca.account_code
                       FROM bank_accounts ba
                       JOIN chart_of_accounts ca ON ca.id = ba.coa_id AND ca.tenant_id = ba.tenant_id
                       WHERE ba.id = $1::uuid AND ba.tenant_id = $2""",
                    UUID(paid_through_id),
                    ctx["tenant_id"],
                )
                if ba_row:
                    bank_name = ba_row["name"]
                    bank_code = ba_row["account_code"]
            except Exception:
                pass
        total_credit = subtotal + tax_amount
        lines.append(
            {
                "account_name": bank_name,
                "account_code": bank_code,
                "debit": 0,
                "credit": total_credit,
            }
        )

        return {"journal_lines": lines}


@router.get("/health")
async def health_check():
    """Health check endpoint for the expenses service."""
    return {"status": "ok", "service": "expenses"}


# =============================================================================
# GET SUMMARY
# =============================================================================
def _syarat_cari(search: Optional[str], idx: int) -> tuple:
    """Predikat ?search= SATU untuk daftar DAN /summary (kartu == daftar): tiap kata cocok nomor / vendor / catatan.
    -> (" AND (...)" atau "", parameter, idx berikut)."""
    kata = (search or "").strip().split() if isinstance(search, str) else []
    if not kata:
        return "", [], idx
    syarat, par = [], []
    for k in kata:
        syarat.append(f"(expenses.expense_number ILIKE ${idx} OR expenses.vendor_name ILIKE ${idx} OR expenses.notes ILIKE ${idx})")
        par.append(f"%{k}%")
        idx += 1
    return " AND (" + " AND ".join(syarat) + ")", par, idx


_JURNAL_BULAN = "(je.journal_date >= DATE_TRUNC('month', {h}) AND je.journal_date < DATE_TRUNC('month', {h}) + INTERVAL '1 month')"


@router.get("/summary", response_model=ExpenseSummaryResponse)
async def get_expenses_summary(
    request: Request,
    period: Literal["week", "month", "quarter", "year"] = Query(
        "month", description="Period for summary"
    ),
    search: Optional[str] = Query(None, description="Predikat cari SAMA dengan GET /api/expenses (kartu {k}_count/_value)"),
):
    """
    Get expense summary statistics for dashboard (Iron Law 1 compliant).

    All financial amounts derived from journal_lines.
    Metadata (vendor_count, billable) from expenses table.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC (00-07 WIB
            # CURRENT_DATE = kemarin -> tgl 1 "bulan ini" menjumlah bulan lalu).
            # Fragmen memakai penanda {h}; tiap kueri mengisinya dengan nomor
            # parameter bebas BERIKUTNYA miliknya sendiri (lihat _jf/_ef).
            # #10b-3b (keputusan MASTER): periode = hari pertama s.d. AKHIR
            # periode (batas atas eksklusif); week = 7 hari terakhir s.d. hari
            # ini inklusif. {h} dipakai 2x per fragmen -> nomor parameter SAMA,
            # tak ada argumen tambahan.
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])

            # Date filter based on period (applied to journal_date)
            _tpl_journal = {
                "week": "(je.journal_date >= {h} - INTERVAL '7 days' AND je.journal_date <= {h})",
                "month": _JURNAL_BULAN,
                "quarter": "(je.journal_date >= DATE_TRUNC('quarter', {h}) AND je.journal_date < DATE_TRUNC('quarter', {h}) + INTERVAL '3 months')",
                "year": "(je.journal_date >= DATE_TRUNC('year', {h}) AND je.journal_date < DATE_TRUNC('year', {h}) + INTERVAL '1 year')",
            }[period]

            # Same date filter for expenses table (metadata queries)
            _tpl_expense = {
                "week": "(e.expense_date >= {h} - INTERVAL '7 days' AND e.expense_date <= {h})",
                "month": "(e.expense_date >= DATE_TRUNC('month', {h}) AND e.expense_date < DATE_TRUNC('month', {h}) + INTERVAL '1 month')",
                "quarter": "(e.expense_date >= DATE_TRUNC('quarter', {h}) AND e.expense_date < DATE_TRUNC('quarter', {h}) + INTERVAL '3 months')",
                "year": "(e.expense_date >= DATE_TRUNC('year', {h}) AND e.expense_date < DATE_TRUNC('year', {h}) + INTERVAL '1 year')",
            }[period]

            def _jf(n: int) -> str:
                return _tpl_journal.replace("{h}", f"${n}::date")

            def _ef(n: int) -> str:
                return _tpl_expense.replace("{h}", f"${n}::date")

            # Iron Law 1: Financial amounts from journal_lines
            journal_summary = await conn.fetchrow(BD.sql_jurnal_beban(_jf(2)), ctx["tenant_id"], hari_ini)

            # Tax total from journal_lines (VAT_INPUT role).
            # Non-PKP tenants return None -> total_tax = 0 (no PPN posted).
            vat_input_id_summary = await resolve_account_id_by_role_if_pkp(
                conn, ctx["tenant_id"], AccountRole.VAT_INPUT
            )
            if vat_input_id_summary is not None:
                total_tax = (
                    await conn.fetchval(
                        f"""
                    WITH expense_journals AS (
                        SELECT je.id
                        FROM journal_entries je
                        WHERE je.tenant_id = $1
                          AND je.status = 'POSTED'
                          AND je.source_type = 'EXPENSE'
                          AND je.reversal_of_id IS NULL
                          AND je.reversed_by_id IS NULL
                          AND {_jf(3)}
                    )
                    SELECT COALESCE(SUM(jl.debit), 0)
                    FROM expense_journals ej
                    JOIN journal_lines jl ON jl.journal_id = ej.id
                    WHERE jl.account_id = $2
                      AND jl.debit > 0
                """,
                        ctx["tenant_id"],
                        vat_input_id_summary,
                        hari_ini,
                    )
                    or 0
                )
            else:
                total_tax = 0

            # Metadata from expenses table (non-financial: counts only)
            metadata = await conn.fetchrow(
                f"""
                SELECT
                    COUNT(DISTINCT vendor_id) as vendor_count,
                    COUNT(CASE WHEN is_billable THEN 1 END) as billable_count
                FROM expenses e
                WHERE e.tenant_id = $1 AND e.status = 'posted' AND {_ef(2)}
            """,
                ctx["tenant_id"],
                hari_ini,
            )

            # Billable amount from journal_lines (only EXPENSE source_type, billable)
            billable_amount = (
                await conn.fetchval(
                    f"""
                WITH billable_journals AS (
                    SELECT je.id
                    FROM journal_entries je
                    JOIN expenses e ON e.journal_id = je.id AND e.tenant_id = $1
                    WHERE je.tenant_id = $1
                      AND je.status = 'POSTED'
                      AND je.source_type = 'EXPENSE'
                      AND je.reversal_of_id IS NULL
                      AND je.reversed_by_id IS NULL
                      AND e.is_billable = true
                      AND {_jf(2)}
                )
                SELECT COALESCE(SUM(jl.debit), 0)
                FROM billable_journals bj
                JOIN journal_lines jl ON jl.journal_id = bj.id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE coa.account_type IN ('EXPENSE', 'OTHER_EXPENSE', 'COGS')
                  AND jl.debit > 0
            """,
                    ctx["tenant_id"],
                    hari_ini,
                )
                or 0
            )

            # Top expense accounts from journal_lines
            top_accounts = await conn.fetch(
                f"""
                WITH expense_journals AS (
                    SELECT je.id
                    FROM journal_entries je
                    WHERE je.tenant_id = $1
                      AND je.status = 'POSTED'
                      AND je.source_type = 'EXPENSE'
                      AND je.reversal_of_id IS NULL
                      AND je.reversed_by_id IS NULL
                      AND {_jf(2)}
                )
                SELECT
                    coa.id as account_id,
                    coa.name as account_name,
                    COALESCE(SUM(jl.debit), 0) as total_amount,
                    COUNT(DISTINCT ej.id) as count
                FROM expense_journals ej
                JOIN journal_lines jl ON jl.journal_id = ej.id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE coa.account_type IN ('EXPENSE', 'OTHER_EXPENSE', 'COGS')
                  AND jl.debit > 0
                GROUP BY coa.id, coa.name
                ORDER BY total_amount DESC
                LIMIT 5
            """,
                ctx["tenant_id"],
                hari_ini,
            )
            # BUG-055: rekening bayar bawaan form biaya = penentu SERVER (terakhir -> utama -> kas), bukan rekening pertama abjad FE
            bawaan = await paid_through_bawaan(conn, ctx["tenant_id"])
            # Biaya standar SO: kartu/pill {k}_count/_value = predikat SAMA dgn ?aksi= daftar (services/biaya_daftar), nominal dokumen
            cari, par_cari, _ = _syarat_cari(search, 3)
            k_aksi = await conn.fetchrow(
                "SELECT " + ", ".join(
                    f"COUNT(*) FILTER (WHERE {BD.sql_aksi(k, '$2')}) AS {k}_count, "
                    f"COALESCE(SUM(total_amount) FILTER (WHERE {BD.sql_aksi(k, '$2')}), 0) AS {k}_value" for k in BD.SEMUA_KUNCI)
                + f" FROM expenses WHERE expenses.tenant_id = $1{cari}",
                ctx["tenant_id"], hari_ini, *par_cari)
            # Kartu "bulan ini" = angka JURNAL (putusan MASTER 8 Des), penentu SAMA dgn total periode; count = dokumen pembentuknya
            jurnal_bulan = await conn.fetchrow(
                BD.sql_jurnal_beban(_JURNAL_BULAN.replace("{h}", "$2::date"), cari), ctx["tenant_id"], hari_ini, *par_cari)

            return {
                "success": True,
                "data": {
                    "period": period,
                    "period_label": BD.period_label(period),   # B4: lingkup tiap angka dari SERVER
                    "cakupan": BD.cakupan(period),
                    "paid_through_bawaan": bawaan,
                    **{f"{k}_{m}": (int(k_aksi[f"{k}_{m}"]) if m == "count" else float(k_aksi[f"{k}_{m}"]))
                       for k in BD.SEMUA_KUNCI for m in ("count", "value")},
                    "bulan_ini_value": float(jurnal_bulan["total_amount"]),
                    "bulan_ini_count": int(jurnal_bulan["total_count"]),   # dokumen pembentuk angka itu (bukan draf)
                    "total_count": journal_summary["total_count"],
                    "total_amount": journal_summary["total_amount"],
                    "total_tax": total_tax,
                    "vendor_count": metadata["vendor_count"],
                    "billable_count": metadata["billable_count"],
                    "billable_amount": billable_amount,
                    "top_accounts": [
                        {
                            "account_id": r["account_id"],
                            "account_name": r["account_name"],
                            "total_amount": r["total_amount"],
                            "count": r["count"],
                        }
                        for r in top_accounts
                    ],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting expense summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get summary")


# =============================================================================
# CALCULATE (Preview)
# =============================================================================
def _hitung_total(subtotal, tax_rate, pph_rate) -> tuple:
    """SATU kalkulator pajak/PPh/total (Biaya BE gelombang 2): /calculate, buat_biaya_inti, ubah_biaya_inti, dan kedua pratinjau memakainya.
    -> (tax_amount, pph_amount, total_amount) Decimal; pajak dan PPh dibulatkan rupiah penuh (putusan pembulatan 4 Nov)."""
    s = Decimal(str(subtotal))
    tax = (s * Decimal(str(tax_rate or 0)) / Decimal("100")).quantize(Decimal("1"))
    pph = (s * Decimal(str(pph_rate or 0)) / Decimal("100")).quantize(Decimal("1"))
    return tax, pph, s + tax - pph


@router.post("/calculate", response_model=CalculateExpenseResponse)
async def calculate_expense_totals(request: Request, body: CreateExpenseRequest):
    """
    Preview expense calculation without saving.

    Use this endpoint to show calculated totals in the UI before submitting.
    """
    try:
        ctx = get_user_context(request)  # Validate auth

        # Calculate subtotal
        if body.is_itemized and body.line_items:
            subtotal = sum(item.amount for item in body.line_items)
        else:
            subtotal = body.amount or 0

        # Calculate tax and PPh
        tax_amount, pph_amount, total_amount = _hitung_total(subtotal, body.tax_rate, body.pph_rate)
        pajak_baris = None
        if _BP.dipakai(body):   # V534: penentu SAMA dengan buat_biaya_inti
            pool = await get_pool()
            async with pool.acquire() as conn:
                if not await _BP.aktif(conn, ctx["tenant_id"]):
                    raise HTTPException(status_code=422, detail={"code": "PPN_BARIS_BELUM_AKTIF", "message": "PPN per baris / harga termasuk pajak belum diaktifkan untuk usaha ini."})
                p = await _BP.rencana(conn, ctx["tenant_id"], body)
            subtotal, pajak_baris = p["subtotal"], p["pajak_baris"]
            _, pph_amount, _ = _hitung_total(subtotal, 0, body.pph_rate)
            tax_amount = Decimal(p["pajak"])
            total_amount = Decimal(subtotal) + tax_amount - pph_amount

        # B8: Tinjau biaya POSTED dari KAS yang membuat saldo minus -> blok KAS_MINUS (penentu SAMA dengan create_expense_journal)
        blocks = []
        if body.status == "posted" and body.paid_through_id:
            pool = await get_pool()
            async with pool.acquire() as conn:
                async with conn.transaction(readonly=True):
                    coa = await conn.fetchval("SELECT coa_id FROM bank_accounts WHERE id = $1 AND tenant_id = $2",
                                              body.paid_through_id, ctx["tenant_id"])
                    blocks = [{k: v for k, v in b.items() if k != "status"}
                              for b in await KT.tolak_kas_minus_coa(conn, ctx["tenant_id"], coa, total_amount, KT.Blok(True))]

        return {
            "success": True,
            "blocks": blocks,
            "calculation": {
                "subtotal": subtotal,
                "tax_amount": tax_amount,
                "pph_amount": pph_amount,
                "total_amount": total_amount,
                **({"pajak_baris": pajak_baris} if pajak_baris is not None else {}),
            },
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error calculating expense: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to calculate")


# =============================================================================
# LIST EXPENSES
# =============================================================================
@router.get("", response_model=ExpenseListResponse)
async def list_expenses(
    request: Request,
    skip: int = Query(0, ge=0, description="Offset for pagination"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[Literal["all", "aktif", "draft", "posted", "void"]] = Query(
        "all", description="Filter by status (aktif = semua kecuali void)"
    ),
    vendor_id: Optional[UUID] = Query(None, description="Filter by vendor"),
    account_id: Optional[UUID] = Query(None, description="Filter by expense account"),
    date_from: Optional[date] = Query(None, description="Filter date from"),
    date_to: Optional[date] = Query(None, description="Filter date to"),
    search: Optional[str] = Query(
        None, description="Search expense number, vendor, or notes"
    ),
    sort_by: Literal[
        "expense_date", "created_at", "total_amount", "vendor_name"
    ] = Query("expense_date", description="Sort field"),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort order"),
    is_billable: Optional[bool] = Query(None, description="Filter by billable status"),
    billing_status: Optional[Literal["billable", "non_billable", "invoiced"]] = Query(
        None, description="Filter by billing status: billable, non_billable, invoiced"
    ),
    aksi: Optional[Literal["draf", "tanpa_bukti", "bulan_ini"]] = Query(None, description="Biaya standar SO: saring kunci aksi/kartu"),
    with_totals: bool = Query(False, description="sum_total = Σ total_amount baris terfilter (tanpa void)"),
    beban_bulan_ini: bool = Query(False, description="Baris pembentuk kartu bulan ini (jurnal beban, journal_date bulan bisnis)"),
):
    """
    List expenses with filtering, sorting, and pagination (+ ?aksi=, with_totals, aksi/position_text/documents per baris).
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Build WHERE clause
            conditions = ["tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if status == "aktif":
                conditions.append("status <> 'void'")
            elif status and status != "all":
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1

            if vendor_id:
                conditions.append(f"vendor_id = ${param_idx}")
                params.append(str(vendor_id))
                param_idx += 1

            if account_id:
                conditions.append(f"account_id = ${param_idx}")
                params.append(str(account_id))
                param_idx += 1

            if date_from:
                conditions.append(f"expense_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                conditions.append(f"expense_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            if is_billable is not None:
                conditions.append(f"is_billable = ${param_idx}")
                params.append(is_billable)
                param_idx += 1

            if billing_status:
                if billing_status == "billable":
                    conditions.append(
                        "is_billable = true AND billed_invoice_id IS NULL"
                    )
                elif billing_status == "non_billable":
                    conditions.append("is_billable = false")
                elif billing_status == "invoiced":
                    conditions.append("billed_invoice_id IS NOT NULL")

            cari, par_cari, param_idx = _syarat_cari(search, param_idx)
            if cari:
                conditions.append(cari[len(" AND "):])
                params.extend(par_cari)
            if isinstance(aksi, str):  # Query() default = objek truthy saat dipanggil langsung
                pred = BD.sql_aksi(aksi, f"${param_idx}")
                conditions.append(pred)
                if f"${param_idx}" in pred:  # hanya bulan_ini memakai tanggal bisnis (argumen lebih = InterfaceError asyncpg)
                    params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
                    param_idx += 1

            if beban_bulan_ini is True:  # penentu SAMA dgn kartu (sql_jurnal_beban); $1 = tenant
                conditions.append("expenses.id IN (" + BD.sql_id_beban(_JURNAL_BULAN.replace("{h}", f"${param_idx}::date")) + ")")
                params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
                param_idx += 1

            where_clause = " AND ".join(conditions)

            # Validate sort_by to prevent SQL injection
            valid_sort = {
                "expense_date": "expense_date",
                "created_at": "created_at",
                "total_amount": "total_amount",
                "vendor_name": "vendor_name",
            }
            sort_column = valid_sort.get(sort_by, "expense_date")

            # Count total
            count_query = f"SELECT COUNT(*) FROM expenses WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            sum_total = None
            if with_totals is True:  # Query() default = objek truthy saat dipanggil langsung -> `is True`
                sum_total = float(await conn.fetchval(
                    f"SELECT COALESCE(SUM(total_amount), 0) FROM expenses WHERE {where_clause} AND {SG.sql_berlaku('expense', 'expenses.status')}", *params))

            # Fetch expenses
            query = f"""
                SELECT
                    id, expense_number, expense_date,
                    paid_through_id, paid_through_name,
                    vendor_id, vendor_name,
                    account_id, account_name,
                    subtotal, tax_amount, total_amount,
                    is_itemized, status, is_billable,
                    billed_invoice_id, billed_to_customer_id,
                    accounting_status,
                    reference, notes, has_receipt,
                    created_at, journal_id,
                    {BD.sql_jumlah_bukti("expenses")} AS jumlah_bukti,
                    (SELECT cu.nama FROM customers cu WHERE cu.id = expenses.billed_to_customer_id AND cu.tenant_id = expenses.tenant_id) AS billed_to_customer_name
                FROM expenses
                WHERE {where_clause}
                ORDER BY {sort_column} {sort_order.upper()}, created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            items = []
            for row in rows:
                items.append(
                    {
                        "id": row["id"],
                        "expense_number": row["expense_number"],
                        "expense_date": row["expense_date"],
                        "paid_through_name": row["paid_through_name"],
                        "vendor": {"id": row["vendor_id"], "name": row["vendor_name"]}
                        if row["vendor_id"]
                        else None,
                        "account_name": row["account_name"],
                        "subtotal": row["subtotal"],
                        "tax_amount": row["tax_amount"],
                        "total_amount": row["total_amount"],
                        "is_itemized": row["is_itemized"] or False,
                        "status": row["status"],
                        "is_billable": row["is_billable"] or False,
                        "has_receipt": row["has_receipt"] or False,
                        "billed_invoice_id": str(row["billed_invoice_id"])
                        if row["billed_invoice_id"]
                        else None,
                        "billed_to_customer_id": str(row["billed_to_customer_id"])
                        if row["billed_to_customer_id"]
                        else None,
                        "billed_to_customer_name": row["billed_to_customer_name"],  # B5c: dulu dideklarasikan tapi tak pernah diisi
                        "accounting_status": row["accounting_status"],
                        "reference": row["reference"],
                        "notes": row["notes"],
                        "created_at": row["created_at"],
                        "attachment_count": int(row["jumlah_bukti"]),
                        "biaya_keadaan": BD.keadaan(row["status"]),
                        "status_text": BD.status_text(row["status"]),
                        "aksi": (BD.aksi_semua(row["status"], row["jumlah_bukti"] > 0) or [None])[0],
                        "aksi_semua": BD.aksi_semua(row["status"], row["jumlah_bukti"] > 0),
                        "position_text": BD.position_text(row["status"], row["paid_through_name"], row["jumlah_bukti"] > 0),
                        "documents": BD.documents_baris(row["journal_id"], row["jumlah_bukti"]),
                        "doc_count": len(BD.documents_baris(row["journal_id"], row["jumlah_bukti"])),
                    }
                )

            return {"items": items, "total": total, "has_more": (skip + limit) < total, "sum_total": sum_total}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing expenses: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list expenses")


# =============================================================================
# AUTOCOMPLETE
# =============================================================================
@router.get("/export")
async def ekspor_expenses(
    request: Request,
    format: Literal["xlsx", "csv"] = "xlsx",
    status: Optional[Literal["all", "draft", "posted", "void"]] = "all",
    vendor_id: Optional[UUID] = None,
    account_id: Optional[UUID] = None,
    date_from: Optional[date] = None,
    date_to: Optional[date] = None,
    search: Optional[str] = None,
    sort_by: Literal["expense_date", "created_at", "total_amount", "vendor_name"] = "expense_date",
    sort_order: Literal["asc", "desc"] = "desc",
    is_billable: Optional[bool] = None,
    billing_status: Optional[Literal["billable", "non_billable", "invoiced"]] = None,
    aksi: Optional[Literal["draf", "tanpa_bukti", "bulan_ini"]] = None,
    beban_bulan_ini: bool = False,
):
    """Ekspor daftar biaya sesuai saringan layar (flag gelap biaya_ekspor_v1). BACA saja."""
    from ..services import biaya_ekspor as BE
    from ..services import ekspor_kasbank as EK
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if (await conn.fetchval(BE.SQL_FLAG, ctx["tenant_id"], BE.FLAG)) is not True:
            raise HTTPException(status_code=404, detail="Tidak ditemukan.")
    items, skip = [], 0
    while True:
        h = await list_expenses(request, skip=skip, limit=100, status=status, vendor_id=vendor_id, account_id=account_id, date_from=date_from,
                                date_to=date_to, search=search, sort_by=sort_by, sort_order=sort_order, is_billable=is_billable,
                                billing_status=billing_status, aksi=aksi, with_totals=False, beban_bulan_ini=beban_bulan_ini)
        if h["total"] > EK.MAKS_BARIS:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {EK.MAKS_BARIS} baris per ekspor; persempit periode."})
        items += h["items"]
        skip += 100
        if not h["has_more"]:
            break
    kolom, baris, bawah = BE.tabel(items)
    return EK.respons_ekspor(format, "biaya", "daftar-biaya", kolom, baris, bawah)


@router.get("/autocomplete", response_model=ExpenseAutocompleteResponse)
async def autocomplete_expenses(
    request: Request,
    q: str = Query(..., min_length=1, description="Search query"),
    limit: int = Query(10, ge=1, le=50, description="Max results"),
):
    """Fast search for expense autocomplete in forms."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            rows = await conn.fetch(
                """
                SELECT id, expense_number, expense_date, total_amount, vendor_name
                FROM expenses
                WHERE tenant_id = $1
                  AND status != 'void'
                  AND (expense_number ILIKE $2 OR vendor_name ILIKE $2)
                ORDER BY expense_date DESC
                LIMIT $3
            """,
                ctx["tenant_id"],
                f"%{q}%",
                limit,
            )

            return {
                "items": [
                    {
                        "id": row["id"],
                        "expense_number": row["expense_number"],
                        "expense_date": row["expense_date"],
                        "total_amount": row["total_amount"],
                        "vendor_name": row["vendor_name"],
                    }
                    for row in rows
                ]
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in expense autocomplete: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Search failed")


# =============================================================================
# LEDGER VIEW — All Expense-Account Debits (Law 16 Compliant)
# =============================================================================
@router.get("/ledger")
async def list_expense_ledger(
    request: Request,
    skip: int = Query(0, ge=0, description="Offset for pagination"),
    limit: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[Literal["all", "posted", "void"]] = Query(
        "all", description="Filter by effective status"
    ),
    date_from: Optional[date] = Query(None, description="Filter date from"),
    date_to: Optional[date] = Query(None, description="Filter date to"),
    search: Optional[str] = Query(
        None, description="Search description or expense number"
    ),
    sort_by: Literal["journal_date", "created_at", "amount"] = Query(
        "journal_date", description="Sort field"
    ),
    sort_order: Literal["asc", "desc"] = Query("desc", description="Sort order"),
    billing_status: Optional[Literal["billable", "non_billable", "invoiced"]] = Query(
        None, description="Filter by billing status (expenses-table entries only)"
    ),
    has_receipt: Optional[bool] = Query(None, description="Filter by receipt status"),
):
    """
    List ALL expense transactions from the journal ledger (Law 16 compliant).

    Returns journal entries that debit expense accounts (EXPENSE, OTHER_EXPENSE),
    enriched with metadata from the expenses table where available.

    Captures ALL expense-type transactions regardless of source module:
    - Expenses module (source_type = 'EXPENSE')
    - Kas & Bank module (source_type = 'BANK_TRANSACTION')
    - Reconciliation adjustments (source_type = 'RECONCILIATION_ADJUSTMENT')
    - Manual journals (source_type = 'MANUAL')
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Build dynamic WHERE conditions
            conditions = []
            params: list = [ctx["tenant_id"]]
            param_idx = 2

            # Date filters on journal_date
            if date_from:
                conditions.append(f"el.journal_date >= ${param_idx}")
                params.append(date_from)
                param_idx += 1

            if date_to:
                conditions.append(f"el.journal_date <= ${param_idx}")
                params.append(date_to)
                param_idx += 1

            # Status filter (posted vs void/reversed)
            if status == "posted":
                conditions.append("el.is_reversed = false")
            elif status == "void":
                conditions.append("(el.is_reversed = true OR e.status = 'void')")

            # Billing status (only applies to expenses-table entries)
            if billing_status:
                if billing_status == "billable":
                    conditions.append(
                        "e.is_billable = true AND e.billed_invoice_id IS NULL"
                    )
                elif billing_status == "non_billable":
                    conditions.append("e.is_billable = false")
                elif billing_status == "invoiced":
                    conditions.append("e.billed_invoice_id IS NOT NULL")

            # Receipt filter (only applies to expenses-table entries)
            if has_receipt is not None:
                if has_receipt:
                    conditions.append("e.has_receipt = true")
                else:
                    conditions.append(
                        "(e.has_receipt = false OR e.has_receipt IS NULL)"
                    )

            # Search across expense number, vendor name, and journal description
            if search:
                conditions.append(
                    f"""(
                        e.expense_number ILIKE ${param_idx}
                        OR e.vendor_name ILIKE ${param_idx}
                        OR el.journal_description ILIKE ${param_idx}
                    )"""
                )
                params.append(f"%{search}%")
                param_idx += 1

            where_clause = (" AND " + " AND ".join(conditions)) if conditions else ""

            # Sort mapping
            sort_map = {
                "journal_date": "el.journal_date",
                "created_at": "el.created_at",
                "amount": "el.total_debit_amount",
            }
            sort_col = sort_map.get(sort_by, "el.journal_date")
            sort_dir = sort_order.upper()

            # Main query: journal-based expense ledger
            query = f"""
                WITH expense_ledger AS (
                    SELECT
                        je.id as journal_id,
                        je.journal_number,
                        je.journal_date,
                        je.source_type,
                        je.source_id,
                        je.description as journal_description,
                        je.created_at,
                        -- Sum all expense-account debit lines
                        SUM(jl.debit) as total_debit_amount,
                        -- First account info (for display)
                        MIN(coa.name) as first_account_name,
                        MIN(coa.account_code) as first_account_code,
                        COUNT(DISTINCT jl.account_id) as account_count,
                        -- Check if reversed (voided)
                        EXISTS (
                            SELECT 1 FROM journal_entries rev
                            WHERE rev.reversal_of_id = je.id
                              AND rev.status = 'POSTED'
                        ) as is_reversed
                    FROM journal_entries je
                    JOIN journal_lines jl ON jl.journal_id = je.id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE je.tenant_id = $1
                      AND je.status = 'POSTED'
                      AND coa.account_type IN ('EXPENSE', 'OTHER_EXPENSE')
                      AND jl.debit > 0
                      AND je.reversal_of_id IS NULL
                    GROUP BY je.id, je.journal_number, je.journal_date,
                             je.source_type, je.source_id, je.description,
                             je.created_at
                )
                SELECT
                    el.*,
                    -- Expenses table metadata (if exists)
                    e.id as expense_id,
                    e.expense_number,
                    e.vendor_id,
                    e.vendor_name,
                    e.paid_through_id,
                    e.paid_through_name,
                    e.account_name as expense_account_name,
                    e.is_billable,
                    e.has_receipt,
                    e.notes,
                    e.billed_invoice_id,
                    e.billed_to_customer_id,
                    e.status as expense_status,
                    e.accounting_status as expense_accounting_status,
                    e.tax_amount,
                    e.total_amount as expense_total_amount,
                    e.subtotal,
                    -- Credit-side account (paid through) for journal-only entries
                    credit_acct.paid_through_name as journal_paid_through
                FROM expense_ledger el
                LEFT JOIN expenses e
                    ON e.journal_id = el.journal_id AND e.tenant_id = $1
                LEFT JOIN LATERAL (
                    SELECT coa2.name as paid_through_name
                    FROM journal_lines jl2
                    JOIN chart_of_accounts coa2 ON coa2.id = jl2.account_id
                    WHERE jl2.journal_id = el.journal_id
                      AND jl2.credit > 0
                      AND coa2.account_type = 'ASSET'
                    ORDER BY jl2.credit DESC
                    LIMIT 1
                ) credit_acct ON true
                WHERE 1=1 {where_clause}
                ORDER BY {sort_col} {sort_dir}, el.created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])

            rows = await conn.fetch(query, *params)

            # Count query (same CTE, just count)
            count_query = f"""
                WITH expense_ledger AS (
                    SELECT
                        je.id as journal_id,
                        je.journal_date,
                        je.source_type,
                        je.description as journal_description,
                        je.created_at,
                        EXISTS (
                            SELECT 1 FROM journal_entries rev
                            WHERE rev.reversal_of_id = je.id
                              AND rev.status = 'POSTED'
                        ) as is_reversed
                    FROM journal_entries je
                    JOIN journal_lines jl ON jl.journal_id = je.id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE je.tenant_id = $1
                      AND je.status = 'POSTED'
                      AND coa.account_type IN ('EXPENSE', 'OTHER_EXPENSE')
                      AND jl.debit > 0
                      AND je.reversal_of_id IS NULL
                    GROUP BY je.id, je.journal_date, je.source_type,
                             je.description, je.created_at
                )
                SELECT COUNT(*) FROM expense_ledger el
                LEFT JOIN expenses e
                    ON e.journal_id = el.journal_id AND e.tenant_id = $1
                WHERE 1=1 {where_clause}
            """
            # Count uses same params minus limit/offset
            count_params = params[:-2]
            total = await conn.fetchval(count_query, *count_params)

            # Transform rows to response
            items = []
            for row in rows:
                has_expense_record = row["expense_id"] is not None

                # Determine effective status
                if row["is_reversed"] or (
                    has_expense_record and row["expense_status"] == "void"
                ):
                    effective_status = "void"
                else:
                    effective_status = "posted"

                # Build account name
                account_name = (
                    row["expense_account_name"]
                    if has_expense_record and row["expense_account_name"]
                    else row["first_account_name"]
                )

                # Paid through info
                paid_through = (
                    row["paid_through_name"]
                    if has_expense_record and row["paid_through_name"]
                    else row["journal_paid_through"]
                )

                # Amount: from journal (Law 16)
                amount = float(row["total_debit_amount"])

                items.append(
                    {
                        "id": str(row["expense_id"])
                        if has_expense_record
                        else str(row["journal_id"]),
                        "expense_number": row["expense_number"]
                        if has_expense_record
                        else None,
                        "journal_number": row["journal_number"],
                        "expense_date": row["journal_date"],
                        "source_type": row["source_type"],
                        "paid_through_name": paid_through,
                        "vendor": {
                            "id": str(row["vendor_id"]),
                            "name": row["vendor_name"],
                        }
                        if has_expense_record and row["vendor_id"]
                        else None,
                        "vendor_name": row["vendor_name"]
                        if has_expense_record
                        else None,
                        "account_name": account_name,
                        "account_code": row["first_account_code"],
                        "account_count": row["account_count"],
                        "subtotal": float(row["subtotal"])
                        if has_expense_record and row["subtotal"]
                        else amount,
                        "tax_amount": float(row["tax_amount"])
                        if has_expense_record and row["tax_amount"]
                        else 0,
                        "total_amount": amount,
                        "is_itemized": False,
                        "status": effective_status,
                        "is_billable": row["is_billable"]
                        if has_expense_record
                        else False,
                        "has_receipt": row["has_receipt"]
                        if has_expense_record
                        else False,
                        "billed_invoice_id": str(row["billed_invoice_id"])
                        if has_expense_record and row["billed_invoice_id"]
                        else None,
                        "billed_to_customer_id": str(row["billed_to_customer_id"])
                        if has_expense_record and row["billed_to_customer_id"]
                        else None,
                        "accounting_status": row["expense_accounting_status"]
                        if has_expense_record
                        else effective_status,
                        "reference": None,
                        "notes": row["notes"]
                        if has_expense_record
                        else row["journal_description"],
                        "description": row["journal_description"],
                        "has_expense_record": has_expense_record,
                        "created_at": row["created_at"],
                    }
                )

            return {
                "items": items,
                "total": total,
                "has_more": (skip + limit) < total,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing expense ledger: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list expense ledger")


# =============================================================================
# GET EXPENSE DETAIL
# =============================================================================
@router.get("/{expense_id}", response_model=ExpenseDetailResponse)
async def get_expense_detail(request: Request, expense_id: UUID):
    """
    Get detailed information for a single expense.

    Includes line items (if itemized) and attachments.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Fetch expense
            expense = await conn.fetchrow(
                """
                SELECT * FROM expenses
                WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            if not expense:
                raise HTTPException(status_code=404, detail="Expense not found")

            result = dict(expense)

            # Fetch items if itemized
            if expense["is_itemized"]:
                items = await conn.fetch(
                    """
                    SELECT id, account_id, account_name, amount, notes, line_number, tax_id, tax_rate, tax_amount
                    FROM expense_items
                    WHERE expense_id = $1
                    ORDER BY line_number
                """,
                    str(expense_id),
                )
                result["items"] = [dict(i) for i in items]
            else:
                result["items"] = []

            # Fetch attachments
            # B8a: bentuk + sumber SAMA dgn GET /{id}/attachments (documents tertaut), bukan tabel mati expense_attachments
            attachments = await conn.fetch(_EXP_ATT_SQL_DAFTAR, str(expense_id), ctx["tenant_id"])
            result["attachments"] = _exp_lampiran_ke_respons(attachments, str(expense_id))
            # B1/B5 (Biaya BE gelombang 1): teks keadaan + posisi dari SERVER (penentu SAMA dgn daftar), vendor objek, nama pelanggan penagihan
            result["biaya_keadaan"] = BD.keadaan(expense["status"])
            result["status_text"] = BD.status_text(expense["status"])
            result["position_text"] = BD.position_text(expense["status"], expense["paid_through_name"], bool(result["attachments"]))
            result["vendor"] = {"id": str(expense["vendor_id"]), "name": expense["vendor_name"]} if expense["vendor_id"] else None
            result["billed_to_customer_name"] = (await conn.fetchval(
                "SELECT nama FROM customers WHERE id = $1 AND tenant_id = $2", expense["billed_to_customer_id"], ctx["tenant_id"])
                if expense["billed_to_customer_id"] else None)
            from ..services.biaya_aksi import aksi_tersedia_biaya   # Biaya t2: penentu SAMA dgn post/void
            return {"success": True, "data": result, "aksi_tersedia": await aksi_tersedia_biaya(conn, ctx["tenant_id"], expense)}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting expense {expense_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get expense")


# =============================================================================
# CREATE EXPENSE
# =============================================================================
async def buat_biaya_inti(conn, ctx: dict, body: CreateExpenseRequest) -> dict:
    """Inti POST /expenses (diekstrak apa adanya, 2 Nov 2026, Milkybook v2 catat biaya). WAJIB di dalam transaksi pemanggil
    (advisory lock xact). ctx = {tenant_id, user_id}."""
    # Law 13: Advisory lock to prevent concurrent expense creation
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"EXPENSE_CREATE:{ctx['tenant_id']}:{body.expense_date}",
    )

    # Law 5: Check accounting period is open
    await check_period_is_open(conn, ctx["tenant_id"], body.expense_date)

    # Generate expense number
    expense_number = await conn.fetchval(
        "SELECT generate_expense_number($1)", ctx["tenant_id"]
    )

    # Calculate totals
    if body.is_itemized and body.line_items:
        subtotal = sum(item.amount for item in body.line_items)
    else:
        subtotal = body.amount or 0

    # Validate subtotal is positive
    if subtotal <= 0:
        raise HTTPException(
            status_code=400, detail="Expense amount must be greater than 0"
        )

    tax_amount, pph_amount, total_amount = _hitung_total(subtotal, body.tax_rate, body.pph_rate)

    # V534 (flag gelap biaya_ppn_baris_v1): PPN per baris / harga termasuk pajak. Hasil = neto per baris (expense_items.amount) + pajak; jalur jurnal lama tak berubah.
    ppn_baris = None
    if _BP.dipakai(body):
        if not await _BP.aktif(conn, ctx["tenant_id"]):
            raise HTTPException(status_code=422, detail={"code": "PPN_BARIS_BELUM_AKTIF", "message": "PPN per baris / harga termasuk pajak belum diaktifkan untuk usaha ini."})
        ppn_baris = await _BP.rencana(conn, ctx["tenant_id"], body)
        body = ppn_baris["body"]
        subtotal = ppn_baris["subtotal"]
        _, pph_amount, _ = _hitung_total(subtotal, 0, body.pph_rate)
        tax_amount = Decimal(ppn_baris["pajak"])
        total_amount = Decimal(subtotal) + tax_amount - pph_amount

    # Get paid_through account info
    paid_through = await conn.fetchrow(
        """
        SELECT ba.id, ba.account_name, ba.coa_id, coa.name as coa_name
        FROM bank_accounts ba
        LEFT JOIN chart_of_accounts coa ON ba.coa_id = coa.id
        WHERE ba.id = $1 AND ba.tenant_id = $2
    """,
        str(body.paid_through_id),
        ctx["tenant_id"],
    )

    if not paid_through:
        raise HTTPException(
            status_code=400, detail="Invalid paid_through account"
        )

    # Auto-set has_receipt if attachments provided
    has_receipt = body.has_receipt or (
        body.attachment_ids and len(body.attachment_ids) > 0
    )

    # Insert expense
    expense_id = await conn.fetchval(
        """
        INSERT INTO expenses (
            tenant_id, expense_number, expense_date,
            paid_through_id, paid_through_name, paid_through_coa_id,
            vendor_id, vendor_name,
            account_id, account_name,
            currency, subtotal,
            tax_id, tax_name, tax_rate, tax_amount,
            pph_type, pph_rate, pph_amount,
            total_amount, is_itemized, status,
            is_billable, billed_to_customer_id, reference, notes, has_receipt,
            created_by, harga_termasuk_pajak
        ) VALUES (
            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10,
            $11, $12, $13, $14, $15, $16, $17, $18, $19,
            $20, $21, $22, $23, $24, $25, $26, $27, $28, $29
        ) RETURNING id
    """,
        ctx["tenant_id"],
        expense_number,
        body.expense_date,
        str(body.paid_through_id),
        paid_through["account_name"],
        paid_through["coa_id"],
        str(body.vendor_id) if body.vendor_id else None,
        body.vendor_name,
        str(body.account_id) if body.account_id else None,
        body.account_name,
        body.currency or "IDR",
        subtotal,
        str(body.tax_id) if body.tax_id else None,
        body.tax_name,
        Decimal(str(body.tax_rate or 0)),
        tax_amount,
        body.pph_type,
        Decimal(str(body.pph_rate or 0)),
        pph_amount,
        total_amount,
        body.is_itemized,
        body.status,
        body.is_billable,
        str(body.billed_to_customer_id)
        if body.billed_to_customer_id
        else None,
        body.reference,
        body.notes,
        has_receipt,
        str(ctx["user_id"]),
        bool(body.harga_termasuk_pajak),
    )

    # Insert line items if itemized
    if body.is_itemized and body.line_items:
        for idx, item in enumerate(body.line_items, 1):
            await conn.execute(
                """
                INSERT INTO expense_items (
                    tenant_id, expense_id, account_id, account_name,
                    amount, notes, line_number, tax_id, tax_rate, tax_amount
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
            """,
                ctx["tenant_id"],
                str(expense_id),
                str(item.account_id),
                item.account_name,
                item.amount,
                item.notes,
                idx,
                str(item.tax_id) if item.tax_id else None,
                Decimal(str(item.tax_rate or 0)),
                ppn_baris["pajak_baris"][idx - 1] if ppn_baris else 0,
            )

    # Draf: TIDAK menjurnal dan TIDAK menyentuh saldo bank.
    # Jurnal + transaksi bank lahir belakangan di /post.
    if body.status == "posted":
        # Create journal entry
        journal_id = await create_expense_journal(
            conn,
            ctx["tenant_id"],
            expense_id,
            expense_number,
            body.expense_date,
            body.is_itemized,
            body.account_id,
            body.line_items,
            subtotal,
            tax_amount,
            pph_amount,
            paid_through["coa_id"],
            body.tax_id,
            pph_type=body.pph_type,
            pph_rate=body.pph_rate,
            vendor_id=body.vendor_id,
        )

        # Update expense with journal_id + mark accounting_status POSTED
        await conn.execute(
            """
            UPDATE expenses
            SET journal_id = $1, accounting_status = 'POSTED',
                operational_status = 'PAID'
            WHERE id = $2
            """,
            str(journal_id),
            str(expense_id),
        )

        # Create bank transaction to update bank balance
        import uuid as uuid_module

        bank_tx_id = uuid_module.uuid4()
        await conn.execute(
            """
            INSERT INTO bank_transactions (
                id, tenant_id, bank_account_id, transaction_date,
                transaction_type, amount, running_balance,
                reference_type, reference_id, description,
                payee_payer, created_by, journal_id
            ) VALUES ($1, $2, $3, $4, 'withdrawal', $5, 0, 'EXPENSE', $6, $7, $8, $9, $10)
            """,
            bank_tx_id,
            ctx["tenant_id"],
            body.paid_through_id,
            body.expense_date,
            -total_amount,  # Negative = outflow
            expense_id,
            f"Expense: {expense_number}",
            body.vendor_name or "Expense",
            ctx["user_id"],
            str(journal_id),
        )

    # Link attachments via document_attachments
    if body.attachment_ids:
        for doc_id in body.attachment_ids[:5]:  # Max 5 attachments
            # Verify document exists and belongs to tenant
            doc_exists = await conn.fetchval(
                """
                SELECT id FROM documents
                WHERE id = $1 AND tenant_id = $2 AND deleted_at IS NULL
            """,
                str(doc_id),
                ctx["tenant_id"],
            )

            if doc_exists:
                # Link document to expense
                await conn.execute(
                    """
                    INSERT INTO document_attachments (
                        tenant_id, document_id, entity_type, entity_id,
                        attachment_type, display_order, attached_by
                    ) VALUES ($1, $2, 'expense', $3, 'receipt', 0, $4)
                    ON CONFLICT (document_id, entity_type, entity_id) DO NOTHING
                """,
                    ctx["tenant_id"],
                    str(doc_id),
                    str(expense_id),
                    str(ctx["user_id"]),
                )

    # Fetch created expense with attachment count
    expense = await conn.fetchrow(
        """
        SELECT e.*,
            (SELECT COUNT(*) FROM document_attachments WHERE entity_type = 'expense' AND entity_id = e.id) as attachment_count
        FROM expenses e WHERE e.id = $1
    """,
        str(expense_id),
    )

    result_data = dict(expense)

    # Fetch attachments with signed URLs
    attachments = await conn.fetch(
        """
        SELECT d.id, d.file_name, d.file_size, d.file_type as mime_type,
               d.width, d.height, d.file_url, d.storage_type,
               d.uploaded_at
        FROM document_attachments da
        JOIN documents d ON da.document_id = d.id
        WHERE da.entity_type = 'expense' AND da.entity_id = $1
        ORDER BY da.display_order
    """,
        str(expense_id),
    )

    result_data["attachments"] = _exp_lampiran_ke_respons(
        attachments, expense_id
    )

    return {
        "success": True,
        "message": f"Expense {expense_number} created successfully",
        "data": result_data,
    }


@router.post("", response_model=CreateExpenseResponse, status_code=201)
async def create_expense(request: Request, body: CreateExpenseRequest, response: Response = None):
    """
    Create a new expense with auto journal posting.

    Creates:
    - Expense record
    - Line items (if itemized)
    - Journal entry (DR Expense, CR Cash/Bank)
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        try:
            kunci_klien = kunci_idempotensi_klien(request)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            async with conn.transaction():
                # Law 14 (Biaya standar SO, 7 Nov): X-Idempotency-Key OPSIONAL sampai FE Biaya CW live (tiket: wajibkan, pola BUG-046);
                # kunci sekali per buka form; sama + isi sama = replay, sama + isi beda = 409. Kunci SEBELUM nomor terbit.
                kunci_penuh = sidik = None
                if kunci_klien:
                    kunci_penuh = f"EXPENSE_CREATE:{ctx['user_id']}:{kunci_klien}"
                    sidik = hash_payload(body.model_dump(mode="json"))
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"IDEM:{ctx['tenant_id']}:{kunci_penuh}")
                    try:
                        lama = await ambil_replay_klien(conn, ctx["tenant_id"], kunci_penuh, sidik)
                    except LookupError as e:
                        asli = (getattr(e, "respons", None) or {}).get("data") or {}
                        raise HTTPException(status_code=409, detail={
                            "code": "IDEMPOTENCY_KEY_REUSED", "message": "Kunci idempotensi sudah dipakai untuk biaya dengan isi berbeda. Muat ulang formulir.",
                            "expense_id": asli.get("id"), "expense_number": asli.get("expense_number")})
                    if lama is not None:
                        if response is not None:
                            response.headers["X-Idempotent-Replay"] = "true"
                        return lama
                hasil = jsonable_encoder(await buat_biaya_inti(conn, ctx, body))
                if kunci_penuh:
                    await simpan_replay_klien(conn, ctx["tenant_id"], kunci_penuh, "EXPENSE_CREATE", sidik, hasil,
                                              result_id=UUID(str(hasil["data"]["id"])))
                return hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error creating expense: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create expense")


async def create_expense_journal(
    conn,
    tenant_id,
    expense_id,
    expense_number,
    expense_date,
    is_itemized,
    account_id,
    line_items,
    subtotal,
    tax_amount,
    pph_amount,
    paid_through_coa_id,
    tax_id,
    pph_type=None,
    pph_rate=None,
    vendor_id=None,
):
    """Create journal entry for expense."""

    # Nomor jurnal = nomor dokumen biaya ("EXP-YYMM-NNNN") bila belum dipakai jurnal mana pun di tenant; selain itu seri cadangan "JV-EXP"
    # (BUG-176: dulu awalan JV-EXP- ditempel ke nomor dokumen yang sudah ber-EXP -> JV-EXP-EXP-2609-0010; putusan MASTER 9/12 Nov, pola SO/penyesuaian; HANYA data baru, jurnal lama tak diubah)
    from ..services import nomor_jurnal as _NJ
    journal_number = await _NJ.nomor_jurnal_dokumen(conn, tenant_id, expense_number, "JV-EXP")

    # Total debit = subtotal + tax, total credit = same
    total_debit = subtotal + tax_amount
    total_credit = subtotal + tax_amount

    # Create journal header
    journal_id = await conn.fetchval(
        """
        INSERT INTO journal_entries (
            tenant_id, journal_number, journal_date, description,
            source_type, source_id, status,
            total_debit, total_credit
        ) VALUES ($1, $2, $3, $4, $5, $6, 'DRAFT', $7, $8)
        RETURNING id
    """,
        tenant_id,
        journal_number,
        expense_date,
        f"Expense: {expense_number}",
        "EXPENSE",
        str(expense_id),
        total_debit,
        total_credit,
    )

    line_number = 1
    from ..services import tagihan_aksi as TA
    vat_input_id = await resolve_account_id_by_role_if_pkp(conn, tenant_id, AccountRole.VAT_INPUT) if tax_amount > 0 else None
    # non-PKP berpajak: PPN DIKAPITALISASI ke baris beban, tanpa Dr PPN Masukan -- penentu SAMA dgn tagihan (dasar_tagihan + neto_baris)
    dasar, kapital = TA.dasar_tagihan(Decimal(str(subtotal)) + Decimal(str(tax_amount)), tax_amount, vat_input_id)
    nilai = TA.neto_baris([{"id": k, "net": i.amount} for k, i in enumerate(line_items or [])], dasar) if kapital else {}

    # DEBIT: Expense account(s)
    if is_itemized and line_items:
        for k, item in enumerate(line_items):
            await conn.execute(
                """
                INSERT INTO journal_lines (
                    journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, 0, $5)
            """,
                str(journal_id),
                line_number,
                str(item.account_id),
                nilai.get(k, item.amount),
                item.notes or "Expense item",
            )
            line_number += 1
    else:
        if account_id:
            await conn.execute(
                """
                INSERT INTO journal_lines (
                    journal_id, line_number, account_id, debit, credit, memo
                ) VALUES ($1, $2, $3, $4, 0, $5)
            """,
                str(journal_id),
                line_number,
                str(account_id),
                dasar,
                "Expense",
            )
            line_number += 1

    # DEBIT: PPN Masukan -- PKP saja (non-PKP: sudah dikapitalisasi ke baris beban di atas)
    if tax_amount > 0 and vat_input_id is not None:
        await conn.execute(
            """
            INSERT INTO journal_lines (
                journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, $4, 0, $5)
        """,
            str(journal_id),
            line_number,
            str(vat_input_id),
            tax_amount,
            "PPN Masukan",
        )
        line_number += 1

    # CREDIT: Kas/Bank (Law 4: total_amount = subtotal + tax - pph)
    cash_credit = subtotal + tax_amount - pph_amount
    # B8 (putusan pemilik LANGSUNG 6 Nov): biaya dari KAS yang membuat saldo minus -> KAS_MINUS. Satu aturan: services/kasbank_tulis.
    # Di sini (penulis jurnal) supaya buat-langsung-posting DAN /{id}/post sama-sama terjaga.
    await KT.tolak_kas_minus_coa(conn, tenant_id, paid_through_coa_id, cash_credit)
    await conn.execute(
        """
        INSERT INTO journal_lines (
            journal_id, line_number, account_id, debit, credit, memo
        ) VALUES ($1, $2, $3, 0, $4, $5)
    """,
        str(journal_id),
        line_number,
        str(paid_through_coa_id),
        cash_credit,
        "Payment",
    )
    line_number += 1

    # CREDIT: Hutang PPh (if pph withheld) — WHT_PPH_PAYABLE role.
    # Pre-D2.1 BUG: previously hardcoded the old generic Utang Pajak
    # account which after D1 split belongs to no canonical role (interim
    # VAT_OUTPUT was repointed to the dedicated PPN Keluaran code).
    # Correct WHT transactional account is resolved via WHT_PPH_PAYABLE role.
    # Law 4: NULL guard -> 422, never silent skip.
    if pph_amount > 0:
        hutang_pph_id = await resolve_account_id_by_role(
            conn, tenant_id, AccountRole.WHT_PPH_PAYABLE
        )
        if not hutang_pph_id:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Akun Hutang PPh (WHT_PPH_PAYABLE) belum dipetakan untuk "
                    "tenant ini. Lengkapi mapping di account_roles."
                ),
            )
        await conn.execute(
            """
            INSERT INTO journal_lines (
                journal_id, line_number, account_id, debit, credit, memo
            ) VALUES ($1, $2, $3, 0, $4, $5)
        """,
            str(journal_id),
            line_number,
            str(hutang_pph_id),
            pph_amount,
            "PPh dipotong",
        )

    # Law 20: DRAFT->POSTED after all lines inserted
    await conn.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
        journal_id,
    )

    # Wave 2: Write document_tax_lines (PPN on expense).
    # Only when PKP tenant + tax line was emitted (vat_input_id resolved).
    if tax_amount > 0 and tax_id and vat_input_id is not None:
        import uuid as _uuid

        # Get the PPN Masukan journal_line_id via resolved VAT_INPUT id.
        ppn_jl_id = await conn.fetchval(
            """
            SELECT id FROM journal_lines
            WHERE journal_id = $1 AND account_id = $2
            LIMIT 1
            """,
            journal_id,
            vat_input_id,
        )
        # Resolve coa_id from tax_codes
        tc_coa = await conn.fetchval(
            "SELECT coa_id FROM tax_codes WHERE id = $1::uuid AND tenant_id = $2",
            str(tax_id), tenant_id,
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
            _uuid.uuid4(),
            tenant_id,
            "EXPENSE",
            expense_id,
            _uuid.UUID(str(tax_id)),
            "input",
            dpp_val,
            float(tax_amount),
            tc_coa,
            ppn_jl_id,
        )

    # Wave 2: Write withholding_tax_records (PPh on expense)
    if pph_amount > 0 and pph_type:
        import uuid as _uuid2

        # Resolve PPh tax_code_id from tax_codes by type
        pph_tax_code_id = await conn.fetchval(
            """
            SELECT id FROM tax_codes
            WHERE tenant_id = $1 AND tax_type = $2 AND is_active = true
            LIMIT 1
            """,
            tenant_id,
            pph_type.lower().replace("_", ""),
        )
        if pph_tax_code_id:
            tax_period = (
                expense_date.strftime("%Y-%m")
                if hasattr(expense_date, "strftime")
                else str(expense_date)[:7]
            )
            await conn.execute(
                """
                INSERT INTO withholding_tax_records (
                    id, tenant_id, direction, tax_code_id,
                    document_type, document_id, journal_id,
                    vendor_id, tax_period,
                    base_amount, tax_amount, status
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                """,
                _uuid2.uuid4(),
                tenant_id,
                "cut",
                pph_tax_code_id,
                "EXPENSE",
                expense_id,
                journal_id,
                _uuid2.UUID(str(vendor_id)) if vendor_id else None,
                tax_period,
                float(subtotal),
                float(pph_amount),
                "recorded",
            )

    return journal_id


# =============================================================================
# UPDATE EXPENSE
# =============================================================================
async def ubah_biaya_inti(conn, ctx: dict, expense_id, body: UpdateExpenseRequest) -> tuple:
    """Inti PATCH /expenses/{id} (diekstrak apa adanya, Biaya BE gelombang 2): kunci baris + periksa + hitung ulang + tulis DRAF. WAJIB di dalam transaksi pemanggil.
    SATU penulis: handler PATCH DAN pratinjau ubah (POST /{id}/edit/preview, transaksi yang selalu di-ROLLBACK). -> (baris sebelum, baris sesudah)."""
    existing = await conn.fetchrow(
        "SELECT * FROM expenses WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
        str(expense_id),
        ctx["tenant_id"],
    )
    if not existing:
        raise GalatBerkode(404, "EXPENSE_TIDAK_DITEMUKAN", "Biaya tidak ditemukan.")
    if existing["status"] != "draft":
        raise GalatBerkode(400, "BIAYA_BUKAN_DRAF", "Hanya biaya draf yang bisa diubah; batalkan biaya yang sudah diterbitkan.")

    data = body.model_dump(exclude_unset=True)

    def _eff(key):
        return data[key] if key in data else existing[key]

    eff_date = _eff("expense_date")
    eff_is_itemized = _eff("is_itemized")
    eff_paid_through = _eff("paid_through_id")
    eff_tax_rate = _eff("tax_rate")
    eff_pph_rate = _eff("pph_rate")

    # Law 5: periode tanggal efektif harus terbuka
    await check_period_is_open(conn, ctx["tenant_id"], eff_date)

    # V534: draf ber-PPN per baris / termasuk pajak. Jumlah kiriman diubah ke NETO sebelum jalur lama; ubahan non-uang mempertahankan pajak tersimpan.
    ppn = await _BP.rencana_ubah(conn, ctx["tenant_id"], str(expense_id), existing, body, data)
    if ppn and not ppn.get("pertahankan"):
        if ppn["body"].line_items:
            data["line_items"] = [i.model_dump() for i in ppn["body"].line_items]
        else:
            data["amount"] = ppn["body"].amount

    # Baris efektif: bila line_items dikirim -> ganti; else pakai yang ada
    new_items = data["line_items"] if "line_items" in data else None
    if new_items is not None and len(new_items) > 0:
        eff_is_itemized = True
    if eff_is_itemized:
        if new_items is not None:
            items_for_sum = new_items
        else:
            rows = await conn.fetch(
                "SELECT account_id, account_name, amount, notes, line_number "
                "FROM expense_items WHERE expense_id = $1 ORDER BY line_number",
                str(expense_id),
            )
            items_for_sum = [dict(r) for r in rows]
        if not items_for_sum:
            raise HTTPException(
                status_code=400,
                detail="At least one line item is required for itemized expense",
            )
        subtotal = sum(int(it["amount"]) for it in items_for_sum)
    else:
        subtotal = data["amount"] if "amount" in data else existing["subtotal"]

    if subtotal is None or subtotal <= 0:
        raise HTTPException(
            status_code=400, detail="Expense amount must be greater than 0"
        )

    # paid_through WAJIB ada
    paid_through = await conn.fetchrow(
        "SELECT id, account_name, coa_id FROM bank_accounts "
        "WHERE id = $1 AND tenant_id = $2",
        str(eff_paid_through),
        ctx["tenant_id"],
    )
    if not paid_through:
        raise HTTPException(
            status_code=400, detail="Invalid paid_through account"
        )

    async def _acct(aid):
        if not aid:
            return None
        return await conn.fetchrow(
            "SELECT id, name FROM chart_of_accounts "
            "WHERE id = $1 AND tenant_id = $2",
            str(aid),
            ctx["tenant_id"],
        )

    # Akun beban WAJIB ada (per baris bila itemized, atau header bila tidak)
    if eff_is_itemized:
        for it in items_for_sum:
            if not await _acct(it["account_id"]):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid expense account in line item",
                )
        eff_account_id = None
        eff_account_name = None
    else:
        eff_account_id = _eff("account_id")
        if not eff_account_id:
            raise HTTPException(
                status_code=400, detail="Expense account required"
            )
        acct = await _acct(eff_account_id)
        if not acct:
            raise HTTPException(
                status_code=400, detail="Invalid expense account"
            )
        eff_account_name = (
            data.get("account_name")
            or (existing["account_name"] if "account_id" not in data else None)
            or acct["name"]
        )

    # Recompute derived (Decimal) — cermin create_expense
    tax_amount, pph_amount, total_amount = _hitung_total(subtotal, eff_tax_rate, eff_pph_rate)
    if ppn:
        tax_amount = Decimal(ppn["pajak"])
        total_amount = Decimal(int(subtotal)) + tax_amount - pph_amount

    eff_vendor_id = _eff("vendor_id")
    eff_billed_to = _eff("billed_to_customer_id")
    eff_tax_id = _eff("tax_id")

    await conn.execute(
        """
        UPDATE expenses SET
            expense_date = $1,
            paid_through_id = $2, paid_through_name = $3, paid_through_coa_id = $4,
            account_id = $5, account_name = $6,
            vendor_id = $7, vendor_name = $8,
            tax_id = $9, tax_name = $10, tax_rate = $11, tax_amount = $12,
            pph_type = $13, pph_rate = $14, pph_amount = $15,
            subtotal = $16, total_amount = $17, is_itemized = $18,
            currency = $19, is_billable = $20, billed_to_customer_id = $21,
            reference = $22, notes = $23, has_receipt = $24,
            updated_at = NOW()
        WHERE id = $25 AND tenant_id = $26 AND status = 'draft'
        """,
        eff_date,
        str(eff_paid_through),
        paid_through["account_name"],
        paid_through["coa_id"],
        str(eff_account_id) if eff_account_id else None,
        eff_account_name,
        str(eff_vendor_id) if eff_vendor_id else None,
        _eff("vendor_name"),
        str(eff_tax_id) if eff_tax_id else None,
        _eff("tax_name"),
        Decimal(str(eff_tax_rate or 0)),
        tax_amount,
        _eff("pph_type"),
        Decimal(str(eff_pph_rate or 0)),
        pph_amount,
        subtotal,
        total_amount,
        eff_is_itemized,
        _eff("currency") or "IDR",
        _eff("is_billable"),
        str(eff_billed_to) if eff_billed_to else None,
        _eff("reference"),
        _eff("notes"),
        _eff("has_receipt"),
        str(expense_id),
        ctx["tenant_id"],
    )

    # Ganti baris bila line_items dikirim; bersihkan bila beralih ke non-itemized
    if new_items is not None:
        await conn.execute(
            "DELETE FROM expense_items WHERE expense_id = $1 AND tenant_id = $2",
            str(expense_id),
            ctx["tenant_id"],
        )
        if eff_is_itemized:
            for idx, it in enumerate(new_items, 1):
                await conn.execute(
                    """
                    INSERT INTO expense_items (
                        tenant_id, expense_id, account_id, account_name,
                        amount, notes, line_number
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7)
                    """,
                    ctx["tenant_id"],
                    str(expense_id),
                    str(it["account_id"]),
                    it.get("account_name"),
                    it["amount"],
                    it.get("notes"),
                    idx,
                )
    if ppn and not ppn.get("pertahankan"):
        await conn.execute("UPDATE expenses SET harga_termasuk_pajak = $1 WHERE id = $2 AND tenant_id = $3", ppn["inklusif"], str(expense_id), ctx["tenant_id"])
        for idx, (kode, tarif, pajak) in enumerate(ppn["baris_pajak"], 1):
            await conn.execute("UPDATE expense_items SET tax_id = $1, tax_rate = $2, tax_amount = $3 WHERE expense_id = $4 AND tenant_id = $5 AND line_number = $6",
                               str(kode) if kode else None, Decimal(str(tarif)), pajak, str(expense_id), ctx["tenant_id"], idx)

    if new_items is None and "is_itemized" in data and not eff_is_itemized:
        await conn.execute(
            "DELETE FROM expense_items WHERE expense_id = $1 AND tenant_id = $2",
            str(expense_id),
            ctx["tenant_id"],
        )

    expense = await conn.fetchrow(
        "SELECT * FROM expenses WHERE id = $1", str(expense_id)
    )
    return existing, expense


@router.patch("/{expense_id}", response_model=UpdateExpenseResponse)
async def update_expense(
    request: Request, expense_id: UUID, body: UpdateExpenseRequest, response: Response = None
):
    """
    Update a DRAFT expense (Unit A, 16 Sep 2026).

    - HANYA draf yang boleh diubah (POSTED/void -> 400). Draf TANPA jurnal, jadi
      tidak ada jurnal/saldo yang disentuh.
    - Medan keuangan boleh diubah: amount, account, paid_through (metode bayar),
      line_items (expense_items). subtotal/tax/pph/total dihitung ULANG spt create.
    - Validasi spt create: paid_through & akun beban WAJIB ada, subtotal > 0, Decimal.
    - Posting berikutnya (/post) memakai nilai BARU dari baris DB.
    """
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
        pool = await get_pool()
        # Optimistic concurrency (opt-in If-Match): reject a stale write.
        from ..services.optimistic_concurrency import assert_if_match_row
        await assert_if_match_row(request, "expenses", expense_id)

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")
            async with conn.transaction():
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"EXPENSE_UPDATE:{expense_id}",
                )

                # B5d: X-Idempotency-Key OPSIONAL (sama + isi sama = replay; isi beda = 409)
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "EXPENSE_UPDATE", expense_id,
                                                             body.model_dump(mode="json", exclude_unset=True), response)
                if _lama is not None:
                    return _lama
                _sebelum, expense = await ubah_biaya_inti(conn, ctx, expense_id, body)
                # BUG-187 (Law 12): jejak ubah draf di transaksi YANG SAMA (gagal catat = ubah batal); BUKAN di pratinjau /edit/preview (ROLLBACK, tak menulis)
                from ..services.biaya_riwayat import ringkas_ubah
                from ..services.so_riwayat import catat_riwayat
                _medan = sorted(body.model_dump(exclude_unset=True))
                await catat_riwayat(conn, ctx["tenant_id"], "expenses", expense_id, expense["expense_number"], _ad_biaya.nama("expense", "updated"), ctx.get("user_id"),
                                    ringkas_ubah(expense["expense_number"], _medan, _sebelum["total_amount"], expense["total_amount"]),
                                    meta={"medan": _medan, "total_sebelum": str(_sebelum["total_amount"]), "total_sesudah": str(expense["total_amount"])},
                                    source="api:expenses.update")
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "EXPENSE_UPDATE", {
                    "success": True,
                    "message": "Expense updated successfully",
                    "data": dict(expense),
                }, expense_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating expense {expense_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to update expense")


# =============================================================================
# DELETE EXPENSE
# =============================================================================
@router.delete("/{expense_id}", response_model=DeleteExpenseResponse)
async def delete_expense(request: Request, expense_id: UUID):
    """
    Delete an expense.

    **Restrictions:**
    - Only draft expenses can be deleted
    - Use void endpoint for posted expenses
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Check exists and status
            existing = await conn.fetchrow(
                """
                SELECT status, expense_number FROM expenses
                WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            blok = BD.blok_hapus(existing)   # B7: SATU penentu dgn POST /{id}/delete/preview
            if blok:
                raise GalatBerkode(blok[0], blok[1], blok[2])

            # Delete expense (cascade deletes items)
            await conn.execute(
                """
                DELETE FROM expenses WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "message": f"Expense {existing['expense_number']} deleted successfully",
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting expense {expense_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete expense")


# =============================================================================
# VOID EXPENSE
# =============================================================================
async def _posting_biaya(conn, ctx: dict, expense_id) -> dict:
    """Inti post_expense di transaksi PEMANGGIL (Biaya t2): tulis (commit) dan pratinjau (ROLLBACK) memakai fungsi SAMA."""
    # Law 13
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"EXPENSE_POST:{str(expense_id)}",
    )

    exp = await conn.fetchrow(
        """
        SELECT * FROM expenses
        WHERE id = $1 AND tenant_id = $2
        FOR UPDATE
        """,
        str(expense_id),
        ctx["tenant_id"],
    )

    if not exp:
        raise GalatBerkode(404, "EXPENSE_TIDAK_DITEMUKAN", "Biaya tidak ditemukan.")

    if exp["status"] != "draft":
        raise GalatBerkode(400, "BIAYA_BUKAN_DRAF", "Hanya biaya draf yang bisa diterbitkan.")

    # Sabuk kedua: tautan jurnal yang sudah ada = jangan pernah
    # menjurnal dua kali, meski status-nya entah bagaimana 'draft'.
    if exp["journal_id"]:
        raise GalatBerkode(409, "BIAYA_SUDAH_BERJURNAL", "Biaya ini sudah berjurnal.")

    # Law 5
    await check_period_is_open(
        conn, ctx["tenant_id"], exp["expense_date"]
    )

    rows = await conn.fetch(
        """
        SELECT account_id, account_name, amount, notes
        FROM expense_items
        WHERE expense_id = $1
        ORDER BY line_number
        """,
        str(expense_id),
    )
    line_items = [
        SimpleNamespace(
            account_id=r["account_id"],
            account_name=r["account_name"],
            amount=r["amount"],
            notes=r["notes"],
        )
        for r in rows
    ]

    journal_id = await create_expense_journal(
        conn,
        ctx["tenant_id"],
        expense_id,
        exp["expense_number"],
        exp["expense_date"],
        exp["is_itemized"],
        exp["account_id"],
        line_items,
        exp["subtotal"],
        exp["tax_amount"],
        exp["pph_amount"],
        exp["paid_through_coa_id"],
        exp["tax_id"],
        pph_type=exp["pph_type"],
        pph_rate=exp["pph_rate"],
        vendor_id=exp["vendor_id"],
    )

    await conn.execute(
        """
        UPDATE expenses
        SET journal_id = $1, status = 'posted',
            accounting_status = 'POSTED', operational_status = 'PAID',
            updated_at = NOW()
        WHERE id = $2
        """,
        str(journal_id),
        str(expense_id),
    )

    await conn.execute(
        """
        INSERT INTO bank_transactions (
            id, tenant_id, bank_account_id, transaction_date,
            transaction_type, amount, running_balance,
            reference_type, reference_id, description,
            payee_payer, created_by, journal_id
        ) VALUES ($1, $2, $3, $4, 'withdrawal', $5, 0, 'EXPENSE',
                  $6, $7, $8, $9, $10)
        """,
        _uuid_post.uuid4(),
        ctx["tenant_id"],
        exp["paid_through_id"],
        exp["expense_date"],
        -exp["total_amount"],
        str(expense_id),
        f"Expense: {exp['expense_number']}",
        exp["vendor_name"] or "Expense",
        ctx["user_id"],
        str(journal_id),
    )

    hasil = await conn.fetchrow(
        "SELECT * FROM expenses WHERE id = $1", str(expense_id)
    )

    return {
        "success": True,
        "message": f"Expense {exp['expense_number']} posted",
        "data": dict(hasil),
    }


async def _efek_jurnal(conn, tid: str, expense_id, aksi_nama: str) -> tuple:
    """Jurnal + transaksi bank yang DITULIS/akan ditulis oleh aksi pada biaya itu (dibaca di transaksi pratinjau yang akan di-ROLLBACK). -> (jurnal[], bank[])."""
    jurnal, bank = [], []
    e = await conn.fetchrow("SELECT journal_id FROM expenses WHERE id = $1 AND tenant_id = $2", str(expense_id), tid)
    jid = e["journal_id"] if e else None
    if aksi_nama == "batalkan" and jid:   # jurnal yang AKAN ditulis = pembalik jurnal asli
        jid = await conn.fetchval("SELECT id FROM journal_entries WHERE reversal_of_id = $1", jid)
    if jid:
        j = await conn.fetchrow("SELECT id, journal_number, source_type, description FROM journal_entries WHERE id = $1", jid)
        baris = await conn.fetch(
            """SELECT c.account_code, c.name AS account_name, jl.debit, jl.credit FROM journal_lines jl
               JOIN chart_of_accounts c ON c.id = jl.account_id WHERE jl.journal_id = $1 ORDER BY jl.line_number""", jid)
        jurnal.append({"source_type": j["source_type"], "description": j["description"],
                       "lines": [{"account_code": b["account_code"], "account_name": b["account_name"],
                                  "debit": float(b["debit"] or 0), "credit": float(b["credit"] or 0)} for b in baris]})
        bank = [{"amount": float(b["amount"]), "transaction_type": b["transaction_type"]} for b in await conn.fetch(
            "SELECT amount, transaction_type FROM bank_transactions WHERE journal_id = $1", jid)]
    return jurnal, bank


async def _keadaan_sesudah(conn, tenant_id, expense_id) -> dict:
    """BUG-193: keadaan + teks posisi SESUDAH aksi, dibaca dari baris biaya di transaksi pratinjau (sebelum ROLLBACK) lewat penentu yang SAMA dgn detail/daftar (BD)."""
    r = await conn.fetchrow(
        f"SELECT status, paid_through_name, {BD.sql_jumlah_bukti('expenses')} AS jb FROM expenses WHERE id = $1 AND tenant_id = $2",
        str(expense_id), tenant_id)
    if not r:
        return {"biaya_keadaan_sesudah": None, "position_text_sesudah": None}
    return {"biaya_keadaan_sesudah": BD.keadaan(r["status"]),
            "position_text_sesudah": BD.position_text(r["status"], r["paid_through_name"], r["jb"] > 0)}


async def _pratinjau_biaya(request: Request, expense_id: UUID, aksi_nama: str, jalankan) -> dict:
    """Biaya t2: pratinjau = jalur tulis YANG SAMA di transaksi yang SELALU di-ROLLBACK -> blok/jurnal/transaksi bank identik."""
    ctx = get_user_context(request)
    pool = await get_pool()
    await _ensure_role_preconditions(pool, ctx["tenant_id"])
    blok, jurnal, bank = [], [], []
    sesudah = {"biaya_keadaan_sesudah": None, "position_text_sesudah": None}
    async with pool.acquire() as conn:
        await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")
        tr = conn.transaction()
        await tr.start()
        try:
            try:
                await jalankan(conn, ctx)
            except HTTPException as e:
                d = e.detail
                blok.append({"code": (d.get("code") if isinstance(d, dict) else None) or getattr(e, "code", None) or f"HTTP_{e.status_code}",
                             "message": (d.get("message") or str(d)) if isinstance(d, dict) else str(d)})
            if not blok:
                jurnal, bank = await _efek_jurnal(conn, ctx["tenant_id"], expense_id, aksi_nama)
                sesudah = await _keadaan_sesudah(conn, ctx["tenant_id"], expense_id)
        finally:
            await tr.rollback()   # SELALU: pratinjau tak pernah menulis
    return {"success": True, "data": {"action": aksi_nama, "can_proceed": not blok, "blocks": blok, "journals": jurnal,
                                      "bank_transactions": bank, "preview": True, **sesudah}}


@router.post("/{expense_id}/post/preview")
async def preview_post_expense(request: Request, expense_id: UUID):
    """Biaya t2: pratinjau terbitkan (nol tulis) -- jurnal EXPENSE + transaksi bank yang AKAN ditulis, atau blok berkalimat."""
    return await _pratinjau_biaya(request, expense_id, "posting", lambda conn, ctx: _posting_biaya(conn, ctx, expense_id))


@router.post("/{expense_id}/void/preview")
async def preview_void_expense(request: Request, expense_id: UUID, body: Optional[VoidExpensePreviewRequest] = None):
    """Biaya t2: pratinjau batalkan (nol tulis) -- jurnal pembalik + cermin bank yang AKAN ditulis, atau blok berkalimat.
    B3 (gelombang 1): `reason` OPSIONAL di pratinjau: kosong -> penentu tulis dijalankan dengan alasan pengganti (blok lain tetap muncul, jurnal pembalik tetap terlihat)
    + blok BIAYA_REASON_REQUIRED, 200 can_proceed=false (pola G0f: Enter pertama = Tinjau, alasan wajib). /void tulis tetap wajib alasan."""
    alasan = ((body.reason if body else None) or "").strip()
    hasil = await _pratinjau_biaya(request, expense_id, "batalkan",
                                   lambda conn, ctx: _batal_biaya(conn, ctx, expense_id, VoidExpenseRequest(reason=alasan or "(alasan belum diisi)")))
    if not alasan:
        d = hasil["data"]
        d["blocks"].append({"code": "BIAYA_REASON_REQUIRED", "message": "Isi alasan pembatalan."})
        d["can_proceed"] = False
        d["biaya_keadaan_sesudah"] = d["position_text_sesudah"] = None  # ditolak -> tak ada keadaan sesudah
    return hasil


async def _pratinjau_tulis(request: Request, jalankan) -> dict:
    """Biaya BE gelombang 2 (B2): pratinjau BUAT/UBAH = jalur tulis YANG SAMA (buat_biaya_inti / ubah_biaya_inti) di transaksi yang SELALU di-ROLLBACK:
    blok/jurnal/transaksi bank/angka identik dgn tulis, nomor dokumen + urut jurnal ikut batal (penghitung berbasis tabel), nol tulisan.
    `jalankan(conn, ctx)` -> dict {expense_id, ...} atau melempar HTTPException (-> blok berkalimat, tetap 200)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    await _ensure_role_preconditions(pool, ctx["tenant_id"])
    blok, jurnal, bank, hasil = [], [], [], None
    async with pool.acquire() as conn:
        await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")
        tr = conn.transaction()
        await tr.start()
        try:
            try:
                hasil = await jalankan(conn, ctx)
            except HTTPException as e:
                d = e.detail
                blok.append({"code": (d.get("code") if isinstance(d, dict) else None) or getattr(e, "code", None) or f"HTTP_{e.status_code}",
                             "message": (d.get("message") or str(d)) if isinstance(d, dict) else str(d)})
            if not blok and hasil:
                jurnal, bank = await _efek_jurnal(conn, ctx["tenant_id"], hasil["expense_id"], "posting")
        finally:
            await tr.rollback()   # SELALU: pratinjau tak pernah menulis
    return {"blocks": blok, "journals": jurnal, "bank_transactions": bank, "hasil": hasil}


_KOLOM_ANGKA = ("subtotal", "tax_amount", "pph_amount", "total_amount")


def _angka_biaya(row) -> dict:
    """Angka + isian tampil satu biaya (sebelum/sesudah ubah, hasil buat) -- dari baris DB yang SAMA dgn tulis."""
    return {**{k: row[k] for k in _KOLOM_ANGKA}, "expense_date": row["expense_date"].isoformat() if row["expense_date"] else None,
            "paid_through_name": row["paid_through_name"], "account_name": row["account_name"], "vendor_name": row["vendor_name"],
            "is_itemized": bool(row["is_itemized"]), "status": row["status"]}


@router.post("/preview")
async def preview_create_expense(request: Request, body: CreateExpenseRequest):
    """B2: pratinjau BUAT biaya (badan = CreateExpenseRequest; itemized + pajak + PPh; status draft|posted). 200 selalu: can_proceed/blocks/journals/
    bank_transactions/calculation/payload. Penentu = buat_biaya_inti (SAMA dgn POST /expenses) di transaksi ROLLBACK; draft = tanpa jurnal/bank."""
    async def jalan(conn, ctx):
        await buat_biaya_inti(conn, ctx, body)
        row = await conn.fetchrow("SELECT * FROM expenses WHERE tenant_id = $1 AND created_by = $2 ORDER BY created_at DESC LIMIT 1", ctx["tenant_id"], str(ctx["user_id"]))
        return {"expense_id": row["id"], "sesudah": _angka_biaya(row)}
    h = await _pratinjau_tulis(request, jalan)
    sesudah = (h["hasil"] or {}).get("sesudah")
    if sesudah:
        hitung = {k: sesudah[k] for k in _KOLOM_ANGKA}
    else:   # ditolak: angka dari kalkulator yang SAMA atas badan (bila masuk akal)
        sub = sum(i.amount for i in body.line_items) if body.is_itemized and body.line_items else (body.amount or 0)
        pajak, pph, total = _hitung_total(sub, body.tax_rate, body.pph_rate) if sub else (None, None, None)
        hitung = {"subtotal": sub or None, "tax_amount": pajak, "pph_amount": pph, "total_amount": total}
    return {"success": True, "data": {"action": "buat", "can_proceed": not h["blocks"], "blocks": h["blocks"], "journals": h["journals"],
                                      "bank_transactions": h["bank_transactions"], "calculation": hitung, "payload": body.model_dump(mode="json"), "preview": True}}


@router.post("/{expense_id}/edit/preview")
async def preview_update_expense(request: Request, expense_id: UUID, body: UpdateExpenseRequest):
    """B2: pratinjau UBAH draf (badan = UpdateExpenseRequest, parsial). Penentu = ubah_biaya_inti (SAMA dgn PATCH) di transaksi ROLLBACK: sebelum/sesudah dari baris
    DB yang sama; draf tanpa jurnal (journals/bank kosong); bukan draf = blok BIAYA_BUKAN_DRAF."""
    async def jalan(conn, ctx):
        sebelum, sesudah = await ubah_biaya_inti(conn, ctx, expense_id, body)
        return {"expense_id": expense_id, "sebelum": _angka_biaya(sebelum), "sesudah": _angka_biaya(sesudah)}
    h = await _pratinjau_tulis(request, jalan)
    hasil = h["hasil"] or {}
    return {"success": True, "data": {"action": "ubah", "can_proceed": not h["blocks"], "blocks": h["blocks"], "journals": h["journals"],
                                      "bank_transactions": h["bank_transactions"], "sebelum": hasil.get("sebelum"), "sesudah": hasil.get("sesudah"),
                                      "calculation": {k: hasil["sesudah"][k] for k in _KOLOM_ANGKA} if hasil.get("sesudah") else None,
                                      "payload": body.model_dump(mode="json", exclude_unset=True), "preview": True}}


@router.post("/{expense_id}/delete/preview")
async def preview_delete_expense(request: Request, expense_id: UUID):
    """B7 (gelombang 1): pratinjau hapus draf (nol tulis; draf tanpa jurnal = hanya konfirmasi). SATU penentu dgn DELETE (BD.blok_hapus)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        existing = await conn.fetchrow("SELECT status, expense_number FROM expenses WHERE id = $1 AND tenant_id = $2", str(expense_id), ctx["tenant_id"])
    blok = BD.blok_hapus(existing)
    return {"success": True, "data": {"action": "hapus", "can_proceed": blok is None,
                                      "blocks": [{"code": blok[1], "message": blok[2]}] if blok else [],
                                      "journals": [], "bank_transactions": [], "preview": True,
                                      "note": f"Draf {existing['expense_number']} akan dihapus." if not blok else None}}


@router.post("/{expense_id}/salin", response_model=CreateExpenseResponse, status_code=201)
async def salin_expense(request: Request, expense_id: UUID, body: SalinExpenseRequest, response: Response = None):
    """Salin biaya (termasuk yang void) menjadi DRAF baru lewat penulis Buat yang sama. Flag gelap biaya_salin_v1."""
    from ..services import biaya_salin as BS
    from ..utils.tanggal_tenant import tanggal_dokumen
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if (await conn.fetchval(BS.SQL_FLAG, ctx["tenant_id"], BS.FLAG)) is not True:
            raise HTTPException(status_code=403, detail={"code": "SALIN_BIAYA_NONAKTIF", "message": "Salin biaya belum diaktifkan untuk usaha ini."})
        asal = await conn.fetchrow(BS.SQL_BIAYA, str(expense_id), ctx["tenant_id"])
        if not asal:
            raise HTTPException(status_code=404, detail="Biaya tidak ditemukan.")
        baris = await conn.fetch(BS.SQL_BARIS, str(expense_id), ctx["tenant_id"])
        tanggal = body.expense_date or await tanggal_dokumen(conn, ctx["tenant_id"])
    try:
        baru = BS.permintaan(dict(asal), [dict(b) for b in baris], tanggal, CreateExpenseRequest)
    except ValueError:
        raise HTTPException(status_code=422, detail={"code": "SALIN_BIAYA_DATA_LAMA", "message": "Biaya ini tidak lengkap untuk disalin. Buat biaya baru secara manual."})
    return await create_expense(request, baru, response)


@router.post("/{expense_id}/post")
async def post_expense(request: Request, expense_id: UUID, response: Response = None):
    """Terbitkan beban draf: jurnal + transaksi bank, sekali dan hanya sekali.

    Cermin dari cabang `posted` di create_expense, tapi seluruh masukannya
    direkonstruksi DARI BARIS DB (+ expense_items), bukan dari body.
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            async with conn.transaction():
                # B5d: X-Idempotency-Key OPSIONAL (kunci sama + isi sama = replay; isi beda = 409)
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "EXPENSE_POST", expense_id, {}, response)
                if _lama is not None:
                    return _lama
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "EXPENSE_POST", await _posting_biaya(conn, ctx, expense_id), expense_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting expense {expense_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to post expense")


async def _batal_biaya(conn, ctx: dict, expense_id, body) -> dict:
    """Inti void_expense di transaksi PEMANGGIL (Biaya t2): tulis (commit) dan pratinjau (ROLLBACK) memakai fungsi SAMA."""
    # Law 13: Advisory lock to prevent concurrent void
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))",
        f"EXPENSE_VOID:{expense_id}",
    )
    await tolak_void_bila_terekonsiliasi(conn, ctx["tenant_id"], expense_id)  # rekon bank: 409 sebelum tulisan

    # Get expense
    expense = await conn.fetchrow(
        """
        SELECT * FROM expenses
        WHERE id = $1 AND tenant_id = $2
    """,
        str(expense_id),
        ctx["tenant_id"],
    )

    if not expense:
        raise GalatBerkode(404, "EXPENSE_TIDAK_DITEMUKAN", "Biaya tidak ditemukan.")

    if expense["status"] == "void":
        raise GalatBerkode(400, "BIAYA_SUDAH_BATAL", "Biaya ini sudah dibatalkan.")

    # Draf tak punya jurnal untuk dibalik; draf DIHAPUS, bukan
    # di-void. Tanpa penjaga ini, void draf akan mencoba
    # membalik jurnal yang tak pernah ada.
    if expense["status"] != "posted":
        raise GalatBerkode(400, "BIAYA_BUKAN_TERBIT", "Hanya biaya yang sudah diterbitkan yang bisa dibatalkan; draf dihapus.")

    # Law 5: Check accounting period is open
    await check_period_is_open(
        conn, ctx["tenant_id"], expense["expense_date"]
    )

    # Void original journal + create reversal (Law 2)
    hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
    await check_period_is_open(conn, ctx["tenant_id"], hari_ini)  # periode jurnal pembalik
    if expense["journal_id"]:
        # Create reversal journal entry
        original_lines = await conn.fetch(
            """
            SELECT account_id, debit, credit, memo
            FROM journal_lines WHERE journal_id = $1
            ORDER BY line_number
            """,
            expense["journal_id"],
        )

        if original_lines:
            reversal_total = sum(r["debit"] or 0 for r in original_lines)
            reversal_journal_id = await conn.fetchval(
                """
                INSERT INTO journal_entries (
                    tenant_id, journal_number, journal_date, description,
                    source_type, source_id, status,
                    total_debit, total_credit, reversal_of_id
                ) VALUES ($1, $2, $8, $3, 'EXPENSE_REVERSAL', $4, 'DRAFT', $5, $6, $7)
                RETURNING id
                """,
                ctx["tenant_id"],
                "REV-" + expense["expense_number"],
                "Reversal: "
                + expense["expense_number"]
                + " - "
                + body.reason,
                str(expense_id),
                reversal_total,
                reversal_total,
                expense["journal_id"],
                hari_ini,  # t10-tanggal-bisnis
            )

            for line_idx, line in enumerate(original_lines, 1):
                await conn.execute(
                    """
                    INSERT INTO journal_lines (
                        journal_id, line_number, account_id, debit, credit, memo
                    ) VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                    str(reversal_journal_id),
                    line_idx,
                    line["account_id"],
                    line["credit"] or 0,  # swap: original credit -> debit
                    line["debit"] or 0,  # swap: original debit -> credit
                    ("Reversal: " + (line["memo"] or "")),
                )

            # Law 20: DRAFT->POSTED after all reversal lines
            await conn.execute(
                "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
                reversal_journal_id,
            )

            # Law 26: Link original journal to reversal
            await conn.execute(
                """
                UPDATE journal_entries
                SET reversed_by_id = $2, reversed_at = NOW()  -- Law 2: status asli TETAP POSTED (lihat backend/docs/TEMUAN-rantai-nomor-ganda-20260912.md)
                WHERE id = $1
                """,
                expense["journal_id"],
                reversal_journal_id,
            )

            # BankSync Rule 3: Create mirror bank transaction for void
            original_btxn = await conn.fetchrow(
                """
                SELECT * FROM bank_transactions
                WHERE reference_type = 'EXPENSE'
                  AND reference_id = $1
                  AND tenant_id = $2
                  AND status != 'void'
                """,
                expense_id,
                ctx["tenant_id"],
            )
            if original_btxn:
                mirror_type = (
                    "deposit"
                    if original_btxn["transaction_type"] == "withdrawal"
                    else "withdrawal"
                )
                await conn.execute(
                    """
                    INSERT INTO bank_transactions (
                        id, tenant_id, bank_account_id, transaction_date,
                        transaction_type, amount, description,
                        reference_type, reference_id, journal_id,
                        status, origin_type, source_module,
                        created_by, created_at
                    ) VALUES (
                        gen_random_uuid(), $1, $2, $9,
                        $3, $4, $5,
                        'EXPENSE', $6, $7,
                        'POSTED', 'SYSTEM', 'EXPENSE',
                        $8, NOW()
                    )
                    """,
                    ctx["tenant_id"],
                    original_btxn["bank_account_id"],
                    mirror_type,
                    abs(original_btxn["amount"]),
                    f"[VOID] {original_btxn['description'] or ''}",
                    expense_id,
                    reversal_journal_id,
                    ctx.get("user_id"),
                    hari_ini,  # t10-tanggal-bisnis
                )
                await KT.tandai_baris_void(conn, ctx["tenant_id"], ctx.get("user_id"), body.reason, tx_id=original_btxn["id"])

    # Update expense status
    await conn.execute(
        """
        UPDATE expenses
        SET status = 'void', operational_status = 'VOID',
            accounting_status = 'REVERSED', updated_at = NOW(),
            notes = COALESCE(notes, '') || ' [VOID: ' || $3 || ']'
        WHERE id = $1 AND tenant_id = $2
    """,
        str(expense_id),
        ctx["tenant_id"],
        body.reason,
    )

    return {
        "success": True,
        "message": f"Expense {expense['expense_number']} voided successfully",
        "data": {"id": str(expense_id), "status": "void"},
    }


@router.post("/{expense_id}/void", response_model=VoidExpenseResponse)
async def void_expense(request: Request, expense_id: UUID, body: VoidExpenseRequest, response: Response = None):
    """
    Void a posted expense.

    - Voids the associated journal entry
    - Reason is required for audit trail
    """
    try:
        ctx = get_user_context(request)

        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        pool = await get_pool()
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            async with conn.transaction():
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "EXPENSE_VOID", expense_id,
                                                             body.model_dump(mode="json"), response)
                if _lama is not None:
                    return _lama
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "EXPENSE_VOID", await _batal_biaya(conn, ctx, expense_id, body), expense_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding expense {expense_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to void expense")


# =============================================================================
# EXPENSE ATTACHMENTS
# =============================================================================


class AddAttachmentRequest(BaseModel):
    """Request to add attachment to expense."""

    document_id: UUID = Field(..., description="Document ID to attach")


class AttachmentResponse(BaseModel):
    """Response for attachment operations."""

    success: bool = True
    message: str
    data: Optional[Dict[str, Any]] = None


@router.get("/{expense_id}/attachments")
async def list_expense_attachments(request: Request, expense_id: UUID):
    """Get all attachments for an expense."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Verify expense exists
            expense = await conn.fetchval(
                """
                SELECT id FROM expenses WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            if not expense:
                raise HTTPException(status_code=404, detail="Expense not found")

            # Fetch attachments with document details
            attachments = await conn.fetch(_EXP_ATT_SQL_DAFTAR, str(expense_id), ctx["tenant_id"])

            return {
                "success": True,
                "data": _exp_lampiran_ke_respons(attachments, expense_id),
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching expense attachments: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch attachments")


@router.get("/{expense_id}/attachments/{attachment_id}/download")
async def download_expense_attachment(
    request: Request,
    expense_id: UUID,
    attachment_id: UUID,
):
    """Stream satu lampiran beban lewat gateway (Unit 1b).

    `attachment_id` = documents.id (sama dengan daftar & DELETE). Izin: pola
    READ `expense` di permission_middleware (modul yang sama dengan
    GET .../attachments). Baris local (banyak lampiran beban lama; berkasnya
    sudah hilang) -> 404 "Berkas tidak tersedia", bukan 500.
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
                _EXP_ATT_SQL_UNDUH, attachment_id, expense_id, tenant_id
            )
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found")

    return stream_lampiran(row, get_storage_service())


@router.post("/{expense_id}/attachments", response_model=AttachmentResponse)
async def add_expense_attachment(
    request: Request, expense_id: UUID, body: AddAttachmentRequest
):
    """Add an attachment to an existing expense."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Verify expense exists
            expense = await conn.fetchrow(
                """
                SELECT id, has_receipt FROM expenses WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            if not expense:
                raise HTTPException(status_code=404, detail="Expense not found")

            # Verify document exists
            document = await conn.fetchrow(
                """
                SELECT id, file_name FROM documents
                WHERE id = $1 AND tenant_id = $2 AND deleted_at IS NULL
            """,
                str(body.document_id),
                ctx["tenant_id"],
            )

            if not document:
                raise HTTPException(status_code=404, detail="Document not found")

            # Kuota (max 5) = lampiran TERSEDIA saja (s3, belum dihapus);
            # baris local mati tak memakan jatah. display_order tetap =
            # jumlah SEMUA tautan (LEFT JOIN: tautan tanpa documents ikut
            # terhitung seperti COUNT(*) lama) supaya urutan lama bertahan.
            tautan = await conn.fetch(
                """
                SELECT d.storage_type, d.deleted_at
                FROM document_attachments da
                LEFT JOIN documents d ON d.id = da.document_id
                WHERE da.entity_type = 'expense' AND da.entity_id = $1
            """,
                str(expense_id),
            )
            current_count = len(tautan)
            jumlah_tersedia = sum(
                1
                for t in tautan
                if _exp_lampiran_tersedia(t["storage_type"], t["deleted_at"])
            )

            if jumlah_tersedia >= _EXP_ATT_MAKS:
                raise HTTPException(
                    status_code=400, detail="Maximum 5 attachments per expense"
                )

            # Check if already attached
            existing = await conn.fetchval(
                """
                SELECT id FROM document_attachments
                WHERE document_id = $1 AND entity_type = 'expense' AND entity_id = $2
            """,
                str(body.document_id),
                str(expense_id),
            )

            if existing:
                raise HTTPException(
                    status_code=400, detail="Document already attached to this expense"
                )

            # Add attachment
            await conn.execute(
                """
                INSERT INTO document_attachments (
                    tenant_id, document_id, entity_type, entity_id,
                    attachment_type, display_order, attached_by
                ) VALUES ($1, $2, 'expense', $3, 'receipt', $4, $5)
            """,
                ctx["tenant_id"],
                str(body.document_id),
                str(expense_id),
                current_count,
                str(ctx["user_id"]),
            )

            # Update has_receipt flag
            if not expense["has_receipt"]:
                await conn.execute(
                    """
                    UPDATE expenses SET has_receipt = true, updated_at = NOW()
                    WHERE id = $1
                """,
                    str(expense_id),
                )

            return {
                "success": True,
                "message": f"Attachment {document['file_name']} added successfully",
                "data": {"document_id": str(body.document_id)},
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error adding expense attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to add attachment")


@router.delete(
    "/{expense_id}/attachments/{attachment_id}", response_model=AttachmentResponse
)
async def remove_expense_attachment(
    request: Request, expense_id: UUID, attachment_id: UUID
):
    """Remove an attachment from an expense."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET app.tenant_id = '{ctx['tenant_id']}'")

            # Verify expense exists
            expense = await conn.fetchval(
                """
                SELECT id FROM expenses WHERE id = $1 AND tenant_id = $2
            """,
                str(expense_id),
                ctx["tenant_id"],
            )

            if not expense:
                raise HTTPException(status_code=404, detail="Expense not found")

            # Delete attachment link (not the document itself)
            deleted = await conn.fetchval(
                """
                DELETE FROM document_attachments
                WHERE document_id = $1 AND entity_type = 'expense' AND entity_id = $2
                AND tenant_id = $3
                RETURNING id
            """,
                str(attachment_id),
                str(expense_id),
                ctx["tenant_id"],
            )

            if not deleted:
                raise HTTPException(status_code=404, detail="Attachment not found")

            # Check remaining attachments and update has_receipt
            remaining = await conn.fetchval(
                """
                SELECT COUNT(*) FROM document_attachments
                WHERE entity_type = 'expense' AND entity_id = $1
            """,
                str(expense_id),
            )

            if remaining == 0:
                await conn.execute(
                    """
                    UPDATE expenses SET has_receipt = false, updated_at = NOW()
                    WHERE id = $1
                """,
                    str(expense_id),
                )

            return {"success": True, "message": "Attachment removed successfully"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing expense attachment: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to remove attachment")


@router.get("/{expense_id}/journal-entries")
async def get_expense_journal_entries(request: Request, expense_id: UUID):
    """
    Tab: Journal Entries - Get journal entries linked to this expense.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            expense = await conn.fetchrow(
                """
                SELECT id, expense_number, journal_id, status
                FROM expenses
                WHERE id = $1 AND tenant_id = $2
                """,
                expense_id,
                ctx["tenant_id"],
            )

            if not expense:
                raise HTTPException(status_code=404, detail="Expense not found")

            journal_ids = set()
            if expense["journal_id"]:
                journal_ids.add(expense["journal_id"])

            source_journals = await conn.fetch(
                """
                SELECT id FROM journal_entries
                WHERE tenant_id = $1 AND source_id = $2
                """,
                ctx["tenant_id"],
                expense_id,
            )
            for row in source_journals:
                journal_ids.add(row["id"])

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
                list(journal_ids),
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
                        "debit": str(line["debit"] or 0),
                        "credit": str(line["credit"] or 0),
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
        logger.error(f"Error getting expense journal entries: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get journal entries")


@router.get("/{expense_id}/documents", response_model=ExpenseDocumentsResponse)
async def get_expense_documents(request: Request, expense_id: UUID):
    """Biaya t2: bundel dokumen satu biaya {anchor, default, groups} -- biaya · jurnal (+ pembalik) · bukti (services/biaya_riwayat)."""
    from ..services.biaya_riwayat import dokumen_biaya
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await dokumen_biaya(conn, ctx["tenant_id"], expense_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Biaya tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{expense_id}/history", response_model=ExpenseHistoryResponse)
async def get_expense_history(request: Request, expense_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Biaya t2: riwayat satu biaya, bentuk SAMA dgn /sales-orders/{id}/history (services/biaya_riwayat; hapus bukti TAK tercatat)."""
    from ..services.biaya_riwayat import riwayat_biaya
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_biaya(conn, ctx["tenant_id"], expense_id, limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Biaya tidak ditemukan.")
    return {"success": True, "data": data}

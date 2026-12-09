"""
Reports Router - SAK EMKM Financial Reports
Endpoints for Neraca (Balance Sheet), Arus Kas (Cash Flow), Laba Rugi (Income Statement),
and Trial Balance using the Accounting Kernel.
Supports both Cash and Accrual accounting basis.
"""
from fastapi import Depends, APIRouter, HTTPException, Request, Query
from ..services.fitur_parkir import fitur_belum_tersedia
from ..utils.tanggal_tenant import tanggal_dokumen
from ..utils.periode import periode_laporan
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, computed_field
from typing import Optional, List, Literal
import logging
import asyncpg
from datetime import datetime, date
from calendar import monthrange
import uuid

# Import centralized config
from ..config import settings

# Import AccountingFacade for proper double-entry reporting
from accounting_kernel.integration.facade import AccountingFacade
from ..services.resolve_account import (
    resolve_account_id_or_none,
)  # LAW16_PENDAPATAN_FIX
from decimal import Decimal, ROUND_HALF_UP  # LAW16_PENDAPATAN_FIX
from ..services.report_engine import baris as _B  # L3: SATU peta tipe/saldo normal

# Import accounting settings schemas
from ..schemas.accounting_settings import (
    AccountingSettingsResponse,
    UpdateAccountingSettingsRequest,
    AccountingSettingsDetailResponse,
    ProfitLossReport,
    ProfitLossReportResponse,
    ReportAccountLine,
    RevenueExpenseSection,
    ComparisonLine,
    ComparisonSection,
    CashAccrualComparisonReport,
    ComparisonReportResponse,
    TimingDifferencesReport,
    TimingDifferencesResponse,
    UnpaidInvoiceItem,
    UnpaidBillItem,
)

logger = logging.getLogger(__name__)
router = APIRouter()

# Connection pool for AccountingFacade (initialized on first request)
_facade: Optional[AccountingFacade] = None


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


async def get_facade() -> AccountingFacade:
    """Get AccountingFacade instance with connection pool."""
    global _facade
    pool = await get_pool()
    if _facade is None:
        _facade = AccountingFacade(pool)
    return _facade


# Database connection helper (legacy - for existing endpoints)
async def get_db_connection():
    """Koneksi dari POOL tunggal (Law 32), bukan koneksi langsung sendiri. .close() di finally tiap
    handler MENGEMBALIKAN koneksi ke pool (PoolConnectionWrapper). Dulu koneksi langsung ke DB dari
    settings: melewati pool -- dan melewati harness gerbang (23 Sep: gerbang scratch menulis ke prod)."""
    from ..services.db_pool import get_db_connection as _koneksi_pool

    return await _koneksi_pool()


def get_user_context(request: Request) -> dict:
    """Extract and validate user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

    user = request.state.user
    tenant_id = user.get("tenant_id")
    user_id = user.get("user_id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

    return {"tenant_id": tenant_id, "user_id": user_id, "user": user}


# ========================================
# Helper Functions
# ========================================


# parse_periode: satu parser ketat bersama (utils/periode.py) — input tak dikenal = 400,
# BUKAN diam-diam "bulan ini" dari jam UTC.


# ========================================
# Response Models
# ========================================


class AsetLancarResponse(BaseModel):
    kas: int
    bank: int
    persediaan: int
    piutang_usaha: int
    beban_dibayar_dimuka: int
    uang_muka_pembelian: int
    total: int


class AsetTetapResponse(BaseModel):
    peralatan: int
    akum_penyusutan_peralatan: int
    kendaraan: int
    akum_penyusutan_kendaraan: int
    bangunan: int
    akum_penyusutan_bangunan: int
    tanah: int
    total: int
    total_neto: int


class KewajibanJangkaPendekResponse(BaseModel):
    hutang_usaha: int
    hutang_bank_jangka_pendek: int
    uang_muka_pelanggan: int
    hutang_pajak: int
    hutang_gaji: int
    total: int


class KewajibanJangkaPanjangResponse(BaseModel):
    hutang_bank: int
    total: int


class EkuitasResponse(BaseModel):
    modal_awal: int
    setor_modal: int
    prive: int
    laba_ditahan: int
    laba_periode_berjalan: int
    total: int


class NeracaResponse(BaseModel):
    periode: str
    tanggal: str
    aset_lancar: AsetLancarResponse
    aset_tetap: AsetTetapResponse
    total_aset: int
    kewajiban_jangka_pendek: KewajibanJangkaPendekResponse
    kewajiban_jangka_panjang: KewajibanJangkaPanjangResponse
    total_kewajiban: int
    ekuitas: EkuitasResponse
    is_balanced: bool


class ArusKasOperasiResponse(BaseModel):
    penerimaan_penjualan: int
    penerimaan_piutang: int
    penerimaan_lainnya: int
    total_penerimaan: int
    pembayaran_kulakan: int
    pembayaran_beban_operasi: int
    pembayaran_gaji: int
    pembayaran_pajak: int
    pembayaran_lainnya: int
    total_pengeluaran: int
    net_arus_kas_operasi: int


class ArusKasInvestasiResponse(BaseModel):
    penjualan_aset_tetap: int
    penerimaan_investasi: int
    total_penerimaan: int
    pembelian_aset_tetap: int
    pengeluaran_investasi: int
    total_pengeluaran: int
    net_arus_kas_investasi: int


class ArusKasPendanaanResponse(BaseModel):
    setor_modal: int
    penerimaan_pinjaman: int
    total_penerimaan: int
    prive: int
    pembayaran_pinjaman: int
    pembayaran_bunga: int
    total_pengeluaran: int
    net_arus_kas_pendanaan: int


class ArusKasResponse(BaseModel):
    periode: str
    tanggal_awal: str
    tanggal_akhir: str
    operasi: ArusKasOperasiResponse
    investasi: ArusKasInvestasiResponse
    pendanaan: ArusKasPendanaanResponse
    kenaikan_bersih_kas: int
    kas_awal_periode: int
    kas_akhir_periode: int


class LabaRugiResponse(BaseModel):
    periode: str
    pendapatan_penjualan: int
    diskon_penjualan: int
    pendapatan_lainnya: int
    total_pendapatan: int
    hpp: int
    laba_kotor: int
    beban_gaji: int
    beban_sewa: int
    beban_listrik: int
    beban_transportasi: int
    beban_penyusutan: int
    beban_lainnya: int
    total_beban: int
    laba_operasional: int
    pendapatan_bunga: int
    beban_bunga: int
    laba_bersih: int
    margin_laba_kotor: float
    margin_laba_bersih: float


# ========================================
# Endpoints
# ========================================


# item9 (18 Sep 2026): get_neraca buckets on coa.category, but the audit found
# coa.category (and psak_sub_category) is NULL for EVERY seeded tenant. Derive the
# bucket from account_code (canonical CoA) + account_type + is_cash when category is
# blank, so /neraca is correct for all tenants with no data backfill. The code map
# mirrors the validated grapgrap data mapping so data and code agree.
_NERACA_CAT_BY_CODE = {
    "1-10100": "kas", "1-10200": "bank", "1-10201": "bank", "1-10202": "bank",
    "1-10203": "kas", "1-10300": "kas", "1-10400": "piutang", "1-10500": "piutang",
    "1-10550": "beban_dibayar_dimuka", "1-10600": "persediaan", "1-10650": "persediaan",
    "1-10700": "beban_dibayar_dimuka", "1-10800": "ppn_masukan",
    "1-10820": "beban_dibayar_dimuka", "1-20100": "aset_tetap", "1-20200": "aset_tetap",
    "1-20300": "aset_tetap", "1-20400": "aset_tetap", "1-20900": "akumulasi_penyusutan",
    "2-10100": "hutang_usaha", "2-10200": "hutang_usaha", "2-10300": "hutang_pajak",
    "2-10310": "hutang_pajak", "2-10320": "hutang_pajak", "2-10400": "hutang_gaji",
    "2-10410": "hutang_gaji", "2-10420": "hutang_gaji", "2-10430": "hutang_gaji",
    "2-10440": "hutang_usaha", "2-10500": "uang_muka_pelanggan", "2-10600": "ppn_keluaran",
    "2-10750": "unearned_revenue", "2-20100": "hutang_bank", "3-10100": "ekuitas",
    "3-20000": "ekuitas", "3-40000": "ekuitas", "3-50000": "ekuitas",
    # 3-30000 Laba Tahun Berjalan intentionally omitted -> derived (avoid double-count).
}


async def _legacy_psak_nyala(conn, tenant_id) -> bool:
    from ..services.report_engine.legacy_psak import FLAG
    return bool(await conn.fetchval(
        "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tenant_id, FLAG))


def _derive_neraca_category(code, atype, is_cash):
    """Fallback bucket when coa.category is blank. Canonical-code map first; then a
    cash asset -> kas/bank; then a coarse account_type bucket so NOTHING is
    unclassified. 3-30000 stays uncategorized (derived laba). Kas-vs-bank split is
    immaterial to every total (both are current assets)."""
    c = _NERACA_CAT_BY_CODE.get(code)
    if c:
        return c
    if atype == "ASSET" and is_cash:
        return "bank" if str(code).startswith("1-102") else "kas"
    if atype == "RECEIVABLE":
        return "piutang"
    if atype == "PAYABLE":
        return "hutang_usaha"
    if atype == "EQUITY":
        return "ekuitas" if code != "3-30000" else ""
    if atype == "LIABILITY":
        return "hutang_usaha"
    if atype == "ASSET":
        return "aset_tetap" if str(code).startswith("1-2") else "kas"
    return ""


@router.get(
    "/neraca/{periode}",
    response_model=NeracaResponse,
    description="Balance Sheet from journal entries (Pure Ledger).",
)
async def get_neraca(request: Request, periode: str):
    """
    Get Laporan Posisi Keuangan (Neraca/Balance Sheet) for a given period.
    NOW USES JOURNAL ENTRIES (Law 1: Ledger Supremacy).
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
        start_date, end_date = await periode_laporan(periode, tenant_id)
        as_of = end_date.date() if hasattr(end_date, "date") else end_date
        pool = await get_pool()
        async with pool.acquire() as conn:
            if await _legacy_psak_nyala(conn, tenant_id):   # laporan_legacy_psak_v1: angka = report_engine PSAK, bentuk tetap
                from ..services.report_engine import legacy_psak as LP
                from ..services.report_engine.balance_sheet import generate_balance_sheet
                async with conn.transaction(readonly=True):
                    bs = await generate_balance_sheet(conn, tenant_id, as_of.isoformat())
                return NeracaResponse(**LP.neraca(bs, periode, end_date.strftime("%d %B %Y"), _NERACA_CAT_BY_CODE.get))
            rows = await conn.fetch(
                """
                -- V168 Fase 9.5: switch LEFT→INNER JOIN. LEFT JOIN with date
                -- filter in ON clause was BUGGY — journal_lines whose je was
                -- filtered out (out-of-period) still contributed to SUM because
                -- LEFT JOIN preserves jl rows with NULL je. INNER JOIN excludes
                -- them properly. Accounts with zero activity excluded by HAVING.
                SELECT coa.account_code, coa.name as account_name, coa.account_type,
                    coa.category, coa.normal_balance, coa.is_cash,
                    COALESCE(SUM(jl.debit), 0) as total_debit,
                    COALESCE(SUM(jl.credit), 0) as total_credit
                FROM chart_of_accounts coa
                INNER JOIN journal_lines jl ON jl.account_id = coa.id
                INNER JOIN journal_entries je ON je.id = jl.journal_id
                WHERE coa.tenant_id = $1 AND coa.is_active = true AND coa.is_header = false
                    AND je.status = 'POSTED' AND je.journal_date <= $2
                    AND is_effective_journal(je.id)  -- T2.5 + Track α
                GROUP BY coa.id, coa.account_code, coa.name, coa.account_type, coa.category, coa.normal_balance, coa.is_cash
                HAVING COALESCE(SUM(jl.debit), 0) != 0 OR COALESCE(SUM(jl.credit), 0) != 0
                ORDER BY coa.account_code
            """,
                tenant_id,
                as_of,
            )

            def net_bal(row):
                d, c = int(row["total_debit"] or 0), int(row["total_credit"] or 0)
                return (d - c) if row["normal_balance"] == "DEBIT" else (c - d)

            # V168 refactor: bucket via coa.category column (Indonesia lowercase),
            # NOT via startswith prefix or name-ILIKE heuristic (which broke
            # against 5-digit codes in 100%-NULL-category tenants).
            # Equity sub-bucket via canonical account_code (per V154 seed).
            kas = (
                bank
            ) = (
                piutang_usaha
            ) = persediaan = beban_dibayar_dimuka = uang_muka_pembelian = 0
            peralatan = kendaraan = bangunan = tanah = akum_penyusutan = 0
            hutang_usaha = (
                hutang_bank_jp
            ) = uang_muka_pelanggan = hutang_pajak = hutang_gaji = 0
            hutang_bank = 0
            modal_awal = setor_modal = prive = laba_ditahan = 0
            total_revenue = total_expense = total_cogs = 0
            unclassified = 0
            unclassified_codes: list[str] = []

            # Canonical equity code map (V154 seed): used for sub-classification
            # within ekuitas category. Specific codes, not prefix heuristic.
            EQUITY_PRIVE_CODES = {"3-40000"}
            EQUITY_LABA_DITAHAN_CODES = {"3-20000"}
            # Modal includes: 3-10100 Modal Pemilik, 3-50000 Modal Saldo Awal.
            # 3-30000 Laba Tahun Berjalan is derived (laba_periode_berjalan).

            for row in rows:
                code = row["account_code"]
                atype = row["account_type"]
                cat = (row["category"] or "").strip().lower()
                if not cat:
                    # item9: category is NULL for all seeded tenants -> derive bucket
                    cat = _derive_neraca_category(code, atype, row["is_cash"])
                bal = net_bal(row)
                # Raw Cr-Dr arithmetic for revenue/cogs/expense net (handles
                # contra accounts correctly without double-counting):
                #   revenue net = SUM(credit - debit) across ALL REVENUE accts
                #     (Penjualan Cr-normal: positive contrib; Retur Dr-normal: negative)
                #   cogs net    = SUM(debit - credit) across ALL COGS accts
                #     (HPP Dr-normal: positive; Diskon/Retur Pembelian Cr-normal: negative)
                #   expense net = SUM(debit - credit) across ALL EXPENSE accts
                d = int(row["total_debit"] or 0)
                c = int(row["total_credit"] or 0)
                rev_contrib = c - d
                cogs_contrib = d - c
                exp_contrib = d - c

                # PPN Masukan / unearned revenue / akumulasi penyusutan handled
                # by their specific category — drop down to category dispatch.
                if cat == "kas":
                    kas += bal
                elif cat == "bank":
                    bank += bal
                elif cat == "piutang":
                    piutang_usaha += bal
                elif cat == "persediaan":
                    persediaan += bal
                elif cat == "beban_dibayar_dimuka":
                    # Includes PPh Dibayar Dimuka, prepaid expenses
                    beban_dibayar_dimuka += bal
                elif cat == "ppn_masukan":
                    # PPN Masukan is a prepaid tax asset — bucket with prepaid
                    beban_dibayar_dimuka += bal
                elif cat == "akumulasi_penyusutan":
                    akum_penyusutan += abs(bal)
                elif cat == "aset_tetap":
                    # Sub-classify by canonical V154 code (5-digit specific match)
                    if code == "1-20100":
                        tanah += bal
                    elif code == "1-20200":
                        bangunan += bal
                    elif code == "1-20300":
                        kendaraan += bal
                    elif code == "1-20400":
                        peralatan += bal
                    else:
                        # Non-canonical aset_tetap code → lump to peralatan default
                        peralatan += bal
                elif cat == "hutang_usaha":
                    hutang_usaha += bal
                elif cat == "hutang_pajak":
                    hutang_pajak += bal
                elif cat == "ppn_keluaran":
                    # PPN Keluaran is tax payable — bucket with hutang_pajak
                    hutang_pajak += bal
                elif cat == "hutang_gaji":
                    hutang_gaji += bal
                elif cat == "uang_muka_pelanggan":
                    uang_muka_pelanggan += bal
                elif cat == "unearned_revenue":
                    # Pendapatan Diterima Dimuka — bucket with uang_muka_pelanggan
                    uang_muka_pelanggan += bal
                elif cat == "hutang_bank":
                    hutang_bank += bal
                elif cat == "ekuitas":
                    # Sub-classify equity via canonical account_code
                    if code in EQUITY_PRIVE_CODES:
                        prive += bal
                    elif code in EQUITY_LABA_DITAHAN_CODES:
                        laba_ditahan += bal
                    else:
                        # 3-10100, 3-50000 → modal_awal; 3-30000 derived elsewhere
                        modal_awal += bal
                elif cat == "pendapatan" or atype in (
                    "INCOME",
                    "REVENUE",
                    "OTHER_INCOME",
                ):
                    # Net revenue: Cr-natural minus contra Dr (Diskon/Retur)
                    total_revenue += rev_contrib
                elif cat == "beban" and atype == "COGS":
                    # Net COGS: Dr-natural minus contra Cr (Diskon/Retur Pembelian)
                    total_cogs += cogs_contrib
                elif atype == "COGS":
                    total_cogs += cogs_contrib
                elif cat == "beban" or atype in ("EXPENSE", "OTHER_EXPENSE"):
                    # Net expense: Dr-natural minus any Cr contra
                    total_expense += exp_contrib
                else:
                    # No category match + no type fallback → unclassified.
                    # NO silent absorption to kas/hutang_usaha (drop catch-all).
                    unclassified += bal
                    unclassified_codes.append(code)

            if unclassified_codes:
                logger.warning(
                    f"Neraca unclassified accounts: tenant={tenant_id}, "
                    f"codes={unclassified_codes}, total={unclassified}"
                )

            laba_periode_berjalan = total_revenue - total_cogs - total_expense
            total_aset_lancar = (
                kas
                + bank
                + persediaan
                + piutang_usaha
                + beban_dibayar_dimuka
                + uang_muka_pembelian
            )
            total_aset_tetap = peralatan + kendaraan + bangunan + tanah
            total_aset_tetap_neto = total_aset_tetap - akum_penyusutan
            total_aset = total_aset_lancar + total_aset_tetap_neto
            total_kewajiban_jangka_pendek = (
                hutang_usaha
                + hutang_bank_jp
                + uang_muka_pelanggan
                + hutang_pajak
                + hutang_gaji
            )
            total_kewajiban_jangka_panjang = hutang_bank
            total_kewajiban = (
                total_kewajiban_jangka_pendek + total_kewajiban_jangka_panjang
            )
            total_ekuitas = (
                modal_awal + setor_modal - prive + laba_ditahan + laba_periode_berjalan
            )
            is_balanced = abs(total_aset - (total_kewajiban + total_ekuitas)) < 1000
            fixed_total = peralatan + kendaraan + bangunan
            if fixed_total > 0:
                akum_peralatan = int(akum_penyusutan * peralatan / fixed_total)
                akum_kendaraan = int(akum_penyusutan * kendaraan / fixed_total)
                akum_bangunan = akum_penyusutan - akum_peralatan - akum_kendaraan
            else:
                akum_peralatan = akum_kendaraan = akum_bangunan = 0
            logger.info(
                f"Neraca (journal) generated: tenant={tenant_id}, periode={periode}, "
                f"aset={total_aset}, balanced={is_balanced}"
            )
            return NeracaResponse(
                periode=periode,
                tanggal=end_date.strftime("%d %B %Y"),
                aset_lancar=AsetLancarResponse(
                    kas=kas,
                    bank=bank,
                    persediaan=persediaan,
                    piutang_usaha=piutang_usaha,
                    beban_dibayar_dimuka=beban_dibayar_dimuka,
                    uang_muka_pembelian=uang_muka_pembelian,
                    total=total_aset_lancar,
                ),
                aset_tetap=AsetTetapResponse(
                    peralatan=peralatan,
                    akum_penyusutan_peralatan=akum_peralatan,
                    kendaraan=kendaraan,
                    akum_penyusutan_kendaraan=akum_kendaraan,
                    bangunan=bangunan,
                    akum_penyusutan_bangunan=akum_bangunan,
                    tanah=tanah,
                    total=total_aset_tetap,
                    total_neto=total_aset_tetap_neto,
                ),
                total_aset=total_aset,
                kewajiban_jangka_pendek=KewajibanJangkaPendekResponse(
                    hutang_usaha=hutang_usaha,
                    hutang_bank_jangka_pendek=hutang_bank_jp,
                    uang_muka_pelanggan=uang_muka_pelanggan,
                    hutang_pajak=hutang_pajak,
                    hutang_gaji=hutang_gaji,
                    total=total_kewajiban_jangka_pendek,
                ),
                kewajiban_jangka_panjang=KewajibanJangkaPanjangResponse(
                    hutang_bank=hutang_bank,
                    total=total_kewajiban_jangka_panjang,
                ),
                total_kewajiban=total_kewajiban,
                ekuitas=EkuitasResponse(
                    modal_awal=modal_awal,
                    setor_modal=setor_modal,
                    prive=prive,
                    laba_ditahan=laba_ditahan,
                    laba_periode_berjalan=laba_periode_berjalan,
                    total=total_ekuitas,
                ),
                is_balanced=is_balanced,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get neraca (journal) error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to generate neraca report")


@router.get(
    "/arus-kas/{periode}",
    response_model=ArusKasResponse,
    description="Cash Flow from journal entries (Pure Ledger).",
)
async def get_arus_kas(request: Request, periode: str):
    """
    Get Laporan Arus Kas (Cash Flow Statement) for a given period.
    NOW USES JOURNAL ENTRIES (Law 1: Ledger Supremacy).
    Derives cash flow by analyzing journal entries on cash/bank accounts,
    classifying contra-accounts to determine operating/investing/financing.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
        start_date, end_date = await periode_laporan(periode, tenant_id)
        sd = start_date.date() if hasattr(start_date, "date") else start_date
        ed = end_date.date() if hasattr(end_date, "date") else end_date
        pool = await get_pool()
        async with pool.acquire() as conn:
            # V168: cash accounts identified by is_cash=TRUE column (populated
            # at seed_default_coa + backfilled for existing tenants). No more
            # prefix/category heuristic — direct column read.
            cash_accounts = await conn.fetch(
                """
                SELECT id, account_code, name, category FROM chart_of_accounts
                WHERE tenant_id = $1 AND is_active = true
                  AND is_cash = true AND is_header = false
            """,
                tenant_id,
            )
            cash_ids = [r["id"] for r in cash_accounts]
            empty = ArusKasResponse(
                periode=periode,
                tanggal_awal=start_date.strftime("%d %B %Y"),
                tanggal_akhir=end_date.strftime("%d %B %Y"),
                operasi=ArusKasOperasiResponse(
                    penerimaan_penjualan=0,
                    penerimaan_piutang=0,
                    penerimaan_lainnya=0,
                    total_penerimaan=0,
                    pembayaran_kulakan=0,
                    pembayaran_beban_operasi=0,
                    pembayaran_gaji=0,
                    pembayaran_pajak=0,
                    pembayaran_lainnya=0,
                    total_pengeluaran=0,
                    net_arus_kas_operasi=0,
                ),
                investasi=ArusKasInvestasiResponse(
                    penjualan_aset_tetap=0,
                    penerimaan_investasi=0,
                    total_penerimaan=0,
                    pembelian_aset_tetap=0,
                    pengeluaran_investasi=0,
                    total_pengeluaran=0,
                    net_arus_kas_investasi=0,
                ),
                pendanaan=ArusKasPendanaanResponse(
                    setor_modal=0,
                    penerimaan_pinjaman=0,
                    total_penerimaan=0,
                    prive=0,
                    pembayaran_pinjaman=0,
                    pembayaran_bunga=0,
                    total_pengeluaran=0,
                    net_arus_kas_pendanaan=0,
                ),
                kenaikan_bersih_kas=0,
                kas_awal_periode=0,
                kas_akhir_periode=0,
            )
            if not cash_ids:
                return empty

            # Get journal entries that hit cash/bank, with contra-account classification
            cash_flows = await conn.fetch(
                """
                WITH cash_lines AS (
                    SELECT jl.journal_id, jl.debit as cash_debit, jl.credit as cash_credit
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    WHERE je.tenant_id = $1 AND je.status = 'POSTED'
                        AND je.journal_date BETWEEN $2 AND $3
                        AND is_effective_journal(je.id)  -- Track α :593 (Surprise #14 defensive)
                        AND jl.account_id = ANY($4)
                ),
                contra_lines AS (
                    SELECT jl.journal_id, coa.account_type, coa.category, coa.account_code
                    FROM journal_lines jl
                    JOIN journal_entries je ON je.id = jl.journal_id
                    JOIN chart_of_accounts coa ON coa.id = jl.account_id
                    WHERE je.tenant_id = $1 AND je.status = 'POSTED'
                        AND je.journal_date BETWEEN $2 AND $3
                        AND is_effective_journal(je.id)  -- Track α (Surprise #14 defensive)
                        AND jl.account_id != ALL($4)
                        AND jl.journal_id IN (SELECT journal_id FROM cash_lines)
                )
                SELECT cl.journal_id,
                    SUM(cl.cash_debit) as cash_in,
                    SUM(cl.cash_credit) as cash_out,
                    contra.account_type as contra_type,
                    contra.category as contra_category,
                    contra.account_code as contra_code
                FROM cash_lines cl
                LEFT JOIN LATERAL (
                    SELECT account_type, category, account_code
                    FROM contra_lines ct WHERE ct.journal_id = cl.journal_id LIMIT 1
                ) contra ON true
                GROUP BY cl.journal_id, contra.account_type, contra.category, contra.account_code
            """,
                tenant_id,
                sd,
                ed,
                cash_ids,
            )

            # Classify cash flows by contra-account type
            pen_penjualan = pen_piutang = pen_lainnya = 0
            bay_kulakan = bay_beban = bay_gaji = bay_pajak = bay_lainnya = 0
            beli_aset = jual_aset = pen_inv = kel_inv = 0
            setor_modal = prv = pen_pinjaman = bay_pinjaman = bay_bunga = 0

            # V168 refactor: classify cash flow by contra-account category column
            # (Indonesia lowercase, no startswith/substring heuristic).
            # Canonical V154 equity codes for sub-classification.
            EQUITY_PRIVE_CODES_CF = {"3-40000"}

            for row in cash_flows:
                ci = int(row["cash_in"] or 0)
                co = int(row["cash_out"] or 0)
                net = ci - co
                ct = row["contra_type"] or ""
                cc = (row["contra_category"] or "").strip().lower()
                ccode = row["contra_code"] or ""

                # Cash-to-cash transfer (contra is also cash) — skip entirely
                if cc in ("kas", "bank"):
                    continue

                # Operating activities — by contra category
                if cc == "pendapatan" or ct in ("INCOME", "REVENUE", "OTHER_INCOME"):
                    pen_penjualan += net
                elif cc == "piutang":
                    if net > 0:
                        pen_piutang += net
                elif cc == "persediaan" or ct == "COGS":
                    if net < 0:
                        bay_kulakan += abs(net)
                elif cc == "hutang_usaha":
                    # AP payment for inventory/expense — typically outflow
                    if net < 0:
                        bay_kulakan += abs(net)
                    else:
                        pen_lainnya += net
                elif cc in ("hutang_pajak", "ppn_keluaran", "ppn_masukan"):
                    if net < 0:
                        bay_pajak += abs(net)
                elif cc == "hutang_gaji":
                    if net < 0:
                        bay_gaji += abs(net)
                elif cc == "uang_muka_pelanggan" or cc == "unearned_revenue":
                    if net > 0:
                        pen_lainnya += net  # customer advance, operating
                elif cc == "beban":
                    # Sub-classify by canonical code (5-20100 = gaji canonical)
                    if ccode == "5-20100":
                        if net < 0:
                            bay_gaji += abs(net)
                    elif (
                        ccode in ("5-80000",)
                        or ct == "EXPENSE"
                        and ccode.startswith("5-80")
                    ):
                        # Tax expense (rare — non-Operating tax)
                        if net < 0:
                            bay_pajak += abs(net)
                    else:
                        if net < 0:
                            bay_beban += abs(net)
                elif ct == "OTHER_EXPENSE":
                    if net < 0:
                        bay_beban += abs(net)
                # Investing activities
                elif cc in ("aset_tetap", "akumulasi_penyusutan"):
                    if net < 0:
                        beli_aset += abs(net)
                    else:
                        jual_aset += net
                elif cc == "beban_dibayar_dimuka":
                    # Prepaid expense purchase = operating outflow typically
                    if net < 0:
                        bay_beban += abs(net)
                    else:
                        pen_lainnya += net
                # Financing activities
                elif cc == "hutang_bank":
                    if net > 0:
                        pen_pinjaman += net
                    else:
                        bay_pinjaman += abs(net)
                elif cc == "ekuitas":
                    if ccode in EQUITY_PRIVE_CODES_CF:
                        if net < 0:
                            prv += abs(net)
                    else:
                        if net > 0:
                            setor_modal += net
                # Fallback by account_type (defensive — should rarely fire post-V168)
                elif ct in ("ASSET", "RECEIVABLE"):
                    if net > 0:
                        pen_lainnya += net
                    else:
                        bay_lainnya += abs(net)
                elif ct in ("LIABILITY", "PAYABLE"):
                    if net > 0:
                        pen_lainnya += net
                    else:
                        bay_lainnya += abs(net)
                elif ct == "EQUITY":
                    if net > 0:
                        setor_modal += net
                else:
                    # Truly unclassified (no category + no type)
                    if net > 0:
                        pen_lainnya += net
                    else:
                        bay_lainnya += abs(net)

            # Compute totals
            tpo = pen_penjualan + pen_piutang + pen_lainnya
            tko = bay_kulakan + bay_beban + bay_gaji + bay_pajak + bay_lainnya
            nop = tpo - tko

            tpi = jual_aset + pen_inv
            tki = beli_aset + kel_inv
            niv = tpi - tki

            tpf = setor_modal + pen_pinjaman
            tkf = prv + bay_pinjaman + bay_bunga
            nfn = tpf - tkf

            kenaikan = nop + niv + nfn

            # Opening cash balance from journals before period
            kas_awal = await conn.fetchval(
                """
                SELECT COALESCE(SUM(jl.debit - jl.credit), 0)::BIGINT
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1 AND je.status = 'POSTED'
                    AND je.journal_date < $2 AND jl.account_id = ANY($3)
            """,
                tenant_id,
                sd,
                cash_ids,
            )
            kav = int(kas_awal or 0)

            logger.info(
                f"Arus Kas (journal) generated: tenant={tenant_id}, periode={periode}, "
                f"kas_akhir={kav + kenaikan}"
            )

            return ArusKasResponse(
                periode=periode,
                tanggal_awal=start_date.strftime("%d %B %Y"),
                tanggal_akhir=end_date.strftime("%d %B %Y"),
                operasi=ArusKasOperasiResponse(
                    penerimaan_penjualan=pen_penjualan,
                    penerimaan_piutang=pen_piutang,
                    penerimaan_lainnya=pen_lainnya,
                    total_penerimaan=tpo,
                    pembayaran_kulakan=bay_kulakan,
                    pembayaran_beban_operasi=bay_beban,
                    pembayaran_gaji=bay_gaji,
                    pembayaran_pajak=bay_pajak,
                    pembayaran_lainnya=bay_lainnya,
                    total_pengeluaran=tko,
                    net_arus_kas_operasi=nop,
                ),
                investasi=ArusKasInvestasiResponse(
                    penjualan_aset_tetap=jual_aset,
                    penerimaan_investasi=pen_inv,
                    total_penerimaan=tpi,
                    pembelian_aset_tetap=beli_aset,
                    pengeluaran_investasi=kel_inv,
                    total_pengeluaran=tki,
                    net_arus_kas_investasi=niv,
                ),
                pendanaan=ArusKasPendanaanResponse(
                    setor_modal=setor_modal,
                    penerimaan_pinjaman=pen_pinjaman,
                    total_penerimaan=tpf,
                    prive=prv,
                    pembayaran_pinjaman=bay_pinjaman,
                    pembayaran_bunga=bay_bunga,
                    total_pengeluaran=tkf,
                    net_arus_kas_pendanaan=nfn,
                ),
                kenaikan_bersih_kas=kenaikan,
                kas_awal_periode=kav,
                kas_akhir_periode=kav + kenaikan,
            )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get arus kas (journal) error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate arus kas report"
        )


@router.get(
    "/laba-rugi/{periode}",
    response_model=LabaRugiResponse,
    description="Income Statement from journal entries (Pure Ledger).",
)
async def get_laba_rugi(
    request: Request,
    periode: str,
    basis: Optional[Literal["cash", "accrual"]] = Query(
        default=None,
        description="Accounting basis: 'cash' or 'accrual'. If not specified, uses tenant default.",
    ),
):
    """
    Get Laporan Laba Rugi (Income Statement) for a given period.
    NOW USES JOURNAL ENTRIES (Law 1: Ledger Supremacy).
    Uses get_revenue_by_basis / get_expenses_by_basis SQL functions.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
        start_date, end_date = await periode_laporan(periode, tenant_id)
        sd = start_date.date() if hasattr(start_date, "date") else start_date
        ed = end_date.date() if hasattr(end_date, "date") else end_date
        conn = await get_db_connection()
        try:
            if basis is None:
                settings_row = await conn.fetchrow(
                    "SELECT default_report_basis FROM accounting_settings WHERE tenant_id = $1",
                    tenant_id,
                )
                basis = (
                    settings_row["default_report_basis"] if settings_row else "accrual"
                )

            if await _legacy_psak_nyala(conn, tenant_id):   # laporan_legacy_psak_v1: angka = report_engine PSAK, bentuk tetap
                from ..services.report_engine import legacy_psak as LP
                from ..services.report_engine.income_statement import hitung_laba_rugi
                m = await hitung_laba_rugi(conn, tenant_id, sd.isoformat(), ed.isoformat(), basis)
                return LabaRugiResponse(**LP.laba_rugi(m, periode))

            # Get revenue using journal-based SQL function
            revenue_rows = await conn.fetch(
                "SELECT * FROM get_revenue_by_basis($1, $2, $3, $4)",
                tenant_id,
                sd,
                ed,
                basis,
            )
            total_revenue = sum(int(r["total_amount"]) for r in revenue_rows)

            # Get expenses using journal-based SQL function
            expense_rows = await conn.fetch(
                "SELECT * FROM get_expenses_by_basis($1, $2, $3, $4)",
                tenant_id,
                sd,
                ed,
                basis,
            )

            # Classify expenses by account name keywords
            total_cogs = beban_gaji = beban_sewa = beban_listrik = 0
            beban_transportasi = beban_penyusutan = beban_bunga = beban_lainnya = 0

            for r in expense_rows:
                amount = int(r["total_amount"])
                account_type = await conn.fetchval(
                    "SELECT account_type FROM chart_of_accounts WHERE id = $1",
                    r["account_id"],
                )
                aname = (r["account_name"] or "").lower()

                if account_type == "COGS":
                    total_cogs += amount
                elif "gaji" in aname or "salary" in aname or "payroll" in aname:
                    beban_gaji += amount
                elif "sewa" in aname or "rent" in aname:
                    beban_sewa += amount
                elif (
                    "listrik" in aname
                    or "utilitas" in aname
                    or "utility" in aname
                    or "electricity" in aname
                ):
                    beban_listrik += amount
                elif "transportasi" in aname or "transport" in aname:
                    beban_transportasi += amount
                elif (
                    "penyusutan" in aname
                    or "depreciation" in aname
                    or "amortization" in aname
                ):
                    beban_penyusutan += amount
                elif "bunga" in aname or "interest" in aname:
                    beban_bunga += amount
                else:
                    beban_lainnya += amount

            # Get other income from journals
            other_income_val = await conn.fetchval(
                """
                SELECT COALESCE(SUM(jl.credit - jl.debit), 0)::BIGINT
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE je.tenant_id = $1
                    AND je.journal_date BETWEEN $2 AND $3
                    AND coa.account_type = 'OTHER_INCOME'
            """,
                tenant_id,
                sd,
                ed,
            )
            pendapatan_lainnya = int(other_income_val or 0)

            # Compute all P&L figures
            total_pendapatan = total_revenue + pendapatan_lainnya
            laba_kotor = total_revenue - total_cogs
            total_beban = (
                beban_gaji
                + beban_sewa
                + beban_listrik
                + beban_transportasi
                + beban_penyusutan
                + beban_lainnya
            )
            laba_operasional = laba_kotor - total_beban
            pendapatan_bunga = 0
            laba_bersih = (
                laba_operasional + pendapatan_lainnya + pendapatan_bunga - beban_bunga
            )

            margin_laba_kotor = (
                (laba_kotor / total_pendapatan * 100) if total_pendapatan > 0 else 0.0
            )
            margin_laba_bersih = (
                (laba_bersih / total_pendapatan * 100) if total_pendapatan > 0 else 0.0
            )

            logger.info(
                f"Laba Rugi (journal) generated: tenant={tenant_id}, periode={periode}, "
                f"basis={basis}, laba_bersih={laba_bersih}"
            )

            return LabaRugiResponse(
                periode=periode,
                pendapatan_penjualan=total_revenue,
                diskon_penjualan=0,
                pendapatan_lainnya=pendapatan_lainnya,
                total_pendapatan=total_pendapatan,
                hpp=total_cogs,
                laba_kotor=laba_kotor,
                beban_gaji=beban_gaji,
                beban_sewa=beban_sewa,
                beban_listrik=beban_listrik,
                beban_transportasi=beban_transportasi,
                beban_penyusutan=beban_penyusutan,
                beban_lainnya=beban_lainnya,
                total_beban=total_beban,
                laba_operasional=laba_operasional,
                pendapatan_bunga=pendapatan_bunga,
                beban_bunga=beban_bunga,
                laba_bersih=laba_bersih,
                margin_laba_kotor=round(margin_laba_kotor, 2),
                margin_laba_bersih=round(margin_laba_bersih, 2),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get laba rugi (journal) error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate laba rugi report"
        )


@router.get("/health")
async def health_check():
    """Health check endpoint"""
    return {"status": "healthy", "service": "reports_router"}


# ========================================
# Trial Balance (using AccountingFacade)
# ========================================


class TrialBalanceAccountRow(BaseModel):
    """Single account row in trial balance."""

    account_id: str
    account_code: str
    account_name: str
    account_type: str
    normal_balance: str
    total_debit: float
    total_credit: float
    balance: float
    # L3 (aditif): kolom sajian server + teks; label dari SATU peta
    debit_saldo: Optional[str] = None
    kredit_saldo: Optional[str] = None
    debit_tampil: Optional[str] = None
    kredit_tampil: Optional[str] = None

    @computed_field
    @property
    def tipe_label(self) -> str:
        return _B.tipe_label(self.account_type)

    @computed_field
    @property
    def saldo_normal_label(self) -> str:
        return _B.saldo_normal_label(self.normal_balance)


class TrialBalanceResponse(BaseModel):
    """Trial Balance report response."""

    tenant_id: str
    as_of_date: str
    period_id: Optional[str] = None
    total_debit: float
    total_credit: float
    is_balanced: bool
    account_count: int
    accounts: List[TrialBalanceAccountRow]
    # L3 (aditif)
    judul: Optional[str] = None
    per_tanggal: Optional[str] = None
    per_text: Optional[str] = None
    total_debit_saldo: Optional[str] = None
    total_kredit_saldo: Optional[str] = None
    total_debit_tampil: Optional[str] = None
    total_kredit_tampil: Optional[str] = None
    selisih: Optional[str] = None
    status_text: Optional[str] = None


class TrialBalanceSummaryByType(BaseModel):
    """Summary for a single account type."""

    total_debit: float
    total_credit: float
    balance: float
    account_count: int


class TrialBalanceSummaryResponse(BaseModel):
    """Trial Balance summary grouped by account type."""

    tenant_id: str
    as_of_date: str
    total_debit: float
    total_credit: float
    is_balanced: bool
    by_type: dict


@router.get("/trial-balance", response_model=TrialBalanceResponse)
async def get_trial_balance(
    request: Request,
    as_of: Optional[date] = Query(default=None, description="Per tanggal (bawaan: tanggal bisnis tenant)"),
    as_of_date: Optional[date] = Query(default=None, description="Alias as_of (yang dikirim FE)"),
):
    """Neraca Saldo per tanggal dari jurnal POSTED (gelombang 4 L3; services/neraca_saldo).

    Dulu lewat facade -> fungsi DB get_trial_balance() yang ikut menjumlah baris jurnal VOID/DRAFT/masa depan dan mengabaikan
    as_of_date dari FE. Medan lama tetap; teks tampil server aditif. Pool + transaksi READ ONLY; 500 tanpa str(e).
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        from ..services import neraca_saldo as NS
        from ..services.uang_presisi import presisi_tenant

        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction(readonly=True):
                per = as_of or as_of_date or await tanggal_dokumen(conn, tenant_id)
                return await NS.neraca_saldo(conn, tenant_id, per, await presisi_tenant(conn, tenant_id))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get trial balance error: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate trial balance report"
        )


@router.get("/trial-balance/summary", response_model=TrialBalanceSummaryResponse)
async def get_trial_balance_summary(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """
    Get Trial Balance summary grouped by account type.

    Useful for quick overview and balance sheet preparation.
    Returns totals for ASSET, LIABILITY, EQUITY, INCOME, EXPENSE.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        facade = await get_facade()
        result = await facade.get_trial_balance_summary(
            tenant_id=tenant_id, as_of_date=as_of
        )

        logger.info(
            f"Trial Balance Summary generated: tenant={tenant_id}, "
            f"balanced={result['is_balanced']}"
        )

        return TrialBalanceSummaryResponse(
            tenant_id=result["tenant_id"],
            as_of_date=result["as_of_date"],
            total_debit=result["total_debit"],
            total_credit=result["total_credit"],
            is_balanced=result["is_balanced"],
            by_type=result["by_type"],
        )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get trial balance summary error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate trial balance summary"
        )


# ========================================
# Enhanced Trial Balance (Neraca Saldo) - Full Report Format
# ========================================


class TrialBalanceAccountEnhanced(BaseModel):
    """Enhanced account row with opening/period/closing columns."""

    id: str
    account_code: str
    account_name: str
    account_type: str
    category: str
    level: int = 2
    is_header: bool = False
    parent_id: Optional[str] = None
    normal_balance: Optional[str] = None  # L3: saldo normal dari CoA

    # Opening balances (start of period)
    opening_debit: float = 0
    opening_credit: float = 0

    # Period movements
    period_debit: float = 0
    period_credit: float = 0

    # Closing balances (end of period)
    closing_debit: float = 0
    closing_credit: float = 0

    # Display
    indent_level: int = 0

    @computed_field
    @property
    def tipe_label(self) -> str:
        return _B.tipe_label(self.account_type)

    @computed_field
    @property
    def saldo_normal_label(self) -> str:
        return _B.saldo_normal_label(self.normal_balance)


class TrialBalanceByTypeTotal(BaseModel):
    """Totals for a single account type."""

    count: int
    closing_debit: float
    closing_credit: float


class TrialBalanceSummaryEnhanced(BaseModel):
    """Enhanced summary with opening/period/closing totals."""

    total_opening_debit: float
    total_opening_credit: float
    opening_difference: float
    is_opening_balanced: bool

    total_period_debit: float
    total_period_credit: float
    period_difference: float
    is_period_balanced: bool

    total_closing_debit: float
    total_closing_credit: float
    closing_difference: float
    is_closing_balanced: bool

    is_fully_balanced: bool
    account_count: int
    by_type: dict


class TrialBalanceFullReport(BaseModel):
    """Full trial balance report structure."""

    id: str
    report_date: str
    generated_at: str
    period_id: Optional[str] = None
    period_name: Optional[str] = None
    period_start_date: Optional[str] = None
    period_end_date: Optional[str] = None
    accounts: List[TrialBalanceAccountEnhanced]
    summary: TrialBalanceSummaryEnhanced
    include_zero_balance: bool
    group_by_type: bool


class TrialBalanceFullResponse(BaseModel):
    """API response wrapper."""

    data: TrialBalanceFullReport


@router.get("/trial-balance/full", response_model=TrialBalanceFullResponse)
async def get_trial_balance_full(
    request: Request,
    period_id: Optional[str] = Query(default=None, description="Period ID (UUID)"),
    show_zero_balance: bool = Query(
        default=False, description="Include accounts with zero balance"
    ),
    group_by_type: bool = Query(default=True, description="Group accounts by type"),
):
    """
    Get comprehensive Trial Balance report with opening/period/closing columns.

    This enhanced endpoint returns:
    - Opening balances (at period start)
    - Period movements (transactions during period)
    - Closing balances (opening + movements)
    - Summary totals by account type

    Query Parameters:
    - period_id: Optional fiscal period UUID (default: current open period)
    - show_zero_balance: Include accounts with zero balance (default: false)
    - group_by_type: Group accounts by type (default: true)
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()
        async with pool.acquire() as conn:
            # Get period info
            if period_id:
                period_row = await conn.fetchrow(
                    """SELECT id, period_name as name, start_date, end_date
                       FROM fiscal_periods WHERE id = $1 AND tenant_id = $2""",
                    uuid.UUID(period_id),
                    tenant_id,
                )
            else:
                # Get current open period
                period_row = await conn.fetchrow(
                    """SELECT id, period_name as name, start_date, end_date
                       FROM fiscal_periods
                       WHERE tenant_id = $1 AND status = 'OPEN'
                       ORDER BY start_date DESC LIMIT 1""",
                    tenant_id,
                )

            if not period_row:
                # Fallback to current month if no period found
                # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
                today = await tanggal_dokumen(conn, tenant_id)
                period_start = date(today.year, today.month, 1)
                _, last_day = monthrange(today.year, today.month)
                period_end = date(today.year, today.month, last_day)
                period_name = today.strftime("%B %Y")
                period_id_val = None
            else:
                period_start = period_row["start_date"]
                period_end = period_row["end_date"]
                period_name = period_row["name"]
                period_id_val = str(period_row["id"])

            # Get all accounts with balances
            accounts_query = """
                WITH account_balances AS (
                    SELECT
                        coa.id,
                        coa.account_code as code,
                        coa.name as account_name,
                        coa.account_type,
                        coa.category,
                        coa.level,
                        coa.is_header,
                        coa.parent_code as parent_id,
                        coa.normal_balance,
                        -- Opening balance (before period start)
                        COALESCE(SUM(CASE WHEN je.journal_date < $2 THEN jl.debit ELSE 0 END), 0) as opening_debit,
                        COALESCE(SUM(CASE WHEN je.journal_date < $2 THEN jl.credit ELSE 0 END), 0) as opening_credit,
                        -- Period movements (within period)
                        COALESCE(SUM(CASE WHEN je.journal_date >= $2 AND je.journal_date <= $3 THEN jl.debit ELSE 0 END), 0) as period_debit,
                        COALESCE(SUM(CASE WHEN je.journal_date >= $2 AND je.journal_date <= $3 THEN jl.credit ELSE 0 END), 0) as period_credit
                    FROM chart_of_accounts coa
                    LEFT JOIN journal_lines jl ON jl.account_id = coa.id
                    LEFT JOIN journal_entries je ON je.id = jl.journal_id
                        AND je.status = 'POSTED'
                        AND je.journal_date <= $3
                    -- BL-07: include inactive accounts that still carry a
                    -- posted balance (je.id IS NOT NULL = has in-scope posted
                    -- line) so their leg is not dropped -> phantom imbalance.
                    -- Zero-balance inactive accounts are skipped Python-side
                    -- via the show_zero_balance / closing==0 filter below.
                    WHERE coa.tenant_id = $1
                      AND (coa.is_active = true OR je.id IS NOT NULL)
                    GROUP BY coa.id, coa.account_code, coa.name, coa.account_type, coa.category, coa.level, coa.is_header, coa.parent_code, coa.normal_balance
                )
                SELECT *,
                    opening_debit + period_debit as closing_debit,
                    opening_credit + period_credit as closing_credit
                FROM account_balances
                ORDER BY code
            """

            rows = await conn.fetch(accounts_query, tenant_id, period_start, period_end)

            accounts = []
            summary = {
                "total_opening_debit": 0,
                "total_opening_credit": 0,
                "total_period_debit": 0,
                "total_period_credit": 0,
                "total_closing_debit": 0,
                "total_closing_credit": 0,
                "by_type": {
                    "asset": {"count": 0, "closing_debit": 0, "closing_credit": 0},
                    "liability": {"count": 0, "closing_debit": 0, "closing_credit": 0},
                    "equity": {"count": 0, "closing_debit": 0, "closing_credit": 0},
                    "revenue": {"count": 0, "closing_debit": 0, "closing_credit": 0},
                    "expense": {"count": 0, "closing_debit": 0, "closing_credit": 0},
                },
            }

            # Map DB types to frontend types
            type_mapping = {
                "ASSET": "asset",
                "LIABILITY": "liability",
                "EQUITY": "equity",
                "INCOME": "revenue",
                "REVENUE": "revenue",
                "EXPENSE": "expense",
            }

            for row in rows:
                # dulu int(): sen terpotong di SEMUA kolom uang (tiket L3 10 Nov); kini Decimal, medan tetap angka
                opening_d = Decimal(str(row["opening_debit"] or 0))
                opening_c = Decimal(str(row["opening_credit"] or 0))
                period_d = Decimal(str(row["period_debit"] or 0))
                period_c = Decimal(str(row["period_credit"] or 0))
                closing_d = Decimal(str(row["closing_debit"] or 0))
                closing_c = Decimal(str(row["closing_credit"] or 0))

                # Skip zero balance accounts unless requested
                if not show_zero_balance and not row["is_header"]:
                    if (
                        closing_d == 0
                        and closing_c == 0
                        and period_d == 0
                        and period_c == 0
                    ):
                        continue

                acc_type = type_mapping.get(
                    row["account_type"], row["account_type"].lower()
                )
                category = row["category"] or acc_type

                account = {
                    "id": str(row["id"]),
                    "account_code": row["code"],
                    "account_name": row["account_name"],
                    "account_type": acc_type,
                    "category": category.lower() if category else acc_type,
                    "level": row["level"] or 2,
                    "is_header": row["is_header"] or False,
                    "parent_id": str(row["parent_id"]) if row["parent_id"] else None,
                    "normal_balance": row["normal_balance"],
                    "opening_debit": opening_d,
                    "opening_credit": opening_c,
                    "period_debit": period_d,
                    "period_credit": period_c,
                    "closing_debit": closing_d,
                    "closing_credit": closing_c,
                    "indent_level": (row["level"] or 2) - 1,
                }
                accounts.append(account)

                # Update summary (only for non-header accounts)
                if not row["is_header"]:
                    summary["total_opening_debit"] += opening_d
                    summary["total_opening_credit"] += opening_c
                    summary["total_period_debit"] += period_d
                    summary["total_period_credit"] += period_c
                    summary["total_closing_debit"] += closing_d
                    summary["total_closing_credit"] += closing_c

                    if acc_type in summary["by_type"]:
                        summary["by_type"][acc_type]["count"] += 1
                        summary["by_type"][acc_type]["closing_debit"] += closing_d
                        summary["by_type"][acc_type]["closing_credit"] += closing_c

            # Calculate differences and balanced flags
            summary["opening_difference"] = (
                summary["total_opening_debit"] - summary["total_opening_credit"]
            )
            summary["is_opening_balanced"] = abs(summary["opening_difference"]) < 0.01

            summary["period_difference"] = (
                summary["total_period_debit"] - summary["total_period_credit"]
            )
            summary["is_period_balanced"] = abs(summary["period_difference"]) < 0.01

            summary["closing_difference"] = (
                summary["total_closing_debit"] - summary["total_closing_credit"]
            )
            summary["is_closing_balanced"] = abs(summary["closing_difference"]) < 0.01

            summary["is_fully_balanced"] = (
                summary["is_opening_balanced"]
                and summary["is_period_balanced"]
                and summary["is_closing_balanced"]
            )
            summary["account_count"] = len(
                [a for a in accounts if not a.get("is_header")]
            )

            report = {
                "id": f"tb-{period_id_val or 'current'}-{datetime.utcnow().strftime('%Y%m%d%H%M%S')}",
                "report_date": datetime.utcnow().isoformat(),
                "generated_at": datetime.utcnow().isoformat(),
                "period_id": period_id_val,
                "period_name": period_name,
                "period_start_date": period_start.isoformat() if period_start else None,
                "period_end_date": period_end.isoformat() if period_end else None,
                "accounts": accounts,
                "summary": summary,
                "include_zero_balance": show_zero_balance,
                "group_by_type": group_by_type,
            }

            logger.info(
                f"Trial Balance Full report generated: tenant={tenant_id}, "
                f"period={period_name}, accounts={len(accounts)}, "
                f"balanced={summary['is_fully_balanced']}"
            )

            return {"data": report}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get trial balance full error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate trial balance report"
        )


# ========================================
# Accounting Settings
# ========================================


@router.get(
    "/accounting-settings",
    deprecated=True,
    description="DEPRECATED: Use GET /api/settings/accounting instead",
)
@router.get("/accounting-settings-old", response_model=AccountingSettingsDetailResponse)
async def get_accounting_settings(request: Request):
    """
    Get tenant's accounting settings.

    Returns current settings including:
    - default_report_basis: 'cash' or 'accrual'
    - fiscal_year_start_month: 1-12
    - base_currency_code: 3-letter currency code
    - number/date formatting preferences
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        conn = await get_db_connection()
        try:
            # Get or create settings for tenant
            row = await conn.fetchrow(
                """
                SELECT * FROM accounting_settings WHERE tenant_id = $1
            """,
                tenant_id,
            )

            if not row:
                # Create default settings
                new_id = str(uuid.uuid4())
                await conn.execute(
                    """
                    INSERT INTO accounting_settings (id, tenant_id)
                    VALUES ($1, $2)
                """,
                    new_id,
                    tenant_id,
                )

                row = await conn.fetchrow(
                    """
                    SELECT * FROM accounting_settings WHERE tenant_id = $1
                """,
                    tenant_id,
                )

            return AccountingSettingsDetailResponse(
                success=True,
                data=AccountingSettingsResponse(
                    id=str(row["id"]),
                    tenant_id=row["tenant_id"],
                    default_report_basis=row["default_report_basis"] or "accrual",
                    fiscal_year_start_month=row["fiscal_year_start_month"] or 1,
                    base_currency_code=row["base_currency_code"] or "IDR",
                    decimal_places=row["decimal_places"] or 0,
                    thousand_separator=row["thousand_separator"] or ".",
                    decimal_separator=row["decimal_separator"] or ",",
                    date_format=row["date_format"] or "DD/MM/YYYY",
                    created_at=row["created_at"].isoformat()
                    if row["created_at"]
                    else "",
                    updated_at=row["updated_at"].isoformat()
                    if row["updated_at"]
                    else "",
                ),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get accounting settings error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get accounting settings")


@router.patch(
    "/accounting-settings",
    deprecated=True,
    description="DEPRECATED: Use PATCH /api/settings/accounting instead",
    response_model=AccountingSettingsDetailResponse,
)
async def update_accounting_settings(
    request: Request, data: UpdateAccountingSettingsRequest
):
    """
    Update tenant's accounting settings.

    Updatable fields:
    - default_report_basis: 'cash' or 'accrual'
    - fiscal_year_start_month: 1-12
    - base_currency_code: 3-letter currency code
    - decimal_places, thousand_separator, decimal_separator
    - date_format
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        conn = await get_db_connection()
        try:
            # Ensure settings exist
            existing = await conn.fetchrow(
                """
                SELECT id FROM accounting_settings WHERE tenant_id = $1
            """,
                tenant_id,
            )

            if not existing:
                new_id = str(uuid.uuid4())
                await conn.execute(
                    """
                    INSERT INTO accounting_settings (id, tenant_id)
                    VALUES ($1, $2)
                """,
                    new_id,
                    tenant_id,
                )

            # Build dynamic update
            updates = []
            params = [tenant_id]
            param_idx = 2

            if data.default_report_basis is not None:
                updates.append(f"default_report_basis = ${param_idx}")
                params.append(data.default_report_basis)
                param_idx += 1

            if data.fiscal_year_start_month is not None:
                updates.append(f"fiscal_year_start_month = ${param_idx}")
                params.append(data.fiscal_year_start_month)
                param_idx += 1

            if data.base_currency_code is not None:
                updates.append(f"base_currency_code = ${param_idx}")
                params.append(data.base_currency_code)
                param_idx += 1

            if data.decimal_places is not None:
                updates.append(f"decimal_places = ${param_idx}")
                params.append(data.decimal_places)
                param_idx += 1

            if data.thousand_separator is not None:
                updates.append(f"thousand_separator = ${param_idx}")
                params.append(data.thousand_separator)
                param_idx += 1

            if data.decimal_separator is not None:
                updates.append(f"decimal_separator = ${param_idx}")
                params.append(data.decimal_separator)
                param_idx += 1

            if data.date_format is not None:
                updates.append(f"date_format = ${param_idx}")
                params.append(data.date_format)
                param_idx += 1

            if updates:
                updates.append("updated_at = NOW()")
                update_sql = f"""
                    UPDATE accounting_settings
                    SET {', '.join(updates)}
                    WHERE tenant_id = $1
                """
                await conn.execute(update_sql, *params)

            # Fetch updated settings
            row = await conn.fetchrow(
                """
                SELECT * FROM accounting_settings WHERE tenant_id = $1
            """,
                tenant_id,
            )

            logger.info(f"Accounting settings updated: tenant={tenant_id}")

            return AccountingSettingsDetailResponse(
                success=True,
                data=AccountingSettingsResponse(
                    id=str(row["id"]),
                    tenant_id=row["tenant_id"],
                    default_report_basis=row["default_report_basis"] or "accrual",
                    fiscal_year_start_month=row["fiscal_year_start_month"] or 1,
                    base_currency_code=row["base_currency_code"] or "IDR",
                    decimal_places=row["decimal_places"] or 0,
                    thousand_separator=row["thousand_separator"] or ".",
                    decimal_separator=row["decimal_separator"] or ",",
                    date_format=row["date_format"] or "DD/MM/YYYY",
                    created_at=row["created_at"].isoformat()
                    if row["created_at"]
                    else "",
                    updated_at=row["updated_at"].isoformat()
                    if row["updated_at"]
                    else "",
                ),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Update accounting settings error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to update accounting settings"
        )


# ========================================
# Cash/Accrual Profit & Loss (Journal-based)
# ========================================


@router.get("/profit-loss/{periode}", response_model=ProfitLossReportResponse)
async def get_profit_loss_by_basis(
    request: Request,
    periode: str,
    basis: Optional[Literal["cash", "accrual"]] = Query(
        default=None,
        description="Accounting basis: 'cash' or 'accrual'. If not specified, uses tenant's default.",
    ),
):
    """
    Get Profit & Loss report using journal entries with specified accounting basis.

    This endpoint uses the proper double-entry journal data rather than legacy transaksi_harian.

    **Accrual basis** (default):
    - Revenue recognized when invoice is issued
    - Expenses recognized when bill is recorded

    **Cash basis**:
    - Revenue recognized when payment is received
    - Expenses recognized when payment is made
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        start_date, end_date = await periode_laporan(periode, tenant_id)
        # Convert to unix timestamp (milliseconds) for bigint column
        start_ts = int(start_date.timestamp() * 1000)  # noqa: F841
        end_ts = int(end_date.timestamp() * 1000)  # noqa: F841
        conn = await get_db_connection()

        try:
            # Get default basis if not specified
            if basis is None:
                settings_row = await conn.fetchrow(
                    """
                    SELECT default_report_basis FROM accounting_settings
                    WHERE tenant_id = $1
                """,
                    tenant_id,
                )
                basis = (
                    settings_row["default_report_basis"] if settings_row else "accrual"
                )

            # Set tenant context for RLS

            # Query revenue using helper function
            revenue_rows = await conn.fetch(
                """
                SELECT * FROM get_revenue_by_basis($1, $2, $3, $4)
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
                basis,
            )

            revenue_accounts = [
                ReportAccountLine(
                    account_id=str(r["account_id"]),
                    account_code=r["account_code"],
                    account_name=r["account_name"],
                    amount=int(r["total_amount"]),
                )
                for r in revenue_rows
            ]
            total_revenue = sum(int(r["total_amount"]) for r in revenue_rows)

            # Query expenses using helper function
            expense_rows = await conn.fetch(
                """
                SELECT * FROM get_expenses_by_basis($1, $2, $3, $4)
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
                basis,
            )

            # Separate into categories
            cogs_accounts = []
            operating_expense_accounts = []
            other_expense_accounts = []
            total_cogs = 0
            total_operating_expenses = 0
            total_other_expenses = 0

            for r in expense_rows:
                account_type = await conn.fetchval(
                    """
                    SELECT account_type FROM chart_of_accounts WHERE id = $1
                """,
                    r["account_id"],
                )

                line = ReportAccountLine(
                    account_id=str(r["account_id"]),
                    account_code=r["account_code"],
                    account_name=r["account_name"],
                    amount=int(r["total_amount"]),
                )

                if account_type == "COGS":
                    cogs_accounts.append(line)
                    total_cogs += int(r["total_amount"])
                elif account_type == "OTHER_EXPENSE":
                    other_expense_accounts.append(line)
                    total_other_expenses += int(r["total_amount"])
                else:  # EXPENSE
                    operating_expense_accounts.append(line)
                    total_operating_expenses += int(r["total_amount"])

            # Query other income (interest, forex gains, etc.)
            other_income_rows = await conn.fetch(
                """
                SELECT
                    jl.account_id,
                    coa.account_code,
                    coa.name as account_name,
                    SUM(jl.credit - jl.debit)::BIGINT as total_amount
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE je.tenant_id = $1
                AND je.journal_date BETWEEN $2 AND $3
                AND coa.account_type = 'OTHER_INCOME'
                GROUP BY jl.account_id, coa.account_code, coa.name
                HAVING SUM(jl.credit - jl.debit) != 0
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            other_income_accounts = [
                ReportAccountLine(
                    account_id=str(r["account_id"]),
                    account_code=r["account_code"],
                    account_name=r["account_name"],
                    amount=int(r["total_amount"]),
                )
                for r in other_income_rows
            ]
            total_other_income = sum(int(r["total_amount"]) for r in other_income_rows)

            # Calculate totals
            gross_profit = total_revenue - total_cogs
            operating_income = gross_profit - total_operating_expenses
            net_income_before_tax = (
                operating_income + total_other_income - total_other_expenses
            )
            net_income = net_income_before_tax  # Tax handling can be added later

            logger.info(
                f"Profit/Loss generated: tenant={tenant_id}, periode={periode}, basis={basis}, net_income={net_income}"
            )

            return ProfitLossReportResponse(
                success=True,
                data=ProfitLossReport(
                    period=periode,
                    basis=basis,
                    revenue=RevenueExpenseSection(
                        accounts=revenue_accounts, total=total_revenue
                    ),
                    cost_of_goods_sold=RevenueExpenseSection(
                        accounts=cogs_accounts, total=total_cogs
                    ),
                    gross_profit=gross_profit,
                    operating_expenses=RevenueExpenseSection(
                        accounts=operating_expense_accounts,
                        total=total_operating_expenses,
                    ),
                    operating_income=operating_income,
                    other_income=RevenueExpenseSection(
                        accounts=other_income_accounts, total=total_other_income
                    ),
                    other_expenses=RevenueExpenseSection(
                        accounts=other_expense_accounts, total=total_other_expenses
                    ),
                    net_income_before_tax=net_income_before_tax,
                    tax_expense=0,
                    net_income=net_income,
                ),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get profit/loss error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate profit/loss report"
        )


# ========================================
# Cash vs Accrual Comparison
# ========================================


@router.get("/comparison/{periode}", response_model=ComparisonReportResponse)
async def get_cash_accrual_comparison(request: Request, periode: str):
    """
    Get side-by-side comparison of Cash vs Accrual basis for a period.

    Useful for understanding timing differences and their impact on reported income.
    Shows the difference in revenue, expenses, and net income between the two methods.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        start_date, end_date = await periode_laporan(periode, tenant_id)
        # Convert to unix timestamp (milliseconds) for bigint column
        start_ts = int(start_date.timestamp() * 1000)  # noqa: F841
        end_ts = int(end_date.timestamp() * 1000)  # noqa: F841
        conn = await get_db_connection()

        try:

            # Get revenue for both bases
            cash_revenue = await conn.fetch(
                """
                SELECT * FROM get_revenue_by_basis($1, $2, $3, 'cash')
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            accrual_revenue = await conn.fetch(
                """
                SELECT * FROM get_revenue_by_basis($1, $2, $3, 'accrual')
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            # Get expenses for both bases
            cash_expenses = await conn.fetch(
                """
                SELECT * FROM get_expenses_by_basis($1, $2, $3, 'cash')
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            accrual_expenses = await conn.fetch(
                """
                SELECT * FROM get_expenses_by_basis($1, $2, $3, 'accrual')
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            # Build comparison dictionaries
            def build_comparison(cash_rows, accrual_rows) -> ComparisonSection:
                all_accounts = {}

                for r in cash_rows:
                    key = str(r["account_id"])
                    all_accounts[key] = {
                        "account_id": key,
                        "account_code": r["account_code"],
                        "account_name": r["account_name"],
                        "cash_amount": int(r["total_amount"]),
                        "accrual_amount": 0,
                    }

                for r in accrual_rows:
                    key = str(r["account_id"])
                    if key in all_accounts:
                        all_accounts[key]["accrual_amount"] = int(r["total_amount"])
                    else:
                        all_accounts[key] = {
                            "account_id": key,
                            "account_code": r["account_code"],
                            "account_name": r["account_name"],
                            "cash_amount": 0,
                            "accrual_amount": int(r["total_amount"]),
                        }

                lines = []
                for acc in all_accounts.values():
                    acc["difference"] = acc["accrual_amount"] - acc["cash_amount"]
                    lines.append(ComparisonLine(**acc))

                cash_total = sum(a["cash_amount"] for a in all_accounts.values())
                accrual_total = sum(a["accrual_amount"] for a in all_accounts.values())

                return ComparisonSection(
                    accounts=lines,
                    cash_total=cash_total,
                    accrual_total=accrual_total,
                    difference=accrual_total - cash_total,
                )

            revenue_comparison = build_comparison(cash_revenue, accrual_revenue)

            # Separate expenses by type for both bases
            async def categorize_expenses(expense_rows):
                cogs = []
                operating = []
                other = []
                for r in expense_rows:
                    account_type = await conn.fetchval(
                        """
                        SELECT account_type FROM chart_of_accounts WHERE id = $1
                    """,
                        r["account_id"],
                    )
                    if account_type == "COGS":
                        cogs.append(r)
                    elif account_type == "OTHER_EXPENSE":
                        other.append(r)
                    else:
                        operating.append(r)
                return cogs, operating, other

            cash_cogs, cash_operating, cash_other = await categorize_expenses(
                cash_expenses
            )
            accrual_cogs, accrual_operating, accrual_other = await categorize_expenses(
                accrual_expenses
            )

            cogs_comparison = build_comparison(cash_cogs, accrual_cogs)
            operating_comparison = build_comparison(cash_operating, accrual_operating)
            other_expense_comparison = build_comparison(cash_other, accrual_other)

            # Other income (same for both bases - no timing difference for interest/forex)
            other_income_rows = await conn.fetch(
                """
                SELECT
                    jl.account_id,
                    coa.account_code,
                    coa.name as account_name,
                    SUM(jl.credit - jl.debit)::BIGINT as total_amount
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE je.tenant_id = $1
                AND je.journal_date BETWEEN $2 AND $3
                AND coa.account_type = 'OTHER_INCOME'
                GROUP BY jl.account_id, coa.account_code, coa.name
                HAVING SUM(jl.credit - jl.debit) != 0
            """,
                tenant_id,
                start_date.date(),
                end_date.date(),
            )

            other_income_comparison = build_comparison(
                other_income_rows, other_income_rows
            )

            # Calculate final numbers
            gross_profit_cash = (
                revenue_comparison.cash_total - cogs_comparison.cash_total
            )
            gross_profit_accrual = (
                revenue_comparison.accrual_total - cogs_comparison.accrual_total
            )

            operating_income_cash = gross_profit_cash - operating_comparison.cash_total
            operating_income_accrual = (
                gross_profit_accrual - operating_comparison.accrual_total
            )

            net_income_cash = (
                operating_income_cash
                + other_income_comparison.cash_total
                - other_expense_comparison.cash_total
            )
            net_income_accrual = (
                operating_income_accrual
                + other_income_comparison.accrual_total
                - other_expense_comparison.accrual_total
            )

            logger.info(
                f"Comparison report generated: tenant={tenant_id}, periode={periode}"
            )

            return ComparisonReportResponse(
                success=True,
                data=CashAccrualComparisonReport(
                    period=periode,
                    revenue=revenue_comparison,
                    cost_of_goods_sold=cogs_comparison,
                    gross_profit_cash=gross_profit_cash,
                    gross_profit_accrual=gross_profit_accrual,
                    gross_profit_difference=gross_profit_accrual - gross_profit_cash,
                    operating_expenses=operating_comparison,
                    operating_income_cash=operating_income_cash,
                    operating_income_accrual=operating_income_accrual,
                    operating_income_difference=operating_income_accrual
                    - operating_income_cash,
                    other_income=other_income_comparison,
                    other_expenses=other_expense_comparison,
                    net_income_cash=net_income_cash,
                    net_income_accrual=net_income_accrual,
                    net_income_difference=net_income_accrual - net_income_cash,
                ),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get comparison report error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate comparison report"
        )


# ========================================
# Timing Differences Report
# ========================================


@router.get("/timing-differences", response_model=TimingDifferencesResponse)
async def get_timing_differences(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """
    Get report of timing differences between cash and accrual basis.

    Shows unpaid invoices (revenue recognized in accrual but not cash)
    and unpaid bills (expenses recognized in accrual but not cash).
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        conn = await get_db_connection()

        try:
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            as_of_date = as_of or await tanggal_dokumen(conn, tenant_id)

            # Get unpaid invoices (journal-based via compute_ar_outstanding)
            unpaid_invoices = await conn.fetch(
                """
                SELECT
                    invoice_id as id,
                    invoice_number,
                    customer_name,
                    invoice_date,
                    due_date,
                    invoice_total as total_amount,
                    paid_amount,
                    outstanding as balance_due
                FROM compute_ar_outstanding($1)
                WHERE invoice_date <= $2
                ORDER BY invoice_date
            """,
                tenant_id,
                as_of_date,
            )

            unpaid_invoice_items = [
                UnpaidInvoiceItem(
                    id=str(r["id"]),
                    invoice_number=r["invoice_number"],
                    customer_name=r["customer_name"] or "Unknown",
                    invoice_date=r["invoice_date"].isoformat()
                    if r["invoice_date"]
                    else "",
                    due_date=r["due_date"].isoformat() if r["due_date"] else None,
                    total_amount=int(r["total_amount"] or 0),
                    paid_amount=int(r["paid_amount"] or 0),
                    balance_due=int(r["balance_due"] or 0),
                )
                for r in unpaid_invoices
            ]
            total_unpaid_revenue = sum(
                int(r["balance_due"] or 0) for r in unpaid_invoices
            )

            # Get unpaid bills (journal-based via compute_ap_outstanding)
            unpaid_bills = await conn.fetch(
                """
                SELECT
                    bill_id as id,
                    bill_number,
                    vendor_name,
                    bill_date as issue_date,
                    due_date,
                    bill_total as total_amount,
                    paid_amount,
                    outstanding as balance_due
                FROM compute_ap_outstanding($1)
                WHERE bill_date <= $2
                ORDER BY bill_date
            """,
                tenant_id,
                as_of_date,
            )

            unpaid_bill_items = [
                UnpaidBillItem(
                    id=str(r["id"]),
                    bill_number=r["bill_number"],
                    vendor_name=r["vendor_name"] or "Unknown",
                    # SELECT memberi alias bill_date AS issue_date; dulu dibaca r["bill_date"] -> KeyError -> 500
                    # untuk SETIAP tenant yang punya tagihan belum lunas (terukur 23 Sep: kaos).
                    bill_date=r["issue_date"].isoformat() if r["issue_date"] else "",
                    due_date=r["due_date"].isoformat() if r["due_date"] else None,
                    total_amount=int(r["total_amount"] or 0),
                    paid_amount=int(r["paid_amount"] or 0),
                    balance_due=int(r["balance_due"] or 0),
                )
                for r in unpaid_bills
            ]
            total_unpaid_expenses = sum(
                int(r["balance_due"] or 0) for r in unpaid_bills
            )

            net_timing_difference = total_unpaid_revenue - total_unpaid_expenses

            logger.info(
                f"Timing differences report: tenant={tenant_id}, as_of={as_of_date}"
            )

            return TimingDifferencesResponse(
                success=True,
                data=TimingDifferencesReport(
                    as_of_date=as_of_date.isoformat(),
                    unpaid_invoices=unpaid_invoice_items,
                    total_unpaid_revenue=total_unpaid_revenue,
                    unpaid_bills=unpaid_bill_items,
                    total_unpaid_expenses=total_unpaid_expenses,
                    net_timing_difference=net_timing_difference,
                ),
            )

        finally:
            await conn.close()

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get timing differences error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate timing differences report"
        )


# ========================================
# AR/AP Aging Reports
# ========================================

from ..schemas.aging_reports import (  # noqa: E402
    ARAgingSummary,
    ARAgingSummaryResponse,
    ARAgingDetailItem,
    ARAgingDetailResponse,
    ARCustomerAgingItem,
    ARCustomerAgingResponse,
    APAgingSummary,
    APAgingSummaryResponse,
    APAgingDetailItem,
    APAgingDetailResponse,
    APVendorAgingItem,
    APVendorAgingResponse,
    CreateSnapshotRequest,
    CreateSnapshotResponse,
    AgingTrendItem,
    AgingTrendResponse,
    AgingType,
)


def _tolak_as_of_lampau(as_of_date: date, hari_ini: date, jenis: str = "piutang") -> None:
    """Umur piutang/utang = saldo JURNAL hari ini (compute_ar_outstanding / compute_ap_outstanding tak
    punya tanggal as-of; V298 untuk AR). Tanggal lampau ditolak jujur, bukan menampilkan saldo hari ini
    seolah-olah saldo masa lalu. AP ikut 25 Sep 2026 (#10b-3a (b)): get_ap_aging_summary hanya
    menyaring bill_date <= as_of, sedangkan sisa tagihannya tetap sisa HARI INI."""
    if as_of_date < hari_ini:  # #10b-3a: hari_ini = tanggal bisnis tenant, bukan UTC
        raise HTTPException(
            status_code=422,
            detail=f"Umur {jenis} per tanggal lampau belum tersedia; saldo dihitung dari jurnal per hari ini.",
        )


@router.get("/ar-aging", response_model=ARAgingSummaryResponse)
async def get_ar_aging_summary(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """
    Get AR (Accounts Receivable) aging summary report.

    Shows total receivables broken down by aging brackets:
    - Current (not yet due)
    - 1-30 days overdue
    - 31-60 days overdue
    - 61-90 days overdue
    - 91-120 days overdue
    - 120+ days overdue
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, tenant_id)
            as_of_date = as_of or hari_ini
            _tolak_as_of_lampau(as_of_date, hari_ini)

            row = await conn.fetchrow(
                "SELECT * FROM get_ar_aging_summary($1, $2)", tenant_id, as_of_date
            )

            summary = ARAgingSummary(
                total_current=row["total_current"],
                total_1_30=row["total_1_30"],
                total_31_60=row["total_31_60"],
                total_61_90=row["total_61_90"],
                total_91_120=row["total_91_120"],
                total_over_120=row["total_over_120"],
                grand_total=row["grand_total"],
                overdue_count=row["overdue_count"],
            )

            return ARAgingSummaryResponse(
                as_of_date=as_of_date,
                summary=summary,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AR aging summary error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AR aging summary"
        )


@router.get("/ar-aging/detail", response_model=ARAgingDetailResponse)
async def get_ar_aging_detail(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """Get AR aging detail by customer."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, tenant_id)
            as_of_date = as_of or hari_ini
            _tolak_as_of_lampau(as_of_date, hari_ini)

            rows = await conn.fetch(
                "SELECT * FROM get_ar_aging_detail($1, $2)", tenant_id, as_of_date
            )

            items = [
                ARAgingDetailItem(
                    customer_id=row["customer_id"],
                    customer_name=row["customer_name"],
                    customer_code=row["customer_code"],
                    current_amount=row["current_amount"],
                    days_1_30=row["days_1_30"],
                    days_31_60=row["days_31_60"],
                    days_61_90=row["days_61_90"],
                    days_91_120=row["days_91_120"],
                    days_over_120=row["days_over_120"],
                    total_balance=row["total_balance"],
                    oldest_invoice_date=row["oldest_invoice_date"],
                    invoice_count=row["invoice_count"],
                )
                for row in rows
            ]

            summary_row = await conn.fetchrow(
                "SELECT * FROM get_ar_aging_summary($1, $2)", tenant_id, as_of_date
            )

            summary = ARAgingSummary(
                total_current=summary_row["total_current"],
                total_1_30=summary_row["total_1_30"],
                total_31_60=summary_row["total_31_60"],
                total_61_90=summary_row["total_61_90"],
                total_91_120=summary_row["total_91_120"],
                total_over_120=summary_row["total_over_120"],
                grand_total=summary_row["grand_total"],
                overdue_count=summary_row["overdue_count"],
            )

            return ARAgingDetailResponse(
                as_of_date=as_of_date,
                items=items,
                summary=summary,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AR aging detail error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AR aging detail"
        )


@router.get("/ar-aging/customer/{customer_id}", response_model=ARCustomerAgingResponse)
async def get_ar_aging_for_customer(
    request: Request,
    customer_id: uuid.UUID,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """Get AR aging for a single customer."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, tenant_id)
            as_of_date = as_of or hari_ini
            _tolak_as_of_lampau(as_of_date, hari_ini)

            customer = await conn.fetchrow(
                "SELECT id, nama as name FROM customers WHERE id = $1 AND tenant_id = $2",
                str(customer_id),
                tenant_id,
            )
            if not customer:
                raise HTTPException(status_code=404, detail="Customer not found")

            rows = await conn.fetch(
                "SELECT * FROM get_ar_aging_customer($1, $2, $3)", tenant_id, customer_id, as_of_date
            )

            items = [
                ARCustomerAgingItem(
                    invoice_id=row["invoice_id"],
                    invoice_number=row["invoice_number"],
                    invoice_date=row["invoice_date"],
                    due_date=row["due_date"],
                    total_amount=row["total_amount"],
                    paid_amount=row["paid_amount"],
                    balance=row["balance"],
                    days_overdue=row["days_overdue"],
                    aging_bucket=row["aging_bucket"],
                )
                for row in rows
            ]

            return ARCustomerAgingResponse(
                customer_id=customer_id,
                customer_name=customer["name"],
                as_of_date=as_of_date,
                items=items,
                total_balance=sum(i.balance for i in items),
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AR aging for customer error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AR aging for customer"
        )


@router.get("/ap-aging", response_model=APAgingSummaryResponse)
async def get_ap_aging_summary(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """
    Get AP (Accounts Payable) aging summary report.

    Shows total payables broken down by aging brackets.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, tenant_id)
            as_of_date = as_of or hari_ini
            _tolak_as_of_lampau(as_of_date, hari_ini, "utang")

            row = await conn.fetchrow(
                "SELECT * FROM get_ap_aging_summary($1, $2)", tenant_id, as_of_date
            )

            summary = APAgingSummary(
                total_current=row["total_current"],
                total_1_30=row["total_1_30"],
                total_31_60=row["total_31_60"],
                total_61_90=row["total_61_90"],
                total_91_120=row["total_91_120"],
                total_over_120=row["total_over_120"],
                grand_total=row["grand_total"],
                overdue_count=row["overdue_count"],
            )

            return APAgingSummaryResponse(
                as_of_date=as_of_date,
                summary=summary,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AP aging summary error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AP aging summary"
        )


@router.get("/ap-aging/detail", dependencies=[Depends(fitur_belum_tersedia)], response_model=APAgingDetailResponse)
async def get_ap_aging_detail(
    request: Request,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """Get AP aging detail by vendor."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            as_of_date = as_of or await tanggal_dokumen(conn, tenant_id)

            rows = await conn.fetch(
                "SELECT * FROM get_ap_aging_detail($1, $2)", tenant_id, as_of_date
            )

            items = [
                APAgingDetailItem(
                    vendor_id=row["vendor_id"],
                    vendor_name=row["vendor_name"],
                    vendor_code=row["vendor_code"],
                    current_amount=row["current_amount"],
                    days_1_30=row["days_1_30"],
                    days_31_60=row["days_31_60"],
                    days_61_90=row["days_61_90"],
                    days_91_120=row["days_91_120"],
                    days_over_120=row["days_over_120"],
                    total_balance=row["total_balance"],
                    oldest_bill_date=row["oldest_bill_date"],
                    bill_count=row["bill_count"],
                )
                for row in rows
            ]

            summary_row = await conn.fetchrow(
                "SELECT * FROM get_ap_aging_summary($1, $2)", tenant_id, as_of_date
            )

            summary = APAgingSummary(
                total_current=summary_row["total_current"],
                total_1_30=summary_row["total_1_30"],
                total_31_60=summary_row["total_31_60"],
                total_61_90=summary_row["total_61_90"],
                total_91_120=summary_row["total_91_120"],
                total_over_120=summary_row["total_over_120"],
                grand_total=summary_row["grand_total"],
                overdue_count=summary_row["overdue_count"],
            )

            return APAgingDetailResponse(
                as_of_date=as_of_date,
                items=items,
                summary=summary,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AP aging detail error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AP aging detail"
        )


@router.get("/ap-aging/vendor/{vendor_id}", dependencies=[Depends(fitur_belum_tersedia)], response_model=APVendorAgingResponse)
async def get_ap_aging_for_vendor(
    request: Request,
    vendor_id: uuid.UUID,
    as_of: Optional[date] = Query(
        default=None, description="As of date (default: today)"
    ),
):
    """Get AP aging for a single vendor."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            as_of_date = as_of or await tanggal_dokumen(conn, tenant_id)

            vendor = await conn.fetchrow(
                "SELECT id, name FROM vendors WHERE id = $1 AND tenant_id = $2",
                vendor_id,
                tenant_id,
            )
            if not vendor:
                raise HTTPException(status_code=404, detail="Vendor not found")

            rows = await conn.fetch(
                "SELECT * FROM get_ap_aging_vendor($1, $2)", vendor_id, as_of_date
            )

            items = [
                APVendorAgingItem(
                    bill_id=row["bill_id"],
                    bill_number=row["bill_number"],
                    bill_date=row["bill_date"],
                    due_date=row["due_date"],
                    total_amount=row["total_amount"],
                    paid_amount=row["paid_amount"],
                    balance=row["balance"],
                    days_overdue=row["days_overdue"],
                    aging_bucket=row["aging_bucket"],
                )
                for row in rows
            ]

            return APVendorAgingResponse(
                vendor_id=vendor_id,
                vendor_name=vendor["name"],
                as_of_date=as_of_date,
                items=items,
                total_balance=sum(i.balance for i in items),
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get AP aging for vendor error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate AP aging for vendor"
        )


@router.post(
    "/aging-snapshot",
    deprecated=True,
    description="DEPRECATED: Use POST /api/settings/aging-snapshot instead",
    response_model=CreateSnapshotResponse,
)
async def create_aging_snapshot(request: Request, data: CreateSnapshotRequest):
    """Create an aging snapshot for trend analysis."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        as_of_date = data.as_of_date
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )
            if as_of_date is None:
                # t10b-3b: tanggal bisnis tenant, bukan UTC
                as_of_date = await tanggal_dokumen(conn, tenant_id)

            if data.snapshot_type == AgingType.ar:
                snapshot_id = await conn.fetchval(
                    "SELECT create_ar_aging_snapshot($1, $2)", tenant_id, as_of_date
                )
            else:
                snapshot_id = await conn.fetchval(
                    "SELECT create_ap_aging_snapshot($1, $2)", tenant_id, as_of_date
                )

            return CreateSnapshotResponse(
                snapshot_id=snapshot_id,
                snapshot_type=data.snapshot_type,
                as_of_date=as_of_date,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Create aging snapshot error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create aging snapshot")


@router.get("/aging-trend", dependencies=[Depends(fitur_belum_tersedia)], response_model=AgingTrendResponse)
async def get_aging_trend(
    request: Request,
    snapshot_type: AgingType = Query(...),
    start_date: date = Query(...),
    end_date: date = Query(...),
):
    """Get aging trend from snapshots."""
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )

            rows = await conn.fetch(
                "SELECT * FROM get_aging_trend($1, $2, $3, $4)",
                tenant_id,
                snapshot_type.value,
                start_date,
                end_date,
            )

            items = [
                AgingTrendItem(
                    snapshot_date=row["snapshot_date"],
                    total_current=row["total_current"],
                    total_overdue=row["total_overdue"],
                    grand_total=row["grand_total"],
                )
                for row in rows
            ]

            return AgingTrendResponse(
                snapshot_type=snapshot_type,
                start_date=start_date,
                end_date=end_date,
                items=items,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get aging trend error: {str(e)}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get aging trend")


# ========================================
# Drill-Down Report
# ========================================

from ..schemas.drill_down import (  # noqa: E402
    DrillDownTransaction,
    DrillDownResponse,
)


@router.get("/drill-down", response_model=DrillDownResponse)
async def get_drill_down(
    request: Request,
    account_id: uuid.UUID = Query(..., description="Account ID to drill into"),
    start_date: date = Query(..., description="Start of period"),
    end_date: date = Query(..., description="End of period"),
    page: int = Query(default=1, ge=1, description="Page number"),
    limit: int = Query(default=50, ge=1, le=200, description="Items per page"),
):
    """
    Get transaction details for a specific account.

    Use this to drill down from P&L or Balance Sheet line items
    to see the underlying journal entries.
    """
    try:
        if not hasattr(request.state, "user") or not request.state.user:
            raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

        tenant_id = request.state.user.get("tenant_id")
        if not tenant_id:
            raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )

            # Get account info
            account = await conn.fetchrow(
                """
                SELECT id, code, name, type, normal_balance
                FROM chart_of_accounts
                WHERE id = $1 AND tenant_id = $2
            """,
                account_id,
                tenant_id,
            )

            if not account:
                raise HTTPException(status_code=404, detail="Account not found")

            # Calculate opening balance (before start_date)
            opening_row = await conn.fetchrow(
                """
                SELECT
                    COALESCE(SUM(jl.debit), 0) as total_debit,
                    COALESCE(SUM(jl.credit), 0) as total_credit
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE jl.account_id = $1
                  AND je.tenant_id = $2
                  AND je.journal_date < $3
                  AND je.status = 'POSTED'
            """,
                account_id,
                tenant_id,
                start_date,
            )

            if account["normal_balance"] == "DEBIT":
                opening_balance = (opening_row["total_debit"] or 0) - (
                    opening_row["total_credit"] or 0
                )
            else:
                opening_balance = (opening_row["total_credit"] or 0) - (
                    opening_row["total_debit"] or 0
                )

            # Get total count for pagination
            total_count = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE jl.account_id = $1
                  AND je.tenant_id = $2
                  AND je.journal_date BETWEEN $3 AND $4
                  AND je.status = 'POSTED'
            """,
                account_id,
                tenant_id,
                start_date,
                end_date,
            )

            # Get transactions with pagination
            offset = (page - 1) * limit
            rows = await conn.fetch(
                """
                SELECT
                    je.id as journal_id,
                    je.journal_number,
                    je.journal_date,
                    je.source_type,
                    je.source_id,
                    je.description,
                    jl.memo,
                    jl.debit,
                    jl.credit
                FROM journal_lines jl
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE jl.account_id = $1
                  AND je.tenant_id = $2
                  AND je.journal_date BETWEEN $3 AND $4
                  AND je.status = 'POSTED'
                ORDER BY je.journal_date, je.created_at
                OFFSET $5 LIMIT $6
            """,
                account_id,
                tenant_id,
                start_date,
                end_date,
                offset,
                limit,
            )

            # Calculate running balance and build transactions
            transactions = []
            running_balance = opening_balance
            total_debit = 0
            total_credit = 0

            for row in rows:
                debit = row["debit"] or 0
                credit = row["credit"] or 0
                total_debit += debit
                total_credit += credit

                if account["normal_balance"] == "DEBIT":
                    running_balance = running_balance + debit - credit
                else:
                    running_balance = running_balance + credit - debit

                transactions.append(
                    DrillDownTransaction(
                        journal_id=row["journal_id"],
                        journal_number=row["journal_number"],
                        entry_date=row["entry_date"],
                        source_type=row["source_type"],
                        source_id=row["source_id"],
                        description=row["description"],
                        memo=row["memo"],
                        debit=debit,
                        credit=credit,
                        running_balance=running_balance,
                    )
                )

            closing_balance = opening_balance
            if account["normal_balance"] == "DEBIT":
                closing_balance = opening_balance + total_debit - total_credit
            else:
                closing_balance = opening_balance + total_credit - total_debit

            logger.info(
                f"Drill-down generated: tenant={tenant_id}, account={account['code']}, transactions={len(transactions)}"
            )

            return DrillDownResponse(
                account_id=account["id"],
                account_code=account["code"],
                account_name=account["name"],
                account_type=account["type"],
                normal_balance=account["normal_balance"],
                period_start=start_date,
                period_end=end_date,
                opening_balance=opening_balance,
                total_debit=total_debit,
                total_credit=total_credit,
                closing_balance=closing_balance,
                transactions=transactions,
                pagination={
                    "page": page,
                    "limit": limit,
                    "total": total_count,
                    "has_more": offset + len(transactions) < total_count,
                },
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get drill-down error: {str(e)}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Failed to generate drill-down report"
        )


# =============================================================================
# PENDAPATAN (Revenue) REPORT
# =============================================================================


@router.get("/pendapatan/{periode}")
async def get_pendapatan_report(
    request: Request,
    periode: str,
    limit: int = Query(10, ge=1, le=100),
):
    """
    Get revenue (pendapatan) report for a period.
    Periode format: YYYY-MM for monthly or YYYY for yearly.

    LAW16_PENDAPATAN_FIX: revenue is journal-derived from CoA 4-10100
    (Penjualan), source_type=INVOICE_REVENUE, status=POSTED, effective-only,
    period by journal_date. TRUE revenue, ex-PPN, PSAK-72-recognized.
    Replaces the old SUM(sales_invoices.total_amount) (billing, incl PPN).
    """
    try:
        ctx = get_user_context(request)
        tenant_id = ctx["tenant_id"]
        pool = await get_pool()

        def _q2(d: Decimal) -> Decimal:
            return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)

        async with pool.acquire() as conn:
            # Parse period -> date objects (journal_date is a SQL date column,
            # asyncpg requires datetime.date, not str). LAW16_PENDAPATAN_FIX
            if len(periode) == 7:  # YYYY-MM format
                import calendar

                year, month = map(int, periode.split("-"))
                last_day = calendar.monthrange(year, month)[1]
                start_date = date(year, month, 1)
                end_date = date(year, month, last_day)
            else:  # YYYY format
                year = int(periode)
                start_date = date(year, 1, 1)
                end_date = date(year, 12, 31)

            # Law 27: resolve 4-10100 (Penjualan) at runtime — never hardcode UUID
            rev_acct_id = await resolve_account_id_or_none(conn, tenant_id, "4-10100")
            svc_acct_id = await resolve_account_id_or_none(conn, tenant_id, "4-10150")
            _rev_ids = [a for a in (rev_acct_id, svc_acct_id) if a]
            if not rev_acct_id:
                logger.warning(
                    f"[PENDAPATAN_RECON] CoA 4-10100 not found, returning zeros "
                    f"period={periode}, tenant={tenant_id}"
                )
                return {
                    "success": True,
                    "period": periode,
                    "total_revenue": 0.0,
                    "by_category": [],
                    "top_customers": [],
                }

            # 1. total_revenue (authoritative, journal-derived)
            total_rev_raw = await conn.fetchval(
                """
                SELECT COALESCE(SUM(jl.credit - jl.debit), 0)
                FROM journal_entries je
                JOIN journal_lines jl ON jl.journal_id = je.id
                WHERE je.tenant_id = $1
                  AND je.source_type = 'INVOICE_REVENUE' AND je.status = 'POSTED'
                  AND is_effective_journal(je.id)  -- #17 Track α residue pendapatan recon
                  AND jl.account_id = ANY($2::uuid[])
                  AND je.journal_date BETWEEN $3 AND $4
                """,
                tenant_id,
                _rev_ids,
                start_date,
                end_date,
            )
            total_revenue = _q2(Decimal(str(total_rev_raw or 0)))

            # 2. top_customers (journal-anchored via source_id -> invoice -> customer)
            top_customers_rows = await conn.fetch(
                """
                SELECT c.nama AS name, COALESCE(SUM(jl.credit - jl.debit), 0) AS total
                FROM journal_entries je
                JOIN journal_lines jl ON jl.journal_id = je.id AND jl.account_id = ANY($2::uuid[])
                JOIN sales_invoices si ON si.id::text = je.source_id::text
                JOIN customers c ON c.id::text = si.customer_id::text
                WHERE je.tenant_id = $1
                  AND je.source_type = 'INVOICE_REVENUE' AND je.status = 'POSTED'
                  AND is_effective_journal(je.id)  -- #17 Track α residue pendapatan recon
                  AND je.journal_date BETWEEN $3 AND $4
                GROUP BY c.id, c.nama
                HAVING SUM(jl.credit - jl.debit) <> 0
                ORDER BY total DESC
                LIMIT $5
                """,
                tenant_id,
                _rev_ids,
                start_date,
                end_date,
                limit,
            )

            # 3. by_category (journal-anchored proportional allocation)
            by_category_rows = await conn.fetch(
                """
                WITH inv_rev AS (
                    SELECT je.source_id::text AS invoice_id,
                           SUM(jl.credit - jl.debit) AS r_inv
                    FROM journal_entries je
                    JOIN journal_lines jl ON jl.journal_id = je.id
                        AND jl.account_id = ANY($2::uuid[])
                    WHERE je.tenant_id = $1
                      AND je.source_type = 'INVOICE_REVENUE'
                      AND je.status = 'POSTED'
                      AND is_effective_journal(je.id)  -- #17 Track α residue
                      AND je.journal_date BETWEEN $3 AND $4
                    GROUP BY je.source_id::text
                ),
                inv_lines AS (
                    SELECT si.id::text AS invoice_id,
                           COALESCE(NULLIF(TRIM(p.kategori), ''), 'Tanpa Kategori')
                               AS category,
                           SUM(COALESCE(sii.quantity, 0)
                               * COALESCE(sii.unit_price, 0)) AS w_cat
                    FROM sales_invoices si
                    JOIN sales_invoice_items sii
                        ON sii.invoice_id::text = si.id::text
                    LEFT JOIN products p ON p.id::text = sii.item_id::text
                    WHERE si.tenant_id = $1
                      AND si.id::text IN (SELECT invoice_id FROM inv_rev)
                    GROUP BY si.id::text,
                             COALESCE(NULLIF(TRIM(p.kategori), ''),
                                      'Tanpa Kategori')
                ),
                inv_tot AS (
                    SELECT invoice_id, SUM(w_cat) AS total_w
                    FROM inv_lines GROUP BY invoice_id
                )
                SELECT il.category,
                       SUM(ir.r_inv * (il.w_cat / NULLIF(it.total_w, 0))) AS total
                FROM inv_lines il
                JOIN inv_rev ir ON ir.invoice_id = il.invoice_id
                JOIN inv_tot it ON it.invoice_id = il.invoice_id
                WHERE it.total_w > 0
                GROUP BY il.category
                ORDER BY total DESC
                """,
                tenant_id,
                _rev_ids,
                start_date,
                end_date,
            )

            # Build by_category with Decimal + reconciliation guard
            by_category = {}
            cat_sum = Decimal("0")
            for row in by_category_rows:
                cat = row["category"]
                val = _q2(Decimal(str(row["total"] or 0)))
                by_category[cat] = by_category.get(cat, Decimal("0")) + val
                cat_sum += val

            residual = total_revenue - cat_sum
            if abs(residual) >= Decimal("0.01"):
                by_category["Tanpa Kategori"] = (
                    by_category.get("Tanpa Kategori", Decimal("0")) + residual
                )
                logger.warning(
                    f"[PENDAPATAN_RECON] residual {residual} folded into "
                    f"Tanpa Kategori, period={periode}, tenant={tenant_id}"
                )

            by_category_list = sorted(
                (
                    {"category": cat, "total": float(_q2(tot))}
                    for cat, tot in by_category.items()
                ),
                key=lambda r: r["total"],
                reverse=True,
            )

            return {
                "success": True,
                "period": periode,
                "total_revenue": float(total_revenue),
                "by_category": by_category_list,
                "top_customers": [
                    {
                        "name": row["name"],
                        "total": float(_q2(Decimal(str(row["total"] or 0)))),
                    }
                    for row in top_customers_rows
                ],
            }
    except Exception as e:
        logger.error(f"Error getting pendapatan report: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get revenue report")


# =============================================================================
# CASH FLOW REPORT
# =============================================================================


@router.get(
    "/cash-flow",
    deprecated=True,
    description="DEPRECATED: Uses transaction tables. Use journal-based cash flow endpoint",
)
async def get_cash_flow_report(
    request: Request,
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
):
    """
    Get cash flow statement for a period.
    """
    return JSONResponse(
        status_code=410,
        content={
            "error": "This endpoint is deprecated. Use /api/reports/arus-kas/{periode} instead.",
            "deprecated": True,
        },
    )
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        # Parse string dates to date objects for asyncpg
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()

        async with pool.acquire() as conn:
            # Operating Activities - Inflows
            customer_receipts = await conn.fetchval(
                """
                SELECT COALESCE(SUM(total_amount), 0)
                FROM receive_payments
                WHERE tenant_id = $1
                  AND payment_date BETWEEN $2 AND $3
                  AND status = 'posted'
            """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            # Operating Activities - Outflows
            vendor_payments = await conn.fetchval(
                """
                SELECT COALESCE(SUM(bp.total_amount), 0)
                FROM bill_payments_v2 bp
                WHERE bp.tenant_id = $1
                  AND bp.payment_date BETWEEN $2 AND $3
                  AND bp.status = 'posted'
            """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            expenses = await conn.fetchval(
                """
                SELECT COALESCE(SUM(total_amount), 0)
                FROM expenses
                WHERE tenant_id = $1
                  AND expense_date BETWEEN $2 AND $3
                  AND status = 'posted'
            """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            operating_net = customer_receipts - vendor_payments - expenses

            # Financing Activities
            bank_transfers_in = await conn.fetchval(
                """
                SELECT COALESCE(SUM(amount), 0)
                FROM bank_transfers
                WHERE tenant_id = $1
                  AND transfer_date BETWEEN $2 AND $3
                  AND status = 'posted'

            """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            bank_transfers_out = await conn.fetchval(
                """
                SELECT COALESCE(SUM(amount), 0)
                FROM bank_transfers
                WHERE tenant_id = $1
                  AND transfer_date BETWEEN $2 AND $3
                  AND status = 'posted'

            """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            financing_net = (bank_transfers_in or 0) - (bank_transfers_out or 0)

            # Opening cash balance (Law 21: journal-derived)
            opening_cash = await conn.fetchval(
                """
                SELECT COALESCE(SUM(bal.balance), 0)
                FROM bank_accounts ba
                CROSS JOIN LATERAL (
                    SELECT COALESCE(SUM(jl.debit)-SUM(jl.credit),0) AS balance
                    FROM journal_lines jl JOIN journal_entries je ON je.id=jl.journal_id
                    WHERE jl.account_id=ba.coa_id AND je.status='POSTED'
                ) bal
                WHERE ba.tenant_id = $1
                  AND ba.account_type IN ('cash', 'bank')
            """,
                ctx["tenant_id"],
            )

            # Calculate closing
            net_change = operating_net + financing_net
            closing_cash = opening_cash + net_change

            return {
                "success": True,
                "period": {"start": start_date, "end": end_date},
                "operating_activities": {
                    "inflows": {
                        "customer_receipts": customer_receipts,
                    },
                    "outflows": {
                        "vendor_payments": vendor_payments,
                        "expenses": expenses,
                    },
                    "net": operating_net,
                },
                "investing_activities": {
                    "inflows": 0,
                    "outflows": 0,
                    "net": 0,
                },
                "financing_activities": {
                    "inflows": bank_transfers_in or 0,
                    "outflows": bank_transfers_out or 0,
                    "net": financing_net,
                },
                "summary": {
                    "opening_cash": opening_cash,
                    "net_change": net_change,
                    "closing_cash": closing_cash,
                },
            }
    except Exception as e:
        logger.error(f"Error getting cash flow: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get cash flow report")


# =============================================================================
# AGING RECEIVABLE REPORT
# =============================================================================


@router.get("/aging-receivable")
async def get_aging_receivable(request: Request):
    """
    Get accounts receivable aging report.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            # Journal-based AR aging via compute_ar_outstanding (Law 16)
            rows = await conn.fetch(
                """
                SELECT
                    a.customer_id::UUID as customer_id,
                    a.customer_name,
                    a.invoice_id,
                    a.invoice_number,
                    a.invoice_date,
                    a.due_date,
                    a.invoice_total as total_amount,
                    a.paid_amount as amount_paid,
                    a.outstanding as balance,
                    GREATEST(0, $2::date - a.due_date) as days_overdue,
                    CASE
                        WHEN $2::date <= a.due_date THEN 'current'
                        WHEN $2::date - a.due_date <= 30 THEN '1-30'
                        WHEN $2::date - a.due_date <= 60 THEN '31-60'
                        WHEN $2::date - a.due_date <= 90 THEN '61-90'
                        ELSE '90+'
                    END as aging_bucket
                FROM compute_ar_outstanding($1) a
                ORDER BY a.due_date ASC, a.invoice_number, a.invoice_id  -- urutan deterministik (tie due_date)
            """,
                ctx["tenant_id"],
                hari_ini,
            )

            # Group by customer
            by_customer = {}
            for row in rows:
                cid = str(row["customer_id"])
                if cid not in by_customer:
                    by_customer[cid] = {
                        "customer_id": cid,
                        "customer_name": row["customer_name"],
                        "invoices": [],
                        "totals": {
                            "current": 0,
                            "1-30": 0,
                            "31-60": 0,
                            "61-90": 0,
                            "90+": 0,
                        },
                    }
                by_customer[cid]["invoices"].append(
                    {
                        "invoice_id": str(row["invoice_id"]) if row["invoice_id"] else None,  # baris kredit tanpa faktur: null, bukan "None"
                        "invoice_number": row["invoice_number"],
                        "invoice_date": row["invoice_date"].isoformat(),
                        "due_date": row["due_date"].isoformat(),
                        "total_amount": row["total_amount"],
                        "amount_paid": row["amount_paid"],
                        "balance": row["balance"],
                        "days_overdue": row["days_overdue"],
                        "aging_bucket": row["aging_bucket"],
                    }
                )
                by_customer[cid]["totals"][row["aging_bucket"]] += row["balance"]

            # BUG-104 (WORKSPACE): total per pelanggan = Σ ember pihak itu (kalkulator SAMA, compute_ar_outstanding) == Σ balance
            for cust in by_customer.values():
                cust["total"] = sum(cust["totals"].values())
            # Summary totals
            summary = {"current": 0, "1-30": 0, "31-60": 0, "61-90": 0, "90+": 0}
            for cust in by_customer.values():
                for bucket, amount in cust["totals"].items():
                    summary[bucket] += amount

            from ..services import laporan_umur as LU  # gelombang 4 L2: teks tampil server (aditif)
            return LU.tambah_tampilan({
                "success": True,
                "customers": list(by_customer.values()),
                "summary": summary,
                "total_outstanding": sum(summary.values()),
            }, "customers", "invoices", "invoice_number", "pelanggan", hari_ini)
    except Exception as e:
        logger.error(f"Error getting AR aging: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get AR aging")


# =============================================================================
# AGING RECEIVABLE - CUSTOMER INVOICES
# =============================================================================


@router.get("/aging-receivable/customer/{customer_id}/invoices")
async def get_customer_aging_invoices(request: Request, customer_id: str):
    """Get unpaid invoices for a specific customer."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            # Journal-based per-invoice outstanding via compute_ar_outstanding (Law 16)
            rows = await conn.fetch(
                """
                SELECT
                    a.invoice_id as id,
                    a.invoice_number,
                    a.invoice_date,
                    a.due_date,
                    a.invoice_total as total_amount,
                    a.paid_amount as amount_paid,
                    a.outstanding as balance,
                    GREATEST(0, $3::date - a.due_date) as days_overdue
                FROM compute_ar_outstanding($1) a
                WHERE a.customer_id = $2
                ORDER BY a.due_date ASC, a.invoice_number, a.invoice_id  -- urutan deterministik (tie due_date)
            """,
                ctx["tenant_id"],
                customer_id,
                hari_ini,
            )

            invoices = [
                {
                    "id": str(row["id"]),
                    "invoice_number": row["invoice_number"],
                    "invoice_date": row["invoice_date"].isoformat(),
                    "due_date": row["due_date"].isoformat(),
                    "total_amount": row["total_amount"],
                    "amount_paid": row["amount_paid"],
                    "balance": row["balance"],
                    "days_overdue": row["days_overdue"],
                }
                for row in rows
            ]

            return {"success": True, "invoices": invoices}
    except Exception as e:
        logger.error(f"Error getting customer invoices: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get invoices")


# =============================================================================
# AGING PAYABLE REPORT
# =============================================================================


@router.get("/aging-payable")
async def get_aging_payable(request: Request):
    """
    Get accounts payable aging report.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            # Journal-based AP aging via compute_ap_outstanding (Law 16)
            rows = await conn.fetch(
                """
                SELECT
                    a.vendor_id,
                    a.vendor_name,
                    a.bill_id,
                    a.bill_number,
                    a.bill_date,
                    a.due_date,
                    a.bill_total as total_amount,
                    a.paid_amount as amount_paid,
                    a.outstanding as balance,
                    GREATEST(0, $2::date - a.due_date) as days_overdue,
                    CASE
                        WHEN $2::date <= a.due_date THEN 'current'
                        WHEN $2::date - a.due_date <= 30 THEN '1-30'
                        WHEN $2::date - a.due_date <= 60 THEN '31-60'
                        WHEN $2::date - a.due_date <= 90 THEN '61-90'
                        ELSE '90+'
                    END AS aging_bucket
                FROM compute_ap_outstanding($1) a
                ORDER BY a.due_date ASC, a.bill_number, a.bill_id  -- urutan deterministik (tie due_date)
            """,
                ctx["tenant_id"],
                hari_ini,
            )

            # Group by vendor
            by_vendor = {}
            for row in rows:
                vid = str(row["vendor_id"])
                if vid not in by_vendor:
                    by_vendor[vid] = {
                        "vendor_id": vid,
                        "vendor_name": row["vendor_name"],
                        "bills": [],
                        "totals": {
                            "current": 0,
                            "1-30": 0,
                            "31-60": 0,
                            "61-90": 0,
                            "90+": 0,
                        },
                    }
                by_vendor[vid]["bills"].append(
                    {
                        "bill_id": str(row["bill_id"]) if row["bill_id"] else None,  # baris tanpa tagihan (bayar/kredit vendor): null, bukan "None"
                        "bill_number": row["bill_number"],
                        "bill_date": row["bill_date"].isoformat(),
                        "due_date": row["due_date"].isoformat(),
                        "total_amount": row["total_amount"],
                        "amount_paid": row["amount_paid"],
                        "balance": row["balance"],
                        "days_overdue": row["days_overdue"],
                        "aging_bucket": row["aging_bucket"],
                    }
                )
                by_vendor[vid]["totals"][row["aging_bucket"]] += row["balance"]

            # BUG-105 (WORKSPACE): total per vendor = Σ ember pihak itu (kalkulator SAMA, compute_ap_outstanding) == Σ balance
            for vendor in by_vendor.values():
                vendor["total"] = sum(vendor["totals"].values())
            # Summary totals
            summary = {"current": 0, "1-30": 0, "31-60": 0, "61-90": 0, "90+": 0}
            for vendor in by_vendor.values():
                for bucket, amount in vendor["totals"].items():
                    summary[bucket] += amount

            from ..services import laporan_umur as LU  # gelombang 4 L2: teks tampil server (aditif)
            return LU.tambah_tampilan({
                "success": True,
                "vendors": list(by_vendor.values()),
                "summary": summary,
                "total_outstanding": sum(summary.values()),
            }, "vendors", "bills", "bill_number", "vendor", hari_ini)
    except Exception as e:
        logger.error(f"Error getting AP aging: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get AP aging")


# =============================================================================
# AGING PAYABLE - VENDOR BILLS
# =============================================================================


@router.get("/aging-payable/vendor/{vendor_id}/bills")
async def get_vendor_aging_bills(request: Request, vendor_id: str):
    """Get unpaid bills for a specific vendor."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            # Journal-based per-bill outstanding via compute_ap_outstanding (Law 16)
            rows = await conn.fetch(
                """
                SELECT
                    a.bill_id as id,
                    a.bill_number,
                    a.bill_date,
                    a.due_date,
                    a.bill_total as total_amount,
                    a.paid_amount as amount_paid,
                    a.outstanding as balance,
                    GREATEST(0, $3::date - a.due_date) as days_overdue
                FROM compute_ap_outstanding($1) a
                WHERE a.vendor_id = $2::UUID
                ORDER BY a.due_date ASC, a.bill_number, a.bill_id  -- urutan deterministik (tie due_date)
            """,
                ctx["tenant_id"],
                vendor_id,
                hari_ini,
            )

            bills = [
                {
                    "id": str(row["id"]),
                    "bill_number": row["bill_number"],
                    "bill_date": row["bill_date"].isoformat(),
                    "due_date": row["due_date"].isoformat(),
                    "total_amount": row["total_amount"],
                    "amount_paid": row["amount_paid"],
                    "balance": row["balance"],
                    "days_overdue": row["days_overdue"],
                }
                for row in rows
            ]

            return {"success": True, "bills": bills}
    except Exception as e:
        logger.error(f"Error getting vendor bills: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get bills")


# =============================================================================
# PROFIT-LOSS WITH QUERY PARAMS (Frontend compatible)
# =============================================================================


@router.get("/profit-loss")
async def get_profit_loss_query_params(
    request: Request,
    start_date: str = Query(..., description="Start date YYYY-MM-DD"),
    end_date: str = Query(..., description="End date YYYY-MM-DD"),
    comparison: Optional[str] = Query(
        None,
        description="Comparison period: 'previous-period', 'previous-year', 'none'",
    ),
    branch_id: Optional[str] = Query(None, description="Filter by branch"),
):
    """
    Get Profit & Loss report using query parameters.
    Compatible with frontend hooks.
    """
    try:
        ctx = get_user_context(request)
        # Convert string dates to date objects for asyncpg
        start_dt = datetime.strptime(start_date, "%Y-%m-%d").date()
        end_dt = datetime.strptime(end_date, "%Y-%m-%d").date()
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Iron Law 1: ALL financial amounts derived from journal_lines
            # Revenue (credit-normal accounts)
            revenue_rows = await conn.fetch(
                """
                SELECT coa.id::text as account_id,
                       coa.account_code,
                       coa.name as account_name,
                       COALESCE(SUM(jl.credit) - SUM(jl.debit), 0) as amount
                FROM chart_of_accounts coa
                JOIN journal_lines jl ON jl.account_id = coa.id
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND coa.account_type = 'REVENUE'
                  AND je.journal_date BETWEEN $2 AND $3
                  AND is_effective_journal(je.id)  -- T2.5: defensive vs Surprise #14
                GROUP BY coa.id, coa.account_code, coa.name
                HAVING SUM(jl.credit) - SUM(jl.debit) != 0
                ORDER BY coa.account_code
                """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            revenue_items = []
            total_revenue = 0
            for row in revenue_rows:
                revenue_items.append(
                    {
                        "accountId": row["account_id"],
                        "accountCode": row["account_code"],
                        "accountName": row["account_name"],
                        "amount": float(row["amount"] or 0),
                    }
                )
                total_revenue += float(row["amount"] or 0)

            # COGS (debit-normal accounts)
            cogs_rows = await conn.fetch(
                """
                SELECT coa.id::text as account_id,
                       coa.account_code,
                       coa.name as account_name,
                       COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) as amount
                FROM chart_of_accounts coa
                JOIN journal_lines jl ON jl.account_id = coa.id
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND coa.account_type = 'COGS'
                  AND je.journal_date BETWEEN $2 AND $3
                  AND is_effective_journal(je.id)  -- T2.5: defensive vs Surprise #14
                GROUP BY coa.id, coa.account_code, coa.name
                HAVING SUM(jl.debit) - SUM(jl.credit) != 0
                ORDER BY coa.account_code
                """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            cogs_items = []
            total_cogs = 0
            for row in cogs_rows:
                cogs_items.append(
                    {
                        "accountId": row["account_id"],
                        "accountCode": row["account_code"],
                        "accountName": row["account_name"],
                        "amount": float(row["amount"] or 0),
                    }
                )
                total_cogs += float(row["amount"] or 0)

            # Operating Expenses (debit-normal: EXPENSE)
            opex_rows = await conn.fetch(
                """
                SELECT coa.id::text as account_id,
                       coa.account_code,
                       coa.name as account_name,
                       COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) as amount
                FROM chart_of_accounts coa
                JOIN journal_lines jl ON jl.account_id = coa.id
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND coa.account_type = 'EXPENSE'
                  AND je.journal_date BETWEEN $2 AND $3
                  AND is_effective_journal(je.id)  -- T2.5: defensive vs Surprise #14
                GROUP BY coa.id, coa.account_code, coa.name
                HAVING SUM(jl.debit) - SUM(jl.credit) != 0
                ORDER BY coa.account_code
                """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            operating_expense_items = []
            total_operating_expenses = 0
            for row in opex_rows:
                operating_expense_items.append(
                    {
                        "accountId": row["account_id"],
                        "accountCode": row["account_code"],
                        "accountName": row["account_name"],
                        "amount": float(row["amount"] or 0),
                    }
                )
                total_operating_expenses += float(row["amount"] or 0)

            # Other Income (credit-normal: OTHER_INCOME)
            other_income_rows = await conn.fetch(
                """
                SELECT coa.id::text as account_id,
                       coa.account_code,
                       coa.name as account_name,
                       COALESCE(SUM(jl.credit) - SUM(jl.debit), 0) as amount
                FROM chart_of_accounts coa
                JOIN journal_lines jl ON jl.account_id = coa.id
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND coa.account_type = 'OTHER_INCOME'
                  AND je.journal_date BETWEEN $2 AND $3
                  AND is_effective_journal(je.id)  -- T2.5: defensive vs Surprise #14
                GROUP BY coa.id, coa.account_code, coa.name
                HAVING SUM(jl.credit) - SUM(jl.debit) != 0
                ORDER BY coa.account_code
                """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            other_income_items = []
            total_other_income = 0
            for row in other_income_rows:
                other_income_items.append(
                    {
                        "accountId": row["account_id"],
                        "accountCode": row["account_code"],
                        "accountName": row["account_name"],
                        "amount": float(row["amount"] or 0),
                    }
                )
                total_other_income += float(row["amount"] or 0)

            # Other Expenses (debit-normal: OTHER_EXPENSE)
            other_expense_rows = await conn.fetch(
                """
                SELECT coa.id::text as account_id,
                       coa.account_code,
                       coa.name as account_name,
                       COALESCE(SUM(jl.debit) - SUM(jl.credit), 0) as amount
                FROM chart_of_accounts coa
                JOIN journal_lines jl ON jl.account_id = coa.id
                JOIN journal_entries je ON je.id = jl.journal_id
                WHERE je.tenant_id = $1
                  AND je.status = 'POSTED'
                  AND coa.account_type = 'OTHER_EXPENSE'
                  AND je.journal_date BETWEEN $2 AND $3
                  AND is_effective_journal(je.id)  -- T2.5: defensive vs Surprise #14
                GROUP BY coa.id, coa.account_code, coa.name
                HAVING SUM(jl.debit) - SUM(jl.credit) != 0
                ORDER BY coa.account_code
                """,
                ctx["tenant_id"],
                start_dt,
                end_dt,
            )

            other_expense_items = []
            total_other_expenses = 0
            for row in other_expense_rows:
                other_expense_items.append(
                    {
                        "accountId": row["account_id"],
                        "accountCode": row["account_code"],
                        "accountName": row["account_name"],
                        "amount": float(row["amount"] or 0),
                    }
                )
                total_other_expenses += float(row["amount"] or 0)

            # Calculate totals
            gross_profit = total_revenue - total_cogs
            operating_income = gross_profit - total_operating_expenses
            net_income_before_tax = (
                operating_income + total_other_income - total_other_expenses
            )
            tax_expense = 0  # TODO: Implement tax calculation
            net_income = net_income_before_tax - tax_expense

            return {
                "success": True,
                "data": {
                    "period": {"startDate": start_date, "endDate": end_date},
                    "revenue": {
                        "label": "Pendapatan",
                        "total": total_revenue,
                        "items": revenue_items,
                    },
                    "costOfGoodsSold": {
                        "label": "Harga Pokok Penjualan",
                        "total": total_cogs,
                        "items": cogs_items,
                    },
                    "grossProfit": gross_profit,
                    "operatingExpenses": {
                        "label": "Biaya Operasional",
                        "total": total_operating_expenses,
                        "items": operating_expense_items,
                    },
                    "operatingIncome": operating_income,
                    "otherIncome": {
                        "label": "Pendapatan Lain",
                        "total": total_other_income,
                        "items": other_income_items,
                    },
                    "otherExpenses": {
                        "label": "Biaya Lain",
                        "total": total_other_expenses,
                        "items": other_expense_items,
                    },
                    "incomeBeforeTax": net_income_before_tax,
                    "taxExpense": tax_expense,
                    "netIncome": net_income,
                },
            }
    except Exception as e:
        logger.error(f"Error getting profit/loss report: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get profit/loss report")


# ============================================================================
# BUG-106 (K-11, MASTER 7 Nov 2026; pola Accurate "Penjualan per Pelanggan"): penjualan BERSIH retur per pelanggan (subtotal faktur
# posted − Nota Kredit posted/applied, tanpa pajak, periode tanggal dokumen). SATU sumber dengan Profitabilitas (profitability_query.
# SQL_BARIS_JUAL) -> Σ penjualan_bersih == Pendapatan L/R; status rekonsiliasi dikirim supaya FE jujur bila ≠ match.
# ============================================================================
@router.get("/inventory-valuation")
async def get_inventory_valuation(
    request: Request,
    as_of: Optional[date] = Query(None, description="Per tanggal (bawaan: tanggal bisnis tenant)"),
    kelompok: Literal["barang", "gudang"] = Query("barang", description="barang = satu baris per barang; gudang = per gudang + barang"),
    warehouse_id: Optional[uuid.UUID] = Query(None, description="Saring qty ke satu gudang (HPP tetap milik barang)"),
    kategori: Optional[str] = Query(None, max_length=100),
    sertakan_nol: bool = Query(False),
):
    """BUG-272 (A): Nilai Persediaan per tanggal + rekonsiliasi ke GL (akun peran INVENTORY_MERCHANDISE). Hanya baca."""
    from ..services import laporan_nilai_persediaan as LNP
    from ..services.role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True):
            tgl = as_of or await tanggal_dokumen(conn, ctx["tenant_id"])
            try:
                akun = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.INVENTORY_MERCHANDISE)
            except AccountRoleUnmappedError:
                akun = None
            data = await LNP.muat_nilai_persediaan(conn, ctx["tenant_id"], tgl, await presisi_tenant(conn, ctx["tenant_id"]), kelompok, warehouse_id, kategori,
                                                   sertakan_nol, akun)
        return {"success": True, "data": data}
    except LNP.LaporanTerlaluBesar:
        raise HTTPException(status_code=422, detail=f"Lebih dari {LNP.BATAS_BARIS} baris. Saring per gudang atau kategori.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error inventory valuation: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyusun laporan nilai persediaan.")


async def _ekspor_laporan(request: Request, format: str, jenis: str, muat):
    """LP-4: ekspor xlsx/csv. `muat(conn, tid, hari, presisi, akun)` = loader laporan yang SAMA dgn GET JSON-nya. Baca saja."""
    from ..services import ekspor_laporan_persediaan as ELP
    from ..services.role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True, isolation="repeatable_read"):
            try:
                akun = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.INVENTORY_MERCHANDISE)
            except AccountRoleUnmappedError:
                akun = None
            hari = await tanggal_dokumen(conn, ctx["tenant_id"])
            data, tabel = await muat(conn, ctx["tenant_id"], hari, await presisi_tenant(conn, ctx["tenant_id"]), akun)
        kolom, baris, bawah = tabel(data)
        if len(baris) > ELP.MAKS_BARIS:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {ELP.MAKS_BARIS} baris per ekspor; saring per gudang atau kategori."})
        if format == "csv":
            isi, mt = ELP.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
        else:
            isi, mt = ELP.bangun_xlsx(jenis, kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=laporan-{jenis}-{hari.isoformat()}.{format}",
                                                               "X-Ekspor-Jumlah": str(len(baris))})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error ekspor laporan {jenis}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyusun ekspor laporan.")


@router.get("/inventory-account-variance")
async def get_inventory_account_variance(request: Request, as_of: Optional[date] = Query(None, description="Per tanggal (bawaan: tanggal bisnis tenant)")):
    """Selisih saldo akun persediaan vs nilai barang per akun (ikut Accurate). Flag gelap selisih_akun_persediaan_v1. Hanya baca."""
    from ..services import laporan_selisih_akun_persediaan as LSA
    from ..services.galat_berkode import GalatBerkode
    from ..services.role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True, isolation="repeatable_read"):
        if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = 'selisih_akun_persediaan_v1' AND enabled)", ctx["tenant_id"]):
            raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Laporan selisih akun persediaan belum diaktifkan untuk usaha ini.")
        tgl = as_of or await tanggal_dokumen(conn, ctx["tenant_id"])
        try:
            peran = str(await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.INVENTORY_MERCHANDISE))
        except AccountRoleUnmappedError:
            peran = None
        data = await LSA.muat(conn, ctx["tenant_id"], tgl, await presisi_tenant(conn, ctx["tenant_id"]), peran)
    return {"success": True, "data": data}


@router.get("/trial-balance/export")
async def ekspor_trial_balance(
    request: Request,
    format: str = Query("xlsx"),
    as_of: Optional[date] = Query(None, description="Per tanggal (bawaan: tanggal bisnis tenant)"),
):
    """Ekspor Neraca Saldo (parameter SAMA dgn GET /trial-balance; loader services/neraca_saldo). Flag gelap ekspor_laporan_akuntansi_v1."""
    from ..services import ekspor_laporan_akuntansi as ELA
    from ..services import neraca_saldo as NS
    from ..services.galat_berkode import GalatBerkode

    async def muat(conn, tid, hari, presisi, akun):
        if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", tid, ELA.FLAG):
            raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Ekspor laporan akuntansi belum diaktifkan untuk usaha ini.")
        return await NS.neraca_saldo(conn, tid, as_of or hari, presisi), ELA.tabel_neraca_saldo

    return await _ekspor_laporan(request, format, "neraca-saldo", muat)


@router.get("/inventory-valuation/export")
async def ekspor_inventory_valuation(
    request: Request,
    format: str = Query("xlsx"),
    as_of: Optional[date] = Query(None),
    kelompok: Literal["barang", "gudang"] = Query("barang"),
    warehouse_id: Optional[uuid.UUID] = Query(None),
    kategori: Optional[str] = Query(None, max_length=100),
    sertakan_nol: bool = Query(False),
):
    """LP-4: ekspor Laporan Nilai Persediaan (parameter SAMA dgn GET /inventory-valuation). xlsx|csv; X-Ekspor-Jumlah; 422 TERLALU_BANYAK."""
    from ..services import ekspor_laporan_persediaan as ELP
    from ..services import laporan_nilai_persediaan as LNP

    async def muat(conn, tid, hari, presisi, akun):
        try:
            d = await LNP.muat_nilai_persediaan(conn, tid, as_of or hari, presisi, kelompok, warehouse_id, kategori, sertakan_nol, akun)
        except LNP.LaporanTerlaluBesar:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": "Terlalu banyak baris; saring per gudang atau kategori."})
        return d, ELP.tabel_nilai

    return await _ekspor_laporan(request, format, "nilai-persediaan", muat)


@router.get("/inventory-mutation/export")
async def ekspor_inventory_mutation(
    request: Request,
    format: str = Query("xlsx"),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    kelompok: Literal["barang", "gudang"] = Query("barang"),
    warehouse_id: Optional[uuid.UUID] = Query(None),
    kategori: Optional[str] = Query(None, max_length=100),
    sertakan_nol: bool = Query(False),
):
    """LP-4: ekspor Laporan Mutasi Persediaan (parameter SAMA dgn GET /inventory-mutation)."""
    from ..services import ekspor_laporan_persediaan as ELP
    from ..services import laporan_mutasi_persediaan as LMP

    async def muat(conn, tid, hari, presisi, akun):
        sampai = end_date or hari
        dari = start_date or sampai.replace(day=1)
        if dari > sampai:
            raise HTTPException(status_code=422, detail="Tanggal awal tidak boleh sesudah tanggal akhir.")
        try:
            d = await LMP.muat_mutasi_persediaan(conn, tid, dari, sampai, presisi, kelompok, warehouse_id, kategori, sertakan_nol, akun)
        except LMP.LaporanTerlaluBesar:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": "Terlalu banyak baris; saring per gudang atau kategori."})
        return d, ELP.tabel_mutasi

    return await _ekspor_laporan(request, format, "mutasi-persediaan", muat)


@router.get("/inventory-card/export")
async def ekspor_inventory_card(
    request: Request,
    item_id: uuid.UUID = Query(...),
    format: str = Query("xlsx"),
    warehouse_id: Optional[uuid.UUID] = Query(None),
    date_from: Optional[date] = Query(None),
    date_to: Optional[date] = Query(None),
):
    """LP-4: ekspor Kartu Stok satu barang (parameter SAMA dgn GET /items/{id}/history; halaman digabung, urut kronologis)."""
    from ..services import ekspor_laporan_persediaan as ELP
    from .items import get_item_history
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    d = await get_item_history(request, item_id, page=1, limit=200, warehouse_id=warehouse_id, date_from=date_from, date_to=date_to)
    if d["total"] > ELP.MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {ELP.MAKS_BARIS} baris per ekspor; persempit periode atau gudang."})
    hal = 2
    while d["has_more"]:
        n = await get_item_history(request, item_id, page=hal, limit=200, warehouse_id=warehouse_id, date_from=date_from, date_to=date_to)
        d["data"] += n["data"]
        d["has_more"] = n["has_more"]
        hal += 1
    kolom, baris, bawah = ELP.tabel_kartu(d)
    hari = date.today() if not date_to else date_to
    if format == "csv":
        isi, mt = ELP.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = ELP.bangun_xlsx("kartu-stok", kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=laporan-kartu-stok-{hari.isoformat()}.{format}",
                                                           "X-Ekspor-Jumlah": str(len(baris))})


@router.get("/inventory-gl-difference")
async def get_inventory_gl_difference(
    request: Request,
    start_date: Optional[date] = Query(None, description="Bawaan: tanggal 1 bulan dari end_date"),
    end_date: Optional[date] = Query(None, description="Bawaan: tanggal bisnis tenant"),
):
    """Selisih saldo akun persediaan vs nilai barang per dokumen (ikut Accurate) + ringkasan awal/mutasi/akhir. Hanya baca."""
    from ..services import laporan_selisih_persediaan as LSP
    from ..services.role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True, isolation="repeatable_read"):
            sampai = end_date or await tanggal_dokumen(conn, ctx["tenant_id"])
            dari = start_date or sampai.replace(day=1)
            if dari > sampai:
                raise HTTPException(status_code=422, detail="Tanggal awal tidak boleh sesudah tanggal akhir.")
            try:
                akun = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.INVENTORY_MERCHANDISE)
            except AccountRoleUnmappedError:
                akun = None
            data = await LSP.muat_selisih_persediaan(conn, ctx["tenant_id"], dari, sampai, await presisi_tenant(conn, ctx["tenant_id"]), akun)
        return {"success": True, "data": data}
    except LSP.LaporanTerlaluBesar:
        raise HTTPException(status_code=422, detail=f"Lebih dari {LSP.BATAS_BARIS} dokumen selisih. Persempit periode.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error inventory gl difference: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyusun laporan selisih persediaan.")


@router.get("/inventory-mutation")
async def get_inventory_mutation(
    request: Request,
    start_date: Optional[date] = Query(None, description="Bawaan: tanggal 1 bulan dari end_date"),
    end_date: Optional[date] = Query(None, description="Bawaan: tanggal bisnis tenant"),
    kelompok: Literal["barang", "gudang"] = Query("barang", description="barang = satu baris per barang; gudang = per gudang + barang"),
    warehouse_id: Optional[uuid.UUID] = Query(None),
    kategori: Optional[str] = Query(None, max_length=100),
    sertakan_nol: bool = Query(False),
):
    """Mutasi persediaan per periode (awal, masuk, keluar, pindah, revaluasi, akhir) + rekonsiliasi ke GL. Hanya baca."""
    from ..services import laporan_mutasi_persediaan as LMP
    from ..services.role_resolver import AccountRole, AccountRoleUnmappedError, resolve_account_id_by_role
    from ..services.uang_presisi import presisi_tenant
    ctx = get_user_context(request)
    try:
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True, isolation="repeatable_read"):
            sampai = end_date or await tanggal_dokumen(conn, ctx["tenant_id"])
            dari = start_date or sampai.replace(day=1)
            if dari > sampai:
                raise HTTPException(status_code=422, detail="Tanggal awal tidak boleh sesudah tanggal akhir.")
            try:
                akun = await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.INVENTORY_MERCHANDISE)
            except AccountRoleUnmappedError:
                akun = None
            data = await LMP.muat_mutasi_persediaan(conn, ctx["tenant_id"], dari, sampai, await presisi_tenant(conn, ctx["tenant_id"]), kelompok, warehouse_id,
                                                    kategori, sertakan_nol, akun)
        return {"success": True, "data": data}
    except LMP.LaporanTerlaluBesar:
        raise HTTPException(status_code=422, detail=f"Lebih dari {LMP.BATAS_BARIS} baris. Saring per gudang atau kategori.")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error inventory mutation: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyusun laporan mutasi persediaan.")


@router.get("/sales-by-customer")
async def penjualan_per_pelanggan(
    request: Request,
    start_date: Optional[str] = Query(None),
    end_date: Optional[str] = Query(None),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
):
    from ..services.db_pool import get_db_pool
    from ..services.profitability_query import get_sales_by_customer
    from ..services.profitability_reconciliation import check_reconciliation
    from .reports_profitability import _get_tenant_id, _parse_dates, _set_rls

    tenant_id = _get_tenant_id(request)
    pool = await get_db_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await _set_rls(conn, tenant_id)
            sd, ed = _parse_dates(start_date, end_date, await tanggal_dokumen(conn, tenant_id))
            items, ringkas = await get_sales_by_customer(conn, tenant_id, sd, ed, limit, offset)
            recon = await check_reconciliation(conn, tenant_id, sd, ed)
    total = ringkas["jumlah_pelanggan"]
    return {
        "success": True,
        "data": {
            "period": {"start_date": sd.isoformat(), "end_date": ed.isoformat(), "days": (ed - sd).days + 1},
            "summary": ringkas,
            "items": items,
            "pagination": {"total": total, "limit": limit, "offset": offset, "has_more": (offset + limit) < total},
            "reconciliation": {"status": "match" if recon["revenue_drift"] <= 0.01 else "drift",
                               "pnl_revenue": recon["pnl_revenue"], "selisih": recon["revenue_drift"]},
        },
    }


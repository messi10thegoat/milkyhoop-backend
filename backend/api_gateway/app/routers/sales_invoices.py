"""
Sales Invoices Router - Faktur Penjualan Management

CRUD endpoints for managing sales invoices with accounting kernel integration.
Handles draft -> posted -> paid lifecycle with AR and journal entry creation.
"""

from decimal import Decimal, ROUND_HALF_UP
from fastapi import APIRouter, HTTPException, Request, Query, UploadFile, File, Body
from fastapi.exceptions import RequestValidationError
from typing import List, Optional, Literal
from uuid import UUID
from pydantic import BaseModel, ConfigDict, Field, model_validator
import logging
import asyncpg

from ..services.ledger_kartu import tulis_kartu
from ..services.nama_pengguna import nama_untuk
from ..services import faktur_cetak as _fc_snap
from ..services import teks_galat as tg
from ..services import batch_aksi as BA  # flag gelap batch_kedaluwarsa_tolak
from ..services import batch_alokasi  # butir 9 (V515): alokasi beberapa batch per baris
from ..services import nomor_dokumen as NOMOR  # BUG-149: nomor dokumen SATU aturan
from ..services.galat_berkode import GalatBerkode
from ..services.dokumen_nol import tolak_faktur_nol  # SI-FPB-RP0

# AUTO-FULFILL-GUDANG (2 Nov 2026): posting faktur ber-stok yang auto-kirim tanpa gudang faktur & tanpa gudang bawaan jelas.
KODE_GUDANG_WAJIB_POSTING = "GUDANG_WAJIB"
PESAN_GUDANG_WAJIB_POSTING = "Pilih gudang di faktur: barang ber-stok dikirim saat faktur diterbitkan dan wajib bergudang."
from ..services.jatuh_tempo import hari_terlambat
from ..services.pihak_helpers import segarkan_cache_piutang_faktur, pelanggan_kanonik_tenant
from ..services.so_riwayat import catat_riwayat, riwayat_faktur
from ..services import audit_dokumen as _ad  # AUDIT-DOKUMEN: jejak audit posting faktur (Law 12)
from ..services import faktur_terbit_rencana as FTR  # U-SI-TERBIT B1: fungsi murni posting (penulis + pratinjau)
from ..services import so_kirim as _so_kirim
from ..services.termin_bayar import tentukan_jatuh_tempo
from ..utils.tanggal_tenant import tanggal_dokumen
from ..services import faktur_aksi as _fa
from ..services.jatuh_tempo import UMUR_KUNCI as _UMUR_KUNCI  # T2: kunci saring umur_* (panggilan langsung: aksi = Query)
from ..services import faktur_daftar as _fd  # LISTPAGE-DATA (16 Okt 2026)
from fastapi import Response as _Response
from ..services import idem_buat  # AS-G8: idempotensi aksi ubah/posting/void/hapus faktur (kunci klien saja)
from ..utils.idempotency import ambil_replay_klien, hash_payload, kunci_idempotensi_klien, simpan_replay_klien
from ..services.lampiran_milik import hapus_objek_sesudah_commit, lepas_berkas_milik
from ..schemas.sales_invoices import (
    CreateInvoiceRequest,
    UpdateInvoiceRequest,
    PostInvoiceRequest,
    VoidInvoiceRequest,
    InvoicePaymentCreate,
    InvoiceResponse,
    InvoiceListResponse,
    InvoiceSummaryResponse,
    InvoiceCalculationResponse,
)
from ..services.role_resolver import (
    AccountRole,
    AccountRoleUnmappedError,
    resolve_account_id_by_role,
    resolve_account_id_by_role_if_pkp,
    resolve_line_revenue_account,
)
from ..services.pkp_guard import PESAN_NON_PKP, tolak_ppn_bila_non_pkp
from ..services.role_precondition import assert_required_roles_for_path
from ..utils.idempotency import get_idempotency_key
from ..utils.metode_pembayaran import label_metode, tentukan_metode
from ..services import uang_presisi as UP  # pembulatan rupiah per tenant (putusan pemilik 4 Nov 2026)
from ..services import harga_minimum as HMN
from ..services import jual_bawah_hpp as JB
from ..services import stok_baris as SB
from ..services.sales_doc_calc import (
    compute_document, DocumentDiscountError, LineAmountError,
    harga_json as _harga_json, warisi_jumlah_baris as _warisi_jb,
)
from ..services.tax_factor import attach_dpp_factors, resolve_shipping_tax, effective_shipping_code

# Fase C1.1: required role mappings for sales_invoices posting path.
# VAT_OUTPUT is interim-mapped to 2-10300 (Hutang Pajak); see
# docs/MAPPING-ROLE-AKUN-LOCKED.md. Fase D will split into VAT_OUTPUT vs WHT_*.
SALES_INVOICE_REQUIRED_ROLES = [
    AccountRole.AR_TRADE,
    AccountRole.REVENUE_SALES_GOODS,
    AccountRole.COGS_SALES,
    AccountRole.INVENTORY_MERCHANDISE,
    AccountRole.VAT_OUTPUT,
    AccountRole.REVENUE_DEFERRED,
]

# One-time precondition check flag. Audit runs once per process at first
# posting-path call. Rationale: this is an architectural invariant (every
# tenant must be mapped) — repeating per request adds a tenant-table SELECT
# to a hot path. After first successful check the audit is skipped; a
# tenant added later without mapping would still fail loud at
# resolve_account_id_by_role(...) via AccountRoleUnmappedError.
_precondition_checked_tenants: set = set()


async def _ensure_role_preconditions(pool, tenant_id):
    """Run the role-mapping precondition for the ACTING tenant.

    FIX_ROLE_PRECOND_PER_TENANT (2026-06-16): scope to the tenant performing the
    post. Previously this audited ALL tenants and cached one global flag, so a
    single misconfigured tenant (e.g. a leftover test tenant lacking role
    mappings) failed-loud and blocked posting for EVERY tenant. Now we only audit
    the acting tenant and cache the pass per-tenant.

    Fails loud (PreconditionFailedError) if THIS tenant lacks any required role.
    """
    if tenant_id in _precondition_checked_tenants:
        return
    await assert_required_roles_for_path(
        pool, "sales_invoices", SALES_INVOICE_REQUIRED_ROLES, tenant_id=tenant_id
    )
    _precondition_checked_tenants.add(tenant_id)


logger = logging.getLogger(__name__)
from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Connection pool (initialized on first request)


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

    try:
        user_uuid = UUID(user_id) if user_id else None
    except (ValueError, TypeError):
        user_uuid = None
    return {"tenant_id": tenant_id, "user_id": user_uuid}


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


def _d(v) -> Decimal:
    """Convert any numeric to Decimal for PSAK/IFRS precision."""
    if isinstance(v, Decimal):
        return v
    return Decimal(str(v)) if v else Decimal("0")


def _r2(v: Decimal) -> float:
    """Round Decimal to 2 decimal places, return float for JSON/DB."""
    return float(v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


# calculate_item_totals() DIHAPUS: aritmetika pajak faktur kini SATU sumber,
# services/sales_doc_calc.compute_document (lihat /calculate, create, update, preview-journal).


# 8a / unit 8: qty per baris SO yang DILEPAS bila draf faktur ini dihapus. SATU sumber untuk
# DELETE (yang melepas) dan GET /{id}/delete-impact (yang menjanjikan) -- pratinjau yang
# menghitung sendiri (mis. dari pencacah quantity_invoiced SO) akan menyimpang begitu satu
# baris SO dipecah ke beberapa faktur.
SO_RELEASE_SQL = (
    "SELECT sales_order_item_id AS soi_id, SUM(quantity) AS qty "
    "FROM sales_invoice_items WHERE invoice_id = $1 "
    "AND sales_order_item_id IS NOT NULL GROUP BY 1"
)


def _plan_so_link_edit(old_lines: list, new_items: list) -> tuple:
    """Pasangkan baris BARU hasil edit draf dengan baris LAMA yang bertaut SO.

    old_lines: baris lama yang punya sales_order_item_id, urut line_number.
    new_items: baris kiriman (dict), urut kiriman.
    Kembalikan (links, deltas): links[i] = sales_order_item_id untuk baris baru i (atau
    None = baris lepas, bukan dari SO); deltas = {soi_id: SIGMA qty baru - SIGMA qty lama}.
    Baris lama yang tak terpasang = dikeluarkan dari faktur -> delta negatif (dilepas ke SO).
    ValueError bila tautan eksplisit bukan milik faktur ini (tak boleh menempel SO baru).
    """
    used, links = set(), [None] * len(new_items)
    by_soi = {}
    for o in old_lines:
        by_soi.setdefault(str(o["sales_order_item_id"]), []).append(o)
    for i, it in enumerate(new_items):  # 1) tautan eksplisit (FE menggemakan GET)
        sid = it.get("sales_order_item_id")
        if not sid:
            continue
        cand = [o for o in by_soi.get(str(sid), []) if o["id"] not in used]
        if not cand:
            raise ValueError(
                f"Baris faktur merujuk baris Sales Order {sid} yang bukan milik faktur ini."
            )
        links[i] = str(sid)
        used.add(cand[0]["id"])

    def _key(r):
        return (("item", str(r["item_id"])) if r.get("item_id")
                else ("desc", (r.get("description") or "").strip()))

    for i, it in enumerate(new_items):  # 2) tanpa tautan: produk/deskripsi, berurutan
        if links[i] is not None:
            continue
        for o in old_lines:
            if o["id"] not in used and _key(o) == _key(it):
                links[i] = str(o["sales_order_item_id"])
                used.add(o["id"])
                break
    deltas = {}
    for o in old_lines:
        k = str(o["sales_order_item_id"])
        deltas[k] = deltas.get(k, Decimal("0")) - _d(o["quantity"])
    for i, it in enumerate(new_items):
        if links[i]:
            deltas[links[i]] = deltas.get(links[i], Decimal("0")) + _d(it["quantity"])
    return links, deltas


def _t43_dibayar_dan_sisa(status, total_amount, outstanding) -> tuple:
    """(dibayar, sisa) untuk hero detail faktur -- #43(b).

    `outstanding` = baris compute_ar_outstanding (None bila fungsi itu tak
    mengembalikan baris). Tanpa baris artinya: lunas (termasuk lewat nota
    kredit/retur), ATAU draf, ATAU void.
    - draf: belum jadi piutang -> sisa = total (angka yang AKAN ditagih).
    - void: dibatalkan -> tak ada yang ditagih -> sisa 0. Dulu = total
      (INV-2609-0077 void menampilkan sisa 850.000), sementara DAFTAR (CASE
      status IN ('draft','void') THEN 0) sudah 0 -> daftar != detail.
    """
    total = float(total_amount or 0)
    if outstanding is not None:
        return float(_d(total_amount) - _d(outstanding)), float(outstanding)
    if status == "draft":
        return 0.0, total
    if status == "void":
        return 0.0, 0.0
    return total, 0.0


async def _apply_so_invoiced_deltas(conn, deltas: dict) -> None:
    """Terapkan deltas ke sales_order_items.quantity_invoiced. Naik: ditolak bila melebihi
    qty SO (tak boleh menagih lebih dari pesanan). Turun: GREATEST(0, ...) seperti void."""
    for soi_id, delta in deltas.items():
        if delta > 0:
            ok = await conn.fetchval(
                """UPDATE sales_order_items
                   SET quantity_invoiced = quantity_invoiced + $2
                   WHERE id = $1 AND quantity_invoiced + $2 <= quantity
                   RETURNING id""",
                UUID(soi_id), delta,
            )
            if not ok:
                raise HTTPException(
                    status_code=400,
                    detail="Kuantitas baris melebihi sisa Sales Order yang belum difakturkan.",
                )
        elif delta < 0:
            await conn.execute(
                """UPDATE sales_order_items
                   SET quantity_invoiced = GREATEST(0, quantity_invoiced + $2)
                   WHERE id = $1""",
                UUID(soi_id), delta,
            )


def _pdf_dpp_rows(invoice, items) -> dict:
    """3c -- baris "DPP" (harga jual) dan "DPP Nilai Lain" untuk PDF, dari nilai TERSIMPAN.
    Dicetak hanya bila ada baris kena pajak yang dpp_harga_jual-nya != dpp (faktor != 1/1).
    Baris lama (dpp_harga_jual NULL) = tak tercatat -> tak dicetak, bukan ditebak dari faktor
    kode pajak hari ini. Ongkir kena pajak ikut: harga jual = shipping_amount, nilai lain =
    shipping_dpp, sehingga tarif x DPP Nilai Lain == PPN tercetak (selisih pembulatan per baris)."""
    taxed = [it for it in items if (it["tax_rate"] or 0) > 0]
    if not taxed or any(it["dpp_harga_jual"] is None or it["dpp"] is None for it in taxed):
        return {"show_dpp_nilai_lain": False}
    hj = sum((it["dpp_harga_jual"] for it in taxed), Decimal("0"))
    nl = sum((it["dpp"] for it in taxed), Decimal("0"))
    if (invoice.get("shipping_tax_amount") or 0) > 0:
        hj += invoice.get("shipping_amount") or 0
        nl += invoice.get("shipping_dpp") or 0
    return {"show_dpp_nilai_lain": hj != nl, "dpp_harga_jual_total": hj, "dpp_nilai_lain_total": nl}


def _ship_json(doc: dict, explicit_code_id=None) -> dict:
    """Medan ongkir header (V290) dari hasil compute_document -> JSON.
    shipping_tax_code_id = pilihan EKSPLISIT (null = ikut barang), SAMA artinya dengan GET;
    shipping_tax_code_id_effective = kode yang benar-benar dipakai (unit 3d)."""
    return {
        "line_tax_amount": float(doc["line_tax_amount"]),
        "shipping_amount": float(doc["shipping_amount"]),
        "shipping_tax_code_id": str(explicit_code_id) if explicit_code_id else None,
        "shipping_tax_code_id_effective": doc["shipping_tax_code_id_effective"],
        "shipping_tax_rate": float(doc["shipping_tax_rate"]),
        "shipping_dpp": float(doc["shipping_dpp"]),
        "shipping_tax_amount": float(doc["shipping_tax_amount"]),
    }


async def _auto_apply_so_deposits(conn, ctx, invoice_id, application_date, skip_ids=()):
    """Unit 6: apply the SO's deposits to a JUST-POSTED SO-derived invoice, in the posting
    transaction (Law 23: post + apply commit or roll back together). Plan and apply are the
    deposit module's own (plan_so_deposit_application + apply_deposit_core). Returns the
    applications made."""
    from types import SimpleNamespace
    from ..services import tanggal_uang_muka as TUM
    from .customer_deposits import (
        apply_deposit_core, plan_so_deposit_application, get_invoice_remaining_from_journal,
    )
    outstanding = await get_invoice_remaining_from_journal(conn, ctx["tenant_id"], invoice_id)
    # Lewati DI DALAM perencana (sama dengan GET /deposit-plan?skip_deposit_ids=...).
    plan = await plan_so_deposit_application(conn, ctx["tenant_id"], invoice_id, outstanding, skip_ids)
    applied = []
    for p in plan:
        if p["planned_amount"] <= 0:
            continue
        res = await apply_deposit_core(
            conn, ctx, UUID(p["deposit_id"]),
            SimpleNamespace(
                applications=[SimpleNamespace(invoice_id=str(invoice_id), amount=p["planned_amount"])],
                # TGL-UM (putusan pemilik 2 Nov): max(tanggal faktur, tanggal DP) -- tak pernah sebelum uangnya ada
                application_date=TUM.tanggal_terap_otomatis(application_date, p["deposit_date"]),
            ),
        )
        applied.append({"deposit_id": p["deposit_id"], "deposit_number": p["deposit_number"],
                        "amount": p["planned_amount"],
                        "application_id": res["data"]["applications"][0]["application_id"]})
    return applied


def _doc_line_json(ln: dict, line_number: int) -> dict:
    """Baris hasil compute_document -> dict JSON (Decimal -> float)."""
    out = {k: (float(v) if isinstance(v, Decimal) else v) for k, v in ln.items()}
    out["line_number"] = line_number
    return out


# =============================================================================
# HEALTH CHECK
# =============================================================================
@router.get("/health")
async def health_check():
    """Health check endpoint."""
    return {"status": "ok", "service": "sales-invoices"}


# =============================================================================
# SUMMARY
# =============================================================================
_FAKTUR_TERBIT = ("belum_lunas", "segera_tempo", "jatuh_tempo")


@router.get("/summary", response_model=InvoiceSummaryResponse)
async def get_invoice_summary(request: Request, search: Optional[str] = Query(None)):
    """Get invoice summary statistics.
    ?search= (LISTPAGE-DATA 16 Okt 2026, angka chip dalam konteks pencarian): predikat SAMA dengan daftar (_syarat_cari);
    membatasi SEMUA medan per faktur (hitungan status, overdue/unpaid, total_outstanding/total_overdue, kunci pill aksi).
    Baris kredit pelanggan (ar_fn tanpa faktur, kredit_nota_belum_terpakai_*) TIDAK disaring -- bukan faktur; invarian
    faktur_belum_lunas_value - kredit == total_outstanding tetap berlaku."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Pure Ledger: Summary via compute_ar_outstanding() DB function
            query = """
                WITH ar_fn AS (
                    SELECT invoice_id, outstanding, due_date
                    FROM compute_ar_outstanding($1) {cari_ar}
                )
                SELECT
                    (SELECT COUNT(*) FROM sales_invoices WHERE tenant_id = $1 {cari_si}) as total_count,
                    (SELECT COUNT(*) FROM sales_invoices WHERE tenant_id = $1 {cari_si} AND status = 'draft') as draft_count,
                    (SELECT COUNT(*) FROM sales_invoices WHERE tenant_id = $1 {cari_si} AND status = 'posted') as posted_count,
                    (SELECT COUNT(*) FROM sales_invoices WHERE tenant_id = $1 {cari_si} AND status = 'partial') as partial_count,
                    (SELECT COUNT(*) FROM sales_invoices WHERE tenant_id = $1 {cari_si} AND status = 'paid') as paid_count,
                    -- 5 Okt 2026 (MASTER): overdue = aturan kartu TELAT (dashboard_v2.pilih_faktur_telat) == outstanding-summary
                    -- overdue_count == ?tugas=telat; dulu berbasis status. Dipakai layar lama (pill Jatuh tempo, DebtPanel).
                    (SELECT COUNT(*) FROM ar_fn WHERE invoice_id IS NOT NULL AND outstanding > 0
                       AND (due_date < $2::date OR due_date IS NULL)) as overdue_count,
                    (SELECT COUNT(*) FROM ar_fn WHERE invoice_id IS NOT NULL AND outstanding > 0) as unpaid_count,
                    COALESCE((SELECT SUM(outstanding) FROM ar_fn), 0) as total_outstanding,
                    COALESCE((SELECT SUM(outstanding) FROM ar_fn WHERE invoice_id IS NOT NULL AND outstanding > 0
                                AND (due_date < $2::date OR due_date IS NULL)), 0) as total_overdue,
                    -- 14 Okt 2026 (MASTER, pola QuickBooks/Xero): kredit pelanggan (baris tanpa faktur = nota kredit belum
                    -- terpakai) ditampilkan TERPISAH; total_outstanding (neto) TIDAK diubah. Σ faktur_belum_lunas - kredit == total_outstanding.
                    (SELECT COUNT(*) FROM ar_fn WHERE invoice_id IS NULL AND outstanding <> 0) as kredit_count,
                    COALESCE((SELECT SUM(ABS(outstanding)) FROM ar_fn WHERE invoice_id IS NULL), 0) as kredit_value
            """
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            id_cari = None
            if isinstance(search, str):  # panggilan langsung tanpa search = objek Query
                _c, _p = _syarat_cari(search, 2)
                id_cari = [r["id"] for r in await conn.fetch(
                    f"SELECT si.id FROM sales_invoices si WHERE si.tenant_id = $1 AND {_c}", ctx["tenant_id"], *_p)]
            if id_cari is None:
                row = await conn.fetchrow(query.format(cari_ar="", cari_si=""), ctx["tenant_id"], hari_ini)
            else:
                row = await conn.fetchrow(
                    query.format(cari_ar="WHERE invoice_id IS NULL OR invoice_id = ANY($3::uuid[])",
                                 cari_si="AND id = ANY($3::uuid[])"), ctx["tenant_id"], hari_ini, id_cari)
            # 14 Okt 2026: pill AKSI (services/faktur_aksi.sql_aksi, SAMA dengan ?aksi= daftar; sisa = compute_ar_outstanding).
            # 22 Okt 2026: SATU fungsi dgn pengingat dashboard (faktur_aksi.ringkas_aksi) + ambang N tenant (pengingat.ambang_segera).
            from ..services.pengingat import ambang_segera
            _ra = await _fa.ringkas_aksi(conn, ctx["tenant_id"], hari_ini, await ambang_segera(conn, ctx["tenant_id"]), id_cari)
            aksi_row = {f"{k}_{m}": (v["count"] if m == "count" else v["amount"]) for k, v in _ra.items() for m in ("count", "value")}
            _ru = await _fa.ringkas_umur(conn, ctx["tenant_id"], hari_ini, id_cari)  # T2: kunci saring umur_* (bukan pill)

            return {
                "success": True,
                "data": {
                    "status": "draft",
                    "total_count": row["total_count"],
                    "draft_count": row["draft_count"],
                    "posted_count": row["posted_count"],
                    "partial_count": row["partial_count"],
                    "paid_count": row["paid_count"],
                    "overdue_count": row["overdue_count"],
                    "unpaid_count": row["unpaid_count"],  # belum lunas = pilih_belum_lunas (5 Okt 2026)
                    "total_outstanding": float(row["total_outstanding"]),
                    "total_overdue": float(row["total_overdue"]),
                    # payung faktur terbuka = Σ tiga kunci terbit (kunci aksi saling eksklusif) == Σ sisa ?tugas=belum_lunas
                    "faktur_belum_lunas_count": sum(int(aksi_row[f"{k}_count"]) for k in _FAKTUR_TERBIT),
                    "faktur_belum_lunas_value": sum(float(aksi_row[f"{k}_value"]) for k in _FAKTUR_TERBIT),
                    "kredit_nota_belum_terpakai_count": int(row["kredit_count"]),
                    "kredit_nota_belum_terpakai_value": float(row["kredit_value"]),
                    **{f"{k}_{m}": (int(aksi_row[f"{k}_{m}"]) if m == "count" else float(aksi_row[f"{k}_{m}"]))
                       for k in _fa.AKSI for m in ("count", "value")},
                    # USANG (alias segera_tempo, KONTRAK-dashboard-pengingat §7): dipertahankan sampai FE T1 terverifikasi
                    "jatuh_tempo_minggu_ini_count": int(aksi_row["segera_tempo_count"]),
                    "jatuh_tempo_minggu_ini_value": float(aksi_row["segera_tempo_value"]),
                    # T2 (aditif): saring umur_* -- {k}_count == total ?aksi={k}; Σ == faktur_belum_lunas_*
                    **{f"{k}_{m}": (v["count"] if m == "count" else float(v["amount"])) for k, v in _ru.items() for m in ("count", "value")},
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting invoice summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan.")


# =============================================================================
# OUTSTANDING SUMMARY (for desktop dashboard)
# =============================================================================
@router.get("/outstanding-summary")
async def get_outstanding_summary(request: Request):
    """Get AR outstanding summary — total, overdue vs current, customer count."""
    try:
        ctx = get_user_context(request)
        tenant_id = ctx["tenant_id"]
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(
                "SELECT set_config('app.tenant_id', $1, true)", tenant_id
            )

            query = """
                WITH ar AS (
                    SELECT invoice_id, customer_id, outstanding, due_date
                    FROM compute_ar_outstanding($1)
                )
                SELECT
                    COALESCE(SUM(outstanding), 0) AS total_outstanding,
                    COALESCE(SUM(CASE WHEN due_date < $2::date THEN outstanding ELSE 0 END), 0) AS overdue_amount,
                    COALESCE(SUM(CASE WHEN due_date >= $2::date THEN outstanding ELSE 0 END), 0) AS current_amount,
                    -- 5 Okt 2026: hitungan = faktur BELUM LUNAS (dashboard_v2.pilih_belum_lunas: invoice_id ada, sisa > 0;
                    -- dulu baris NOTA KREDIT ikut terhitung "faktur"). overdue = aturan kartu telat (jatuh tempo lewat ATAU
                    -- tanpa jatuh tempo) -> ?tugas=belum_lunas == overdue + current, ?tugas=telat == overdue. Nominal TETAP.
                    COUNT(*) FILTER (WHERE invoice_id IS NOT NULL AND outstanding > 0
                                       AND (due_date < $2::date OR due_date IS NULL)) AS overdue_count,
                    COUNT(*) FILTER (WHERE invoice_id IS NOT NULL AND outstanding > 0
                                       AND due_date >= $2::date) AS current_count,
                    COUNT(DISTINCT customer_id) AS customer_count
                FROM ar
            """
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC
            hari_ini = await tanggal_dokumen(conn, tenant_id)
            row = await conn.fetchrow(query, tenant_id, hari_ini)

            # Fix A: per-customer aggregation for deterministic AR rollup intent.
            # Iron Law 1: numbers come from compute_ar_outstanding() (journal-derived).
            # Iron Law 25: keep Decimal precision via str() serialization.
            by_customer_query = """
                WITH ar AS (
                    SELECT customer_id, customer_name, invoice_id, outstanding
                    FROM compute_ar_outstanding($1)
                )
                SELECT
                    ar.customer_id,
                    -- Group by customer_id only; resolve display name from
                    -- master (customers.nama) first, then fall back to any
                    -- snapshot name on the invoice. Avoids duplicate rows when
                    -- legacy invoice snapshots disagree with current master.
                    COALESCE(MAX(c.nama), MAX(ar.customer_name), '(Tanpa Pelanggan)') AS name,
                    COUNT(ar.invoice_id) AS invoice_count,
                    COALESCE(SUM(ar.outstanding), 0) AS total_outstanding
                FROM ar
                LEFT JOIN customers c
                       ON c.id::text = ar.customer_id AND c.tenant_id = $1
                GROUP BY ar.customer_id
                HAVING COALESCE(SUM(ar.outstanding), 0) > 0
                ORDER BY total_outstanding DESC
            """
            by_customer_rows = await conn.fetch(by_customer_query, tenant_id)
            by_customer = [
                {
                    "customer_id": str(r["customer_id"])
                    if r["customer_id"] is not None
                    else None,
                    "name": r["name"],
                    "count": int(r["invoice_count"]),
                    "total_outstanding": str(r["total_outstanding"]),
                }
                for r in by_customer_rows
            ]

            return {
                "success": True,
                "data": {
                    "total_outstanding": float(row["total_outstanding"]),
                    "overdue_amount": float(row["overdue_amount"]),
                    "current_amount": float(row["current_amount"]),
                    "overdue_count": int(row["overdue_count"]),
                    "current_count": int(row["current_count"]),
                    "customer_count": int(row["customer_count"]),
                    "by_customer": by_customer,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting outstanding summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan piutang.")


# =============================================================================
# CALCULATE (Preview without saving)
# =============================================================================
@router.post("/calculate", response_model=InvoiceCalculationResponse)
async def calculate_invoice(request: Request, body: CreateInvoiceRequest):
    """Preview invoice calculation without saving."""
    try:
        ctx = get_user_context(request)  # noqa: F841  # pre-existing: kept for auth side-effect

        # KONTRAK: /calculate mengembalikan PERSIS yang akan disimpan create -- satu
        # kalkulator bersama (services/sales_doc_calc.py), bukan salinan aritmetika.
        # discount_amount header = DISKON DOKUMEN SAJA (arti yang disimpan create/update
        # sejak dulu); diskon baris ada di items[].discount_amount. Dulu endpoint ini
        # mengembalikan diskon baris + dokumen -- arti kedua yang tak pernah disimpan.
        _items = [item.model_dump() for item in body.items]
        _pool = await get_pool()
        async with _pool.acquire() as _conn:
            await attach_dpp_factors(_conn, ctx["tenant_id"], _items, "tax_code_id")
            _ship = await resolve_shipping_tax(
                _conn, ctx["tenant_id"], body.shipping_tax_code_id, _items,
                body.shipping_amount, "tax_code_id",
            )
            _presisi = await UP.presisi_tenant(_conn, ctx["tenant_id"])
        try:
            res = compute_document(
                _items,
                doc_discount_amount=body.discount_amount,
                doc_discount_percent=body.discount_percent,
                shipping_amount=body.shipping_amount,
                shipping_tax=_ship,
                presisi=_presisi,
            )
        except LineAmountError as _e:
            raise HTTPException(status_code=422, detail=str(_e))
        async with _pool.acquire() as _conn:
            await tolak_ppn_bila_non_pkp(_conn, ctx["tenant_id"], res["tax_amount"])
            _isyarat = await SB.isyarat(_conn, ctx["tenant_id"], body.invoice_date, await tanggal_dokumen(_conn, ctx["tenant_id"]),
                                        _items, getattr(body, "warehouse_id", None), kecuali_so=getattr(body, "sales_order_id", None))
            _peringatan = await JB.peringatan_jual(_conn, ctx["tenant_id"], request.state.user, JB.baris_dari_hasil(res["items"]))  # BUG-207
            _peringatan = _peringatan + await HMN.peringatan_jual(  # BUG-040: konversi SO -> Faktur tak mengulang bila harga baris tak berubah
                _conn, ctx["tenant_id"], body.customer_id, body.invoice_date, HMN.baris_dari_hasil(res["items"]),
                await HMN.harga_asal_so(_conn, ctx["tenant_id"], getattr(body, "sales_order_id", None)))
            from ..services import dimensi_barang as DIMB
            _peringatan = _peringatan + await DIMB.peringatan_baris(_conn, ctx["tenant_id"], _items, "jual")  # V517
        if body.auto_post:  # SI-FPB-RP0: == penulis (create auto_post -> _internal_post_invoice)
            tolak_faktur_nol("si", res["total_amount"])
        return {
            "success": True,
            "data": {
                "isyarat_stok": _isyarat,  # B2 BUG-049/075: isyarat, bukan blok
                "peringatan": _peringatan,  # BUG-207: jual di bawah HPP (konfirmasi, bukan blok)
                "status": "draft",
                "subtotal": float(res["gross_subtotal"]),
                "item_discount_total": float(res["line_discount_total"]),
                "discount_amount": float(res["doc_discount"]),
                "tax_amount": float(res["tax_amount"]),
                "total_amount": float(res["total_amount"]),
                **_ship_json(res, body.shipping_tax_code_id),
                "items": [
                    _doc_line_json(ln, i + 1) for i, ln in enumerate(res["items"])
                ],
            },
        }

    except HTTPException:
        raise
    except DocumentDiscountError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        logger.error(f"Error calculating invoice: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghitung faktur.")


# =============================================================================
# LIST INVOICES
# =============================================================================
_EVENT_PRATINJAU = {
    "INVOICE": "JV", "INVOICE_REVENUE": "RECOG", "INVOICE_FULFILLMENT": "COGS", "SALES_INVOICE_COGS": "COGS",
    "DELIVERY_INVOICED": "COGS",
}


def _pratinjau_ditolak(detail, status: int) -> dict:
    """terbit-pratinjau-1: penolakan penulis -> bentuk B8 (blok berkode + kalimat penulis apa adanya), nol baris jurnal."""
    if isinstance(detail, dict):
        kode, pesan = detail.get("code") or "TERBIT_DITOLAK", detail.get("message") or detail.get("detail") or str(detail)
    else:
        kode, pesan = "TERBIT_DITOLAK", str(detail)
    if kode == "TERBIT_DITOLAK" and status == 409 and str(pesan).startswith("Stok "):
        kode = SB.KODE_STOK_KURANG
    return {"ok": False, "blocks": [{"code": kode, "message": pesan, "status": status}], "journal_lines": [], "warnings": [],
            "simulasi_posting": True}


async def _pratinjau_dari_posting(pool, ctx: dict, invoice_ref) -> Optional[dict]:
    """Tinjau faktur DRAF dengan jalur posting SUNGGUHAN di savepoint lalu ROLLBACK (nol jejak). None = bukan draf milik tenant.
    Deposit TIDAK diterapkan di pratinjau (apply_deposits=False; bukan dampak faktur). Kunci baris posting dipegang singkat."""
    try:
        invoice_id = UUID(str(invoice_ref))
    except (ValueError, TypeError):
        return None
    tid = ctx["tenant_id"]
    async with pool.acquire() as conn:
        inv = await conn.fetchrow(
            "SELECT id, invoice_number, total_amount, invoice_date, status, tax_amount, shipping_amount, warehouse_id, sales_order_id "
            "FROM sales_invoices WHERE id = $1 AND tenant_id = $2", invoice_id, tid)
        if not inv or inv["status"] != "draft":
            return None
        # B2 BUG-049/075: isyarat stok SEBELUM posting simulasi (stok belum digerakkan faktur ini); pesanan asalnya tak dihitung dipesan
        isyarat = await SB.isyarat(
            conn, tid, inv["invoice_date"], await tanggal_dokumen(conn, tid),
            [dict(r) for r in await conn.fetch("SELECT item_id, quantity, unit FROM sales_invoice_items WHERE invoice_id = $1", invoice_id)],
            inv["warehouse_id"], kecuali_so=inv["sales_order_id"])
        tr = conn.transaction()
        await tr.start()
        try:
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", tid)
            hasil = await terbitkan_faktur(
                conn, ctx, invoice_id, inv["invoice_number"], inv["total_amount"], inv["invoice_date"], apply_deposits=False)
            rows = await conn.fetch(
                """SELECT je.id AS jid, je.source_type, je.journal_number, a.account_code, a.name AS account_name,
                          jl.debit, jl.credit
                   FROM journal_entries je JOIN journal_lines jl ON jl.journal_id = je.id
                   JOIN chart_of_accounts a ON a.id = jl.account_id
                   WHERE je.tenant_id = $1 AND je.source_id = $2 AND je.status = 'POSTED'
                   ORDER BY je.created_at, je.journal_number, jl.line_number""", tid, invoice_id)
            alok = await conn.fetchrow(
                """SELECT COALESCE(SUM(a.quantity), 0) AS qty, COALESCE(SUM(a.total_cost), 0) AS nilai
                   FROM sj_faktur_alokasi a JOIN sales_invoice_items sii ON sii.id = a.invoice_item_id
                   WHERE sii.invoice_id = $1 AND a.tenant_id = $2 AND a.voided_at IS NULL""", invoice_id, tid)
            kebijakan = await conn.fetchval("SELECT revenue_recognition_policy FROM tenant_config WHERE tenant_id = $1", tid) or "invoice"
        finally:
            await tr.rollback()
    lines, total_cogs = [], Decimal("0")
    for r in rows:
        ev = _EVENT_PRATINJAU.get(r["source_type"], r["source_type"])
        d, k = Decimal(str(r["debit"])), Decimal(str(r["credit"]))
        lines.append({"account_name": r["account_name"], "account_code": r["account_code"], "debit": float(d), "credit": float(k),
                      "event": ev, "journal_source": r["source_type"]})
        if ev == "COGS":
            total_cogs += d
    peringatan = list(hasil.get("warnings") or [])
    if Decimal(str(alok["qty"])) > 0:
        peringatan.append(
            f"Pesanan ini punya Surat Jalan tanpa faktur: {Decimal(str(alok['qty'])):f} unit ikut ditagih; HPP-nya memakai nilai kirim "
            f"(Barang Terkirim) dan pendapatannya diakui sekarang.")
    return {
        "journal_lines": lines, "warnings": peringatan, "isyarat_stok": isyarat, "total_cogs": float(total_cogs), "revenue_policy": kebijakan,
        "cogs_recognized_at_invoice": total_cogs > 0, "simulasi_posting": True,
        "alokasi_surat_jalan": {"qty": float(Decimal(str(alok["qty"]))), "nilai": float(Decimal(str(alok["nilai"])))},
        "subtotal": float(Decimal(str(inv["total_amount"])) - Decimal(str(inv["tax_amount"] or 0)) - Decimal(str(inv["shipping_amount"] or 0))),
        "tax_amount": float(Decimal(str(inv["tax_amount"] or 0))), "shipping_amount": float(Decimal(str(inv["shipping_amount"] or 0))),
        "total_amount": float(Decimal(str(inv["total_amount"]))),
    }


@router.post("/preview-journal")
async def preview_journal(request: Request, body: dict = Body(...)):
    """Pratinjau jurnal faktur penjualan — READ-ONLY, nol tulis.

    Menampilkan KETIGA peristiwa yang benar-benar terjadi saat posting
    (bandingkan `_post_invoice`):

        JV     Dr Piutang Usaha (termasuk PPN) / Cr Pendapatan Diterima Dimuka
                                               / Cr PPN Keluaran  <- bila ada pajak
        RECOG  Dr Pendapatan Diterima Dimuka   / Cr Penjualan      (nilai TANPA pajak)
        COGS   Dr HPP                          / Cr Persediaan     <- hanya bila auto-fulfill

    COGS ditampilkan HANYA bila tenant ini benar-benar akan mem-posting-nya
    saat invoice. Kebijakan efektif dibaca dengan urutan yang SAMA dengan
    `_post_invoice`: `recognize_at` per-faktur -> `tenant_config
    .revenue_recognition_policy` -> default 'invoice'. Kalau kebijakannya
    'delivery', atau ada item ber-WAC 0, posting akan MENUNDA COGS — dan
    pratinjau harus mencerminkan itu, bukan kasus umum.

    Biaya pokok memakai `get_weighted_average_cost()` — fungsi yang SAMA
    dengan yang dipakai posting. Sengaja tidak menghitung ulang WAC di sini:
    pratinjau yang memakai sumber berbeda dari eksekusi akan menyimpang
    darinya, dan itu justru cacat yang endpoint ini ada untuk menutup.
    `products.stok` TIDAK dipakai (terbukti basi: 0 sementara warehouse_stock 98).

    Law 27: seluruh akun di-resolve lewat peran, nol kode akun ditulis keras.

    YANG DIPERIKSA (dan dilaporkan di `warnings`, bukan menolak — ini pratinjau):
      - pelanggan ada
      - tiap item ada, aktif, milik tenant ini
      - WAC tersedia (WAC 0 => COGS ditunda, sama seperti posting)
      - stok cukup di gudang
      - periode fiskal untuk tanggal faktur terbuka
      - peran akun ter-resolve

    YANG TIDAK DIPERIKSA (sengaja, dan harus tetap tertulis di sini):
      - kunci idempotensi / duplikasi nomor faktur
      - RBAC di luar middleware yang sudah berjalan
      - advisory lock, rantai hash
      - keabsahan tax_code / faktur pajak keluaran (nomor seri, e-Faktur):
        yang dicerminkan hanya DAMPAK JURNAL pajaknya
      - batas kredit pelanggan
    """
    ctx = get_user_context(request)
    pool = await get_pool()

    # 12 Okt 2026 (Tinjau = angka server): faktur DRAF tersimpan (badan memuat `invoice_id`/`id`) ditinjau dengan MENULIS-SUNGGUHAN-
    # LALU-ROLLBACK jalur posting yang SAMA (`terbitkan_faktur`) di dalam savepoint; baris jurnal yang tampil = jurnal yang akan terbit
    # (termasuk alokasi Surat Jalan tanpa faktur: HPP snapshot, Barang Terkirim, pendapatan). Tanpa invoice tersimpan / simulasi gagal ->
    # jalur perkiraan lama (di bawah) + peringatan.
    # terbit-pratinjau-1 (10 Nov 2026, TESTER INV-2611-0022): draf tersimpan yang simulasinya DITOLAK penulis -> BLOK berkode, NOL baris
    # jurnal. Dulu galat ditelan lalu jatuh ke jalur perkiraan dari BADAN (yang hanya memuat invoice_id) -> jurnal Rp 0 + "Pelanggan belum
    # dipilih". Jalur perkiraan di bawah HANYA untuk form yang belum tersimpan.
    _inv_ref = body.get("invoice_id") or body.get("id")
    if _inv_ref:
        try:
            _sim = await _pratinjau_dari_posting(pool, ctx, _inv_ref)
            if _sim is not None:
                return {"ok": True, "blocks": [], **_sim}
            if not body.get("items"):  # bukan draf tenant ini & tak ada badan form -> jangan hitung perkiraan dari badan kosong
                return _pratinjau_ditolak({"code": "SI_BUKAN_DRAF", "message": "Hanya faktur berstatus Draf yang bisa diterbitkan."}, 400)
        except HTTPException as _he:
            return _pratinjau_ditolak(_he.detail, _he.status_code)
        except Exception as _e:  # noqa: BLE001
            logger.warning("preview-journal: simulasi posting gagal: %s", _e)
            return _pratinjau_ditolak({"code": "PRATINJAU_GAGAL",
                                       "message": "Pratinjau terbit belum bisa dihitung. Coba lagi; bila tetap gagal, simpan sebagai draf."}, 500)

    def _n(v) -> str:
        """Angka untuk mata manusia: 98.0000 -> '98', 2.5000 -> '2,5'."""
        d = Decimal(str(v))
        d = d.quantize(Decimal("1")) if d == d.to_integral_value() else d.normalize()
        return f"{d}".replace(".", ",")

    items = body.get("items") or []
    invoice_date = body.get("invoice_date")
    customer_id = body.get("customer_id")
    warnings: list[str] = []

    # Aritmetika memakai compute_document() — KALKULATOR YANG SAMA dengan create/
    # update//calculate, yang menghasilkan `tax_amount` yang kelak dibaca
    # _post_invoice. Sengaja TIDAK dihitung ulang di sini: dua salinan aritmetika
    # pajak akan menyimpang, dan divergensi itu persis penyakit yang endpoint ini
    # ada untuk menyembuhkan. (Sebelum kalkulator bersama, pratinjau ini mengabaikan
    # diskon dokumen sama sekali -- pendapatan DAN PPN-nya.)
    subtotal = Decimal("0")   # sesudah diskon baris DAN dokumen, SEBELUM pajak
    tax_total = Decimal("0")
    ship_amt = Decimal("0")   # V290: ongkir = baris JV sendiri (REVENUE_SHIPPING)
    try:
        norms = []
        for it in items:
            norm = dict(it)
            norm["quantity"] = it.get("quantity", it.get("qty", 0)) or 0
            norm["unit_price"] = it.get("unit_price", it.get("price", 0)) or 0
            norms.append(norm)
        async with pool.acquire() as _conn:
            await attach_dpp_factors(_conn, ctx["tenant_id"], norms, "tax_code_id")
            _pv_ship = await resolve_shipping_tax(
                _conn, ctx["tenant_id"], body.get("shipping_tax_code_id"), norms,
                body.get("shipping_amount") or 0, "tax_code_id",
            )
            _pv_presisi = await UP.presisi_tenant(_conn, ctx["tenant_id"])
        _res = compute_document(
            norms,
            doc_discount_amount=body.get("discount_amount") or 0,
            doc_discount_percent=body.get("discount_percent") or 0,
            shipping_amount=body.get("shipping_amount") or 0,
            shipping_tax=_pv_ship,
            presisi=_pv_presisi,
        )
        subtotal = _res["dpp_total"]
        tax_total = _res["tax_amount"]
        async with pool.acquire() as _conn:
            await tolak_ppn_bila_non_pkp(_conn, ctx["tenant_id"], tax_total)
        ship_amt = _res["shipping_amount"]
        if subtotal == 0 and tax_total == 0:
            subtotal = Decimal(str(body.get("total_amount") or 0))
    except DocumentDiscountError as _e:
        warnings.append(str(_e))
        subtotal = Decimal(str(body.get("total_amount") or 0))
        tax_total = Decimal("0")
    except (ValueError, TypeError, ArithmeticError, KeyError):
        subtotal = Decimal(str(body.get("total_amount") or 0))
        tax_total = Decimal("0")

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        async def _acct(role: str, fallback_name: str) -> tuple[str, str]:
            """(nama, kode) untuk sebuah peran. Gagal -> warning, bukan diam."""
            try:
                aid = await resolve_account_id_by_role(conn, ctx["tenant_id"], role)
                row = await conn.fetchrow(
                    "SELECT name, account_code FROM chart_of_accounts WHERE id = $1",
                    aid,
                )
                if row:
                    return row["name"], row["account_code"]
                warnings.append(f"Akun untuk peran {role} tidak ditemukan.")
            except Exception as exc:  # noqa: BLE001
                # Detail teknis ke log, bukan ke layar pemilik usaha: nama peran
                # internal dan pesan galat asyncpg tak bisa ditindaklanjuti user.
                logger.warning("preview-journal: peran %s gagal resolve: %s", role, exc)
                warnings.append(
                    f"Akun untuk '{fallback_name}' belum diatur di Daftar Akun. "
                    f"Hubungi admin sebelum faktur ini diterbitkan."
                )
            return fallback_name, ""

        # --- periksa pelanggan ---
        if customer_id:
            cust = await conn.fetchrow(
                "SELECT id FROM customers WHERE id = $1 AND tenant_id = $2",
                customer_id,
                ctx["tenant_id"],
            )
            if not cust:
                warnings.append("Pelanggan tidak ditemukan.")
        else:
            warnings.append("Pelanggan belum dipilih untuk faktur ini.")

        # --- periode fiskal ---
        if invoice_date:
            try:
                # asyncpg menuntut objek date untuk parameter bertipe date;
                # meneruskan str menghasilkan galat yang dulu tertelan menjadi
                # warning "tidak dapat diperiksa" — pemeriksaan yang diam-diam mati.
                from datetime import date as _date

                _inv_date = (
                    invoice_date
                    if isinstance(invoice_date, _date)
                    else _date.fromisoformat(str(invoice_date)[:10])
                )
                period = await conn.fetchrow(
                    """SELECT period_name, status FROM fiscal_periods
                       WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
                       ORDER BY start_date DESC LIMIT 1""",
                    ctx["tenant_id"],
                    _inv_date,
                )
                if period and period["status"] in ("CLOSED", "LOCKED"):
                    _tutup = (
                        "dikunci" if period["status"] == "LOCKED" else "ditutup"
                    )
                    warnings.append(
                        f"Pembukuan bulan {period['period_name']} sudah {_tutup}, "
                        f"jadi faktur ini belum bisa diterbitkan."
                    )
                elif not period:
                    warnings.append("Belum ada periode fiskal untuk tanggal ini.")
            except ValueError:
                warnings.append("Tanggal faktur tidak dikenali. Periksa kembali.")
            except Exception as _pexc:  # noqa: BLE001
                logger.warning("preview-journal: cek periode gagal: %s", _pexc)
                warnings.append(
                    "Status pembukuan bulan ini belum dapat diperiksa."
                )

        # BUG-046: penjualan tunai -> syarat SAMA dengan tulis; pengakuan dipaksa 'invoice'.
        _bt = body.get("bayar_tunai") or None
        if _bt:
            _galat_bt = _tolak_bayar_tunai(_bt, body.get("auto_post", True), customer_id, body.get("recognize_at"))
            if _galat_bt:
                warnings.append(_galat_bt)
            body["recognize_at"] = "invoice"

        # --- kebijakan pengakuan pendapatan EFEKTIF (urutan sama dgn posting) ---
        effective_policy = body.get("recognize_at")
        if not effective_policy:
            try:
                effective_policy = await conn.fetchval(
                    "SELECT revenue_recognition_policy FROM tenant_config WHERE tenant_id=$1",
                    ctx["tenant_id"],
                )
            except Exception:  # noqa: BLE001
                effective_policy = None
        if not effective_policy:
            effective_policy = "invoice"

        # --- item: keberadaan, keaktifan, WAC, stok ---
        total_cogs = Decimal("0")
        has_inventory_items = False
        all_have_cost = True
        for it in items:
            item_id = it.get("item_id") or it.get("product_id")
            if not item_id:
                continue
            prod = await conn.fetchrow(
                """SELECT id, nama_produk, item_type, track_inventory, status
                   FROM products WHERE id = $1::uuid AND tenant_id = $2""",
                item_id,
                ctx["tenant_id"],
            )
            if not prod:
                warnings.append(
                    "Ada barang di faktur ini yang tidak dikenali — "
                    "mungkin sudah dihapus. Periksa kembali daftar barangnya."
                )
                continue
            if prod["status"] and prod["status"] != "active":
                warnings.append(f"Item '{prod['nama_produk']}' tidak aktif.")
            if not prod["track_inventory"]:
                continue

            has_inventory_items = True
            qty = Decimal(str(it.get("quantity") or it.get("qty") or 0))
            # QTY-DASAR R2: HPP & stok dalam SATUAN DASAR (penentu SATU == _execute_fulfillment); tanpa konversi -> peringatan berkalimat
            from ..services import satuan_dasar as _SD
            _h_sd = _SD.hitung(await _SD.muat(conn, ctx["tenant_id"], [item_id] if _SD.normal(it.get("unit")) else []), item_id,
                               it.get("unit"), qty, "konversi")
            if _h_sd["blok"]:
                warnings.append(_h_sd["blok"]["message"])
            else:
                qty = _h_sd["qty_dasar"]

            wac = await conn.fetchval(
                "SELECT get_weighted_average_cost($1, $2)", ctx["tenant_id"], item_id
            )
            wac = Decimal(str(wac or 0))
            if wac <= 0:
                all_have_cost = False
                warnings.append(
                    f"Harga beli '{prod['nama_produk']}' belum pernah tercatat, "
                    f"jadi laba faktur ini belum terhitung. Catat pembelian "
                    f"barangnya dulu supaya HPP ikut terbentuk."
                )
            else:
                total_cogs += (wac * qty).quantize(Decimal("1"), rounding=ROUND_HALF_UP)

            # stok tersedia (warehouse_stock = sumber yang benar; products.stok basi)
            on_hand = await conn.fetchval(
                """SELECT COALESCE(SUM(quantity), 0) FROM warehouse_stock
                   WHERE tenant_id = $1 AND item_id = $2::uuid""",
                ctx["tenant_id"],
                item_id,
            )
            on_hand = Decimal(str(on_hand or 0))
            if on_hand < qty:
                warnings.append(
                    f"Stok '{prod['nama_produk']}' tinggal {_n(on_hand)}, "
                    f"sedangkan yang dijual {_n(qty)} — stok akan jadi minus."
                )

        # R1 irisan 2: Surat Jalan dari pesanan yang belum difakturkan -> pratinjau BELUM menirunya (alokasi per baris)
        try:
            _pv_so = body.get("sales_order_id")
            if _pv_so and await conn.fetchval(
                    "SELECT 1 FROM invoice_fulfillments WHERE tenant_id = $1 AND asal = 'so' AND sales_order_id = $2::uuid "
                    "AND status <> 'voided' LIMIT 1", ctx["tenant_id"], str(_pv_so)):
                warnings.append(
                    "Pesanan ini punya Surat Jalan tanpa faktur: HPP dan pendapatan barang yang sudah terkirim "
                    "mengikuti nilai kirim saat faktur diposting; pratinjau jurnal ini belum memperhitungkannya.")
        except Exception:  # noqa: BLE001
            pass
        # apakah COGS BENAR-BENAR akan terbentuk saat posting?
        cogs_will_post = (
            has_inventory_items and all_have_cost and effective_policy != "delivery"
        )
        if has_inventory_items and all_have_cost and effective_policy == "delivery":
            warnings.append(
                "Kebijakan tenant: pendapatan & HPP diakui saat pengiriman, "
                "bukan saat faktur."
            )

        # --- akun (Law 27) ---
        ar_name, ar_code = await _acct(AccountRole.AR_TRADE, "Piutang Usaha")
        defer_name, defer_code = await _acct(
            AccountRole.REVENUE_DEFERRED, "Pendapatan Diterima Dimuka"
        )
        # Pratinjau cermin posting: faktur murni-jasa (tanpa inventory) -> Pendapatan Jasa.
        # KOREKSI item_type: SERVICE hanya bila SEMUA baris item_type='service'; selain itu
        # Penjualan barang (4-10100). Baris manual (tanpa produk) -> barang.
        _pv_all_service = bool(items)
        for _pit in items:
            _ppid = _pit.get("item_id") or _pit.get("product_id")
            if not _ppid:
                _pv_all_service = False
                break
            _pitype = await conn.fetchval(
                "SELECT item_type FROM products WHERE id=($1)::uuid AND tenant_id=$2",
                _ppid, ctx["tenant_id"],
            )
            if _pitype != "service":
                _pv_all_service = False
                break
        _rev_role = (
            AccountRole.REVENUE_SALES_SERVICE
            if _pv_all_service
            else AccountRole.REVENUE_SALES_GOODS
        )
        rev_name, rev_code = await _acct(
            _rev_role, "Pendapatan Jasa" if _pv_all_service else "Penjualan"
        )

        # Cermin _post_invoice:1729-1778 —
        #   Dr Piutang        = total TERMASUK pajak  (:1745)
        #   Cr Ditangguhkan   = total - pajak         (:1730)
        #   Cr PPN Keluaran   = pajak, hanya bila > 0 (:1767)
        # Pengakuan pendapatan (RECOG) memakai nilai TANPA pajak (:1862-1863).
        amt = round(float(subtotal), 2)
        tax_amt = round(float(tax_total), 2)
        ship = round(float(ship_amt), 2)
        lines = [
            {"account_name": ar_name, "account_code": ar_code,
             "debit": round(amt + tax_amt + ship, 2), "credit": 0, "event": "JV"},
            {"account_name": defer_name, "account_code": defer_code,
             "debit": 0, "credit": amt, "event": "JV"},
        ]
        if ship > 0:
            # V290: ongkir langsung ke akunnya sendiri, BUKAN lewat Ditangguhkan/allocated.
            ship_name, ship_code = await _acct(AccountRole.REVENUE_SHIPPING, "Pendapatan Ongkos Kirim")
            lines.append({"account_name": ship_name, "account_code": ship_code,
                          "debit": 0, "credit": ship, "event": "JV"})
        if tax_amt > 0:
            # _post_invoice TIDAK memeriksa Tenant.is_pkp di sini: ia menerbitkan
            # baris PPN semata-mata karena tax_amount > 0, lewat
            # resolve_account_id_by_role (BUKAN varian _if_pkp). Pratinjau meniru
            # persis itu — menambah gerbang is_pkp di sini justru akan membuat
            # pratinjau dan posting tak sepakat untuk sebagian tenant.
            vat_name, vat_code = await _acct(AccountRole.VAT_OUTPUT, "PPN Keluaran")
            lines.append({"account_name": vat_name, "account_code": vat_code,
                          "debit": 0, "credit": tax_amt, "event": "JV"})
        lines += [
            {"account_name": defer_name, "account_code": defer_code,
             "debit": amt, "credit": 0, "event": "RECOG"},
            {"account_name": rev_name, "account_code": rev_code,
             "debit": 0, "credit": amt, "event": "RECOG"},
        ]

        if cogs_will_post and total_cogs > 0:
            cogs_name, cogs_code = await _acct(AccountRole.COGS_SALES, "HPP")
            inv_name, inv_code = await _acct(
                AccountRole.INVENTORY_MERCHANDISE, "Persediaan"
            )
            c = round(float(total_cogs), 2)
            lines.append({"account_name": cogs_name, "account_code": cogs_code,
                          "debit": c, "credit": 0, "event": "COGS"})
            lines.append({"account_name": inv_name, "account_code": inv_code,
                          "debit": 0, "credit": c, "event": "COGS"})

        pembayaran = None
        if _bt:
            _total_bt = round(float(subtotal + tax_total + ship_amt), 2)
            _rek = await _rekening_bayar_tunai(conn, ctx["tenant_id"], (_bt or {}).get("bank_account_id"))
            if _total_bt <= 0:
                warnings.append("Faktur tidak punya sisa tagihan untuk dibayar.")
            if not _rek:
                warnings.append("Rekening penerimaan tidak ditemukan.")
            else:
                _kas = await conn.fetchrow(
                    "SELECT name, account_code FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2",
                    _rek["coa_id"], ctx["tenant_id"],
                )
                ar_name, ar_code = await _acct(AccountRole.AR_TRADE, "Piutang Usaha")
                lines += [
                    {"account_name": _kas["name"] if _kas else _rek["account_name"],
                     "account_code": _kas["account_code"] if _kas else "",
                     "debit": _total_bt, "credit": 0, "event": "PAYMENT"},
                    {"account_name": ar_name, "account_code": ar_code,
                     "debit": 0, "credit": _total_bt, "event": "PAYMENT"},
                ]
                pembayaran = {"bank_account_id": str(_rek["id"]),
                              "bank_account_name": _rek["account_name"], "amount": _total_bt}

        return {
            **({"pembayaran": pembayaran} if pembayaran else {}),
            "journal_lines": lines,
            "warnings": warnings,
            "total_cogs": round(float(total_cogs), 2) if cogs_will_post else 0,
            "revenue_policy": effective_policy,
            "cogs_recognized_at_invoice": cogs_will_post,
            "subtotal": round(float(subtotal), 2),
            "tax_amount": round(float(tax_total), 2),
            "shipping_amount": round(float(ship_amt), 2),
            "total_amount": round(float(subtotal + tax_total + ship_amt), 2),
        }


# Q-014 (25 Sep 2026): SATU aturan "jatuh tempo" untuk filter ?status=overdue DAN penanda per baris
# `is_overdue` di daftar. Kolom status tak pernah berisi 'overdue' (prod 25 Sep: 0 baris) -- tanpa
# penanda ini baris daftar tak bisa membedakan jatuh tempo dari belum, dan FE terpaksa memanggil dua kali.
# Hari ini = tanggal bisnis tenant (#10b-3a), sisa = compute_ar_outstanding (turunan jurnal).
_SISA_AR_POSITIF = "si.id IN (SELECT invoice_id FROM compute_ar_outstanding($1) WHERE outstanding > 0)"


_STATUS_TERBUKA_AR = "si.status IN ('posted', 'partial')"


def _syarat_terbuka_ar() -> str:
    """Faktur terbuka (belum lunas) menurut aturan is_overdue/?status=overdue -- bagian yang SAMA (_STATUS_TERBUKA_AR +
    _SISA_AR_POSITIF) dengan _syarat_jatuh_tempo minus tanggal; = jatuh_tempo_terbuka daftar (LISTPAGE-DATA 16 Okt 2026)."""
    return f"({_STATUS_TERBUKA_AR} AND {_SISA_AR_POSITIF})"


AKSI_MINGGU_INI = "jatuh_tempo_minggu_ini"  # kunci aksi TAMBAHAN (tak saling-eksklusif dgn _fa.AKSI; kolom aksi baris tetap)


def _syarat_minggu_ini(p_hari: str, p_akhir: str) -> str:
    """Faktur terbuka (SAMA dgn jatuh_tempo_terbuka) yang jatuh tempo hari ini s.d. akhir minggu (dashboard_v2.akhir_minggu).
    Kembaran Python: services/faktur_daftar.jatuh_tempo_minggu_ini. Dipakai ?aksi=jatuh_tempo_minggu_ini DAN /summary."""
    return f"({_STATUS_TERBUKA_AR} AND si.due_date >= {p_hari}::date AND si.due_date <= {p_akhir}::date AND {_SISA_AR_POSITIF})"


def _syarat_jatuh_tempo(p_hari: str) -> str:
    return f"({_STATUS_TERBUKA_AR} AND si.due_date < {p_hari}::date AND {_SISA_AR_POSITIF})"


def _syarat_cari(search: str, mulai: int) -> tuple:
    """Predikat ?search= daftar faktur (alias `si`; $1 = tenant). SATU sumber untuk GET daftar dan /summary?search=
    (LISTPAGE-DATA 16 Okt 2026). -> (predikat, parameter); tiap kata satu parameter mulai $mulai, semua kata wajib cocok."""
    from ..services.kode_order import sql_cari_so_induk
    kata = search.strip().split()
    if not kata:  # hanya spasi: dulu "()" -> 500; kini tanpa penyaring
        return "TRUE", []
    syarat = [f"(si.invoice_number ILIKE ${mulai + i} OR si.customer_name ILIKE ${mulai + i} OR si.search_text ILIKE ${mulai + i} OR si.customer_id::text IN (SELECT c.id::text FROM customers c WHERE c.tenant_id = si.tenant_id AND c.search_text ILIKE ${mulai + i}) OR " + sql_cari_so_induk("sales_invoice", "si", "$1", f"${mulai + i}") + ")"
              for i in range(len(kata))]
    return (syarat[0] if len(syarat) == 1 else f"({' AND '.join(syarat)})"), [f"%{w}%" for w in kata]


from datetime import date as _date  # noqa: E402  (anotasi query /defaults; modul tak mengimpor date di atas)


@router.get("/next-number")
async def nomor_faktur_berikut(request: Request, tanggal: Optional[str] = Query(None, alias="date", max_length=10)):
    """BUG-149: nomor otomatis BERIKUTNYA untuk form (PERKIRAAN: hanya baca, seri tak dimakan; penulis paralel bisa mengambilnya dulu)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, "data": {"number": await NOMOR.pratinjau(conn, ctx["tenant_id"], "sales_invoice", tanggal), "estimated": True}}


@router.get("/defaults")
async def get_sales_invoice_defaults(request: Request, customer_id: Optional[str] = None,
                                     invoice_date: Optional[_date] = None, sales_order_id: Optional[str] = None):
    """Default form Faktur Penjualan (U1c CW, 4 Okt 2026), pola /sales-orders/defaults: rekening penerimaan UTAMA +
    jatuh tempo dari termin (penentu SAMA dengan to-invoice). null = tak ada default. DI ATAS /{invoice_id}."""
    ctx = get_user_context(request)
    if customer_id:
        try:
            customer_id = str(UUID(str(customer_id)))
        except ValueError:
            raise HTTPException(status_code=422, detail="customer_id bukan UUID")
    if sales_order_id:  # DEFAULTS-SO-TERMS (14 Okt 2026): termin SO, penentu SAMA dengan /to-invoice
        try:
            sales_order_id = str(UUID(str(sales_order_id)))
        except ValueError:
            raise HTTPException(status_code=422, detail="sales_order_id bukan UUID")
    from ..services.default_dokumen import default_faktur
    pool = await get_pool()
    async with pool.acquire() as conn:
        tgl = invoice_date or await tanggal_dokumen(conn, ctx["tenant_id"])
        data = await default_faktur(conn, ctx["tenant_id"], tgl, customer_id, sales_order_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Pesanan penjualan tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("", response_model=InvoiceListResponse)
async def list_invoices(
    request: Request,
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    search: Optional[str] = Query(
        None, description="Search invoice number or customer"
    ),
    # Kosakata = CHECK constraint tabel (hidup di MIGRASI, jadi ia KODE) UNION
    # nilai khusus yang punya CABANG SENDIRI di handler ini. Mengambilnya dari
    # `SELECT DISTINCT status` akan MEMBEKUKAN DRIFT jadi spesifikasi: `posted`
    # ada di constraint sales_invoices tapi nol baris memakainya, dan
    # `unpaid`/`active`/`overdue`/`all` tak pernah tersimpan sebagai nilai kolom
    # sama sekali -- mereka dihitung. Sebelum ini `status` adalah str polos,
    # jadi nilai asing dijawab 200 daftar kosong dan pemanggil tak bisa
    # membedakan "tidak ada data" dari "parameter tidak dimengerti".
    status: Optional[
        Literal["all", "draft", "posted", "partial", "paid", "overdue",
                "void", "unpaid", "active"]
    ] = Query(None, description="Filter by status"),
    customer_id: Optional[str] = Query(None, description="Filter by customer"),
    start_date: Optional[str] = Query(None, description="Start date (YYYY-MM-DD)"),
    end_date: Optional[str] = Query(None, description="End date (YYYY-MM-DD)"),
    sort_by: Literal["invoice_date", "due_date", "total_amount", "created_at", "outstanding"] = Query(
        "created_at"
    ),
    sort_order: Literal["asc", "desc"] = Query("desc"),
    amount_min: Optional[float] = Query(None, description="Minimum amount filter"),
    amount_max: Optional[float] = Query(None, description="Maximum amount filter"),
    # SATU sumber dengan kartu dashboard "Perlu dikerjakan" (dashboard_v2.id_tugas), aditif terhadap filter lain
    tugas: Optional[Literal["telat", "jatuh_tempo_hari_ini", "belum_lunas"]] = Query(None),
    # 14 Okt 2026: pill AKSI -- keanggotaan ditentukan SERVER (services/faktur_aksi), nilai asing = 422
    aksi: Optional[Literal["perlu_diterbitkan", "belum_lunas", "segera_tempo", "jatuh_tempo",
                           "jatuh_tempo_minggu_ini", "umur_current", "umur_1_30", "umur_31_60", "umur_61_90",
                           "umur_90_plus"]] = Query(None),  # T2: umur_* = kunci SARING (bukan pill), faktur_aksi.sql_umur
    # 16 Okt 2026 (LISTPAGE-DATA): sum_total/sum_sisa atas SEMUA hasil filter (opt-in; FE: muat pertama saja)
    with_totals: bool = Query(False),
):
    """List invoices with search, filtering, and pagination."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            conditions = ["si.tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2
            # #10b-3a: hari ini = tanggal bisnis tenant, bukan UTC (filter overdue DAN is_overdue per baris)
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])

            if search:
                _c, _p = _syarat_cari(search, param_idx)
                conditions.append(_c)
                params.extend(_p)
                param_idx += len(_p)

            # Status filter (with dynamic overdue calculation like bills)
            #
            # `all` = tanpa penyaring. DITAMBAHKAN untuk menyeragamkan dengan
            # quotes dan proformas, yang sudah memahaminya. Sebelum ini
            # `?status=all` jatuh ke `else` dan dicocokkan HARFIAH dengan kolom
            # -> total=0 (terukur), padahal dua endpoint sekeluarga menjawab
            # seluruh baris. Tiga endpoint, dua bahasa, dan yang ini berbohong.
            #
            # ⚠️ JANGAN SALIN `all` KE ENDPOINT KEEMPAT. Ia REDUNDAN:
            # menghilangkan parameternya sudah berarti "tanpa penyaring", dan
            # log nginx 14 hari (7 Sep 2026) mencatat NOL permintaan nyata
            # mengirim `all` ke endpoint mana pun. Ia dipertahankan di sini
            # HANYA karena mencabut kosakata yang sudah terlanjur ada menuntut
            # pengukurannya sendiri -- nol dalam 14 hari bukan nol selamanya.
            # Arah yang benar untuk ketiganya adalah MENCABUT `all`, bukan
            # menyebarkannya.
            if status and status != "all":
                if status == "unpaid":
                    # Exclude draft, void, AND paid — for piutang queries (outstanding > 0 only)
                    conditions.append("si.status IN ('posted', 'partial')")
                elif status == "active":
                    # Exclude draft & void
                    conditions.append("si.status NOT IN ('draft', 'void')")
                elif status == "overdue":
                    # Overdue = posted/partial + past due + has outstanding via DB function (Q-014: aturan bersama)
                    conditions.append(_syarat_jatuh_tempo(f"${param_idx}"))
                    params.append(hari_ini)
                    param_idx += 1
                else:
                    conditions.append(f"si.status = ${param_idx}")
                    params.append(status)
                    param_idx += 1

            if tugas:
                from ..services.dashboard_v2 import id_tugas
                conditions.append(f"si.id = ANY(${param_idx}::uuid[])")
                params.append(await id_tugas(conn, ctx["tenant_id"], tugas, hari_ini))
                param_idx += 1

            from ..services.pengingat import ambang_segera
            _ambang = await ambang_segera(conn, ctx["tenant_id"])  # SATU definisi "segera" (N hari tenant, bawaan 7)
            if aksi == AKSI_MINGGU_INI:  # USANG: alias segera_tempo (KONTRAK-dashboard-pengingat §7) sampai FE T1 terverifikasi
                aksi = "segera_tempo"
            if aksi in _fa.AKSI:  # FastAPI memvalidasi Literal; panggilan langsung tanpa aksi = Query(None)
                _pred, _par = _fa.sql_aksi_berparam(aksi, param_idx, hari_ini, _ambang)
                conditions.append(_pred)
                params.extend(_par)
                param_idx += len(_par)
            elif isinstance(aksi, str) and aksi in _UMUR_KUNCI:  # T2 (KONTRAK-dashboard-T2 §5): rumus umur TUNGGAL services/jatuh_tempo
                _pred, _par = _fa.sql_umur_berparam(aksi, param_idx, hari_ini)
                conditions.append(_pred)
                params.extend(_par)
                param_idx += len(_par)

            if customer_id:
                # sales_invoices.customer_id = UUID (terverifikasi [SQL] 2026-08-09).
                # Komentar lama ("TEXT, not UUID") SALAH. varchar hanya di
                # credit_notes.customer_id dan customer_deposits.customer_id.
                conditions.append(f"si.customer_id = ${param_idx}")
                params.append(customer_id)
                param_idx += 1

            if start_date:
                conditions.append(f"si.invoice_date >= ${param_idx}::date")
                params.append(start_date)
                param_idx += 1

            if end_date:
                conditions.append(f"si.invoice_date <= ${param_idx}::date")
                params.append(end_date)
                param_idx += 1

            # Amount range filter
            if amount_min is not None:
                conditions.append(f"si.total_amount >= ${param_idx}")
                params.append(amount_min)
                param_idx += 1
            if amount_max is not None:
                conditions.append(f"si.total_amount <= ${param_idx}")
                params.append(amount_max)
                param_idx += 1

            where_clause = " AND ".join(conditions)

            valid_sorts = {
                "invoice_date": "si.invoice_date",
                "due_date": "si.due_date",
                "total_amount": "si.total_amount",
                "created_at": "si.created_at",
                "outstanding": "sisa_faktur",  # 5 Okt 2026: alias kolom keluaran (draf/void NULL -> paling akhir)
            }
            sort_field = valid_sorts.get(sort_by, "created_at")
            sort_dir = "DESC" if sort_order == "desc" else "ASC"
            if sort_by == "outstanding":
                sort_dir += " NULLS LAST, si.created_at DESC"

            # Count
            total = await conn.fetchval(
                f"SELECT COUNT(*) FROM sales_invoices si WHERE {where_clause}", *params
            )
            jumlah = {}
            if with_totals is True:  # panggilan langsung (uji) = objek Query -> mati
                # LISTPAGE-DATA: WHERE + parameter YANG SAMA dengan COUNT; sisa = ekspresi sisa_faktur kolom Sisa
                # (compute_ar_outstanding, draf/void tak menyumbang) -> sum_sisa == Σ kolom Sisa seluruh hasil.
                _j = await conn.fetchrow(
                    f"""SELECT COALESCE(SUM(si.total_amount) FILTER (WHERE {SG.sql_berlaku('sales_invoice', 'si.status')}), 0) AS t,
                               COALESCE(SUM(CASE WHEN si.status IN ('draft','void') THEN 0
                                                 ELSE COALESCE(ar_fn.outstanding, 0) END), 0) AS s
                        FROM sales_invoices si
                        LEFT JOIN compute_ar_outstanding($1) ar_fn ON ar_fn.invoice_id = si.id
                        WHERE {where_clause}""", *params)
                jumlah = {"sum_total": float(_j["t"]), "sum_sisa": float(_j["s"])}

            # Q-014: penanda jatuh tempo per baris, aturan SAMA dengan filter ?status=overdue
            p_hari = param_idx
            params.append(hari_ini)
            param_idx += 1

            # Pure Ledger: derive amount_paid via compute_ar_outstanding() DB function
            query = f"""
                SELECT si.id, si.invoice_number, si.customer_id, si.customer_name,
                       si.invoice_date, si.due_date, si.total_amount,
                       -- B1 FIX_AR_LIST_DRAFTVOID (2026-06-19): mirror DETAIL endpoint.
                       -- compute_ar_outstanding excludes draft/void -> LEFT JOIN NULL ->
                       -- COALESCE 0 -> journal_paid=total (false "fully paid"). Gate by status.
                       CASE WHEN si.status IN ('draft','void') THEN 0
                            ELSE si.total_amount - COALESCE(ar_fn.outstanding, 0)
                       END as journal_paid,
                       -- 5 Okt 2026: sisa tagihan journal-derived (Law 1/16); lunas = 0; draf/void = NULL
                       CASE WHEN si.status IN ('draft','void') THEN NULL
                            ELSE COALESCE(ar_fn.outstanding, 0) END AS sisa_faktur,
                       si.status, si.operational_status, si.accounting_status,
                       si.fulfillment_status, si.revenue_status, si.created_at,
                       -- nomor pesanan (permintaan pemilik 25 Sep): JOIN berpagar tenant, NULL bila lepas
                       si.sales_order_id, so.order_number AS sales_order_number,
                       {_syarat_jatuh_tempo(f"${p_hari}")} AS is_overdue,
                       {_syarat_terbuka_ar()} AS jt_terbuka
                FROM sales_invoices si
                LEFT JOIN compute_ar_outstanding($1) ar_fn ON ar_fn.invoice_id = si.id
                LEFT JOIN sales_orders so ON so.id = si.sales_order_id AND so.tenant_id = si.tenant_id
                WHERE {where_clause}
                ORDER BY {sort_field} {sort_dir}, si.id
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, skip])
            rows = await conn.fetch(query, *params)
            dok_faktur = await _fd.dokumen_per_faktur(conn, ctx["tenant_id"], [row["id"] for row in rows])

            items = [
                {
                    "id": str(row["id"]),
                    "invoice_number": row["invoice_number"],
                    "customer_id": str(row["customer_id"])
                    if row["customer_id"]
                    else None,
                    "customer_name": row["customer_name"],
                    "invoice_date": row["invoice_date"].isoformat(),
                    "due_date": row["due_date"].isoformat(),
                    "total_amount": row["total_amount"],
                    "amount_paid": int(row["journal_paid"])
                    if row["journal_paid"] is not None
                    else 0,
                    "status": row["status"],
                    "operational_status": row.get("operational_status") or "DRAFT",
                    "accounting_status": row.get("accounting_status") or "UNPOSTED",
                    # TIDAK di-COALESCE ke nilai tebakan: kalau NULL, katakan
                    # NULL. `not_applicable` dan "belum dihitung" adalah dua
                    # keadaan berbeda, dan menyamakannya di sini akan membuat
                    # pemanggil menyembunyikan kendali dengan yakin.
                    "fulfillment_status": row.get("fulfillment_status"),
                    "revenue_status": row.get("revenue_status"),
                    "created_at": row["created_at"].isoformat(),
                    "sales_order_id": str(row["sales_order_id"]) if row["sales_order_id"] else None,
                    "sales_order_number": row["sales_order_number"],
                    "is_overdue": bool(row["is_overdue"]),
                    "outstanding_amount": None if row.get("sisa_faktur") is None else f"{Decimal(str(row['sisa_faktur'])):.2f}",
                    "aksi": _fa.aksi_faktur(row["status"], row.get("sisa_faktur"), row["due_date"], row["invoice_date"], hari_ini, _ambang),
                    # LISTPAGE-DATA (16 Okt 2026): FE hanya memformat; is_overdue == terbuka AND hari < 0
                    "jatuh_tempo_terbuka": bool(row["jt_terbuka"]),
                    "jatuh_tempo_hari": _fd.jatuh_tempo_hari(bool(row["jt_terbuka"]), row["due_date"], hari_ini),
                    # USANG: alias segera_tempo (satu definisi N hari)
                    "jatuh_tempo_minggu_ini": _fa.aksi_faktur(row["status"], row.get("sisa_faktur"), row["due_date"], row["invoice_date"], hari_ini, _ambang) == "segera_tempo",
                    "jatuh_tempo_keadaan": _fd.jatuh_tempo_keadaan(row["status"], bool(row["jt_terbuka"]), row["due_date"], hari_ini),
                    "documents": dok_faktur.get(row["id"], _fd.dokumen_faktur(0, 0)),
                    "position_text": _fd.posisi_faktur(row["status"], row["total_amount"], row.get("sisa_faktur")),
                }
                for row in rows
            ]

            from ..services.kode_order import tempel_kode as _tempel_kode
            await _tempel_kode(conn, ctx["tenant_id"], "sales_invoice", items)
            return {"items": items, "total": total, "has_more": (skip + limit) < total, **jumlah}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing invoices: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar faktur.")


# =============================================================================
# GET INVOICE DETAIL
# =============================================================================
@router.get("/{invoice_id}")
async def get_invoice(request: Request, invoice_id: UUID,
                      aksi_tersedia: Optional[int] = Query(None, description="1 = sertakan data.aksi_tersedia (opt-in, J1b)")):
    """Get invoice detail with items and payments. aksi_tersedia OPT-IN (?aksi_tersedia=1; putusan MASTER 10 Nov: biaya murni p95 +28 ms /
    +66% > kriteria (b)) -- tanpa parameter kunci aksi_tersedia TIDAK ada (FE memakai logika lamanya). Panggilan langsung (bawaan = objek
    Query) = mati."""
    _opt_aksi = aksi_tersedia == 1
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Get invoice
            invoice = await conn.fetchrow(
                """
                SELECT si.*, so.order_number AS sales_order_number,
                       c.alamat  AS pelanggan_alamat,
                       c.telepon AS pelanggan_telepon,
                       c.tax_id  AS pelanggan_npwp
                  FROM sales_invoices si
                  LEFT JOIN sales_orders so ON so.id = si.sales_order_id AND so.tenant_id = si.tenant_id
                  LEFT JOIN customers c ON c.id = si.customer_id
                 WHERE si.id = $1 AND si.tenant_id = $2
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            if not invoice:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

            # Get items (+ nama master sebagai product_name; description = teks dokumen)
            items = await conn.fetch(
                """
                SELECT sii.*, p.nama_produk AS product_name
                FROM sales_invoice_items sii
                LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
                WHERE sii.invoice_id = $1
                ORDER BY sii.line_number
            """,
                invoice_id,
                ctx["tenant_id"],
            )
            _alok = await batch_alokasi.baca(conn, [i["id"] for i in items])   # butir 9 (V515): alokasi batch per baris

            # Get payments from receive_payments (NOT deprecated sales_invoice_payments)
            payments = await conn.fetch(
                """
                SELECT rp.id, rp.payment_number, rp.total_amount AS amount,
                       rp.payment_date, rp.payment_method,
                       rp.bank_account_id, rp.reference_number AS reference,
                       rp.notes, rp.journal_id, rp.created_at, rp.status,
                       rp.posted_at,
                       ba.account_name AS bank_account_name,
                       rpa.id AS allocation_id, rpa.amount_applied AS allocated_amount,
                       rpa.status AS allocation_status, rpa.reversed_at AS allocation_reversed_at,
                       COALESCE(NULLIF(trim(up_c.display_name), ''), NULLIF(trim(u_created.fullname), ''), NULLIF(trim(u_created.name), ''), u_created.email) AS created_by_name,
                       COALESCE(NULLIF(trim(up_p.display_name), ''), NULLIF(trim(u_posted.fullname), ''), NULLIF(trim(u_posted.name), ''), u_posted.email) AS posted_by_name
                FROM receive_payment_allocations rpa
                JOIN receive_payments rp ON rp.id = rpa.payment_id
                LEFT JOIN LATERAL (
                    -- rp.bank_account_id = bank_accounts.id (jalur faktur lama) ATAU CoA id (inti create, 29 Sep)
                    SELECT b.account_name FROM bank_accounts b
                    WHERE b.tenant_id = rp.tenant_id AND (b.id = rp.bank_account_id OR b.coa_id = rp.bank_account_id)
                    ORDER BY (b.id = rp.bank_account_id) DESC LIMIT 1
                ) ba ON true
                LEFT JOIN "User" u_created ON u_created.id = rp.created_by::text
                LEFT JOIN user_profiles up_c ON up_c.user_id = u_created.id
                LEFT JOIN "User" u_posted ON u_posted.id = rp.posted_by::text
                LEFT JOIN user_profiles up_p ON up_p.user_id = u_posted.id
                WHERE rpa.invoice_id = $1
                  AND rp.tenant_id = $2
                  AND rp.status = 'posted'
                ORDER BY rp.payment_date
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            # FIX_AR_HERO_SETTLED (2026-06-15): credit notes / retur that settle this
            # invoice are NOT receive_payments — surface them so the settlement history
            # is complete (else 75k of payments shows on a 125k invoice marked paid,
            # with the 50k retur invisible). Amount = the CN journal's RECEIVABLE credit.
            applied_credits = await conn.fetch(
                """
                SELECT cn.id, cn.credit_note_number, cn.credit_note_date, cn.reason,
                       COALESCE(SUM(jl.credit), 0) AS amount
                FROM credit_notes cn
                JOIN journal_entries je
                  ON je.source_id::uuid = cn.id AND je.source_type = 'CREDIT_NOTE'
                JOIN journal_lines jl ON jl.journal_id = je.id
                JOIN chart_of_accounts coa
                  ON coa.id = jl.account_id AND coa.account_type = 'RECEIVABLE'
                WHERE cn.tenant_id = $2 AND cn.status IN ('posted', 'partial', 'applied')
                  AND je.status = 'POSTED' AND je.reversed_by_id IS NULL
                  AND jl.credit > 0
                  AND (
                      cn.original_invoice_id = $1
                      OR cn.id IN (
                          SELECT credit_note_id FROM credit_note_applications
                          WHERE invoice_id = $1 AND status = 'active'
                      )
                  )
                GROUP BY cn.id, cn.credit_note_number, cn.credit_note_date, cn.reason
                ORDER BY cn.credit_note_date
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            # L2 (a): uang muka (DP / LPS lepas pembayaran) yang diterapkan ke faktur ini. Dulu tak
            # terlihat: faktur yang lunas lewat uang muka terbaca "Lunas" tanpa sumber. Aktif DAN
            # dibatalkan (status/reversed_at) -- riwayat, bukan hanya yang berlaku.
            deposit_applications = await conn.fetch(
                """
                SELECT cda.id, cda.deposit_id, cd.deposit_number, cda.amount_applied,
                       cda.application_date, cda.status, cda.reversed_at, je.journal_number
                FROM customer_deposit_applications cda
                JOIN customer_deposits cd ON cd.id = cda.deposit_id AND cd.tenant_id = cda.tenant_id
                LEFT JOIN journal_entries je ON je.id = cda.journal_id AND je.tenant_id = cda.tenant_id
                WHERE cda.invoice_id = $1 AND cda.tenant_id = $2
                ORDER BY cda.application_date, cda.created_at
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            # Pure Ledger: derive amount_paid via compute_ar_outstanding() DB function
            ar_row = await conn.fetchrow(
                """
                SELECT paid_amount, outstanding
                FROM compute_ar_outstanding($1)
                WHERE invoice_id = $2
            """,
                ctx["tenant_id"],
                invoice_id,
            )
            # FIX_AR_HERO_SETTLED (2026-06-15): derive paid/due from ledger truth.
            # No row from compute_ar_outstanding means either fully settled (outstanding
            # 0 — incl. settlement via credit note/retur) OR draft/void. Distinguish by
            # status: only draft/void are unpaid. Do NOT gate "fully paid" on cached
            # status=='paid' — a stale cache (e.g. 'partial') otherwise shows DITERIMA 0
            # / SISA = full on an invoice that the ledger says is settled.
            journal_amount_paid, _amount_due = _t43_dibayar_dan_sisa(
                invoice["status"],
                invoice["total_amount"],
                ar_row["outstanding"] if ar_row else None,
            )
            # S1-U3 (20 Okt 2026): rincian pelunasan dari jurnal (V430 compute_ar_rincian; cabang SAMA dgn
            # compute_ar_outstanding, digerbang outstanding sama untuk semua faktur). Draf/void tak punya baris.
            _rincian = await conn.fetchrow(
                "SELECT * FROM compute_ar_rincian($1) WHERE invoice_id = $2", ctx["tenant_id"], invoice_id,
            )

            # Detail == daftar (26 Sep 2026): SATU aturan jatuh tempo (_syarat_jatuh_tempo, Q-014) di tanggal BISNIS
            # tenant — FE tak lagi menghitung dari tanggal klien di header detail.
            _hari_jt = await tanggal_dokumen(conn, ctx["tenant_id"])
            from ..services.pengingat import ambang_segera as _ambang_segera_d
            _ambang_d = await _ambang_segera_d(conn, ctx["tenant_id"])  # SATU definisi "segera" (paritas detail == baris)
            _jt_row = await conn.fetchrow(
                f"SELECT {_syarat_jatuh_tempo('$3')} AS jt, {_syarat_terbuka_ar()} AS terbuka"
                " FROM sales_invoices si WHERE si.id = $2 AND si.tenant_id = $1",
                ctx["tenant_id"], invoice_id, _hari_jt,
            )
            _jt, _terbuka = bool(_jt_row["jt"]), bool(_jt_row["terbuka"])
            # S1 detail faktur (20 Okt 2026): medan baris daftar dari fungsi YANG SAMA (detail == baris daftar, diuji
            # berpasangan). sisa = aturan baris daftar (faktur_daftar.sisa_baris).
            _sisa_daftar = _fd.sisa_baris(invoice["status"], ar_row["outstanding"] if ar_row else None)
            _sj_draf = None
            if invoice["status"] == "draft" and invoice.get("sales_order_id"):
                from ..services import sj_so as _sj_so_draf
                _sj_draf = await _sj_so_draf.teks_sj_akan_ditautkan(conn, ctx["tenant_id"], invoice["id"])
            _dok = (await _fd.dokumen_per_faktur(conn, ctx["tenant_id"], [invoice["id"]])).get(
                invoice["id"], _fd.dokumen_faktur(0, 0))
            from ..services.kode_order import tempel_kode as _tempel_kode
            _kode = (await _tempel_kode(conn, ctx["tenant_id"], "sales_invoice", [{"id": invoice["id"]}]))[0]
            _kode.pop("id")
            return {
                "success": True,
                "data": {
                    **_kode,
                    **({"aksi_tersedia": await aksi_tersedia_si(conn, ctx, invoice)} if _opt_aksi else {}),  # J1b: opt-in, satu transaksi RO
                    "status": invoice["status"],
                    "id": str(invoice["id"]),
                    "invoice_number": invoice["invoice_number"],
                    "customer_id": str(invoice["customer_id"])
                    if invoice["customer_id"]
                    else None,
                    "customer_name": invoice["customer_name"],
                    "invoice_date": invoice["invoice_date"].isoformat(),
                    "due_date": invoice["due_date"].isoformat(),
                    "is_overdue": _jt,
                    "overdue_days": hari_terlambat(_jt, invoice["due_date"], _hari_jt),
                    "aksi": _fa.aksi_faktur(invoice["status"], _sisa_daftar, invoice["due_date"], invoice["invoice_date"], _hari_jt, _ambang_d),
                    "jatuh_tempo_terbuka": _terbuka,
                    "jatuh_tempo_hari": _fd.jatuh_tempo_hari(_terbuka, invoice["due_date"], _hari_jt),
                    "jatuh_tempo_minggu_ini": _fa.aksi_faktur(invoice["status"], _sisa_daftar, invoice["due_date"], invoice["invoice_date"], _hari_jt, _ambang_d) == "segera_tempo",  # USANG: alias segera_tempo
                    "jatuh_tempo_keadaan": _fd.jatuh_tempo_keadaan(invoice["status"], _terbuka, invoice["due_date"], _hari_jt),
                    "position_text": _fd.posisi_faktur(invoice["status"], invoice["total_amount"], _sisa_daftar)
                    + (f" · {_sj_draf}" if _sj_draf else ""),   # BUG-109 (B): SJ yang ditautkan saat terbit (draf dari SO)
                    # PARITAS detail == baris (21 Okt 2026): format SAMA dengan baris daftar (string 2 desimal / null)
                    "outstanding_amount": None if _sisa_daftar is None else f"{Decimal(str(_sisa_daftar)):.2f}",
                    "payment_summary": _fd.ringkasan_bayar_faktur(invoice["status"], invoice["total_amount"], _rincian),
                    "documents": _dok,
                    "ref_no": invoice["ref_no"],
                    "purchase_order_no": invoice["purchase_order_no"],
                    "delivery_order_no": invoice["delivery_order_no"],
                    "sales_order_id": (
                        str(invoice["sales_order_id"])
                        if invoice["sales_order_id"] else None
                    ),
                    "sales_order_number": invoice["sales_order_number"],
                    "notes": invoice["notes"],
                    "payment_bank_name": invoice["payment_bank_name"],
                    # SENGAJA TIDAK ADA payment_bank_branch/address di sini.
                    # Keduanya diturunkan dengan mencocokkan nomor rekening ke
                    # bank_accounts, dan penurunan itu hanya ada di rute PDF --
                    # di situlah ia dipakai. Tambalanku sempat menyisipkan dua
                    # baris ini KE SINI JUGA (satu perintah ganti dengan n=2,
                    # tanpa memeriksa bahwa kedua tempatnya cocok), memanggil
                    # `bank_row` yang tak pernah didefinisikan di fungsi ini:
                    # SETIAP GET detail faktur jadi 500. Kontrak detail memang
                    # tak menjanjikan kedua medan itu; kalau kelak dibutuhkan,
                    # penurunannya harus ditulis DI SINI, bukan disalin.
                    "payment_account_number": invoice["payment_account_number"],
                    "payment_account_holder": invoice["payment_account_holder"],
                    "subtotal": invoice["subtotal"],
                    "discount_percent": float(invoice["discount_percent"] or 0),
                    "discount_amount": invoice["discount_amount"],
                    "tax_rate": float(invoice["tax_rate"] or 0),
                    "tax_amount": invoice["tax_amount"],
                    "total_amount": invoice["total_amount"],
                    # 3e: kunci yang SAMA dengan /calculate, arti yang sama (lihat InvoiceCalculation).
                    "line_tax_amount": (invoice["tax_amount"] or 0) - (invoice.get("shipping_tax_amount") or 0),
                    "item_discount_total": sum((it["discount_amount"] or 0) for it in items),
                    # V290: ongkir + pajaknya terpisah (tax_amount sudah termasuk PPN ongkir).
                    "shipping_amount": invoice.get("shipping_amount") or 0,
                    "shipping_tax_code_id": str(invoice["shipping_tax_code_id"])
                    if invoice.get("shipping_tax_code_id")
                    else None,
                    "shipping_tax_rate": float(invoice.get("shipping_tax_rate") or 0),
                    "shipping_dpp": invoice.get("shipping_dpp") or 0,
                    "shipping_tax_amount": invoice.get("shipping_tax_amount") or 0,
                    "shipping_tax_code_id_effective": effective_shipping_code(
                        invoice.get("shipping_tax_code_id"), [dict(i) for i in items],
                        "tax_code_id", invoice.get("shipping_amount") or 0,
                    ),
                    "amount_paid": journal_amount_paid,
                    # FIX_AR_HERO_SETTLED: amount_due + remaining_amount from ledger
                    # truth (_amount_due). remaining_amount is the field the FE hero
                    # reads first for SISA.
                    "amount_due": _amount_due,
                    "remaining_amount": _amount_due,
                    "status": invoice["status"],  # noqa: F601  # pre-existing duplicate key
                    "operational_status": invoice.get("operational_status") or "DRAFT",
                    "accounting_status": invoice.get("accounting_status") or "UNPOSTED",
                    # Lihat catatan di schemas/sales_invoices.py: kedua medan ini
                    # dipelihara di tabel tapi tak pernah ikut di jalur baca.
                    # Detail tak memakai response_model, jadi di sini cukup
                    # menyebutkannya. NULL dibiarkan NULL.
                    "fulfillment_status": invoice.get("fulfillment_status"),
                    "revenue_status": invoice.get("revenue_status"),
                    "items": [
                        {
                            "id": str(item["id"]),
                            "item_id": str(item["item_id"])
                            if item["item_id"]
                            else None,
                            "item_code": item["item_code"],
                            "description": item["description"],
                            "product_name": item["product_name"],
                            "quantity": float(item["quantity"]),
                            "unit": item.get("unit"),
                            "unit_price": _harga_json(item["unit_price"]),
                            "line_amount": float(item["jumlah_baris"]) if item.get("jumlah_baris") is not None else None,
                            "discount_percent": float(item["discount_percent"] or 0),
                            "discount_amount": item["discount_amount"],
                            "tax_code": item["tax_code"],
                            "tax_code_id": str(item["tax_code_id"]) if item["tax_code_id"] else None,  # FE Ubah faktur: peta kode pajak baris
                            "tax_rate": float(item["tax_rate"] or 0),
                            "tax_amount": item["tax_amount"],
                            "subtotal": item["subtotal"],
                            "total": item["total"],
                            "line_number": item["line_number"],
                            "dpp": item.get("dpp"),
                            "sales_order_item_id": str(item["sales_order_item_id"])
                            if item.get("sales_order_item_id")
                            else None,
                            "batch_id": str(item["batch_id"])
                            if item.get("batch_id")
                            else None,
                            "batch_no": item.get("batch_no"),
                            "exp_date": item["exp_date"].isoformat()
                            if item.get("exp_date")
                            else None,
                            "allocations": _alok.get(item["id"]),   # butir 9 (V515); None = tanpa alokasi
                        }
                        for item in items
                    ],
                    "lines": [
                        {
                            "id": str(item["id"]),
                            "item_id": str(item["item_id"])
                            if item["item_id"]
                            else None,
                            "item_code": item["item_code"],
                            "description": item["description"],
                            "product_name": item["product_name"],
                            "quantity": float(item["quantity"]),
                            "unit": item.get("unit"),
                            "unit_price": _harga_json(item["unit_price"]),
                            "line_amount": float(item["jumlah_baris"]) if item.get("jumlah_baris") is not None else None,
                            "discount_percent": float(item["discount_percent"] or 0),
                            "discount_amount": item["discount_amount"],
                            "tax_code": item["tax_code"],
                            "tax_code_id": str(item["tax_code_id"]) if item["tax_code_id"] else None,  # FE Ubah faktur: peta kode pajak baris
                            "tax_rate": float(item["tax_rate"] or 0),
                            "tax_amount": item["tax_amount"],
                            "subtotal": item["subtotal"],
                            "total": item["total"],
                            "line_number": item["line_number"],
                            "dpp": item.get("dpp"),
                            "sales_order_item_id": str(item["sales_order_item_id"])
                            if item.get("sales_order_item_id")
                            else None,
                            "batch_id": str(item["batch_id"])
                            if item.get("batch_id")
                            else None,
                            "batch_no": item.get("batch_no"),
                            "exp_date": item["exp_date"].isoformat()
                            if item.get("exp_date")
                            else None,
                            "allocations": _alok.get(item["id"]),   # butir 9 (V515); None = tanpa alokasi
                        }
                        for item in items
                    ],
                    "payments": [
                        {
                            "id": str(p["id"]),
                            "payment_number": p.get("payment_number") or "-",
                            "amount": float(p["amount"] or 0),
                            "payment_date": p["payment_date"].isoformat()
                            if p["payment_date"]
                            else None,
                            "payment_method": p.get("payment_method"),
                            "bank_account_id": str(p["bank_account_id"])
                            if p.get("bank_account_id")
                            else None,
                            "bank_account_name": p.get("bank_account_name"),
                            "reference": p.get("reference"),
                            "notes": p.get("notes"),
                            "journal_id": str(p["journal_id"])
                            if p.get("journal_id")
                            else None,
                            "created_at": p["created_at"].isoformat()
                            if p.get("created_at")
                            else None,
                            "status": p.get("status"),
                            # V299: per-ALLOCATION fields (amount above is the whole payment)
                            "allocation_id": str(p["allocation_id"]) if p.get("allocation_id") else None,
                            "allocated_amount": float(p["allocated_amount"] or 0) if p.get("allocated_amount") is not None else None,
                            "allocation_status": p.get("allocation_status") or "active",
                            "allocation_reversed_at": p["allocation_reversed_at"].isoformat() if p.get("allocation_reversed_at") else None,
                            "created_by_name": p.get("created_by_name"),
                            "posted_at": p["posted_at"].isoformat()
                            if p.get("posted_at")
                            else None,
                            "posted_by_name": p.get("posted_by_name"),
                        }
                        for p in payments
                    ],
                    # FIX_AR_HERO_SETTLED: credit notes / retur settling this invoice
                    "applied_credits": [
                        {
                            "id": str(c["id"]),
                            "credit_note_number": c.get("credit_note_number") or "-",
                            "amount": float(c["amount"] or 0),
                            "credit_note_date": c["credit_note_date"].isoformat()
                            if c.get("credit_note_date")
                            else None,
                            "reason": c.get("reason"),
                        }
                        for c in applied_credits
                    ],
                    # L2 (a): pemakaian uang muka pada faktur ini
                    "deposit_applications": [
                        {
                            "application_id": str(a["id"]),
                            "deposit_id": str(a["deposit_id"]),
                            "deposit_number": a["deposit_number"],
                            "amount_applied": float(a["amount_applied"] or 0),
                            "application_date": a["application_date"].isoformat()
                            if a["application_date"]
                            else None,
                            "status": "reversed" if a["status"] == "reversed" else "active",
                            "reversed_at": a["reversed_at"].isoformat()
                            if a["reversed_at"]
                            else None,
                            "journal_number": a["journal_number"],
                        }
                        for a in deposit_applications
                    ],
                    "ar_id": str(invoice["ar_id"]) if invoice["ar_id"] else None,
                    "journal_id": str(invoice["journal_id"])
                    if invoice["journal_id"]
                    else None,
                    "posted_at": invoice["posted_at"].isoformat()
                    if invoice["posted_at"]
                    else None,
                    "posted_by": str(invoice["posted_by"])
                    if invoice["posted_by"]
                    else None,
                    "voided_at": invoice["voided_at"].isoformat()
                    if invoice["voided_at"]
                    else None,
                    "voided_reason": invoice["voided_reason"],
                    "created_at": invoice["created_at"].isoformat(),
                    "updated_at": invoice["updated_at"].isoformat(),
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat faktur.")


# =============================================================================
# CREATE INVOICE (Draft)
# =============================================================================


# =============================================================================
# INTERNAL HELPER: Post invoice (for auto_post)


# =============================================================================
# HELPERS: Revenue Recognition & Fulfillment (3-Event Model)
# =============================================================================


def canonical_json(data) -> str:
    """Deterministic JSON for payload hashing (v1.3 spec)."""
    import json as _json
    from decimal import Decimal as _Dec

    def _norm(obj):
        if isinstance(obj, dict):
            return {k: _norm(obj[k]) for k in sorted(obj)}
        elif isinstance(obj, list):
            return [_norm(x) for x in obj]
        elif isinstance(obj, _Dec):
            return format(obj, "f")
        else:
            return obj

    return _json.dumps(_norm(data), separators=(",", ":"), ensure_ascii=False)


async def _biaya_kirim(conn, tenant_id, product_id, qd, description):
    """BUG-450: HPP baris kirim. Barang FIFO aktif (flag fifo_v1 + costing fifo + costing_mulai) = Σ nilai lapisan yang dimakan (T4: kurang -> 409
    STOK_FIFO_KURANG) -- penentu SAMA dgn record_inventory_outbound; selain itu WAC (perilaku lama, WAC 0 -> 409).
    -> {"avg_cost": biaya per satuan dasar (2dp utk FIFO), "line_cogs", "ambil": daftar lapisan | None}."""
    from ..services import inventory_helpers as _IH
    ambil = await _IH._fifo_ambil(conn, tenant_id, product_id, qd)
    if ambil is not None:
        total = _r2d(sum((a.nilai for a in ambil), Decimal("0")))
        return {"avg_cost": (total / qd).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP), "line_cogs": total, "ambil": ambil}
    avg_cost = await conn.fetchval("SELECT get_weighted_average_cost($1, $2)", tenant_id, product_id)
    if not avg_cost or Decimal(str(avg_cost)) == 0:
        raise HTTPException(409, f"WAC = 0 untuk '{description}'. Catat penerimaan barang terlebih dahulu.")
    avg_cost = Decimal(str(avg_cost))
    return {"avg_cost": avg_cost, "line_cogs": _r2d(avg_cost * qd), "ambil": None}  # QTY-DASAR R2: HPP = WAC dasar x qty dasar


def _r2d(v) -> Decimal:
    """Round to 2 decimals, returning Decimal (NOT float). Use instead of _r2 for DB writes."""
    if not isinstance(v, Decimal):
        v = Decimal(str(v)) if v else Decimal("0")
    return v.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


async def _resolve_unearned_revenue(conn, tenant_id: str):
    """Resolve Pendapatan Diterima Dimuka via REVENUE_DEFERRED role (Fase C1.1 addendum).

    REVENUE_DEFERRED is promoted to TIER 1 — it is the core contract liability
    of the 3-event PSAK 72 model (V137): billing credits this; revenue debits this.
    Seeded by V152 across all tenants -> 2-10750.
    """
    return await resolve_account_id_by_role(
        conn, tenant_id, AccountRole.REVENUE_DEFERRED
    )


async def _update_invoice_fulfillment_status(conn, invoice_id, tenant_id):
    """Recompute fulfillment_status and revenue_status from line items."""
    # V318: status PENGIRIMAN dihitung atas baris yang PERLU DIKIRIM saja (snapshot perlu_kirim; baris lama =
    # track_inventory). Dulu semua baris -> faktur campuran (barang+jasa) tak pernah 'fulfilled'.
    stats = await conn.fetchrow(
        """
        SELECT SUM(sii.quantity) FILTER (WHERE COALESCE(sii.perlu_kirim, p.track_inventory, false)) AS total_qty,
               SUM(sii.fulfilled_qty) FILTER (WHERE COALESCE(sii.perlu_kirim, p.track_inventory, false)) AS total_fulfilled,
               SUM(sii.allocated_amount) AS total_allocated, SUM(sii.recognized_amount) AS total_recognized
        FROM sales_invoice_items sii
        LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
        WHERE sii.invoice_id = $1
    """,
        invoice_id,
        tenant_id,
    )
    total_qty = Decimal(str(stats["total_qty"] or 0))
    total_fulfilled = Decimal(str(stats["total_fulfilled"] or 0))
    total_allocated = Decimal(str(stats["total_allocated"] or 0))
    total_recognized = Decimal(str(stats["total_recognized"] or 0))

    if total_qty == 0:
        f_status = "not_applicable"
    elif total_fulfilled >= total_qty:
        f_status = "fulfilled"
    elif total_fulfilled > 0:
        f_status = "partial"
    else:
        f_status = "pending"

    if total_allocated == 0:
        r_status = "not_applicable"
    elif total_recognized >= total_allocated:
        r_status = "recognized"
    elif total_recognized > 0:
        r_status = "partial"
    else:
        r_status = "deferred"

    await conn.execute(
        """
        UPDATE sales_invoices SET fulfillment_status=$1, revenue_status=$2,
            total_fulfilled_qty=$3, total_recognized_amount=$4
        WHERE id=$5 AND tenant_id=$6
    """,
        f_status,
        r_status,
        str(total_fulfilled),
        str(total_recognized),
        invoice_id,
        tenant_id,
    )


async def _galat_batch(conn, tenant_id, batch_id, warehouse_id, p_name, tersedia, diminta, product_id=None):
    """BUG-431: galat batch BERKODE (dulu 400 tanpa kode). Kueri hanya di jalur galat. batch_id None = FEFO tak cukup."""
    gudang = await conn.fetchval("SELECT name FROM warehouses WHERE id = $1 AND tenant_id = $2", warehouse_id, tenant_id) if warehouse_id else None
    gudang = gudang or "gudang ini"
    if batch_id is None:
        raise GalatBerkode(409, "BATCH_STOK_KURANG", f"Stok batch {p_name} di {gudang} tidak cukup: tersedia {tg.qty(tersedia)}, diminta {tg.qty(diminta)}.")
    b = await BA.muat_batch(conn, tenant_id, batch_id)   # pembaca batch bersama (disaring tenant)
    if b is None or (product_id is not None and str(b["item_id"]) != str(product_id)):
        raise GalatBerkode(422, "BATCH_TIDAK_DIKENAL", f"Batch yang dipilih bukan batch {p_name}. Pilih batch dari daftar.", field="batch_id")
    raise GalatBerkode(409, "BATCH_STOK_KURANG", f"Stok batch {b['batch_number']} ({p_name}) di {gudang} tidak cukup: tersedia {tg.qty(tersedia)}, diminta {tg.qty(diminta)}.",
                       field="batch_id")


async def _execute_fulfillment(
    conn,
    tenant_id,
    user_id,
    invoice,
    items_to_fulfill,
    warehouse_id,
    fulfillment_date,
    recognize_revenue=True,
    idempotency_key=None,
    notes=None,
    payload_hash=None,
):
    """
    Core shared fulfillment function for 3-Event Revenue Recognition.
    Called by both auto-fulfill (posting) and manual /fulfill endpoint.

    items_to_fulfill: list of {"invoice_item_id": uuid, "quantity": Decimal, "batch_id": uuid|None, "serials": [str]|None (Serial S2)}
    """
    import uuid
    from datetime import date as dt_date

    invoice_id = invoice["id"]
    invoice_number = invoice["invoice_number"]
    today = await tanggal_dokumen(conn, tenant_id)  # t10-tanggal-bisnis
    year_month_str = today.strftime("%y%m")

    total_cogs = Decimal("0")
    total_revenue = Decimal("0")
    cogs_items = []
    fulfillment_item_ids = []

    # Sisa baris dinilai atas TOTAL permintaan per baris faktur SEBELUM dipecah per batch (dulu potongan kedua melapor "hanya 0, diminta 2"
    # padahal yang diminta 4 dan sisanya 2).
    total_minta: dict = {}
    for _r in items_to_fulfill:
        total_minta[str(_r["invoice_item_id"])] = total_minta.get(str(_r["invoice_item_id"]), Decimal("0")) + Decimal(str(_r["quantity"]))
    # Paritas butir 9 (V515): baris ber-alokasi dipecah per batch (satu gerak kartu stok per batch)
    items_to_fulfill = await batch_alokasi.pecah_kirim(conn, items_to_fulfill)
    items_to_fulfill = await batch_alokasi.pecah_fefo(conn, tenant_id, warehouse_id, items_to_fulfill)   # BUG-445: FEFO memecah antar-batch
    # -- Per-item loop ---------------------------------------------------------
    for req in items_to_fulfill:
        inv_item_id = req["invoice_item_id"]
        req_qty = Decimal(str(req["quantity"]))

        # 1. Lock invoice item row
        inv_item = await conn.fetchrow(
            """
            SELECT id, item_id, description, quantity, fulfilled_qty,
                   allocated_amount, recognized_amount, perlu_kirim, unit, batch_id
            FROM sales_invoice_items WHERE id=$1 AND invoice_id=$2 FOR UPDATE
        """,
            inv_item_id,
            invoice["id"],
        )
        if not inv_item:
            # C1 (26 Sep 2026): baris faktur LAIN tak boleh ikut dikunci/diubah sementara jurnal dibukukan ke
            # faktur ini. Galat = rollback transaksi -> nol tulisan.
            raise HTTPException(404, f"Baris {inv_item_id} bukan milik faktur {invoice['invoice_number']}")

        product_id = inv_item["item_id"]
        description = inv_item["description"] or ""
        quantity_total = Decimal(str(inv_item["quantity"]))
        # Paritas butir 9: batch dipilih DI BARIS faktur dipakai saat kirim (dulu diabaikan -> selalu FEFO); permintaan kirim boleh menimpa
        if not req.get("batch_id") and inv_item.get("batch_id"):
            req = {**req, "batch_id": inv_item.get("batch_id")}
        fulfilled_so_far = Decimal(str(inv_item["fulfilled_qty"] or 0))
        allocated = Decimal(str(inv_item["allocated_amount"] or 0))
        recognized_so_far = Decimal(str(inv_item["recognized_amount"] or 0))

        # 2. Check remaining qty
        remaining_qty = quantity_total - fulfilled_so_far
        _total = total_minta.pop(str(inv_item_id), None)   # potongan PERTAMA baris ini: nilai total diminta terhadap sisa awal
        if _total is not None and _total > remaining_qty:
            raise HTTPException(409, f"Sisa {description} hanya {tg.qty(remaining_qty)}, diminta {tg.qty(_total)}.")
        if req_qty > remaining_qty:
            raise HTTPException(
                409, f"Sisa {description} hanya {tg.qty(remaining_qty)}, diminta {tg.qty(req_qty)}."
            )

        # P4 (26 Sep 2026): nilai baris SUDAH habis dikreditkan nota kredit atas pendapatan tertunda (V312:
        # allocated_amount turun) -> kirim = HPP + stok keluar dengan pendapatan 0. Tolak dengan jelas. Syaratnya
        # porsi NK AKTIF di baris ini — baris harga-nol (bonus) tanpa NK tetap boleh dikirim. Law 13: di bawah kunci
        # INVOICE_FULFILL yang sama dengan pemecahan NK (cn_tertunda.kunci_faktur) -> allocated tak bergeser.
        if allocated - recognized_so_far <= Decimal("0.005"):
            nk_penuh = await conn.fetch(
                """SELECT DISTINCT c.credit_note_number
                   FROM credit_note_deferral_lines d
                   JOIN credit_notes c ON c.id = d.credit_note_id AND c.tenant_id = d.tenant_id
                   WHERE d.invoice_item_id = $1 AND d.tenant_id = $2 AND d.reversed_at IS NULL
                   ORDER BY 1""",
                inv_item_id,
                tenant_id,
            )
            if nk_penuh:
                nomor_nk = [r["credit_note_number"] for r in nk_penuh]
                raise HTTPException(409, detail={
                    "code": "FULFILL_LINE_FULLY_CREDITED",
                    "message": (f"Baris '{description}' sudah dikreditkan penuh lewat nota kredit "
                                f"{', '.join(n or '-' for n in nomor_nk)}; tak ada nilai tersisa untuk dikirim. "
                                "Batalkan nota kredit itu dulu, atau buat faktur baru bila barang tetap dikirim."),
                    "invoice_item_id": str(inv_item_id),
                    "credit_notes": nomor_nk,
                })

        # V318 (27 Sep 2026) KIRIM NON-STOK: baris produk TAK dilacak stok dikirim HANYA bila snapshot baris
        # perlu_kirim = true (barang ber-flag bisa_dikirim saat dokumen dibuat). Pola NetSuite/SAP NLAG: NOL jurnal,
        # NOL inventory_ledger, NOL HPP; pendapatannya SUDAH diakui saat faktur diposting -> pendapatan 0 di sini.
        # Tanpa flag = ditolak jelas (dulu jatuh ke "Stok tidak cukup").
        _dilacak = await conn.fetchval(
            "SELECT COALESCE(track_inventory, false) FROM products WHERE id = $1 AND tenant_id = $2",
            product_id, tenant_id,
        ) if product_id else False
        if not _dilacak:
            if not inv_item["perlu_kirim"]:
                raise HTTPException(409, detail={
                    "code": "FULFILL_LINE_NOT_SHIPPABLE",
                    "message": (f"Baris '{description}' bukan barang yang dikirim (non-stok tanpa tanda "
                                "'bisa dikirim' saat dokumen dibuat)."),
                    "invoice_item_id": str(inv_item_id),
                })
            fulfillment_item_ids.append({
                "id": uuid.uuid4(), "invoice_item_id": inv_item_id, "product_id": product_id,
                "quantity": req_qty, "unit_cost": Decimal("0"), "total_cost": Decimal("0"),
                "batch_id": None, "notes": notes,
            })
            await conn.execute(
                "UPDATE sales_invoice_items SET fulfilled_qty = fulfilled_qty + $2 WHERE id = $1 AND invoice_id = $3",
                inv_item_id, str(req_qty), invoice["id"],
            )
            continue

        # GUDANG-NONSTOK (2 Nov 2026): baris ber-stok WAJIB bergudang -- pagar inti untuk SEMUA pemanggil (/fulfill, kirim SO,
        # posting auto-fulfill). Kalimat sama dengan rute lama.
        if warehouse_id is None:
            raise HTTPException(400, "Gudang wajib dipilih.")
        # QTY-DASAR R2: satuan dokumen -> SATUAN DASAR (penentu SATU; tanpa konversi -> 400 SATUAN_TAK_TERKONVERSI). Cek stok, kartu,
        # batch, dan HPP dalam DASAR (WAC dasar x qty dasar, Rule 3); fulfilled_qty / pendapatan tetap qty DOKUMEN. Semua pemanggil
        # (/fulfill, kirim SO + pratinjaunya, auto-fulfill) lewat sini.
        from ..services import satuan_dasar as _SD
        _qd = await _SD.qty_dasar(conn, tenant_id, product_id, inv_item.get("unit"), req_qty, "konversi")
        qd, _f = _qd["qty_dasar"], _qd["faktor"]

        # 3. Availability gate ONLY (read-only).
        # warehouse_stock is a DERIVED CACHE owned by the AFTER-INSERT trigger
        # on inventory_ledger (trg_update_warehouse_stock). The ledger insert in
        # step 7 below decrements warehouse_stock via that trigger. We MUST NOT
        # manually UPDATE warehouse_stock here or the stock double-decrements
        # (inventory Rule 1 / dual-ledger; trigger owns warehouse_stock).
        # terbit-pratinjau-1: penentu SATU (SB.tersedia_gudang + SB.blok_kurang) == blok pratinjau terbit (faktur_terbit_rencana).
        _tersedia = await SB.tersedia_gudang(conn, tenant_id, warehouse_id, product_id, "quantity")
        if _tersedia < qd:
            _bk = SB.blok_kurang(description, await SB.nama_gudang(conn, tenant_id, warehouse_id), _tersedia, _qd, req_qty,
                                 inv_item.get("unit"))
            raise HTTPException(409, _bk["message"])

        # 4. HPP: FIFO bila barang FIFO aktif (BUG-450), selain itu WAC
        _bk2 = await _biaya_kirim(conn, tenant_id, product_id, qd, description)
        avg_cost, line_cogs, _ambil = _bk2["avg_cost"], _bk2["line_cogs"], _bk2["ambil"]
        total_cogs += line_cogs
        # biaya per satuan DOKUMEN (presisi penuh, Law 9/25) untuk baris kirim/alokasi SJ; satuan dasar = WAC apa adanya (perilaku lama)
        biaya_dok = avg_cost if _f == _SD.SATU else line_cogs / req_qty

        # 5. Revenue rounding safe
        remaining_rev = allocated - recognized_so_far
        if req_qty == remaining_qty:  # last fulfillment -- take remainder
            item_revenue = remaining_rev
        else:
            proportional = allocated * req_qty / quantity_total
            proportional = _r2d(proportional)
            item_revenue = min(proportional, remaining_rev)
        if item_revenue < Decimal("0"):
            item_revenue = Decimal("0")
        total_revenue += item_revenue

        # 6. INSERT fulfillment item (fulfillment_id set after header insert)
        fi_id = uuid.uuid4()
        _fi_rec = {
            "id": fi_id,
            "invoice_item_id": inv_item_id,
            "product_id": product_id,
            "quantity": req_qty,
            "unit_cost": biaya_dok,
            "total_cost": line_cogs,
            "batch_id": req.get("batch_id"),
            "notes": notes,
        }
        fulfillment_item_ids.append(_fi_rec)

        cogs_items.append(
            {
                "item_id": str(product_id),
                "description": description,
                "quantity": req_qty,
                "unit_cost": biaya_dok,
                "total_cost": line_cogs,
            }
        )

        # 7. Inventory ledger entry (inline -- not record_inventory_outbound)
        current_balance = await conn.fetchval(
            "SELECT get_inventory_balance($1, $2)", tenant_id, product_id
        )
        new_balance = Decimal(str(current_balance or 0)) - qd

        # Get product info for ledger
        product_info = await conn.fetchrow(
            """
            SELECT item_code, nama_produk, track_batches FROM products WHERE id = $1
        """,
            product_id,
        )
        p_code = product_info["item_code"] if product_info else ""
        p_name = product_info["nama_produk"] if product_info else ""

        batch_id = req.get("batch_id")
        # FEFO auto-allocation if needed
        if not batch_id and product_info and product_info.get("track_batches"):
            fefo_batches = await conn.fetch(
                "SELECT * FROM get_available_batches($1, $2, $3, $4, 'FEFO')",
                tenant_id,
                product_id,
                warehouse_id,
                qd,
            )
            if fefo_batches:
                total_allocated_batch = sum(
                    Decimal(str(r["quantity_to_use"])) for r in fefo_batches
                )
                if total_allocated_batch >= qd:
                    batch_id = fefo_batches[0]["batch_id"]
                else:
                    await _galat_batch(conn, tenant_id, None, warehouse_id, p_name, total_allocated_batch, qd)
            else:
                await _galat_batch(conn, tenant_id, None, warehouse_id, p_name, Decimal("0"), qd)

        _fi_rec["batch_id"] = batch_id   # BUG-445: catat batch hasil FEFO (dulu kosong -> pratinjau/riwayat tak menampilkan batch)
        await BA.tolak_jual_kedaluwarsa(conn, tenant_id, batch_id, today)   # flag gelap batch_kedaluwarsa_tolak: 422 BATCH_KEDALUWARSA
        if batch_id:   # BUG-286: cek kecukupan batch SEBELUM kartu stok ditulis (trigger lalu menggeser saldo); baris batch dikunci
            bws_row = await conn.fetchrow(
                """
                SELECT available_quantity FROM batch_warehouse_stock
                WHERE tenant_id = $3 AND batch_id = $1 AND warehouse_id = $2
                FOR UPDATE
            """,
                batch_id,
                warehouse_id,
                tenant_id,
            )
            if bws_row is None or Decimal(str(bws_row["available_quantity"])) < qd:
                available = Decimal(str(bws_row["available_quantity"])) if bws_row else Decimal("0")
                await _galat_batch(conn, tenant_id, batch_id, warehouse_id, p_name, available, qd, product_id=product_id)

        # QTY-DASAR R2: baris bersatuan BUKAN dasar mencatat satuan dokumen di kartu (append-only: kolom ikut INSERT, tak di-UPDATE).
        _arg_sd = {"transaction_unit": inv_item.get("unit"), "transaction_quantity": str(req_qty), "conversion_factor": str(_f)} if _f != _SD.SATU else {}
        _lid = uuid.uuid4()
        _rata = None
        if _ambil is not None:   # BUG-450: average_cost kartu FIFO = nilai sisa lapisan / qty sisa SESUDAH baris ini (aturan 3.3)
            from ..services import fifo_lapisan as _FL
            _rata = await _FL.rata_sisa_sesudah(conn, tenant_id, product_id, _ambil)
        await tulis_kartu(
            conn, id=_lid,
            tenant_id=tenant_id, product_id=product_id, product_code=p_code, product_name=p_name, movement_type='SALE',
            movement_date=fulfillment_date, source_type='INVOICE_FULFILLMENT', source_id=invoice_id, source_number=invoice_number,
            quantity_in=0, quantity_out=str(qd), quantity_balance=str(new_balance), unit_cost=str(avg_cost), total_cost=str(line_cogs),
            average_cost=str(_rata or avg_cost), created_by=user_id, notes=f"Fulfillment: {invoice_number}", warehouse_id=warehouse_id,
            batch_id=batch_id, serials=req.get("serials"), **_arg_sd)   # Serial S2: None = tanpa nomor seri (pintu kartu menilai)
        if _ambil is not None:
            from ..services import fifo_lapisan as _FL2
            await _FL2.catat_pakai(conn, tenant_id, _lid, _ambil)   # BUG-450: lapisan yang dimakan tercatat (void pulih persis)

        # Batch: saldo digeser HANYA oleh trigger trg_update_batch_stock saat INSERT inventory_ledger di atas (BUG-286: UPDATE manual dulu
        # menggandakan pengurangan); kecukupan batch diperiksa SEBELUM INSERT ledger (blok di atas).
        if batch_id:
            await conn.execute(
                """
                UPDATE item_batches SET status = 'depleted'
                WHERE id = $1 AND current_quantity <= 0 AND status = 'active'
            """,
                batch_id,
            )

        # 8. Update invoice item fulfilled/recognized
        await conn.execute(
            """
            UPDATE sales_invoice_items
            SET fulfilled_qty = fulfilled_qty + $2,
                recognized_amount = recognized_amount + $3
            WHERE id = $1 AND invoice_id = $4
        """,
            inv_item_id,
            str(req_qty),
            str(item_revenue),
            invoice["id"],
        )

    # -- After item loop -------------------------------------------------------

    # 1. Generate fulfillment_number via self-healing canonical fn (V176).
    #    journal_date = fulfillment_date so SJ YYMM tracks the document date (BL-05).
    fulfillment_number = await conn.fetchval(
        "SELECT get_next_journal_number($1, $2, $3)",
        tenant_id,
        "SJ",
        fulfillment_date,
    )

    # 2. Idempotency pre-check (safety net for auto-fulfill retries)
    if idempotency_key:
        existing = await conn.fetchrow(
            "SELECT id, payload_hash FROM invoice_fulfillments WHERE tenant_id=$1 AND idempotency_key=$2 AND status='posted'",
            tenant_id,
            idempotency_key,
        )
        if existing:
            if payload_hash and existing["payload_hash"] != payload_hash:
                raise HTTPException(409, "Idempotency key conflict: payload berbeda")
            return {
                "fulfillment_id": str(existing["id"]),
                "message": "Sudah dikirim sebelumnya",
            }

    # INSERT invoice_fulfillments header
    fulfillment_id = uuid.uuid4()
    await conn.execute(
        """
        INSERT INTO invoice_fulfillments (
            id, tenant_id, invoice_id, fulfillment_number, fulfillment_date,
            warehouse_id, status, notes, idempotency_key, payload_hash,
            created_by, created_at, updated_at
        ) VALUES ($1, $2, $3, $4, $5, $6, 'posted', $7, $8, $9, $10, NOW(), NOW())
    """,
        fulfillment_id,
        tenant_id,
        invoice_id,
        fulfillment_number,
        fulfillment_date,
        warehouse_id,
        notes,
        idempotency_key,
        payload_hash,
        user_id,
    )

    # INSERT fulfillment item rows
    for fi in fulfillment_item_ids:
        await conn.execute(
            """
            INSERT INTO invoice_fulfillment_items (
                id, fulfillment_id, invoice_item_id, product_id,
                quantity, unit_cost, total_cost, batch_id, notes
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
        """,
            fi["id"],
            fulfillment_id,
            fi["invoice_item_id"],
            fi["product_id"],
            str(fi["quantity"]),
            str(fi["unit_cost"]),
            str(fi["total_cost"]),
            fi["batch_id"],
            fi["notes"],
        )

    # 3. COGS journal -- DRAFT->POSTED (Law 20)
    cogs_journal_id = None
    if total_cogs > Decimal("0"):
        cogs_journal_id = uuid.uuid4()
        cogs_trace_id = str(uuid.uuid4())

        hpp_account_id = await resolve_account_id_by_role(
            conn, tenant_id, AccountRole.COGS_SALES
        )
        inventory_account_id = await resolve_account_id_by_role(
            conn, tenant_id, AccountRole.INVENTORY_MERCHANDISE
        )

        # COGS journal number via self-healing canonical fn (V176);
        # YYMM tracks fulfillment_date (the journal_date).
        cogs_journal_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            tenant_id,
            "COGS",
            fulfillment_date,
        )

        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                total_debit, total_credit, status, created_by
            ) VALUES ($1, $2, $3, $4, $5, 'INVOICE_FULFILLMENT', $6, $7, $8, $8, 'DRAFT', $9)
        """,
            cogs_journal_id,
            tenant_id,
            cogs_journal_number,
            fulfillment_date,
            f"HPP Fulfillment {fulfillment_number} - {invoice['customer_name']}",
            invoice_id,
            cogs_trace_id,
            str(total_cogs),
            user_id,
        )

        await conn.execute(
            """
            INSERT INTO journal_lines (
                id, journal_id, account_id, memo, debit, credit, line_number
            ) VALUES
            ($1, $2, $3, 'HPP Barang Dagang', $5, 0, 1),
            ($4, $2, $6, 'Persediaan Barang Dagang', 0, $5, 2)
        """,
            uuid.uuid4(),
            cogs_journal_id,
            hpp_account_id,
            uuid.uuid4(),
            str(total_cogs),
            inventory_account_id,
        )

        # Law 20: DRAFT->POSTED triggers hash chain
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            cogs_journal_id,
        )

        # TAUTKAN LEDGER -> JURNAL HPP. Sampai 12 Sep 2026 daftar kolom INSERT
        # `inventory_ledger` di atas (baris ~1437) tak menyebut `journal_id`
        # sama sekali, sehingga SETIAP baris pengiriman lahir tanpa tautan --
        # 6 baris di 2 tenant, terukur. Akibatnya jalur pembalikan berbasis
        # jurnal tak bisa menemukan gerakan yang harus dibalik.
        #
        # MENGAPA DI SINI, BUKAN DI INSERT-nya: `cogs_journal_id` baru lahir
        # SETELAH loop, karena keberadaannya bergantung pada `total_cogs > 0`
        # yang menumpuk DI DALAM loop. Menaikkan `uuid4()` ke atas akan
        # menulis tautan ke jurnal yang mungkin TAK PERNAH DIBUAT -- dan
        # `journal_id` TIDAK punya FK (klaim skill v1.5 salah, diukur 12 Sep),
        # jadi tautan menggantung akan MENGENDAP DIAM, bukan gagal bersuara.
        #
        # `WHERE journal_id IS NULL` BUKAN sekadar pagar Rule 8 -- ia yang
        # membuat CAKUPANNYA benar. Satu faktur bisa dikirim beberapa kali
        # (INV-2608-0001 dua kali); tanpa syarat itu, pengiriman kedua akan
        # menaut ulang baris pengiriman PERTAMA ke jurnal yang salah.
        await conn.execute(
            """
            UPDATE inventory_ledger
               SET journal_id = $1
             WHERE tenant_id = $2
               AND source_type = 'INVOICE_FULFILLMENT'
               AND source_id = $3
               AND journal_id IS NULL
            """,
            cogs_journal_id,
            tenant_id,
            invoice_id,
        )

    # 4. Revenue journal (if recognize_revenue and total_revenue > 0)
    revenue_journal_id = None
    if recognize_revenue and total_revenue > Decimal("0"):
        revenue_journal_id = uuid.uuid4()
        rev_trace_id = str(uuid.uuid4())

        deferred_rev_account_id = await _resolve_unearned_revenue(conn, tenant_id)
        sales_account_id = await resolve_account_id_by_role(
            conn, tenant_id, AccountRole.REVENUE_SALES_GOODS
        )

        # Revenue-recognition journal number via self-healing canonical fn (V176);
        # YYMM tracks fulfillment_date (the journal_date).
        recog_journal_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            tenant_id,
            "RECOG",
            fulfillment_date,
        )

        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                total_debit, total_credit, status, created_by
            ) VALUES ($1, $2, $3, $4, $5, 'INVOICE_REVENUE', $6, $7, $8, $8, 'DRAFT', $9)
        """,
            revenue_journal_id,
            tenant_id,
            recog_journal_number,
            fulfillment_date,
            f"Revenue Recognition {fulfillment_number} - {invoice['customer_name']}",
            invoice_id,
            rev_trace_id,
            str(total_revenue),
            user_id,
        )

        await conn.execute(
            """
            INSERT INTO journal_lines (
                id, journal_id, account_id, memo, debit, credit, line_number
            ) VALUES
            ($1, $2, $3, 'Pendapatan Diterima Dimuka', $5, 0, 1),
            ($4, $2, $6, 'Penjualan', 0, $5, 2)
        """,
            uuid.uuid4(),
            revenue_journal_id,
            deferred_rev_account_id,
            uuid.uuid4(),
            str(total_revenue),
            sales_account_id,
        )

        # Law 20: DRAFT->POSTED
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            revenue_journal_id,
        )

    # 5. UPDATE fulfillment header with journal IDs
    await conn.execute(
        """
        UPDATE invoice_fulfillments
        SET journal_id = $2, revenue_journal_id = $3
        WHERE id = $1
    """,
        fulfillment_id,
        cogs_journal_id,
        revenue_journal_id,
    )

    # 6. Update invoice fulfillment/revenue status
    await _update_invoice_fulfillment_status(conn, invoice_id, tenant_id)

    return {
        "fulfillment_id": str(fulfillment_id),
        "fulfillment_number": fulfillment_number,
        "total_cogs": str(total_cogs),
        "total_revenue": str(total_revenue),
        "cogs_journal_id": str(cogs_journal_id) if cogs_journal_id else None,
        "revenue_journal_id": str(revenue_journal_id) if revenue_journal_id else None,
    }


# =============================================================================
# =============================================================================
# T206 - PAGAR FAKTUR CAMPURAN (baris barang berstok + baris jasa satu faktur)
# =============================================================================
# KENAPA pagar ini ada:
#   Pemilihan jalur 3-Event di _internal_post_invoice bersifat EKSKLUSIF: bila
#   faktur memuat SATU saja baris ber-track_inventory, SELURUH faktur masuk
#   cabang persediaan dan cabang JASA (pengakuan pendapatan seketika) TIDAK
#   PERNAH dijalankan untuk faktur itu. Sementara nilai pendapatan yang diakui
#   saat penyerahan (_execute_fulfillment) hanya menjumlahkan baris yang ADA DI
#   DAFTAR PENYERAHAN - dan daftar itu hanya berisi baris ber-track_inventory
#   dengan harga pokok > 0. Baris jasa tidak pernah masuk.
#   Akibatnya nilai terakui < nilai tertagih SELAMANYA; selisihnya mengendap
#   PERMANEN sebagai saldo 2-10750 Pendapatan Diterima Dimuka di neraca dan
#   bertambah tiap faktur campuran, tanpa mekanisme apa pun yang menutupnya.
#   Memaksa baris jasa masuk daftar penyerahan bukan jalan keluar - ia akan
#   kena penolakan stok/WAC.
#
# KAPAN pagar ini boleh DICABUT:
#   Setelah peristiwa penyelesaian kewajiban pelaksanaan (performance
#   obligation) untuk baris JASA dibangun - yakni ketika baris non-persediaan
#   punya jalur pengakuan pendapatannya sendiri yang berjalan berdampingan
#   dengan penyerahan barang, sehingga sisa 2-10750 selalu tertutup. Sebelum
#   itu ada, mencabut pagar ini menghidupkan kembali kebocoran neraca di atas.
#   Ini BUKAN pembatasan sewenang-wenang.
#
# Klasifikasi baris DISENGAJA MENCERMINKAN PERSIS predikat cabangnya sendiri
# (item_id ada DAN produk ada DAN track_inventory bukan false), supaya pagar
# menyala tepat pada kondisi yang menyebabkan kebocoran - tidak lebih lebar.
# Baris non-persediaan bernilai 0 diabaikan (tak ada pendapatan yang tersangkut).
def _t206_classify_lines(rows):
    """Bagi baris faktur menjadi (baris_barang, baris_jasa).

    baris_barang = baris yang AKAN masuk jalur persediaan. baris_jasa = baris
    bernilai > 0 yang TIDAK akan masuk jalur itu (tanpa item_id, produk tidak
    ditemukan, atau track_inventory = false).
    """
    goods, services = [], []
    for r in rows:
        label = r.get("description") or r.get("item_code") or "(tanpa nama)"
        if r.get("is_inventory"):
            goods.append(label)
        elif _d(r.get("line_value") or 0) > 0:
            services.append(label)
    return goods, services


async def _t206_reject_mixed_invoice(conn, tenant_id, invoice_id, invoice_number):
    """Tolak posting faktur yang memuat baris barang berstok DAN baris jasa."""
    rows = await conn.fetch(
        """
        SELECT sii.description,
               sii.item_code,
               (sii.quantity * sii.unit_price
                    - COALESCE(sii.discount_amount, 0)) AS line_value,
               (sii.item_id IS NOT NULL
                    AND p.id IS NOT NULL
                    AND COALESCE(p.track_inventory, TRUE)) AS is_inventory
        FROM sales_invoice_items sii
        JOIN sales_invoices si
          ON si.id = sii.invoice_id AND si.tenant_id = $1
        LEFT JOIN products p
          ON p.id = sii.item_id AND p.tenant_id = $1
        WHERE sii.invoice_id = $2
        """,
        tenant_id,
        invoice_id,
    )
    goods, services = _t206_classify_lines([dict(r) for r in rows])
    if not goods or not services:
        return
    raise HTTPException(
        status_code=400,
        detail=(
            f"Faktur {invoice_number} memuat barang berstok DAN jasa sekaligus, "
            f"sehingga tidak dapat diposting. Baris barang berstok "
            f"({len(goods)}): {', '.join(goods)}. Baris jasa ({len(services)}): "
            f"{', '.join(services)}. Pada faktur campuran, pendapatan baris jasa "
            f"tidak pernah diakui - selisihnya mengendap permanen di 2-10750 "
            f"Pendapatan Diterima Dimuka. Jalan keluar: pisahkan menjadi dua "
            f"faktur - satu berisi barang berstok saja, satu berisi jasa saja."
        ),
    )


async def _internal_post_invoice(conn, ctx, invoice_id, invoice_number, total_amount):
    """Internal helper to post an invoice within the same transaction.
    3-Event Revenue Recognition (PSAK 72):
    - Billing journal credits Unearned Revenue (2-10700), not Sales (4-10100)
    - Revenue recognized on fulfillment (inventory) or immediately (service)
    """
    import uuid
    from datetime import date as dt_date

    # Law 25: coerce total_amount at boundary. Pydantic schema declares it as
    # float; asyncpg returns numeric(18,2) as Decimal. Mixing causes TypeError
    # in downstream arithmetic (e.g. total_amount - tax_amount at line ~1355).
    total_amount = _d(total_amount)

    # Law 13: Advisory lock - prevent concurrent posting
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))", f"INVOICE:{invoice_id}"
    )

    # T206 RETIRED (tiket-3, 20 Sep): mixed stock+service invoices are now legal.
    # Non-track lines recognize revenue at posting (per-line block below), so their
    # billing credit to 2-10750 no longer leaks. _t206_reject_mixed_invoice kept for
    # reference; only the guard call is removed.

    # Get invoice data
    invoice = await conn.fetchrow(
        """
        SELECT id, invoice_number, customer_id, customer_name, total_amount,
               tax_amount, subtotal, invoice_date, due_date, warehouse_id,
               recognize_at, shipping_amount, shipping_tax_code_id,
               shipping_tax_rate, shipping_tax_amount, shipping_dpp, is_opening_balance
        FROM sales_invoices WHERE id = $1 AND tenant_id = $2
        """,
        invoice_id,
        ctx["tenant_id"],
    )
    # Non-PKP + PPN: tolak SEBELUM tulis apa pun (AR, jurnal). Jalur langsung, SO->INV, quote->INV
    # semuanya bermuara di sini.
    await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], invoice["tax_amount"])
    # SI-FPB-RP0 (putusan pemilik 3 Nov): faktur Rp 0 ditolak berkalimat SEBELUM tulis (dulu jurnal Rp 0 -> jl_has_amount -> 500)
    tolak_faktur_nol("si", total_amount)

    # Create AR record
    ar_id = await conn.fetchval(
        """
        INSERT INTO accounts_receivable (
            tenant_id, customer_id, customer_name,
            source_type, source_id, invoice_number,
            amount, amount_paid,
            invoice_date, due_date, status
        ) VALUES ($1, $2::uuid, $3, 'INVOICE', $4, $5, $6, 0, $7, $8, 'OPEN')
        RETURNING id
        """,
        ctx["tenant_id"],
        invoice["customer_id"],
        invoice["customer_name"],
        invoice_id,
        invoice_number,
        total_amount,
        invoice["invoice_date"],
        invoice["due_date"],
    )

    # Create journal entry
    journal_id = uuid.uuid4()
    trace_id = str(uuid.uuid4())
    today = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis
    year_month_str = today.strftime("%y%m")

    # Billing (INVOICE) journal number via self-healing canonical fn (V176).
    # This was the deadlock site: an inline ON CONFLICT counter that drifted
    # behind the actual JV-{yymm}-NNNN max -> unique violation -> txn rollback.
    # The fn reconciles counter vs actual max (GREATEST) so it self-heals.
    # journal_date = invoice_date so JV YYMM tracks the invoice date (BL-05).
    journal_number = await conn.fetchval(
        "SELECT get_next_journal_number($1, $2, $3)",
        ctx["tenant_id"],
        "JV",
        invoice["invoice_date"],
    )

    await conn.execute(
        """
        INSERT INTO journal_entries (
            id, tenant_id, journal_number, journal_date,
            description, source_type, source_id, trace_id,
            total_debit, total_credit, status, created_by
        ) VALUES ($1, $2, $3, $4, $5, 'INVOICE', $6, $7, $8, $8, 'DRAFT', $9)
        """,
        journal_id,
        ctx["tenant_id"],
        journal_number,
        invoice["invoice_date"],
        f"Faktur Penjualan {invoice_number} - {invoice['customer_name']}",
        invoice_id,
        trace_id,
        total_amount,
        ctx["user_id"],
    )

    # Get AR and Unearned Revenue accounts
    # 3-Event: Credit goes to Pendapatan Diterima Dimuka (2-10700), NOT Penjualan (4-10100)
    ar_account = {
        "id": await resolve_account_id_by_role(
            conn, ctx["tenant_id"], AccountRole.AR_TRADE
        )
    }
    pembuka = bool(invoice["is_opening_balance"])  # B0 V478: faktur pembuka saldo awal -> Cr Modal Saldo Awal (FTR.CABANG_PEMBUKA)
    unearned_account = {"id": await resolve_account_id_by_role(conn, ctx["tenant_id"], AccountRole.EQUITY_OPENING_BALANCE) if pembuka
                        else await _resolve_unearned_revenue(conn, ctx["tenant_id"])}
    # Fase C1.1: VAT_OUTPUT interim → 2-10300 (Hutang Pajak) per LOCKED mapping.
    # Was hardcoded to 2-10600 which only existed for 2/5 tenants (latent bug
    # for anthonius-iwan, ponte-publishing, potus-id on any taxed invoice).
    # Varian _if_pkp (sama dgn nota kredit): non-PKP -> None; pajak > 0 sudah ditolak di atas.
    vat_output_account = {
        "id": await resolve_account_id_by_role_if_pkp(
            conn, ctx["tenant_id"], AccountRole.VAT_OUTPUT
        )
    }
    if vat_output_account["id"] is None and _d(invoice["tax_amount"] or 0) > 0:
        raise HTTPException(status_code=422, detail=PESAN_NON_PKP)

    # Compute subtotal (revenue without tax)
    tax_amount = _d(invoice["tax_amount"] or 0)
    # V290: ongkir = pendapatan SENDIRI (REVENUE_SHIPPING), bukan bagian Ditangguhkan
    # dan bukan bagian allocated_amount baris barang.
    shipping_amount = _d(invoice.get("shipping_amount") or 0)
    subtotal_amount = total_amount - tax_amount - shipping_amount
    shipping_rev_account = None
    if shipping_amount > 0:
        try:
            shipping_rev_account = await resolve_account_id_by_role(
                conn, ctx["tenant_id"], AccountRole.REVENUE_SHIPPING
            )
        except AccountRoleUnmappedError:
            raise HTTPException(
                status_code=422,
                detail=("Akun Pendapatan Ongkos Kirim belum diatur untuk usaha ini "
                        "(peran REVENUE_SHIPPING). Atur dulu sebelum memposting faktur "
                        "berongkos kirim."),
            )
    line_number = 1

    # Insert journal lines -- U-SI-TERBIT B1: baris dari SATU penentu (faktur_terbit_rencana.baris_jv, dipakai juga pratinjau
    # READ ONLY): Dr Piutang = total · Cr Dimuka = total - pajak - ongkir · Cr Ongkos Kirim (V290) · Cr PPN Keluaran. SQL & urutan tetap.
    for _b in FTR.baris_jv(total_amount, tax_amount, shipping_amount, ar_account["id"], unearned_account["id"],
                           shipping_rev_account, vat_output_account["id"], invoice_number, *([FTR.LABEL_PEMBUKA] if pembuka else [])):
        if _b["sisi"] == "D":
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1, $2, $3, $4, $5, 0, $6)
                """,
                uuid.uuid4(),
                journal_id,
                line_number,
                _b["akun"],
                _b["debit"],
                _b["memo"],
            )
        else:
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1, $2, $3, $4, 0, $5, $6)
                """,
                uuid.uuid4(),
                journal_id,
                line_number,
                _b["akun"],
                _b["kredit"],
                _b["memo"],
            )
        line_number += 1

    # =============================================================
    # Law 20: DRAFT->POSTED triggers hash chain
    await conn.execute(
        "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", journal_id
    )

    # T3: Write document_tax_lines per taxable item
    tax_items_dtl = await conn.fetch(
        """
        SELECT id, tax_code_id, tax_rate, tax_amount, subtotal, discount_amount, dpp
        FROM sales_invoice_items
        WHERE invoice_id = $1 AND COALESCE(tax_amount, 0) > 0
        ORDER BY line_number, id
        """,
        invoice_id,
    )
    # Get the PPN Keluaran journal_line_id
    vat_jl_id = None
    if tax_amount > 0 and vat_output_account.get("id"):
        vat_jl_id = await conn.fetchval(
            """
            SELECT id FROM journal_lines
            WHERE journal_id = $1 AND account_id = $2
            LIMIT 1
            """,
            journal_id,
            vat_output_account["id"],
        )
    for ti in tax_items_dtl:
        _tcid = ti["tax_code_id"]
        if not _tcid:
            if float(ti["tax_rate"] or 0) <= 0 or float(ti["tax_amount"] or 0) <= 0:
                continue
            _tcid = await conn.fetchval(
                "SELECT id FROM tax_codes WHERE tenant_id=$1 AND tax_type='ppn' AND rate=$2 AND is_active=true ORDER BY (name ILIKE '%%Keluaran%%') DESC LIMIT 1",
                ctx["tenant_id"],
                ti["tax_rate"],
            )
            if not _tcid:
                continue
        tc_coa = await conn.fetchval(
            "SELECT coa_id FROM tax_codes WHERE id = $1",
            _tcid,
        )
        dpp_val = float(ti["dpp"] or 0) or (
            float(ti["subtotal"] or 0) - float(ti["discount_amount"] or 0)
        )
        await conn.execute(
            """
            INSERT INTO document_tax_lines (
                id, tenant_id, document_type, document_id, line_item_id,
                tax_code_id, direction, base_amount, tax_amount,
                coa_id, journal_line_id
            ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
            """,
            uuid.uuid4(),
            ctx["tenant_id"],
            "SALES_INVOICE",
            invoice_id,
            ti["id"],
            _tcid,
            "output",
            dpp_val,
            float(ti["tax_amount"]),
            tc_coa,
            vat_jl_id,
        )

    # V290: PPN ongkir -> baris document_tax_lines sendiri (line_item_id NULL), supaya
    # SIGMA DTL == PPN Keluaran di jurnal.
    _ship_tax = _d(invoice.get("shipping_tax_amount") or 0)
    if _ship_tax > 0:
        _stc = invoice.get("shipping_tax_code_id")
        if not _stc:
            _stc = await conn.fetchval(
                "SELECT id FROM tax_codes WHERE tenant_id=$1 AND tax_type='ppn' AND rate=$2 AND is_active=true ORDER BY (direction = 'output') DESC, (name ILIKE '%%Keluaran%%') DESC LIMIT 1",
                ctx["tenant_id"],
                invoice["shipping_tax_rate"],
            )
        if _stc:
            await conn.execute(
                """
                INSERT INTO document_tax_lines (
                    id, tenant_id, document_type, document_id, line_item_id,
                    tax_code_id, direction, base_amount, tax_amount,
                    coa_id, journal_line_id
                ) VALUES ($1, $2, $3, $4, NULL, $5, $6, $7, $8,
                          (SELECT coa_id FROM tax_codes WHERE id = $5), $9)
                """,
                uuid.uuid4(),
                ctx["tenant_id"],
                "SALES_INVOICE",
                invoice_id,
                _stc,
                "output",
                float(invoice["shipping_dpp"] or 0),
                float(_ship_tax),
                vat_jl_id,
            )

    if pembuka:  # B0: sesudah jurnal INVOICE -- nol alokasi/SJ/RECOG/kirim (bukan pendapatan); == pratinjau FTR.CABANG_PEMBUKA
        return await _tandai_terposting(conn, ctx, invoice_id, invoice_number, ar_id, journal_id, journal_number,
                                        "not_applicable", "not_applicable", [])

    # =============================================================
    # PSAK 72 Step 4: Calculate allocated_amount per item
    # =============================================================
    items = await conn.fetch(
        """
        SELECT id, item_id, item_code, description, quantity, unit_price,
               batch_id, batch_no, exp_date, discount_amount, jumlah_baris
        FROM sales_invoice_items
        WHERE invoice_id = $1
        ORDER BY line_number, id
        """,
        invoice_id,
    )

    # U-SI-TERBIT B1: alokasi per baris dari SATU penentu (faktur_terbit_rencana.alokasi_baris == sales_doc_calc.allocate): dasar =
    # total - pajak - ongkir (V290), proporsi subtotal baris (V427 jumlah_baris) - diskon, 0,01 HALF_UP, baris terakhir menyerap sisa.
    _alokasi = FTR.alokasi_baris(items, invoice["total_amount"], invoice.get("tax_amount", 0) or 0, invoice.get("shipping_amount") or 0)
    items = [dict(itm, _allocated=_a) for itm, _a in zip(items, _alokasi)]

    # Persist allocated_amount
    for itm in items:
        await conn.execute(
            "UPDATE sales_invoice_items SET allocated_amount = $1 WHERE id = $2",
            str(itm["_allocated"]),
            itm["id"],
        )

    # R1 (12 Okt 2026): Surat Jalan dari SO TANPA faktur yang sudah ada ditautkan ke baris faktur ini (alokasi INSERT-only, tertua-dulu)
    # SEBELUM jalur 3-event dipilih. Non-stok: tautan + fulfilled_qty. BER-STOK: + reklas Dr HPP / Cr Barang Terkirim (snapshot SJ)
    # + INVOICE_REVENUE qty teralokasi; qty yang sudah terkirim TIDAK ikut kirim-otomatis (tak ada keluar stok ganda).
    # Tanpa SJ-so = nol efek.
    from ..services import sj_so as _sj_so
    _alok = await _sj_so.alokasikan_saat_faktur(conn, ctx["tenant_id"], ctx.get("user_id"), invoice_id)
    _ful_map = {}
    if _alok["qty"] > Decimal("0"):
        _ful_map = {r_["id"]: Decimal(str(r_["fulfilled_qty"] or 0)) for r_ in await conn.fetch(
            "SELECT id, fulfilled_qty FROM sales_invoice_items WHERE invoice_id=$1", invoice_id)}

    # =============================================================
    # 3-Event Path Selection
    # =============================================================
    has_inventory_items = False
    all_have_cost = True
    inventory_items_for_fulfill = []

    for itm in items:
        if not itm.get("item_id"):
            continue
        product = await conn.fetchrow(
            "SELECT id, track_inventory FROM products WHERE tenant_id=$1 AND id=$2",
            ctx["tenant_id"],
            itm["item_id"],
        )
        if not product or not product.get("track_inventory", True):
            continue
        has_inventory_items = True
        _sisa_kirim = Decimal(str(itm["quantity"])) - _ful_map.get(itm["id"], Decimal("0"))
        if _alok["qty"] > Decimal("0") and _sisa_kirim <= Decimal("0"):
            continue   # sudah terkirim penuh lewat SJ-so: tak ada keluar stok / HPP kedua
        avg_cost = await conn.fetchval(
            "SELECT get_weighted_average_cost($1, $2)",
            ctx["tenant_id"],
            itm["item_id"],
        )
        if not avg_cost or avg_cost == 0:
            all_have_cost = False
        else:
            inventory_items_for_fulfill.append(
                {
                    "invoice_item_id": itm["id"],
                    "quantity": _sisa_kirim if _alok["qty"] > Decimal("0") else itm["quantity"],
                }
            )

    # =============================================================
    # P4 (PSAK-72 revenue-timing policy) — resolve EFFECTIVE policy.
    # Per-invoice recognize_at overrides tenant_config; tenant_config
    # overrides the global default 'invoice' (preserves legacy behavior).
    #   'invoice'  -> recognize at post (auto-fulfill+recognize) — UNCHANGED
    #   'delivery' -> defer; recognize at /fulfill (reuse make-to-order branch)
    # =============================================================
    effective_policy = invoice.get("recognize_at")
    if not effective_policy:
        effective_policy = await conn.fetchval(
            "SELECT revenue_recognition_policy FROM tenant_config WHERE tenant_id=$1",
            ctx["tenant_id"],
        )
    if not effective_policy:
        effective_policy = "invoice"

    # P4 user-visible warnings (e.g. WAC=0 silent-defer). Returned in post result.
    post_warnings = []

    fulfillment_status = "not_applicable"
    revenue_status = "recognized"

    # U-SI-TERBIT B1: cabang dari SATU penentu (dipakai juga pratinjau)
    _cabang = FTR.pilih_cabang(_alok["qty"], has_inventory_items, all_have_cost, bool(inventory_items_for_fulfill), effective_policy)
    if _cabang == FTR.CABANG_SJ_PENUH:
        # Semua barang ber-stok sudah terkirim lewat Surat Jalan dari pesanan; reklas HPP + pengakuan pendapatan sudah ditulis
        # oleh alokasi di atas (P2: pendapatan saat faktur). Nol keluar stok / HPP kedua.
        fulfillment_status = "fulfilled"
        revenue_status = "recognized"

    elif _cabang == FTR.CABANG_TANGGUH_KIRIM:
        # P4 DELIVERY MODE, sell-from-stock: DEFER. Route into the EXISTING
        # make-to-order deferred branch verbatim — billing journal already
        # credited Pendapatan Diterima Dimuka (2-10750/role) above; here we
        # simply do NOT auto-fulfill: no COGS, no INVOICE_REVENUE at post.
        # Recognition (+ COGS) happens at /fulfill (UNTOUCHED path).
        fulfillment_status = "pending"
        revenue_status = "deferred"

    elif _cabang == FTR.CABANG_KIRIM_OTOMATIS:
        # SELL-FROM-STOCK: auto-fulfill (zero UX change)
        from hashlib import sha256

        payload_for_hash = canonical_json(
            {
                "warehouse_id": str(invoice.get("warehouse_id", "")),
                "items": sorted(
                    [
                        {"id": str(i["invoice_item_id"]), "qty": str(i["quantity"])}
                        for i in inventory_items_for_fulfill
                    ],
                    key=lambda x: x["id"],
                ),
            }
        )
        p_hash = sha256(payload_for_hash.encode()).hexdigest()

        posting_warehouse_id = invoice.get("warehouse_id")
        if not posting_warehouse_id:
            # AUTO-FULFILL-GUDANG (2 Nov 2026, putusan MASTER, pola NetSuite: lokasi wajib untuk barang stok): gudang bawaan
            # SATU aturan (gudang_bawaan.bawaan: satu aktif / satu is_default). Dulu "ORDER BY created_at LIMIT 1" tanpa saring
            # aktif -> bisa gudang nonaktif/acak. None -> posting DITOLAK; galat me-rollback SELURUH posting (Law 23).
            from ..services import gudang_bawaan as _gb
            _g = await _gb.bawaan(conn, ctx["tenant_id"])
            if _g is None:
                raise GalatBerkode(400, KODE_GUDANG_WAJIB_POSTING, PESAN_GUDANG_WAJIB_POSTING, field="warehouse_id")
            posting_warehouse_id = _g["id"]

        await _execute_fulfillment(
            conn,
            ctx["tenant_id"],
            ctx["user_id"],
            dict(invoice),
            inventory_items_for_fulfill,
            posting_warehouse_id,
            invoice["invoice_date"],
            recognize_revenue=True,
            idempotency_key=f"AUTO_FULFILL:{invoice_id}",
            payload_hash=p_hash,
        )
        fulfillment_status = "fulfilled"
        revenue_status = "recognized"

    elif _cabang == FTR.CABANG_TANGGUH_WAC0:
        # MAKE-TO-ORDER / degrade-to-defer: billing only, fulfill later.
        # WAC=0 on at least one tracked item -> revenue deferred (cannot post
        # COGS without a cost). P4: surface this to the user (was silent).
        fulfillment_status = "pending"
        revenue_status = "deferred"
        for itm in items:
            if not itm.get("item_id"):
                continue
            avg_cost = await conn.fetchval(
                "SELECT get_weighted_average_cost($1, $2)",
                ctx["tenant_id"],
                itm["item_id"],
            )
            if not avg_cost or avg_cost == 0:
                _desc = itm.get("description") or itm.get("item_code") or "item"
                post_warnings.append(
                    f"Pendapatan ditangguhkan: {_desc} belum punya harga "
                    f"pokok (WAC=0). Catat penerimaan barang dulu, lalu kirim "
                    f"(fulfill) untuk mengakui pendapatan & HPP."
                )

    else:  # FTR.CABANG_JASA
        # SERVICE: no inventory items, recognize revenue immediately
        total_service_revenue = FTR.jumlah_recog_jasa([itm["_allocated"] for itm in items])
        if total_service_revenue > 0:
            unearned_id2 = await _resolve_unearned_revenue(conn, ctx["tenant_id"])
            # Unit pendapatan jasa: cabang ini HANYA jalan utk faktur MURNI-JASA
            # (tanpa item inventory; faktur campur ditolak T206). Semua -> 4-10150.
            # KOREKSI item_type: non_inventory = BARANG non-stok (bukan jasa).
            # service -> 4-10150; goods/non_inventory/manual -> 4-10100.
            _pasangan = []
            for _itm in items:
                _a = _d(_itm["_allocated"])
                if _a == 0:  # U-SI-LAW: alokasi negatif ikut (penjaga Law 4 di pecah_pendapatan)
                    continue
                _pid = _itm.get("item_id") or _itm.get("product_id")
                _itype = (
                    await conn.fetchval(
                        "SELECT item_type FROM products WHERE id=($1)::uuid AND tenant_id=$2",
                        _pid, ctx["tenant_id"],
                    )
                    if _pid else None
                )
                _pasangan.append((_a, _itype))
            _goods_rev, _svc_rev = FTR.pecah_pendapatan(_pasangan)  # U-SI-TERBIT B1: satu penentu pecahan barang/jasa
            rev_j_id = uuid.uuid4()
            rev_trace = str(uuid.uuid4())
            # Service revenue-recognition journal number via self-healing
            # canonical fn (V176); YYMM tracks invoice_date (the journal_date).
            rev_jn = await conn.fetchval(
                "SELECT get_next_journal_number($1, $2, $3)",
                ctx["tenant_id"],
                "RECOG",
                invoice["invoice_date"],
            )
            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, tenant_id, journal_number, journal_date,
                    description, source_type, source_id, trace_id,
                    total_debit, total_credit, status, created_by
                ) VALUES ($1,$2,$3,$4,$5,'INVOICE_REVENUE',$6,$7,$8,$8,'DRAFT',$9)
                """,
                rev_j_id,
                ctx["tenant_id"],
                rev_jn,
                invoice["invoice_date"],
                f"Revenue Recognition {invoice_number} (Service)",
                invoice_id,
                rev_trace,
                float(total_service_revenue),
                ctx["user_id"],
            )
            _recog = FTR.baris_recog(total_service_revenue, _goods_rev, _svc_rev, unearned_id2,
                                     f"Dimuka \u2192 Penjualan {invoice_number}", invoice_number)  # U-SI-TERBIT B1
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1,$2,1,$3,$4,0,$5)
                """,
                uuid.uuid4(),
                rev_j_id,
                _recog[0]["akun"],
                float(_recog[0]["debit"]),
                _recog[0]["memo"],
            )
            _ln_rev = 2
            for _bk in _recog[1:]:
                _racct = await resolve_line_revenue_account(
                    conn, ctx["tenant_id"], is_service=_bk["jasa"]
                )
                await conn.execute(
                    """
                    INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                    VALUES ($1,$2,$3,$4,0,$5,$6)
                    """,
                    uuid.uuid4(),
                    rev_j_id,
                    _ln_rev,
                    _racct,
                    float(_bk["kredit"]),
                    _bk["memo"],
                )
                _ln_rev += 1
            await conn.execute(
                "UPDATE journal_entries SET status='POSTED' WHERE id=$1",
                rev_j_id,
            )
            # Update items as fully recognized
            for itm in items:
                await conn.execute(
                    "UPDATE sales_invoice_items SET recognized_amount = allocated_amount WHERE id = $1",
                    itm["id"],
                )
        fulfillment_status = "not_applicable"
        revenue_status = "recognized"

    # tiket-3: per-line revenue recognition for NON-TRACK lines inside an inventory
    # branch. Track lines recognize via fulfillment (now, or later at /fulfill);
    # non-track lines (service / non_inventory / manual) have no fulfillment event,
    # so their billing credit to 2-10750 would otherwise never clear (the leak T206
    # used to block). Recognize them immediately at posting: Dr 2-10750 / Cr revenue
    # (no COGS). Runs only when the invoice took an inventory branch AND has non-track
    # lines -> pure-track and pure-service invoices are unchanged.
    if has_inventory_items:
        _nt_items = []
        for _itm in items:
            _pid = _itm.get("item_id") or _itm.get("product_id")
            _is_track = False
            if _pid:
                _tp = await conn.fetchrow(
                    "SELECT track_inventory FROM products WHERE tenant_id=$1 AND id=$2",
                    ctx["tenant_id"], _pid,
                )
                _is_track = bool(_tp and _tp["track_inventory"])
            if not _is_track and _d(_itm.get("_allocated") or 0) > 0:
                _nt_items.append(_itm)
        _nt_total = sum((_d(i["_allocated"]) for i in _nt_items), Decimal("0"))
        if _nt_total > 0:
            _un_id = await _resolve_unearned_revenue(conn, ctx["tenant_id"])
            _pasangan_nt = []
            for _itm in _nt_items:
                _pid = _itm.get("item_id") or _itm.get("product_id")
                _it = (
                    await conn.fetchval(
                        "SELECT item_type FROM products WHERE id=($1)::uuid AND tenant_id=$2",
                        _pid, ctx["tenant_id"],
                    ) if _pid else None
                )
                _pasangan_nt.append((_itm["_allocated"], _it))
            _goods_r, _svc_r = FTR.pecah_pendapatan(_pasangan_nt)  # U-SI-TERBIT B1: satu penentu pecahan barang/jasa
            _rj = uuid.uuid4()
            _rt = str(uuid.uuid4())
            _rjn = await conn.fetchval(
                "SELECT get_next_journal_number($1, $2, $3)",
                ctx["tenant_id"], "RECOG", invoice["invoice_date"],
            )
            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, tenant_id, journal_number, journal_date,
                    description, source_type, source_id, trace_id,
                    total_debit, total_credit, status, created_by
                ) VALUES ($1,$2,$3,$4,$5,'INVOICE_REVENUE',$6,$7,$8,$8,'DRAFT',$9)
                """,
                _rj, ctx["tenant_id"], _rjn, invoice["invoice_date"],
                f"Revenue Recognition {invoice_number} (baris non-persediaan)",
                invoice_id, _rt, float(_nt_total), ctx["user_id"],
            )
            _recog_nt = FTR.baris_recog(_nt_total, _goods_r, _svc_r, _un_id,
                                        f"Dimuka → Penjualan {invoice_number} (non-persediaan)", invoice_number)  # U-SI-TERBIT B1
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1,$2,1,$3,$4,0,$5)
                """,
                uuid.uuid4(), _rj, _recog_nt[0]["akun"], float(_recog_nt[0]["debit"]),
                _recog_nt[0]["memo"],
            )
            _lnr = 2
            for _bk in _recog_nt[1:]:
                _ra = await resolve_line_revenue_account(
                    conn, ctx["tenant_id"], is_service=_bk["jasa"]
                )
                await conn.execute(
                    """
                    INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                    VALUES ($1,$2,$3,$4,0,$5,$6)
                    """,
                    uuid.uuid4(), _rj, _lnr, _ra, float(_bk["kredit"]),
                    _bk["memo"],
                )
                _lnr += 1
            await conn.execute(
                "UPDATE journal_entries SET status='POSTED' WHERE id=$1", _rj
            )
            for _itm in _nt_items:
                await conn.execute(
                    "UPDATE sales_invoice_items SET recognized_amount = allocated_amount WHERE id = $1",
                    _itm["id"],
                )

    # V318: faktur memuat baris NON-STOK yang perlu dikirim -> status pengiriman menunggu Surat Jalan untuk baris
    # itu (kirim-otomatis posting TIDAK menyertakannya; pola NetSuite Item Fulfillment terpisah). Faktur tanpa
    # baris seperti itu (semua data sebelum V318, grapgrap tanpa flag) -> status TIDAK disentuh.
    if await conn.fetchval(
        """SELECT EXISTS (SELECT 1 FROM sales_invoice_items sii
               LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
               WHERE sii.invoice_id = $1 AND sii.perlu_kirim AND NOT COALESCE(p.track_inventory, false))""",
        invoice_id, ctx["tenant_id"],
    ):
        _k = await conn.fetchrow(
            """SELECT SUM(sii.quantity) AS q, SUM(sii.fulfilled_qty) AS f FROM sales_invoice_items sii
               LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
               WHERE sii.invoice_id = $1 AND COALESCE(sii.perlu_kirim, p.track_inventory, false)""",
            invoice_id, ctx["tenant_id"],
        )
        _q, _f = _d(_k["q"] or 0), _d(_k["f"] or 0)
        fulfillment_status = "fulfilled" if _f >= _q else ("partial" if _f > 0 else "pending")

    return await _tandai_terposting(conn, ctx, invoice_id, invoice_number, ar_id, journal_id, journal_number,
                                    fulfillment_status, revenue_status, post_warnings)


async def _tandai_terposting(conn, ctx, invoice_id, invoice_number, ar_id, journal_id, journal_number,
                             fulfillment_status, revenue_status, post_warnings) -> dict:
    """Ekor SATU _internal_post_invoice (jalur biasa + faktur pembuka B0): status posted + total kirim/pengakuan + audit dokumen."""
    # Query totals from items
    totals = await conn.fetchrow(
        "SELECT COALESCE(SUM(fulfilled_qty),0) as f, COALESCE(SUM(recognized_amount),0) as r FROM sales_invoice_items WHERE invoice_id=$1",
        invoice_id,
    )

    # Update invoice status (including fulfillment/revenue info)
    await conn.execute(
        """
        UPDATE sales_invoices
        SET status = 'posted', operational_status = 'SENT', accounting_status = 'POSTED',
            ar_id = $1, journal_id = $2, posted_at = NOW(), posted_by = $3,
            fulfillment_status = $5, revenue_status = $6,
            total_fulfilled_qty = $7, total_recognized_amount = $8
        WHERE id = $4
        """,
        ar_id,
        journal_id,
        ctx["user_id"],
        invoice_id,
        fulfillment_status,
        revenue_status,
        float(totals["f"]),
        float(totals["r"]),
    )
    # AUDIT-DOKUMEN (Law 12): SATU titik posting faktur (buat-posted + draf->posted), transaksi pemanggil
    await _ad.catat_dokumen(conn, ctx["tenant_id"], "sales_invoice", "posted", invoice_id, invoice_number, ctx["user_id"])

    return {
        "journal_id": str(journal_id),
        "ar_id": str(ar_id),
        "journal_number": journal_number,
        "fulfillment_status": fulfillment_status,
        "revenue_status": revenue_status,
        "warnings": post_warnings,
    }


async def _simpan_idem_buat(conn, ctx: dict, kunci_penuh, sidik, resp: dict, invoice_id) -> dict:
    """Respons SUKSES buat faktur -> bentuk JSON yang SAMA untuk jawaban pertama dan replay (Decimal -> angka
    seperti yang dikirim FastAPI), dicatat di tx yang SAMA dengan fakturnya (gagal = ikut rollback)."""
    from fastapi.encoders import jsonable_encoder
    resp = jsonable_encoder(resp)
    if kunci_penuh:
        await simpan_replay_klien(conn, ctx["tenant_id"], kunci_penuh, "SI_CREATE", sidik, resp,
                                  result_id=invoice_id)
    return resp


def _tolak_bayar_tunai(bayar_tunai, auto_post, customer_id, recognize_at) -> Optional[str]:
    """BUG-046: syarat penjualan tunai -- satu tempat untuk tulis (400) DAN pratinjau (peringatan)."""
    if not bayar_tunai:
        return None
    if not auto_post:
        return "Bayar tunai butuh faktur yang langsung diterbitkan."
    if not customer_id:
        return "Pilih pelanggan dulu (untuk pembeli eceran: Pelanggan Umum)."
    if recognize_at == "delivery":
        return "Penjualan tunai diakui saat faktur, tidak bisa saat dikirim."
    return None


async def _rekening_bayar_tunai(conn, tid: str, bank_account_id: str):
    """BUG-046: rekening penerimaan milik tenant & aktif (Law 24/27: CoA dari bank_accounts.coa_id)."""
    try:
        bid = UUID(str(bank_account_id))
    except (ValueError, TypeError):
        return None
    return await conn.fetchrow(
        "SELECT id, coa_id, account_name FROM bank_accounts WHERE id = $1 AND tenant_id = $2 AND is_active",
        bid, tid,
    )


async def _bayar_tunai_faktur(conn, ctx: dict, invoice_id, body) -> dict:
    """BUG-046: pelunasan faktur yang BARU terbit, di transaksi PEMANGGIL (create_invoice). Inti = buat_penerimaan
    (SAMA dengan record_payment / POST /receive-payments): jurnal DRAFT->POSTED, alokasi, cermin bank, cache.
    Jumlah = sisa compute_ar_outstanding (turunan jurnal, Law 16/29). Galat -> HTTPException -> seluruh transaksi batal."""
    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"INVOICE_PAYMENT:{invoice_id}")
    rek = await _rekening_bayar_tunai(conn, ctx["tenant_id"], body.bayar_tunai.bank_account_id)
    if not rek:
        raise HTTPException(status_code=400, detail="Rekening penerimaan tidak ditemukan.")
    from .receive_payments import buat_penerimaan, get_invoice_remaining_from_journal
    from ..schemas.receive_payments import CreateReceivePaymentRequest
    pelanggan = await conn.fetchval(
        "SELECT customer_id FROM sales_invoices WHERE id = $1 AND tenant_id = $2", invoice_id, ctx["tenant_id"],
    )
    sisa = Decimal(str(await get_invoice_remaining_from_journal(conn, ctx["tenant_id"], invoice_id) or 0))
    if sisa <= 0:
        raise HTTPException(status_code=400, detail="Faktur tidak punya sisa tagihan untuk dibayar.")
    inti = await buat_penerimaan(conn, ctx, CreateReceivePaymentRequest(
        customer_id=str(pelanggan),
        customer_name=body.customer_name,
        payment_date=body.invoice_date,
        payment_method=None,  # turunkan dari jenis akun (#29)
        bank_account_id=str(rek["id"]),
        bank_account_name=rek["account_name"],
        total_amount=sisa,
        allocations=[{"invoice_id": str(invoice_id), "amount_applied": sisa}],
        reference_number=body.bayar_tunai.reference,
        save_as_draft=False,
    ))
    rp_id = UUID(inti["data"]["id"])
    rp = await conn.fetchrow(
        "SELECT journal_id, journal_number, payment_number FROM receive_payments WHERE id = $1 AND tenant_id = $2",
        rp_id, ctx["tenant_id"],
    )
    return {
        "id": str(rp_id),
        "payment_number": rp["payment_number"],
        "journal_id": str(rp["journal_id"]) if rp["journal_id"] else None,
        "journal_number": rp["journal_number"],
        "amount": float(sisa),
        "bank_account_id": str(rek["id"]),
        "bank_account_name": rek["account_name"],
    }


@router.post("", response_model=InvoiceResponse, status_code=201)
async def create_invoice(request: Request, body: CreateInvoiceRequest, response: _Response = None):
    """Create a new sales invoice as draft (atau langsung posted bila auto_post).

    X-Idempotency-Key opsional (4 Okt 2026, MASTER GO; temuan uji nyata U1c: header dikirim form CW tapi DIABAIKAN ->
    klik ganda / retry / balasan hilang = DUA faktur, dengan auto_post = dua piutang terposting). Kunci sama + badan
    sama -> respons PERTAMA tanpa tulis (X-Idempotent-Replay: true); badan beda -> 409 IDEMPOTENCY_KEY_REUSED (+ id
    & nomor faktur tersimpan, pola SO_CREATE Q-006). Tanpa kunci: perilaku lama. Pola PATCH SO / POST SO."""
    try:
        ctx = get_user_context(request)
        try:
            _kunci_klien = kunci_idempotensi_klien(request)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        _galat_bt = _tolak_bayar_tunai(body.bayar_tunai, body.auto_post, body.customer_id, body.recognize_at)
        if _galat_bt:
            raise HTTPException(status_code=400, detail=_galat_bt)
        if body.bayar_tunai and not _kunci_klien:
            raise HTTPException(status_code=400, detail="Penjualan tunai butuh kunci idempotensi.")
        if body.bayar_tunai:
            body.recognize_at = "invoice"  # barang diserahkan di tempat (BUG-046)
        pool = await get_pool()

        # Fase C1.1: fail-loud if any tenant lacks required role mapping
        # (auto-post path inside create posts to AR/REV/COGS/INV/VAT).
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Law 14: idempotensi SEBELUM nomor terbit (pengulangan tak menghabiskan nomor / tak ditolak "nomor dipakai")
                _kunci_penuh = _sidik = None
                if _kunci_klien:
                    _kunci_penuh = f"SI_CREATE:{ctx['user_id']}:{_kunci_klien}"
                    _sidik = hash_payload(body.model_dump(mode="json"))
                    await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))",
                                       f"IDEM:{ctx['tenant_id']}:{_kunci_penuh}")
                    try:
                        _lama = await ambil_replay_klien(conn, ctx["tenant_id"], _kunci_penuh, _sidik)
                    except LookupError as _e:
                        _asli = (getattr(_e, "respons", None) or {}).get("data") or {}
                        _fk = None
                        if _asli.get("id"):
                            _fk = await conn.fetchrow(
                                "SELECT id, invoice_number FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                                UUID(str(_asli["id"])), ctx["tenant_id"])
                        raise HTTPException(status_code=409, detail={
                            "code": "IDEMPOTENCY_KEY_REUSED",
                            "message": "Idempotency-Key sudah dipakai untuk faktur dengan isi berbeda",
                            "invoice_id": str(_fk["id"]) if _fk else None,
                            "invoice_number": _fk["invoice_number"] if _fk else None})
                    if _lama is not None:
                        if response is not None:
                            response.headers["X-Idempotent-Replay"] = "true"
                        return _lama

                # Generate invoice number
                invoice_number = await NOMOR.tetapkan_nomor(conn, ctx["tenant_id"], "sales_invoice", getattr(body, "invoice_number", None),
                                                       tanggal=getattr(body, "invoice_date", None))

                # Satu kalkulator bersama (services/sales_doc_calc.py): diskon dokumen
                # dialokasikan pro-rata ke SEMUA baris, PPN per baris dari DPP sesudah
                # alokasi, header = jumlah baris. discount_amount header = diskon DOKUMEN
                # saja (arti yang sudah disimpan sejak dulu).
                _items = [item.model_dump() for item in body.items]
                await attach_dpp_factors(conn, ctx["tenant_id"], _items, "tax_code_id")
                _ship = await resolve_shipping_tax(
                    conn, ctx["tenant_id"], body.shipping_tax_code_id, _items,
                    body.shipping_amount, "tax_code_id",
                )
                try:
                    _doc = compute_document(
                        _items,
                        doc_discount_amount=body.discount_amount,
                        doc_discount_percent=body.discount_percent,
                        shipping_amount=body.shipping_amount,
                        shipping_tax=_ship,
                        presisi=await UP.presisi_tenant(conn, ctx["tenant_id"]),
                    )
                except DocumentDiscountError as _e:
                    raise HTTPException(status_code=400, detail=str(_e))
                except LineAmountError as _e:
                    raise HTTPException(status_code=422, detail=str(_e))
                calculated_items = []
                for i, _ln in enumerate(_doc["items"]):
                    _ln["line_number"] = i + 1
                    calculated_items.append(_ln)
                subtotal = _doc["gross_subtotal"]
                invoice_discount = _doc["doc_discount"]
                total_tax = _doc["tax_amount"]
                total_amount = _doc["total_amount"]
                await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], total_tax)

                # Convert customer_id
                # customer_id is TEXT column, use string directly
                customer_id_str = body.customer_id if body.customer_id else None
                # Validate UUID format if provided
                if customer_id_str:
                    try:
                        UUID(customer_id_str)  # Validate format
                    except ValueError:
                        raise HTTPException(
                            status_code=400, detail="Pelanggan tidak sah."
                        )

                # Pelanggan WAJIB milik tenant ini (30 Sep 2026; dulu hanya format UUID).
                if customer_id_str:
                    customer_id_str = await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], customer_id_str)

                # BUG-02 fix: Resolve customer_id from customer_name when missing
                if not customer_id_str and body.customer_name:
                    # Exact match first (customers.nama is Bahasa Indonesia column)
                    resolved_id = await conn.fetchval(
                        """SELECT id FROM customers
                           WHERE tenant_id = $1 AND nama = $2
                             AND is_active = true AND deleted_at IS NULL
                           LIMIT 1""",
                        ctx["tenant_id"],
                        body.customer_name,
                    )
                    # Fallback: case-insensitive ILIKE match
                    if not resolved_id:
                        resolved_id = await conn.fetchval(
                            """SELECT id FROM customers
                               WHERE tenant_id = $1 AND nama ILIKE $2
                                 AND is_active = true AND deleted_at IS NULL
                               LIMIT 1""",
                            ctx["tenant_id"],
                            body.customer_name,
                        )
                    if resolved_id:
                        customer_id_str = str(resolved_id)

                # Phase 4 hardening (Iron Law 30 mirror): reject unresolved customer_name.
                # Without this guard, a name without a matching master row produces an
                # invoice with customer_id=NULL — orphan that breaks AR aggregation by
                # customer and silently inflates the customer_name string column.
                # Frontend (CustomerSheet.tsx) is fixed to never POST invoice with
                # unresolved name, but mobile/bot/API integrations may still try.
                if body.customer_name and not customer_id_str:
                    raise HTTPException(
                        status_code=400,
                        detail=(
                            f"Pelanggan '{body.customer_name}' tidak ditemukan. "
                            "Buat dulu di modul Pelanggan."
                        ),
                    )

                # U-SI-LAW (a): auto_post = terbit di tempat -> periode dicek SEBELUM tulis apa pun, kalimat/kode SAMA dengan
                # POST /post (terbitkan_faktur). Dulu langsung _internal_post_invoice: pagar DB menolak -> 500 generik.
                if body.auto_post:
                    await check_period_is_open(conn, ctx["tenant_id"], body.invoice_date)

                # F3: jatuh tempo = isian pengguna, atau termin pelanggan, atau tanggal faktur (aturan SAMA
                # dengan faktur dari SO; tenant eksplisit di kueri pelanggan, Law 24)
                due_date, due_date_source = await tentukan_jatuh_tempo(
                    conn, ctx["tenant_id"], body.invoice_date, body.due_date, None, customer_id_str,
                )

                # Insert invoice
                invoice_id = await conn.fetchval(
                    """
                    INSERT INTO sales_invoices (
                        tenant_id, invoice_number, customer_id, customer_name,
                        invoice_date, due_date, ref_no, notes,
                        subtotal, discount_percent, discount_amount,
                        tax_rate, tax_amount, total_amount,
                        status, created_by, recognize_at,
                        payment_bank_name, payment_account_number, payment_account_holder,
                        purchase_order_no, delivery_order_no,
                        shipping_amount, shipping_tax_code_id, shipping_tax_rate,
                        shipping_tax_amount, shipping_dpp
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, 'draft', $15, $16, $17, $18, $19, $20, $21, $22, $23, $24, $25, $26)
                    RETURNING id
                """,
                    ctx["tenant_id"],
                    invoice_number,
                    customer_id_str,
                    body.customer_name,
                    body.invoice_date,
                    due_date,
                    body.ref_no,
                    body.notes,
                    subtotal,
                    body.discount_percent,
                    invoice_discount,
                    (
                        body.tax_rate
                        if body.tax_rate and float(body.tax_rate) > 0
                        else (
                            max(
                                (float(it.tax_rate or 0) for it in body.items),
                                default=0,
                            )
                        )
                    ),
                    total_tax,
                    total_amount,
                    ctx["user_id"],
                    body.recognize_at,
                    body.payment_bank_name,
                    body.payment_account_number,
                    await _fc_snap.pemilik_cetak(conn, ctx["tenant_id"], body.payment_bank_name, body.payment_account_number, body.payment_account_holder),  # 28 Sep: snapshot pemilik rekening, bukan nama akun
                    body.purchase_order_no,
                    body.delivery_order_no,
                    _doc["shipping_amount"],
                    # disimpan HANYA pilihan eksplisit: NULL = ikut kode pajak barang,
                    # supaya edit barang berikutnya tetap menyeret ongkir.
                    UUID(body.shipping_tax_code_id) if body.shipping_tax_code_id else None,
                    _doc["shipping_tax_rate"],
                    _doc["shipping_tax_amount"],
                    _doc["shipping_dpp"],
                )

                # Insert items
                _nama_master: dict = {}
                for item in calculated_items:
                    item_uuid = None
                    _raw_item_id = item.get("item_id") or item.get("product_id")
                    if _raw_item_id:
                        try:
                            item_uuid = UUID(str(_raw_item_id))
                        except ValueError:
                            pass

                    # Q5 2026-08-10: bila item_id TER-RESOLVE, `description` diisi
                    # nama master — bukan teks yang diketik user di chat.
                    #
                    # Sebabnya: `description` BUKAN catatan bebas dalam praktiknya.
                    # PDF faktur (templates/pdf/sales_invoice.html:118) dan surat
                    # jalan (:100) menampilkannya sebagai NAMA BARANG, dan
                    # fallback `{{ item.product_name or item.description }}` di
                    # sana adalah ilusi: :4352 mengisi product_name DARI
                    # description, dan :5092 memakai `sii.description AS
                    # product_name`. Kedua sisi `or` adalah field yang sama.
                    # Akibatnya faktur resmi ke pelanggan berbunyi "kaos"
                    # (dok. 52, INV-2608-0005) alih-alih "Kaos Hitam Gramasi 24s"
                    # — padahal item_id-nya ter-resolve benar (harga dan HPP
                    # terbukti benar).
                    #
                    # Ter-resolve = kita TAHU barang apa ini; nama master adalah
                    # kebenarannya. Bila TIDAK ter-resolve (jasa, barang non-
                    # katalog, teks bebas), teks user dipertahankan apa adanya —
                    # ia satu-satunya keterangan yang kita punya.
                    _desc = item["description"]
                    # Unit D: keterangan yang sengaja disunting pengguna menang atas nama master.
                    if item_uuid and not item.get("description_custom"):
                        if item_uuid not in _nama_master:
                            _nama_master[item_uuid] = await conn.fetchval(
                                """SELECT nama_produk FROM products
                                   WHERE id = $1 AND tenant_id = $2""",
                                item_uuid,
                                ctx["tenant_id"],
                            )
                        if _nama_master[item_uuid]:
                            _desc = _nama_master[item_uuid]

                    # Auto-populate batch_no/exp_date from item_batches if only batch_id provided
                    item_batch_no = item.get("batch_no")
                    item_exp_date = item.get("exp_date")
                    # Parse exp_date string (e.g. "2026-04" or "2026-04-01") to date object
                    if isinstance(item_exp_date, str):
                        try:
                            from datetime import date as _date

                            parts = item_exp_date.split("-")
                            if len(parts) == 2:  # "YYYY-MM" format
                                item_exp_date = _date(int(parts[0]), int(parts[1]), 1)
                            elif len(parts) == 3:  # "YYYY-MM-DD" format
                                item_exp_date = _date(
                                    int(parts[0]), int(parts[1]), int(parts[2])
                                )
                            else:
                                item_exp_date = None
                        except (ValueError, TypeError):
                            item_exp_date = None
                    item_batch_id = item.get("batch_id")
                    if item_batch_id and (not item_batch_no or not item_exp_date):
                        batch_info = await conn.fetchrow(
                            # PAGAR TENANT (3 Sep 2026). `batch_id` datang dari badan
                            # permintaan dan TIDAK dipasangkan dengan apa pun yang
                            # sudah diverifikasi -- beda dengan jalur fulfillment,
                            # yang memasangkannya dengan warehouse_id ber-tenant
                            # sehingga terlindung SECARA KEBETULAN.
                            #
                            # Tanpa saringan ini, nomor batch dan tanggal
                            # kedaluwarsa milik tenant lain masuk ke baris faktur
                            # penyerang. `item_batches` masih 0 baris saat ini,
                            # tapi kosong itu PENUNDAAN, bukan perlindungan.
                            "SELECT batch_number, expiry_date FROM item_batches "
                            "WHERE id = $1 AND tenant_id = $2",
                            UUID(item_batch_id)
                            if isinstance(item_batch_id, str)
                            else item_batch_id,
                            ctx["tenant_id"],
                        )
                        if batch_info:
                            if not item_batch_no:
                                item_batch_no = batch_info["batch_number"]
                            if not item_exp_date:
                                item_exp_date = batch_info["expiry_date"]

                    await conn.execute(
                        """
                        INSERT INTO sales_invoice_items (
                            invoice_id, item_id, item_code, description,
                            quantity, unit, unit_price,
                            discount_percent, discount_amount,
                            tax_code, tax_rate, tax_amount,
                            subtotal, total, line_number,
                            batch_id, batch_no, exp_date,
                            tax_code_id, dpp, dpp_harga_jual, jumlah_baris
                        ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
                    """,
                        invoice_id,
                        item_uuid,
                        item.get("item_code"),
                        _desc,
                        item["quantity"],
                        item.get("unit"),
                        item["unit_price"],
                        item.get("discount_percent", 0),
                        item["discount_amount"],
                        item.get("tax_code"),
                        item.get("tax_rate", 0),
                        item["tax_amount"],
                        item["subtotal"],
                        item["total"],
                        item["line_number"],
                        UUID(item_batch_id) if item_batch_id else None,
                        item_batch_no,
                        item_exp_date,
                        UUID(item.get("tax_code_id"))
                        if item.get("tax_code_id")
                        else None,
                        # DPP yang BENAR-BENAR dipakai menghitung PPN (sesudah alokasi
                        # diskon dokumen). Tanpa `or`-fallback: DPP 0 yang sah (baris
                        # terdiskon penuh) dulu diam-diam diganti subtotal-diskon.
                        item["dpp"],
                        # 3c: DPP harga jual DISIMPAN (faktor kode pajak bisa berubah kelak).
                        item["dpp_harga_jual"],
                        item["line_amount"] if item.get("line_amount") is not None else item.get("jumlah_baris"),  # V427
                    )
                    await batch_alokasi.tulis(conn, ctx["tenant_id"], invoice_id, item["line_number"], item_uuid, item["quantity"],
                                               item.get("unit"), body.items[item["line_number"] - 1].allocations)   # butir 9 (V515)

                logger.info(f"Invoice created: {invoice_id}, number={invoice_number}")

                # If auto_post requested, post the invoice immediately
                if body.auto_post:
                    # Import here to avoid circular import
                    from uuid import UUID as UUID_type

                    # Post the invoice (creates AR, journal, COGS)
                    post_result = await _internal_post_invoice(
                        conn,
                        ctx,
                        UUID_type(str(invoice_id)),
                        invoice_number,
                        total_amount,
                    )

                    pembayaran = None
                    status_akhir = "posted"
                    if body.bayar_tunai:
                        pembayaran = await _bayar_tunai_faktur(conn, ctx, invoice_id, body)
                        status_akhir = await conn.fetchval(
                            "SELECT status FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                            invoice_id, ctx["tenant_id"],
                        )

                    return await _simpan_idem_buat(conn, ctx, _kunci_penuh, _sidik, {
                        "success": True,
                        "message": "Faktur dibuat, diterbitkan, dan dibayar" if pembayaran else "Faktur dibuat dan diterbitkan",
                        "data": {
                            **({"pembayaran": pembayaran} if pembayaran else {}),
                            "status": status_akhir,
                            "id": str(invoice_id),
                            "invoice_number": invoice_number,
                            "total_amount": total_amount,
                            "journal_id": post_result.get("journal_id"),
                            "ar_id": post_result.get("ar_id"),
                            "cogs_journal_id": post_result.get("cogs_journal_id"),
                            "total_cogs": post_result.get("total_cogs", 0),
                            "revenue_status": post_result.get("revenue_status"),
                            "fulfillment_status": post_result.get("fulfillment_status"),
                            "warnings": post_result.get("warnings", []),
                        },
                    }, invoice_id)

                return await _simpan_idem_buat(conn, ctx, _kunci_penuh, _sidik, {
                    "success": True,
                    "message": "Faktur dibuat",
                    "data": {
                        "status": "draft",
                        "id": str(invoice_id),
                        "invoice_number": invoice_number,
                        "total_amount": float(total_amount),
                        "amount_paid": 0,
                        "customer_id": body.customer_id,
                        "customer_name": body.customer_name,
                        "invoice_date": str(body.invoice_date),
                        "due_date": str(due_date),
                        "due_date_source": due_date_source,
                        "created_at": None,
                    },
                }, invoice_id)

    except HTTPException:
        raise
    except Exception as e:
        galat_nomor = NOMOR.dari_pelanggaran_unik(e)
        if galat_nomor:
            raise galat_nomor from e
        logger.error(f"Error creating invoice: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat faktur.")


# =============================================================================
# UPDATE INVOICE (Draft only)
# =============================================================================
async def _pagar_ganti_nomor(conn, tenant_id, invoice_id, nomor_baru):
    """Tolak ganti nomor bila nomornya sudah TERSALIN ke tabel lain.

    `invoice_number` disalin (bukan di-join) ke empat tabel:
    accounts_receivable, receive_payment_allocations,
    credit_note_applications, customer_deposit_applications. Kalau salinan
    sudah ada, mengganti nomor di sales_invoices menghasilkan dua nomor untuk
    satu faktur -- dan yang salah justru ada di sisi pembukuan.

    Diukur 6 Sep 2026: NOL baris di keempat tabel yang menunjuk faktur draft,
    dan PATCH memang cuma melayani draft. Jadi pagar ini hari ini tak pernah
    menyala. Ia tetap ada karena kosong itu PENUNDAAN, bukan perlindungan --
    pelajaran yang sudah dibayar di `item_batches`.
    """
    lama = await conn.fetchval(
        "SELECT invoice_number FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
        invoice_id, tenant_id,
    )
    if lama is None or lama == nomor_baru:
        return
    salinan = await conn.fetchval(
        """
        SELECT (SELECT count(*) FROM accounts_receivable
                 WHERE tenant_id = $1 AND invoice_number = $2)
             + (SELECT count(*) FROM receive_payment_allocations
                 WHERE invoice_id = $3)
             + (SELECT count(*) FROM credit_note_applications
                 WHERE invoice_id = $3)
             + (SELECT count(*) FROM customer_deposit_applications
                 WHERE invoice_id = $3)
        """,
        tenant_id, lama, invoice_id,
    )
    if salinan:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Nomor faktur {lama!r} sudah dipakai di {salinan} catatan "
                "pembukuan (piutang/pembayaran/nota kredit/uang muka) dan "
                "tidak bisa diubah."
            ),
        )


@router.patch("/{invoice_id}", response_model=InvoiceResponse)
async def update_invoice(
    request: Request, invoice_id: UUID, body: UpdateInvoiceRequest, response: _Response = None
):
    """Update a draft invoice.

    TIDAK mem-posting. `auto_post=true` ditolak 400 — lihat catatan di
    `UpdateInvoiceRequest.auto_post`.
    """
    try:
        # Ditolak SEBELUM sentuhan DB apa pun: jawabannya tidak bergantung pada
        # keadaan faktur, dan pengguna berhak tahu segera bahwa tombolnya tidak
        # melakukan apa yang dijanjikan.
        if body.auto_post is True:
            raise HTTPException(
                status_code=400,
                detail=(
                    "auto_post tidak didukung pada PATCH — gunakan "
                    "POST /api/sales-invoices/{id}/post untuk memposting faktur."
                ),
            )

        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # AS-G8 (24 Okt 2026): SEMUA cek (ada/If-Match/nomor/status/pelanggan) kini di DALAM transaksi, sesudah idempotensi
                # (SI_UPDATE, isi = badan; badan beda = 409) dan di bawah kunci baris faktur (dulu dibaca tanpa kunci di luar transaksi).
                # If-Match dinilai SESUDAH idem: replay sah tak gagal 412 karena updated_at sudah diubah panggilan pertama.
                kp, sidik, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "SI_UPDATE", invoice_id,
                                                             lambda: body.model_dump(mode="json", exclude_unset=True), response)
                if lama is not None:
                    return lama
                # Check invoice exists and is draft
                invoice = await conn.fetchrow(
                    """
                    SELECT id, status, updated_at FROM sales_invoices
                    WHERE id = $1 AND tenant_id = $2
                    FOR UPDATE
                """,
                    invoice_id,
                    ctx["tenant_id"],
                )

                if not invoice:
                    raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

                # Optimistic concurrency (opt-in): reject a stale write (lost-update guard).
                from ..services.optimistic_concurrency import assert_if_match
                assert_if_match(request, invoice["updated_at"])

                _new_num = NOMOR.bersihkan(getattr(body, "invoice_number", None))
                if _new_num is None:
                    body.__pydantic_fields_set__.discard("invoice_number")
                else:
                    if invoice["status"] != "draft":
                        raise HTTPException(status_code=400, detail="Nomor dokumen yang sudah terbit tidak dapat diubah")
                    await NOMOR.pastikan_bebas(conn, ctx["tenant_id"], "sales_invoice", _new_num, invoice_id)
                    body.invoice_number = _new_num

                # Guard: Cannot update voided invoices
                if invoice["status"] == "void":
                    raise HTTPException(
                        status_code=400, detail="Faktur berstatus Batal tidak bisa diubah."
                    )

                # Guard: Cannot update non-draft invoices
                if invoice["status"] != "draft":
                    raise HTTPException(
                        status_code=400,
                        detail="Faktur yang sudah diterbitkan tidak bisa diubah. Hanya faktur berstatus Draf yang bisa diubah.",
                    )

                # Pelanggan WAJIB milik tenant ini (30 Sep 2026; dulu hanya format UUID) -- SEBELUM tulisan apa pun.
                if "customer_id" in body.model_fields_set and body.customer_id:
                    body.customer_id = await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], body.customer_id)

                async with conn.transaction():
                    # Hitung ulang bila BARIS atau DISKON DOKUMEN berubah. Diskon dokumen kini
                    # memengaruhi PPN tiap baris, jadi suntingan diskon-saja (tanpa `items`)
                    # WAJIB menghitung ulang dari baris tersimpan -- dulu total/pajaknya
                    # dibiarkan basi. Ongkir (dibawa dari SO) ikut di total, di luar DPP.
                    _fs = body.model_fields_set
                    _recalc = body.items is not None or bool(
                        {"discount_amount", "discount_percent", "shipping_amount",
                         "shipping_tax_code_id"} & _fs
                    )
                    if _recalc:
                        _cur = await conn.fetchrow(
                            """SELECT discount_amount, discount_percent, shipping_amount,
                                      shipping_tax_code_id
                               FROM sales_invoices WHERE id = $1""",
                            invoice_id,
                        )
                        _pct = (
                            body.discount_percent
                            if "discount_percent" in _fs and body.discount_percent is not None
                            else _cur["discount_percent"]
                        ) or 0
                        _amt = (
                            body.discount_amount
                            if "discount_amount" in _fs and body.discount_amount is not None
                            else _cur["discount_amount"]
                        ) or 0
                        if body.items is not None:
                            _src = [item.model_dump() for item in body.items]
                            # JUMLAH BARIS: kirim-ulang baris tanpa line_amount mewarisi jumlah tersimpan (qty/harga tak berubah)
                            _warisi_jb(_src, [dict(r) for r in await conn.fetch(
                                "SELECT sales_order_item_id, id, quantity, unit_price, jumlah_baris FROM sales_invoice_items "
                                "WHERE invoice_id = $1 AND jumlah_baris IS NOT NULL", invoice_id)],
                                key_item="sales_order_item_id", key_row="sales_order_item_id")
                        else:
                            _src = [
                                dict(r)
                                for r in await conn.fetch(
                                    """SELECT id, quantity, unit_price, discount_percent,
                                              discount_amount, tax_rate, tax_code_id, jumlah_baris
                                       FROM sales_invoice_items
                                       WHERE invoice_id = $1 ORDER BY line_number""",
                                    invoice_id,
                                )
                            ]
                        await attach_dpp_factors(conn, ctx["tenant_id"], _src, "tax_code_id")
                        _ship_amt = (
                            body.shipping_amount
                            if "shipping_amount" in _fs and body.shipping_amount is not None
                            else _cur["shipping_amount"]
                        ) or 0
                        _ship_code = (
                            (body.shipping_tax_code_id or None)
                            if "shipping_tax_code_id" in _fs
                            else (str(_cur["shipping_tax_code_id"]) if _cur["shipping_tax_code_id"] else None)
                        )
                        _ship = await resolve_shipping_tax(
                            conn, ctx["tenant_id"], _ship_code, _src, _ship_amt, "tax_code_id"
                        )
                        try:
                            _doc = compute_document(
                                _src,
                                doc_discount_amount=_amt,
                                doc_discount_percent=_pct,
                                shipping_amount=_ship_amt,
                                shipping_tax=_ship,
                                presisi=await UP.presisi_dari(conn, ctx["tenant_id"], "sales_invoices", invoice_id),
                            )
                        except DocumentDiscountError as _e:
                            raise HTTPException(status_code=400, detail=str(_e))
                        except LineAmountError as _e:
                            raise HTTPException(status_code=422, detail=str(_e))
                        await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], _doc["tax_amount"])
                        subtotal = _doc["gross_subtotal"]
                        invoice_discount = _doc["doc_discount"]
                        total_tax = _doc["tax_amount"]
                        total_amount = _doc["total_amount"]

                    if body.items is not None:
                        # 8a: tautan SO per baris WAJIB bertahan melewati hapus+sisip ulang,
                        # dan quantity_invoiced SO WAJIB mengikuti perubahan qty. Dulu tautan
                        # hilang -> void tak lagi mengurangi SO, baris SO macet "sudah
                        # difakturkan" (V271 bergantung pada tautan ini).
                        _old_linked = await conn.fetch(
                            """SELECT id, item_id, description, quantity, sales_order_item_id
                               FROM sales_invoice_items
                               WHERE invoice_id = $1 AND sales_order_item_id IS NOT NULL
                               ORDER BY line_number""",
                            invoice_id,
                        )
                        try:
                            _so_links, _so_deltas = _plan_so_link_edit(
                                [dict(r) for r in _old_linked],
                                [item.model_dump() for item in body.items],
                            )
                        except ValueError as _e:
                            raise HTTPException(status_code=400, detail=str(_e))

                        # Delete existing items
                        await conn.execute(
                            "DELETE FROM sales_invoice_items WHERE invoice_id = $1",
                            invoice_id,
                        )

                        for i, item in enumerate(body.items):
                            calc = _doc["items"][i]
                            calc["line_number"] = i + 1

                            item_uuid = None
                            if item.item_id:
                                try:
                                    item_uuid = UUID(item.item_id)
                                except ValueError:
                                    pass

                            # Auto-populate batch_no/exp_date from item_batches if only batch_id provided
                            item_batch_no = item.batch_no
                            item_exp_date = item.exp_date
                            # Parse exp_date string (e.g. "2026-04" or "2026-04-01") to date object
                            if isinstance(item_exp_date, str):
                                try:
                                    from datetime import date as _date

                                    parts = item_exp_date.split("-")
                                    if len(parts) == 2:
                                        item_exp_date = _date(
                                            int(parts[0]), int(parts[1]), 1
                                        )
                                    elif len(parts) == 3:
                                        item_exp_date = _date(
                                            int(parts[0]), int(parts[1]), int(parts[2])
                                        )
                                    else:
                                        item_exp_date = None
                                except (ValueError, TypeError):
                                    item_exp_date = None
                            item_batch_id = item.batch_id
                            if item_batch_id and (not item_batch_no or not item_exp_date):
                                batch_info = await conn.fetchrow(
                                    # PAGAR TENANT (3 Sep 2026). `batch_id` datang dari badan
                                    # permintaan dan TIDAK dipasangkan dengan apa pun yang
                                    # sudah diverifikasi -- beda dengan jalur fulfillment,
                                    # yang memasangkannya dengan warehouse_id ber-tenant
                                    # sehingga terlindung SECARA KEBETULAN.
                                    #
                                    # Tanpa saringan ini, nomor batch dan tanggal
                                    # kedaluwarsa milik tenant lain masuk ke baris faktur
                                    # penyerang. `item_batches` masih 0 baris saat ini,
                                    # tapi kosong itu PENUNDAAN, bukan perlindungan.
                                    "SELECT batch_number, expiry_date FROM item_batches "
                                    "WHERE id = $1 AND tenant_id = $2",
                                    UUID(item_batch_id)
                                    if isinstance(item_batch_id, str)
                                    else item_batch_id,
                                    ctx["tenant_id"],
                                )
                                if batch_info:
                                    if not item_batch_no:
                                        item_batch_no = batch_info["batch_number"]
                                    if not item_exp_date:
                                        item_exp_date = batch_info["expiry_date"]

                            await conn.execute(
                                """
                                INSERT INTO sales_invoice_items (
                                    invoice_id, item_id, item_code, description,
                                    quantity, unit, unit_price,
                                    discount_percent, discount_amount,
                                    tax_code, tax_rate, tax_amount,
                                    subtotal, total, line_number,
                                    batch_id, batch_no, exp_date,
                                    tax_code_id, dpp, sales_order_item_id, dpp_harga_jual, jumlah_baris
                                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23)
                            """,
                                invoice_id,
                                item_uuid,
                                item.item_code,
                                item.description,
                                item.quantity,
                                item.unit,
                                item.unit_price,
                                item.discount_percent,
                                calc["discount_amount"],
                                item.tax_code,
                                item.tax_rate,
                                calc["tax_amount"],
                                calc["subtotal"],
                                calc["total"],
                                calc["line_number"],
                                UUID(item_batch_id) if item_batch_id else None,
                                item_batch_no,
                                item_exp_date,
                                UUID(str(item.tax_code_id))
                                if getattr(item, "tax_code_id", None)
                                else None,
                                calc["dpp"],
                                UUID(_so_links[i]) if _so_links[i] else None,
                                calc["dpp_harga_jual"],
                                calc["line_amount"] if calc.get("line_amount") is not None else calc.get("jumlah_baris"),  # V427
                            )
                            await batch_alokasi.tulis(conn, ctx["tenant_id"], invoice_id, calc["line_number"], item_uuid, item.quantity,
                                                       item.unit, item.allocations)   # butir 9 (V515)

                        await _apply_so_invoiced_deltas(conn, _so_deltas)

                    elif _recalc:
                        # Suntingan diskon-saja: baris tetap, DPP/PPN tiap baris dihitung ulang.
                        for _ln in _doc["items"]:
                            await conn.execute(
                                """UPDATE sales_invoice_items
                                   SET subtotal = $2, discount_amount = $3, dpp = $4,
                                       tax_amount = $5, total = $6, dpp_harga_jual = $7
                                   WHERE id = $1""",
                                _ln["id"],
                                _ln["subtotal"],
                                _ln["discount_amount"],
                                _ln["dpp"],
                                _ln["tax_amount"],
                                _ln["total"],
                                _ln["dpp_harga_jual"],
                            )

                    if _recalc:
                        await conn.execute(
                            """
                            UPDATE sales_invoices
                            SET subtotal = $2, discount_percent = $3, discount_amount = $4,
                                tax_amount = $5, total_amount = $6,
                                shipping_amount = $7, shipping_tax_code_id = $8,
                                shipping_tax_rate = $9, shipping_tax_amount = $10, shipping_dpp = $11
                            WHERE id = $1
                        """,
                            invoice_id,
                            subtotal,
                            _pct,
                            invoice_discount,
                            total_tax,
                            total_amount,
                            _doc["shipping_amount"],
                            UUID(_ship_code) if _ship_code else None,
                            _doc["shipping_tax_rate"],
                            _doc["shipping_tax_amount"],
                            _doc["shipping_dpp"],
                        )

                    # Update other fields
                    # `auto_post` BUKAN kolom sales_invoices; ia hanya sinyal niat dari FE.
                    # Tanpa dikecualikan di sini, ia ikut masuk pembangun UPDATE
                    # dinamis dan menghasilkan 500 (kolom tak ada) untuk
                    # auto_post=false -- terungkap oleh gerbang T222 butir (3).
                    # discount_amount/discount_percent ditulis HANYA oleh blok hitung-ulang
                    # di atas. Dulu nilai mentah badan permintaan menimpa hasil hitungan
                    # SESUDAHNYA (mis. percent=3 + amount=0 -> total berdiskon tapi
                    # discount_amount tersimpan 0).
                    update_data = body.model_dump(
                        exclude_unset=True,
                        exclude={"items", "auto_post", "discount_amount", "discount_percent",
                                 "shipping_amount", "shipping_tax_code_id"},
                    )

                    # Ganti nomor faktur: pagar salinan SEBELUM menulis.
                    if "invoice_number" in update_data:
                        await _pagar_ganti_nomor(
                            conn, ctx["tenant_id"], invoice_id,
                            update_data["invoice_number"],
                        )

                    if update_data:
                        updates = []
                        params = []
                        param_idx = 1

                        for field, value in update_data.items():
                            if field == "customer_id" and value:
                                updates.append(f"{field} = ${param_idx}::uuid")
                            else:
                                updates.append(f"{field} = ${param_idx}")
                            params.append(value)
                            param_idx += 1

                        if updates:
                            updates.append("updated_at = NOW()")
                            params.extend([invoice_id, ctx["tenant_id"]])
                            query = f"""
                                UPDATE sales_invoices
                                SET {', '.join(updates)}
                                WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
                            """
                            try:
                                await conn.execute(query, *params)
                            except asyncpg.UniqueViolationError as e:
                                # uq_sales_invoices_tenant_number. Tanpa tangkapan
                                # ini, nomor kembar keluar sebagai 500 -- galat
                                # basis data mentah untuk kesalahan yang sepenuhnya
                                # bisa dijelaskan ke pengguna.
                                if "uq_sales_invoices_tenant_number" not in str(e):
                                    raise
                                raise HTTPException(
                                    status_code=409,
                                    detail=(
                                        "Nomor faktur "
                                        f"{update_data.get('invoice_number')!r} sudah "
                                        "dipakai faktur lain di tenant ini."
                                    ),
                                ) from e

                    logger.info(f"Invoice updated: {invoice_id}")

                    # Fetch updated invoice for response
                    updated = await conn.fetchrow(
                        "SELECT id, invoice_number, total_amount, amount_paid, status, invoice_date, due_date, customer_id, customer_name, created_at FROM sales_invoices WHERE id = $1",
                        invoice_id,
                    )
                    resp = {
                        "success": True,
                        "message": "Faktur diperbarui",
                        "data": {
                            "id": str(updated["id"]),
                            "invoice_number": updated["invoice_number"],
                            "total_amount": float(updated["total_amount"] or 0),
                            "amount_paid": float(updated["amount_paid"] or 0),
                            "status": updated["status"] or "draft",
                            "invoice_date": str(updated["invoice_date"])
                            if updated["invoice_date"]
                            else None,
                            "due_date": str(updated["due_date"])
                            if updated["due_date"]
                            else None,
                            "customer_id": str(updated["customer_id"])
                            if updated["customer_id"]
                            else None,
                            "customer_name": updated["customer_name"],
                            "created_at": str(updated["created_at"])
                            if updated["created_at"]
                            else None,
                        },
                    }
                    return (await idem_buat.simpan(conn, ctx, kp, sidik, "SI_UPDATE", resp, invoice_id)) if kp else resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memperbarui faktur.")


# =============================================================================
# POST INVOICE (Create AR + Journal Entry + COGS)
# =============================================================================
async def terbitkan_faktur(conn, ctx, invoice_id, invoice_number, total_amount, invoice_date,
                          apply_deposits: bool = True, skip_deposit_ids=()) -> dict:
    """SATU jalur terbit (27 Sep 2026): cek periode (Law 5) -> _internal_post_invoice (jurnal billing/COGS/pendapatan)
    -> uang muka SO diterapkan (Unit 6) — di transaksi PEMANGGIL (Law 23). Dipakai POST /{id}/post DAN
    to-invoice {post:true} (+ pratinjaunya), supaya "terbitkan" tak punya dua definisi."""
    await check_period_is_open(conn, ctx["tenant_id"], invoice_date)
    post_result = await _internal_post_invoice(conn, ctx, invoice_id, invoice_number, total_amount)
    post_result["deposit_applications"] = (
        await _auto_apply_so_deposits(conn, ctx, invoice_id, invoice_date, skip_deposit_ids or ())
        if apply_deposits else []
    )
    return post_result


SI_BUKAN_DRAF = "Hanya faktur berstatus Draf yang bisa diterbitkan."


def penjaga_terbit_faktur(invoice) -> None:
    """Penjaga status POST /{id}/post (penulis DAN aksi_tersedia `terbit` detail SI; teks = blok SI_BUKAN_DRAF rencana_terbit_ro)."""
    if invoice["status"] != "draft":
        raise HTTPException(status_code=400, detail=SI_BUKAN_DRAF)


@router.post("/{invoice_id}/post", response_model=InvoiceResponse)
async def post_invoice(
    request: Request, invoice_id: UUID, body: PostInvoiceRequest = None, response: _Response = None
):
    """
    Post invoice to accounting (creates AR, journal entry).
    3-Event Revenue Recognition (PSAK 72):
    - Billing journal credits Unearned Revenue
    - Revenue recognized based on fulfillment path
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        # Fase C1.1: fail-loud if any tenant lacks required role mapping.
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                # AS-G8: idempotensi (SI_POST; isi = badan opsional) SEBELUM pra-cek -- posting ulang dgn kunci sama = respons asli,
                # bukan "Hanya faktur berstatus Draf". Pra-cek (isi & teks lama) kini di dalam transaksi; kunci domain tetap di terbitkan_faktur.
                kp, sidik, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "SI_POST", invoice_id,
                                                             lambda: body.model_dump(mode="json") if body else {}, response)
                if lama is not None:
                    return lama
                # Check invoice exists and is draft
                invoice = await conn.fetchrow(
                    """
                    SELECT id, invoice_number, customer_id, customer_name, total_amount,
                           invoice_date, due_date, status, warehouse_id
                    FROM sales_invoices
                    WHERE id = $1 AND tenant_id = $2
                """,
                    invoice_id,
                    ctx["tenant_id"],
                )

                if not invoice:
                    raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

                penjaga_terbit_faktur(invoice)

                post_result = await terbitkan_faktur(
                    conn, ctx, invoice_id, invoice["invoice_number"], invoice["total_amount"],
                    invoice["invoice_date"],
                    apply_deposits=(body is None or body.apply_deposits),
                    skip_deposit_ids=(body.skip_deposit_ids if body else ()),
                )
                deposit_applications = post_result["deposit_applications"]

                logger.info(
                    f"Invoice posted: {invoice_id}, AR: {post_result.get('ar_id')}"
                )

                resp = {
                    "success": True,
                    "message": "Faktur diterbitkan",
                    "data": {
                        "id": str(invoice_id),
                        "ar_id": post_result.get("ar_id"),
                        "journal_id": post_result.get("journal_id"),
                        "journal_number": post_result.get("journal_number"),
                        "fulfillment_status": post_result.get("fulfillment_status"),
                        "revenue_status": post_result.get("revenue_status"),
                        "warnings": post_result.get("warnings", []),
                        "deposit_applications": deposit_applications,
                    },
                }
                return (await idem_buat.simpan(conn, ctx, kp, sidik, "SI_POST", resp, invoice_id)) if kp else resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error posting invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memposting faktur.")


# =============================================================================
# RECORD PAYMENT
# =============================================================================
@router.post("/{invoice_id}/payments", response_model=InvoiceResponse)
async def record_payment(
    request: Request, invoice_id: UUID, body: InvoicePaymentCreate
):
    """
    Record payment for a sales invoice (pembayaran cepat: daftar faktur + halaman CW faktur).

    29 Sep 2026 (putusan pemilik, opsi A): pemeriksaan jalur ini TETAP miliknya (lock INVOICE_PAYMENT,
    kunci idempotensi + amplop respons lama, status faktur posted/partial/overdue, kelebihan bayar DITOLAK,
    rekening wajib baris bank_accounts), tetapi PENCATATAN lewat receive_payments.buat_penerimaan -- inti
    yang SAMA dengan POST /receive-payments (5 artefak ARAP Rule 1 + cermin bank). Dulu jalur ini punya
    INSERT receive_payments/jurnal/bank_transactions sendiri + CTE sisa sendiri (kaos INV-2609-0005:
    sisa lama -475.000 vs compute_ar_outstanding 1.825.000 -> pembayaran sah ditolak). Kini sisa =
    compute_ar_outstanding (Law 1/16/29). Teks jurnal/mutasi bank mengikuti format inti (disetujui pemilik).
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        # Fase C1.1: fail-loud if any tenant lacks required role mapping
        # (payment shortcut posts AR settlement journal).
        await _ensure_role_preconditions(pool, ctx["tenant_id"])

        async with pool.acquire() as conn:
            async with conn.transaction():
                await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")  # nosec B608

                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"INVOICE_PAYMENT:{str(invoice_id)}",
                )

                # Law 14: Idempotency check
                idem_key = get_idempotency_key(
                    # nominal bulat ditulis PERSIS seperti dulu (1165500, bukan 1165500.0)
                    # supaya kunci idempotensi tak berubah untuk pembayaran bulat.
                    request, f"INVOICE_PAYMENT:{invoice_id}:{int(body.amount) if body.amount == body.amount.to_integral_value() else body.amount}"
                )
                existing_idem = await conn.fetchrow(
                    "SELECT result FROM idempotency_keys WHERE tenant_id = $1 AND key = $2 AND expires_at > NOW()",
                    ctx["tenant_id"],
                    idem_key,
                )
                if existing_idem and existing_idem["result"]:
                    import json as json_mod

                    _lama = json_mod.loads(existing_idem["result"])
                    # dokumen penerimaan hasilnya sudah dihapus/dibatalkan -> bukan replay (id hantu); proses baru
                    from ..utils.idempotency import sumber_basi
                    if not await sumber_basi(conn, ctx["tenant_id"], idem_key, "RECEIVE_PAYMENT", _lama,
                                             None, not request.headers.get("X-Idempotency-Key")):
                        return _lama

                # Lock domain per-pelanggan yang SAMA dengan POST /receive-payments, DIAMBIL SEBELUM
                # FOR UPDATE faktur: create memegang domain lalu mengunci baris faktur -> urutan sama,
                # tak ada tunggu-silang (deadlock) antara dua penerimaan pelanggan yang sama.
                _pelanggan = await conn.fetchval(
                    "SELECT customer_id FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                    invoice_id, ctx["tenant_id"],
                )
                if _pelanggan:
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtext($1))",
                        f"RECEIVE_PAYMENT_CREATE:{ctx['tenant_id']}:{_pelanggan}",
                    )

                # Fetch invoice (FOR UPDATE)
                invoice = await conn.fetchrow(
                    """
                    SELECT id, invoice_number, customer_id, customer_name,
                           status, total_amount, amount_paid, ar_id
                    FROM sales_invoices
                    WHERE id = $1 AND tenant_id = $2
                    FOR UPDATE
                """,
                    invoice_id,
                    ctx["tenant_id"],
                )

                if not invoice:
                    raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
                if invoice["status"] not in ("posted", "partial", "overdue"):
                    raise HTTPException(
                        status_code=400,
                        detail="Terbitkan faktur dulu sebelum mencatat pembayaran.",
                    )

                # Law 16/29: sisa = compute_ar_outstanding, lewat helper yang SAMA dengan validator
                # inti create (dulu CTE sendiri yang bisa berbeda dari kanon).
                from .receive_payments import get_invoice_remaining_from_journal
                journal_remaining = await get_invoice_remaining_from_journal(conn, ctx["tenant_id"], invoice_id)

                # 6b: Decimal -- int() memotong sen, sisa ,75 tak pernah bisa dibayar.
                remaining = Decimal(str(journal_remaining or 0))
                if body.amount > remaining:
                    raise HTTPException(
                        status_code=400,
                        detail=f"Jumlah bayar melebihi sisa tagihan {tg.rp(remaining)}.",
                    )

                # --- Resolve bank account ---
                # Frontend sends account_id (CoA UUID). May also send bank_account_id.
                # bank_accounts schema: id (UUID PK), coa_id (UUID FK to CoA), account_name (varchar)
                account_uuid = UUID(body.account_id)
                bank_account_uuid = None
                bank_account_name = ""
                bank_coa_id = account_uuid  # fallback: treat as CoA directly

                if body.bank_account_id:
                    bank_row = await conn.fetchrow(
                        "SELECT id, coa_id, account_name FROM bank_accounts WHERE id = $1 AND tenant_id = $2",
                        UUID(body.bank_account_id),
                        ctx["tenant_id"],
                    )
                    if bank_row:
                        bank_account_uuid = bank_row["id"]
                        bank_account_name = bank_row["account_name"]
                        bank_coa_id = bank_row["coa_id"]
                else:
                    # Try: account_id is coa_id → reverse lookup bank_account
                    bank_row = await conn.fetchrow(
                        "SELECT id, coa_id, account_name FROM bank_accounts WHERE coa_id = $1 AND tenant_id = $2",
                        account_uuid,
                        ctx["tenant_id"],
                    )
                    if bank_row:
                        bank_account_uuid = bank_row["id"]
                        bank_account_name = bank_row["account_name"]
                        bank_coa_id = bank_row["coa_id"]
                    else:
                        # Try: account_id IS a bank_accounts.id
                        bank_row = await conn.fetchrow(
                            "SELECT id, coa_id, account_name FROM bank_accounts WHERE id = $1 AND tenant_id = $2",
                            account_uuid,
                            ctx["tenant_id"],
                        )
                        if bank_row:
                            bank_account_uuid = bank_row["id"]
                            bank_account_name = bank_row["account_name"]
                            bank_coa_id = bank_row["coa_id"]

                if not bank_account_uuid:
                    raise HTTPException(
                        status_code=400,
                        detail="Rekening untuk akun yang dipilih tidak ditemukan.",
                    )

                # === PENCATATAN = inti create yang SAMA dengan POST /receive-payments ===
                # (receive_payments + alokasi + jurnal DRAFT->POSTED + cermin bank + cache faktur).
                from .receive_payments import buat_penerimaan
                from ..schemas.receive_payments import CreateReceivePaymentRequest
                if not invoice["customer_id"]:
                    raise HTTPException(status_code=400, detail="Faktur belum punya pelanggan.")
                # kosakata lama (transfer/check/other) = "turunkan dari jenis akun" (#29) -> None di inti
                metode_klien = body.payment_method if body.payment_method in ("cash", "bank_transfer", "e_wallet") else None
                pay_amount = body.amount
                inti = await buat_penerimaan(conn, ctx, CreateReceivePaymentRequest(
                    customer_id=str(invoice["customer_id"]),
                    customer_name=invoice["customer_name"],
                    payment_date=body.payment_date,
                    payment_method=metode_klien,
                    bank_account_id=str(bank_account_uuid),
                    bank_account_name=bank_account_name or None,
                    total_amount=pay_amount,
                    allocations=[{"invoice_id": str(invoice_id), "amount_applied": pay_amount}],
                    reference_number=body.reference,
                    notes=body.notes,
                    save_as_draft=False,
                ))
                rp_id = UUID(inti["data"]["id"])
                rp_row = await conn.fetchrow(
                    "SELECT journal_id, journal_number, payment_number, payment_method FROM receive_payments WHERE id = $1 AND tenant_id = $2",
                    rp_id, ctx["tenant_id"],
                )
                journal_id, journal_number = rp_row["journal_id"], rp_row["journal_number"]
                payment_number, pm = rp_row["payment_number"], rp_row["payment_method"]

                # Law 14: Store idempotency
                import json as json_mod

                result_payload = {
                    "success": True,
                    "message": "Pembayaran dicatat",
                    "created_payment_id": str(rp_id),
                    "data": {
                        "status": "posted",
                        "id": str(rp_id),
                        "invoice_id": str(invoice_id),
                        "amount": pay_amount,
                        "journal_id": str(journal_id),
                        "journal_number": journal_number,
                        "payment_number": payment_number,
                        "payment_method": pm,  # nilai TERSIMPAN
                    },
                }
                await conn.execute(
                    """INSERT INTO idempotency_keys (key, tenant_id, source_type, result, result_status, expires_at)
                    VALUES ($1, $2, 'RECEIVE_PAYMENT', $3, 'SUCCESS', NOW() + interval '24 hours')
                    ON CONFLICT (tenant_id, key) DO NOTHING""",
                    idem_key,
                    ctx["tenant_id"],
                    json_mod.dumps(result_payload, default=str),
                )

                logger.info(
                    f"Payment recorded via receive_payments: {rp_id} for invoice {invoice_id}, journal={journal_id}"
                )
                return result_payload

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error recording payment for {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mencatat pembayaran.")


# =============================================================================
# VOID INVOICE
# =============================================================================
# Status periode untuk pesan pengguna (CLOSED/LOCKED dulu tampil apa adanya: "yang sudah closed").
_STATUS_PERIODE = {"CLOSED": "ditutup", "LOCKED": "dikunci"}


async def _rencana_void_faktur(conn, ctx: dict, invoice_id: UUID) -> dict:
    """Pemeriksaan void (dipakai /void DAN /void/preview) — SEMUA penghalang dikumpulkan. Nol tulisan.
    Blok = {code, message, status, detail}: /void menaikkan blok PERTAMA dengan status+detail LAMA apa adanya."""
    blocks, notes = [], []
    # Get full invoice data including COGS info
    invoice = await conn.fetchrow(
        """
        SELECT id, invoice_number, customer_id, customer_name, total_amount, invoice_date,
               status, ar_id, journal_id, cogs_journal_id, total_cogs
        FROM sales_invoices
        WHERE id = $1 AND tenant_id = $2
    """,
        invoice_id,
        ctx["tenant_id"],
    )

    if not invoice:
        raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

    if invoice["status"] == "void":
        d = f"Faktur {invoice['invoice_number']} sudah dibatalkan."
        blocks.append({"code": "VOID_ALREADY_VOID", "message": d, "status": 400, "detail": d})
        return {"invoice": invoice, "blocks": blocks, "notes": notes, "fulfillments": [],
                "active_deposit_apps": [], "today": None, "payments": [], "credit_notes": []}

    # Pure Ledger: check if invoice has journal-based payments (Law 16)
    journal_paid = await conn.fetchval(
        """
        SELECT
            COALESCE((SELECT SUM(rpa.amount_applied)
                FROM receive_payment_allocations rpa
                JOIN receive_payments rp ON rp.id = rpa.payment_id
                WHERE rpa.invoice_id = $1 AND rpa.tenant_id = $2
                  AND rpa.status = 'active'  -- V299: a DILEPAS allocation no longer settles
                  AND rp.status = 'posted' AND rp.journal_id IS NOT NULL), 0)
            + COALESCE((SELECT SUM(sip_jl.credit)
                FROM sales_invoice_payments sip
                JOIN journal_entries sip_je ON sip_je.id = sip.journal_id
                JOIN journal_lines sip_jl ON sip_jl.journal_id = sip_je.id
                JOIN chart_of_accounts sip_coa ON sip_coa.id = sip_jl.account_id
                WHERE sip.invoice_id = $1 AND sip_je.status = 'POSTED'
                  AND sip_coa.account_type = 'RECEIVABLE'), 0)
            + COALESCE((SELECT SUM(jl5.credit)
                FROM journal_lines jl5
                JOIN journal_entries je5 ON je5.id = jl5.journal_id
                JOIN chart_of_accounts coa5 ON coa5.id = jl5.account_id
                WHERE je5.source_type = 'PAYMENT_RECEIVED'
                  AND je5.tenant_id = $2 AND je5.status = 'POSTED'
                  AND coa5.account_type = 'RECEIVABLE'
                  AND je5.description LIKE '%%' || (SELECT invoice_number FROM sales_invoices WHERE id = $1) || '%%'
                  AND NOT EXISTS(
                      SELECT 1 FROM receive_payment_allocations rpa5
                      WHERE rpa5.payment_id = je5.source_id AND rpa5.tenant_id = $2
                  )), 0)
    """,
        invoice_id,
        ctx["tenant_id"],
    )
    if (journal_paid or 0) > 0:
        # Sebut pembayarannya. "Refund first" dulu menyesatkan: tak ada jalan refund
        # yang membuka faktur; fitur lepas-pembayaran belum ada (menunggu pemilik).
        bayar = await conn.fetch(
            """SELECT DISTINCT rp.payment_number
               FROM receive_payment_allocations rpa
               JOIN receive_payments rp ON rp.id = rpa.payment_id
               WHERE rpa.invoice_id = $1 AND rpa.tenant_id = $2 AND rpa.status = 'active'
                 AND rp.status = 'posted' AND rp.journal_id IS NOT NULL
               ORDER BY rp.payment_number""",
            invoice_id,
            ctx["tenant_id"],
        )
        nomor = ", ".join(r["payment_number"] for r in bayar if r["payment_number"])
        d = (f"Faktur {invoice['invoice_number']} sudah menerima pembayaran"
             + (f" ({nomor})" if nomor else "")
             + ". Lepas pembayaran itu dulu (Lepas Pembayaran), lalu batalkan fakturnya.")
        blocks.append({"code": "VOID_HAS_PAYMENTS", "message": d, "status": 400, "detail": d,
                       "payments": [r["payment_number"] for r in bayar if r["payment_number"]]})

    # Unit B (14 Sep 2026): nota kredit yang terkait (original_invoice_id) mengkredit piutang faktur ini.
    # Membatalkan faktur akan membuat kredit itu tak teratribusi lagi tanpa suara -> tolak.
    cn_terkait = await conn.fetch(
        """SELECT credit_note_number FROM credit_notes
           WHERE tenant_id = $1 AND original_invoice_id = $2 AND status NOT IN ('draft', 'void')
           ORDER BY credit_note_number""",
        ctx["tenant_id"],
        invoice_id,
    )
    if cn_terkait:
        d = (f"Faktur {invoice['invoice_number']} punya nota kredit terkait ("
             + ", ".join(r["credit_note_number"] for r in cn_terkait)
             + "). Faktur yang punya nota kredit tidak bisa dibatalkan.")
        blocks.append({"code": "VOID_HAS_CREDIT_NOTES", "message": d, "status": 400, "detail": d,
                       "credit_notes": [r["credit_note_number"] for r in cn_terkait]})

    # ============================================================
    # FIX_P3_BRIDGE 2026-06-16: void-cascade guard for applied deposits
    # ------------------------------------------------------------
    # An applied customer deposit (Dr Uang Muka / Cr Piutang) settles
    # this invoice's AR. Voiding the invoice while that application is
    # still ACTIVE (non-reversed) would strand the application against a
    # gone obligation (symmetric-state lesson #23). Block the void and
    # point the user at the P1 un-apply remediation. Reversed
    # applications (status='reversed') do NOT block.
    active_deposit_apps = await conn.fetch(
        """
        SELECT cda.id AS application_id,
               cda.deposit_id,
               cda.amount_applied,
               cd.deposit_number
        FROM customer_deposit_applications cda
        LEFT JOIN customer_deposits cd ON cd.id = cda.deposit_id
        WHERE cda.invoice_id = $1
          AND cda.tenant_id = $2
          AND cda.status = 'active'
          AND cda.reversed_by_id IS NULL
        ORDER BY cda.created_at
        """,
        invoice_id,
        ctx["tenant_id"],
    )
    # Unit 6: void MEMBATALKAN penerapan uang muka yang masih aktif (termasuk yang
    # diterapkan otomatis saat posting), di transaksi void di bawah, lewat logika
    # un-apply YANG SAMA dengan /reverse. Dulu (FIX_P3_BRIDGE) void DITOLAK sampai
    # pengguna un-apply manual; kini keadaan tetap simetris tanpa jalan buntu:
    # deposit kembali tersedia, piutang faktur ikut dibalik oleh void.

    # ============================================================
    # Fulfillment pre-checks (3-Event Revenue Recognition)
    # ============================================================
    fulfillments = await conn.fetch(
        """
        SELECT id, fulfillment_number, fulfillment_date, journal_id, revenue_journal_id, status
        FROM invoice_fulfillments
        WHERE invoice_id = $1 AND tenant_id = $2 AND status = 'posted'
        ORDER BY created_at DESC
    """,
        invoice_id,
        ctx["tenant_id"],
    )

    # Pre-check: ALL fulfillment periods must be open
    for f in fulfillments:
        f_period = await conn.fetchrow(
            "SELECT id, period_name, status FROM fiscal_periods WHERE tenant_id=$1 AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1",
            ctx["tenant_id"],
            f["fulfillment_date"],
        )
        if f_period and f_period["status"] in ("CLOSED", "LOCKED"):
            d = {
                    "message": f"Pengiriman {f['fulfillment_number']} ada di periode {f_period['period_name']} yang sudah {_STATUS_PERIODE.get(f_period['status'], 'ditutup')}",
                    "suggestion": "credit_note",
                    "action_url": f"/api/credit-notes/from-invoice/{invoice_id}",
                    "prefill": {
                        "customer_id": str(invoice.get("customer_id", "")),
                        "customer_name": invoice.get("customer_name", ""),
                        "invoice_id": str(invoice_id),
                        "invoice_number": invoice.get("invoice_number", ""),
                    },
                }
            blocks.append({"code": "VOID_FULFILLMENT_PERIOD_CLOSED", "message": d["message"], "status": 409, "detail": d})
            break  # seperti dulu: satu penghalang per jenis (Surat Jalan terbaru lebih dulu)

    # Check billing period (with CN suggestion if closed)
    today = await tanggal_dokumen(conn, ctx["tenant_id"])  # t10-tanggal-bisnis

    billing_period = await conn.fetchrow(
        "SELECT id, period_name, status FROM fiscal_periods WHERE tenant_id=$1 AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1",
        ctx["tenant_id"],
        invoice["invoice_date"],
    )
    if billing_period and billing_period["status"] in ("CLOSED", "LOCKED"):
        d = {
                "message": f"Faktur {invoice['invoice_number']} ada di periode {billing_period['period_name']} yang sudah {_STATUS_PERIODE.get(billing_period['status'], 'ditutup')}",
                "suggestion": "credit_note",
                "action_url": f"/api/credit-notes/from-invoice/{invoice_id}",
                "prefill": {
                    "customer_id": str(invoice.get("customer_id", "")),
                    "customer_name": invoice.get("customer_name", ""),
                    "invoice_id": str(invoice_id),
                    "invoice_number": invoice.get("invoice_number", ""),
                },
            }
        blocks.append({"code": "VOID_INVOICE_PERIOD_CLOSED", "message": d["message"], "status": 409, "detail": d})
    # Still check void date period
    try:
        await check_period_is_open(conn, ctx["tenant_id"], today)
    except HTTPException as e:
        blocks.append({"code": "VOID_PERIOD_CLOSED", "message": str(e.detail), "status": e.status_code, "detail": e.detail})

    if active_deposit_apps:
        from ..services.deposit_jenis import frasa_daftar, label_deposit_banyak  # PELUNASAN-TEKS
        _lb = await label_deposit_banyak(conn, ctx["tenant_id"], [a["deposit_id"] for a in active_deposit_apps])
        _unik = sorted({(a["deposit_number"] or "-", _lb.get(a["deposit_id"], "Uang muka")) for a in active_deposit_apps})
        notes.append({"code": "VOID_DEPOSITS_RELEASED",
                      "message": frasa_daftar([f"{lb} {no}" for no, lb in _unik])
                                 + " dilepas dari faktur ini dan kembali jadi saldo pelanggan."})
    if fulfillments:
        notes.append({"code": "VOID_FULFILLMENTS_VOIDED",
                      "message": "Surat Jalan " + ", ".join(f["fulfillment_number"] or "-" for f in fulfillments)
                                 + " ikut dibatalkan; barang kembali ke stok."})
    return {"invoice": invoice, "blocks": blocks, "notes": notes, "fulfillments": fulfillments,
            "active_deposit_apps": active_deposit_apps, "today": today}


async def _tulis_void_faktur(conn, ctx: dict, invoice_id: UUID, r: dict, body) -> dict:
    """Tulisan void (isi transaksi LAMA, tanpa perubahan): pemanggil memegang transaksi + kunci INVOICE_VOID dan
    rencana tanpa blok. Dipakai /void (commit) dan /void/preview (savepoint, lalu rollback)."""
    import uuid

    invoice, fulfillments, active_deposit_apps, today = r["invoice"], r["fulfillments"], r["active_deposit_apps"], r["today"]
    if active_deposit_apps:
        from .customer_deposits import reverse_deposit_application_core
        for _a in active_deposit_apps:
            await reverse_deposit_application_core(
                conn, ctx, _a["deposit_id"], _a["application_id"]
            )

    # R1 irisan 1: alokasi SJ-so (tanpa faktur) ke faktur ini dilepas; SJ-so KEMBALI 'belum ditagih', TIDAK ikut void.
    from ..services import sj_so as _sj_so
    await _sj_so.balik_alokasi_faktur(conn, ctx, invoice_id, today, body.reason)

    year_month_str = today.strftime("%y%m")
    reversal_journal_id = None
    cogs_reversal_journal_id = None
    last_cogs_rev_id = None

    # ============================================================
    # 0. VOID FULFILLMENTS (reverse chronological)
    # 3-Event Revenue Recognition cascade
    # ============================================================
    for f in fulfillments:
        # 0a. Reverse revenue journal (if exists)
        if f["revenue_journal_id"]:
            rev_rev_id = uuid.uuid4()
            rev_trace = str(uuid.uuid4())
            # Self-healing canonical generator (V176): emits REV, bumps REV counter.
            rev_number = await conn.fetchval(
                "SELECT get_next_journal_number($1, $2, $3)",
                ctx["tenant_id"],
                "REV",
                today,
            )

            orig_rev = await conn.fetchrow(
                "SELECT total_debit, description FROM journal_entries WHERE id=$1",
                f["revenue_journal_id"],
            )
            rev_amount = orig_rev["total_debit"] if orig_rev else 0

            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, tenant_id, journal_number, journal_date,
                    description, source_type, source_id, trace_id,
                    total_debit, total_credit,
                    status, created_by, reversal_of_id, reversal_reason
                ) VALUES ($1,$2,$3,$4,$5,'INVOICE_REVENUE_REVERSAL',$6,$7,$8,$8,'DRAFT',$9,$10,$11)
            """,
                rev_rev_id,
                ctx["tenant_id"],
                rev_number,
                today,
                f"VOID Revenue: {invoice['invoice_number']}",
                invoice_id,
                rev_trace,
                rev_amount,
                ctx["user_id"],
                f["revenue_journal_id"],
                body.reason,
            )
            # Reverse lines: flip debit/credit
            orig_lines = await conn.fetch(
                "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id=$1 ORDER BY line_number",
                f["revenue_journal_id"],
            )
            for ln_num, ol in enumerate(orig_lines, 1):
                await conn.execute(
                    "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                    uuid.uuid4(),
                    rev_rev_id,
                    ln_num,
                    ol["account_id"],
                    ol["credit"],
                    ol["debit"],
                    f"VOID: {ol['memo']}",
                )
            await conn.execute(
                "UPDATE journal_entries SET status='POSTED' WHERE id=$1",
                rev_rev_id,
            )
            await conn.execute(
                "UPDATE journal_entries SET reversed_by_id=$2, reversed_at=NOW() WHERE id=$1",
                f["revenue_journal_id"],
                rev_rev_id,
            )

        # 0b. Reverse COGS journal (if exists)
        if f["journal_id"]:
            last_cogs_rev_id = uuid.uuid4()
            cogs_trace = str(uuid.uuid4())
            # Self-healing canonical generator (V176): emits COGS-REV, bumps COGS-REV counter.
            cogs_rev_number_f = await conn.fetchval(
                "SELECT get_next_journal_number($1, $2, $3)",
                ctx["tenant_id"],
                "COGS-REV",
                today,
            )
            orig_cogs = await conn.fetchrow(
                "SELECT total_debit FROM journal_entries WHERE id=$1",
                f["journal_id"],
            )
            cogs_amount = orig_cogs["total_debit"] if orig_cogs else 0

            await conn.execute(
                """
                INSERT INTO journal_entries (
                    id, tenant_id, journal_number, journal_date,
                    description, source_type, source_id, trace_id,
                    total_debit, total_credit,
                    status, created_by, reversal_of_id, reversal_reason
                ) VALUES ($1,$2,$3,$4,$5,'INVOICE_FULFILLMENT_REVERSAL',$6,$7,$8,$8,'DRAFT',$9,$10,$11)
            """,
                last_cogs_rev_id,
                ctx["tenant_id"],
                cogs_rev_number_f,
                today,
                f"VOID COGS: {invoice['invoice_number']}",
                invoice_id,
                cogs_trace,
                cogs_amount,
                ctx["user_id"],
                f["journal_id"],
                body.reason,
            )
            orig_cogs_lines = await conn.fetch(
                "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id=$1 ORDER BY line_number",
                f["journal_id"],
            )
            for ln_num, ol in enumerate(orig_cogs_lines, 1):
                await conn.execute(
                    "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                    uuid.uuid4(),
                    last_cogs_rev_id,
                    ln_num,
                    ol["account_id"],
                    ol["credit"],
                    ol["debit"],
                    f"VOID: {ol['memo']}",
                )
            await conn.execute(
                "UPDATE journal_entries SET status='POSTED' WHERE id=$1",
                last_cogs_rev_id,
            )
            await conn.execute(
                "UPDATE journal_entries SET reversed_by_id=$2, reversed_at=NOW() WHERE id=$1",
                f["journal_id"],
                last_cogs_rev_id,
            )
            # VOID-SJ-FAKTUR (15 Okt 2026): kartu stok dibalik PER SJ (baris ber-journal_id jurnal HPP SJ ini). Dulu SATU panggilan
            # per source_id faktur sesudah loop -> SJ yang sudah dibatalkan mandiri (kartunya sudah dibalik) akan dibalik LAGI.
            # Terukur 15 Okt: 0 baris kartu INVOICE_FULFILLMENT tanpa journal_id / tak cocok SJ (semua tenant).
            from ..services.inventory_helpers import record_inventory_reversal

            await record_inventory_reversal(
                conn,
                ctx["tenant_id"],
                source_type="INVOICE_FULFILLMENT",
                source_id=invoice_id,
                reversal_journal_id=last_cogs_rev_id,
                created_by=ctx["user_id"],
                reversal_date=today,
                notes_prefix="VOID",
                journal_id=f["journal_id"],
            )

        # 0c. Mark fulfillment as voided
        await conn.execute(
            "UPDATE invoice_fulfillments SET status='voided', voided_at=NOW(), voided_reason=$2 WHERE id=$1",
            f["id"],
            body.reason,
        )
        # Riwayat SO: invoice_fulfillments tak punya kolom voided_by -> audit_logs, tx yang sama (Law 12)
        await catat_riwayat(
            conn, ctx["tenant_id"], "invoice_fulfillments", f["id"], f["fulfillment_number"],
            "FULFILLMENT_VOIDED", ctx.get("user_id"),
            f"Surat Jalan {f['fulfillment_number'] or ''} dibatalkan: {body.reason}".replace("  ", " "),
            {"reason": body.reason, "invoice_id": str(invoice_id)}, source="api:sales_invoices.void",
        )

    # Reset fulfillment tracking on invoice items
    if fulfillments:
        await conn.execute(
            "UPDATE sales_invoice_items SET fulfilled_qty=0, recognized_amount=0 WHERE invoice_id=$1",
            invoice_id,
        )

    # ============================================================
    # 1. Create REVERSAL Journal for AR/Billing (if posted)
    # Iron Law 2: Journal Immutability - REVERSAL, not delete
    # Uses flip-lines approach: automatically handles Dimuka + PPN
    # ============================================================
    if invoice["journal_id"]:
        reversal_journal_id = uuid.uuid4()
        trace_id = str(uuid.uuid4())

        # Self-healing canonical generator (V176): emits REV, bumps REV counter.
        rev_journal_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            ctx["tenant_id"],
            "REV",
            today,
        )

        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                total_debit, total_credit,
                status, created_by, reversal_of_id, reversal_reason
            ) VALUES ($1, $2, $3, $4, $5, 'INVOICE_REVERSAL', $6, $7, $8, $8, 'DRAFT', $9, $10, $11)
        """,
            reversal_journal_id,
            ctx["tenant_id"],
            rev_journal_number,
            today,
            f"VOID: Faktur {invoice['invoice_number']} - {invoice['customer_name']}",
            invoice_id,
            trace_id,
            invoice["total_amount"],
            ctx["user_id"],
            invoice["journal_id"],
            body.reason,
        )

        # Flip original billing journal lines (handles Dimuka + PPN correctly)
        orig_billing_lines = await conn.fetch(
            "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id=$1 ORDER BY line_number",
            invoice["journal_id"],
        )
        for ln_num, ol in enumerate(orig_billing_lines, 1):
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
                uuid.uuid4(),
                reversal_journal_id,
                ln_num,
                ol["account_id"],
                ol["credit"],
                ol["debit"],
                f"VOID: {ol['memo']}",
            )

        # Law 20: DRAFT->POSTED triggers hash chain
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            reversal_journal_id,
        )

        # Mark original journal as reversed
        await conn.execute(
            """
            UPDATE journal_entries
            SET reversed_by_id = $2, reversed_at = NOW()
            WHERE id = $1
        """,
            invoice["journal_id"],
            reversal_journal_id,
        )

        logger.info(f"AR reversal journal created: {reversal_journal_id}")

    # ============================================================
    # 1b. FIX_VOID_REVREC_ORPHAN 2026-06-18: source-agnostic
    # recognition-leg reversal. void_invoice reverses recognition
    # only via invoice_fulfillments.revenue_journal_id (loop above),
    # which is EMPTY for SERVICE invoices (no fulfillment row) ->
    # their INVOICE_REVENUE journal (Dr Unearned / Cr Penjualan)
    # survives orphaned + is_effective -> deferred-rev guard FAIL.
    # Reverse any live INVOICE_REVENUE for this invoice not already
    # reversed (reversed_by_id IS NULL naturally skips fulfilled
    # invoices already handled by loop 0a; Law 26 max-1).
    # ============================================================
    # R1 irisan 2: alokasi Surat Jalan menambah jurnal INVOICE_REVENUE kedua per faktur -> SEMUA yang belum dibalik, bukan satu.
    for orphan_rev in await conn.fetch(
        """
        SELECT id, total_debit FROM journal_entries
        WHERE source_type = 'INVOICE_REVENUE'
          AND source_id = $1
          AND tenant_id = $2
          AND status = 'POSTED'
          AND reversed_by_id IS NULL
        ORDER BY created_at, id
        """,
        invoice_id,
        ctx["tenant_id"],
    ):
        orphan_rev_rev_id = uuid.uuid4()
        orphan_rev_trace = str(uuid.uuid4())
        # Self-healing canonical generator (V176): emits REV, bumps REV counter.
        orphan_rev_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            ctx["tenant_id"],
            "REV",
            today,
        )
        orphan_rev_amount = orphan_rev["total_debit"] or 0

        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                total_debit, total_credit,
                status, created_by, reversal_of_id, reversal_reason
            ) VALUES ($1,$2,$3,$4,$5,'INVOICE_REVENUE_REVERSAL',$6,$7,$8,$8,'DRAFT',$9,$10,$11)
        """,
            orphan_rev_rev_id,
            ctx["tenant_id"],
            orphan_rev_number,
            today,
            f"VOID Revenue: {invoice['invoice_number']}",
            invoice_id,
            orphan_rev_trace,
            orphan_rev_amount,
            ctx["user_id"],
            orphan_rev["id"],
            body.reason,
        )
        # Reverse lines: flip debit/credit
        orphan_rev_lines = await conn.fetch(
            "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id=$1 ORDER BY line_number",
            orphan_rev["id"],
        )
        for ln_num, ol in enumerate(orphan_rev_lines, 1):
            await conn.execute(
                "INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo) VALUES ($1,$2,$3,$4,$5,$6,$7)",
                uuid.uuid4(),
                orphan_rev_rev_id,
                ln_num,
                ol["account_id"],
                ol["credit"],
                ol["debit"],
                f"VOID: {ol['memo']}",
            )
        # Law 20: DRAFT->POSTED triggers hash chain
        await conn.execute(
            "UPDATE journal_entries SET status='POSTED' WHERE id=$1",
            orphan_rev_rev_id,
        )
        # Law 26: mark original reversed (max-1 enforced)
        await conn.execute(
            "UPDATE journal_entries SET reversed_by_id=$2, reversed_at=NOW() WHERE id=$1",
            orphan_rev["id"],
            orphan_rev_rev_id,
        )
        logger.info(
            f"Orphan INVOICE_REVENUE reversal created: {orphan_rev_rev_id}"
        )

    # ============================================================
    # 2. Legacy COGS reversal (pre-3-event invoices only)
    # For invoices that have cogs_journal_id but NO fulfillment records
    # ============================================================
    if (
        not fulfillments
        and invoice["cogs_journal_id"]
        and invoice["total_cogs"]
        and invoice["total_cogs"] > 0
    ):
        cogs_reversal_journal_id = uuid.uuid4()
        cogs_trace_id = str(uuid.uuid4())

        # Self-healing canonical generator (V176): emits COGS-REV, bumps COGS-REV counter.
        cogs_rev_number = await conn.fetchval(
            "SELECT get_next_journal_number($1, $2, $3)",
            ctx["tenant_id"],
            "COGS-REV",
            today,
        )

        await conn.execute(
            """
            INSERT INTO journal_entries (
                id, tenant_id, journal_number, journal_date,
                description, source_type, source_id, trace_id,
                total_debit, total_credit,
                status, created_by, reversal_of_id, reversal_reason
            ) VALUES ($1, $2, $3, $4, $5, 'SALES_INVOICE_COGS_REVERSAL', $6, $7, $8, $8, 'DRAFT', $9, $10, $11)
        """,
            cogs_reversal_journal_id,
            ctx["tenant_id"],
            cogs_rev_number,
            today,
            f"VOID HPP: {invoice['invoice_number']} - {invoice['customer_name']}",
            invoice_id,
            cogs_trace_id,
            invoice["total_cogs"],
            ctx["user_id"],
            invoice["cogs_journal_id"],
            body.reason,
        )

        # Flip original COGS journal lines
        orig_cogs_lines = await conn.fetch(
            "SELECT account_id, debit, credit, memo FROM journal_lines WHERE journal_id=$1 ORDER BY line_number",
            invoice["cogs_journal_id"],
        )
        for ln_num, ol in enumerate(orig_cogs_lines, 1):
            await conn.execute(
                """
                INSERT INTO journal_lines (id, journal_id, line_number, account_id, debit, credit, memo)
                VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
                uuid.uuid4(),
                cogs_reversal_journal_id,
                ln_num,
                ol["account_id"],
                ol["credit"],
                ol["debit"],
                f"VOID: {ol['memo']}",
            )

        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1",
            cogs_reversal_journal_id,
        )

        await conn.execute(
            """
            UPDATE journal_entries
            SET reversed_by_id = $2, reversed_at = NOW()
            WHERE id = $1
        """,
            invoice["cogs_journal_id"],
            cogs_reversal_journal_id,
        )

        logger.info(
            f"COGS reversal journal created: {cogs_reversal_journal_id}"
        )

    # ============================================================
    # 3. Restore Inventory (legacy path, pre-3-event)
    # ============================================================
    if not fulfillments:
        from ..services.inventory_helpers import record_inventory_reversal

        await record_inventory_reversal(
            conn,
            ctx["tenant_id"],
            source_type="SALES_INVOICE",
            source_id=invoice_id,
            reversal_journal_id=cogs_reversal_journal_id
            or (reversal_journal_id if reversal_journal_id else invoice_id),
            created_by=ctx["user_id"],
            reversal_date=today,
            notes_prefix="VOID",
        )

    # ============================================================
    # 3.5. Reverse Bank Transactions (BankSync Rule 3)
    # ============================================================
    payment_bank_txns = await conn.fetch(
        """
        SELECT bt.id, bt.bank_account_id, bt.amount, bt.transaction_type,
               bt.description, bt.journal_id
        FROM bank_transactions bt
        JOIN sales_invoice_payments sip ON sip.journal_id = bt.journal_id
        WHERE sip.invoice_id = $1 AND bt.tenant_id = $2
    """,
        invoice_id,
        ctx["tenant_id"],
    )

    for bt in payment_bank_txns:
        reversal_bt_id = uuid.uuid4()
        reversed_type = (
            "CREDIT" if bt["transaction_type"] == "DEBIT" else "DEBIT"
        )
        await conn.execute(
            """
            INSERT INTO bank_transactions (
                id, tenant_id, bank_account_id, transaction_date,
                transaction_type, amount, running_balance,
                reference_type, reference_id, description,
                journal_id, created_by
        ) VALUES ($1, $2, $3, $4, $5, $6, 0, 'invoice_void', $7, $8, $9, $10)
        """,
            reversal_bt_id,
            ctx["tenant_id"],
            bt["bank_account_id"],
            today,
            reversed_type,
            -bt["amount"],
            invoice_id,
            f"VOID: Reversal of {bt['description']}",
            reversal_journal_id,
            ctx["user_id"],
        )
        logger.info(
            f"Bank transaction reversed: {bt['id']} -> {reversal_bt_id}"
        )

    # ============================================================
    # 4. Update AR status to VOID
    # ============================================================
    if invoice["ar_id"]:
        await conn.execute(
            """
            UPDATE accounts_receivable
            SET status = 'VOID', updated_at = NOW()
            WHERE id = $1
        """,
            invoice["ar_id"],
        )

    # ============================================================
    # 5. Update invoice status to void (+ fulfillment tracking reset)
    # ============================================================
    # #43(a): status respons dibaca dari baris yang BENAR-BENAR ditulis,
    # bukan literal (dulu membalas "draft" untuk faktur yang void).
    voided_status = await conn.fetchval(
        """
        UPDATE sales_invoices
        SET status = 'void', operational_status = 'VOID', accounting_status = 'REVERSED',
            voided_at = NOW(), voided_reason = $2,
            fulfillment_status = 'not_applicable', revenue_status = 'not_applicable',
            total_fulfilled_qty = 0, total_recognized_amount = 0,
            updated_at = NOW()
        WHERE id = $1
        RETURNING status
    """,
        invoice_id,
        body.reason,
    )

    # V271 (item 7): reverse the create-invoice increment of
    # sales_order_items.quantity_invoiced (sales_orders.py). Without this,
    # voiding an invoice created from a SO leaves the SO line stuck
    # 'invoiced'. Linked per-line via sales_invoice_items.sales_order_item_id;
    # GREATEST(0, ...) never goes negative.
    await conn.execute(
        """
        UPDATE sales_order_items soi
        SET quantity_invoiced = GREATEST(0, soi.quantity_invoiced - v.qty)
        FROM (
            SELECT sii.sales_order_item_id AS soi_id, SUM(sii.quantity) AS qty
            FROM sales_invoice_items sii
            WHERE sii.invoice_id = $1 AND sii.sales_order_item_id IS NOT NULL
            GROUP BY sii.sales_order_item_id
        ) v
        WHERE soi.id = v.soi_id
        """,
        invoice_id,
    )

    # Clean up document_tax_lines on void
    await conn.execute(
        "DELETE FROM document_tax_lines WHERE document_id = $1 AND tenant_id = $2",
        invoice_id,
        ctx["tenant_id"],
    )

    # Riwayat SO: sales_invoices tak menyimpan voided_by -> audit_logs, tx yang sama (Law 12)
    await catat_riwayat(
        conn, ctx["tenant_id"], "sales_invoices", invoice_id, invoice["invoice_number"],
        "SALES_INVOICE_VOIDED", ctx.get("user_id"),
        f"Faktur {invoice['invoice_number'] or ''} dibatalkan (void): {body.reason}".replace("  ", " "),
        {"reason": body.reason}, source="api:sales_invoices.void",
    )

    logger.info(f"Invoice voided: {invoice_id}, reason: {body.reason}")

    return {
        "success": True,
        "message": "Faktur dibatalkan dengan jurnal pembalik",
        "data": {
            "status": voided_status,
            "id": str(invoice_id),
            "reversal_journal_id": str(reversal_journal_id)
            if reversal_journal_id
            else None,
            "cogs_reversal_journal_id": str(cogs_reversal_journal_id)
            if cogs_reversal_journal_id
            else None,
            "fulfillments_voided": len(fulfillments),
        },
    }


class VoidInvoicePreviewRequest(BaseModel):
    reason: Optional[str] = Field(None, max_length=500)  # kosong -> blok VOID_REASON_REQUIRED (angka tetap dihitung)


def _blok_keluar(b: dict) -> dict:
    """Blok rencana -> bentuk respons: {code, message} + nomor terkait + saran nota kredit (periode tutup)."""
    k = {"code": b["code"], "message": b["message"]}
    for x in ("payments", "credit_notes"):
        if x in b:
            k[x] = b[x]
    if isinstance(b.get("detail"), dict):
        for x in ("suggestion", "action_url"):
            if x in b["detail"]:
                k[x] = b["detail"][x]
    return k


_JENIS_BALIK = {
    "INVOICE_REVERSAL": "ar", "INVOICE_REVENUE_REVERSAL": "revenue",
    "INVOICE_FULFILLMENT_REVERSAL": "cogs", "SALES_INVOICE_COGS_REVERSAL": "cogs", "DEPOSIT_APPLICATION": "deposit",
}


async def _pratinjau_void_faktur(conn, ctx: dict, invoice_id: UUID, r: dict, alasan: str) -> dict:
    """Di transaksi PEMANGGIL (wajib ROLLBACK): bila rencana bersih, _tulis_void_faktur di savepoint lalu hasil
    NYATA-nya dibaca — jurnal pembalik (reversed_at = NOW() = cap transaksi ini), stok kembali, mutasi bank."""
    from types import SimpleNamespace
    tid = ctx["tenant_id"]
    inv = r["invoice"]
    blocks = [_blok_keluar(b) for b in r["blocks"]]
    if not alasan:
        blocks.append({"code": "VOID_REASON_REQUIRED", "message": "Tulis alasan pembatalan."})
    ar_sisa = await conn.fetchval(
        "SELECT COALESCE(SUM(outstanding), 0) FROM compute_ar_outstanding($1) WHERE invoice_id = $2", tid, invoice_id)
    so = await conn.fetchrow(
        """SELECT so.id, so.order_number FROM sales_invoices si JOIN sales_orders so ON so.id = si.sales_order_id
           WHERE si.id = $1 AND si.tenant_id = $2""", invoice_id, tid)
    jurnal, stok, bank, dp = [], [], 0, []
    jumlah = {"ar": Decimal("0"), "revenue": Decimal("0"), "cogs": Decimal("0"), "deposit": Decimal("0")}
    ditulis = False
    if not r["blocks"]:
        try:
            async with conn.transaction():  # savepoint
                await _tulis_void_faktur(conn, ctx, invoice_id, r, SimpleNamespace(reason=alasan or "(pratinjau)"))
                # SEMUA jurnal pembalik yang lahir di transaksi ini (created_at = NOW() = cap transaksi), termasuk
                # pelepasan uang muka (reverse_deposit_application_core) yang tak menandai reversed_at jurnal asal.
                for j in await conn.fetch(
                    """SELECT b.journal_number, b.source_type, b.total_debit, o.journal_number AS reverses
                       FROM journal_entries b LEFT JOIN journal_entries o ON o.id = b.reversal_of_id
                       WHERE b.tenant_id = $1 AND b.created_at = NOW() AND b.reversal_of_id IS NOT NULL
                       ORDER BY b.journal_number""", tid):
                    jenis = _JENIS_BALIK.get(j["source_type"])
                    if jenis:
                        jumlah[jenis] += Decimal(str(j["total_debit"] or 0))
                    jurnal.append({"journal_number": j["journal_number"], "source_type": j["source_type"],
                                   "amount": float(j["total_debit"] or 0), "reverses": j["reverses"]})
                stok = [{"product_name": s["product_name"], "quantity": float(s["q"])} for s in await conn.fetch(
                    """SELECT product_name, SUM(quantity_in) AS q FROM inventory_ledger
                       WHERE tenant_id = $1 AND created_at = NOW() AND quantity_in > 0 GROUP BY 1 ORDER BY 1""", tid)]
                bank = await conn.fetchval(
                    "SELECT count(*) FROM bank_transactions WHERE tenant_id = $1 AND reference_type = 'invoice_void' AND reference_id = $2",
                    tid, invoice_id)
                ditulis = True
        except HTTPException as e:
            d = e.detail
            blocks.append({"code": "VOID_REJECTED",
                           "message": d if isinstance(d, str) else (d.get("message") if isinstance(d, dict) else str(d))})
    dp = [{"deposit_number": a["deposit_number"], "amount": float(a["amount_applied"] or 0)}
          for a in r["active_deposit_apps"]]
    return {
        "invoice_id": str(invoice_id),
        "invoice_number": inv["invoice_number"],
        "status": inv["status"],
        "ok": not blocks,
        "can_save": not blocks,
        "blocks": blocks,
        "notes": r["notes"],
        "void_date": r["today"].isoformat() if r.get("today") else None,
        "ar_outstanding_before": float(ar_sisa or 0),
        "reversals": ({"ar_amount": float(jumlah["ar"]), "revenue_amount": float(jumlah["revenue"]),
                       "cogs_amount": float(jumlah["cogs"]), "deposit_released_amount": float(jumlah["deposit"]),
                       "journals": jurnal} if ditulis else None),
        "fulfillments_voided": [f["fulfillment_number"] for f in r["fulfillments"]],
        "stock_returned": stok if ditulis else None,
        "bank_reversals": bank if ditulis else None,
        "deposits_released": dp,
        "sales_order": {"id": str(so["id"]), "order_number": so["order_number"]} if so else None,
        "payload": {"reason": alasan} if not blocks else None,
    }


from ..services.so_pelunasan import SIReceivePaymentPreviewRequest, pratinjau_pelunasan_faktur  # noqa: E402


@router.post("/{invoice_id}/receive-payment/preview")
async def preview_receive_payment_for_invoice(
    request: Request, invoice_id: UUID, body: SIReceivePaymentPreviewRequest = None
):
    """PRATINJAU "Terima pembayaran" per faktur (halaman CW, F2 a): rencana SAMA dengan pratinjau SO (sisa
    compute_ar_outstanding, rekening, periode, kelebihan = uang muka) + penerimaan NYATA lewat inti create
    (receive_payments.buat_penerimaan) di transaksi yang SELALU di-ROLLBACK. 200 walau diblok. Tulis =
    POST /api/receive-payments dengan `payload`. Lihat services/so_pelunasan.py."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from .receive_payments import _ensure_receive_payments_role_preconditions
        await _ensure_receive_payments_role_preconditions(pool, ctx["tenant_id"])
        async with pool.acquire() as conn:
            tr = conn.transaction(readonly=True)  # U-P4b-1: pratinjau baca saja (penentu tanpa tulis)
            await tr.start()
            try:
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"]))
                data = await pratinjau_pelunasan_faktur(conn, ctx, invoice_id, body or SIReceivePaymentPreviewRequest())
            finally:
                await tr.rollback()  # SELALU: pratinjau tak pernah menulis
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing receive payment for invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau penerimaan.")


@router.post("/{invoice_id}/post/preview")
async def preview_post_invoice(request: Request, invoice_id: UUID,
                               skip_deposit_ids: List[str] = Query(default=[], description="Berulang atau dipisah koma")):
    """U-SI-TERBIT B1 (2 Nov 2026, disetujui MASTER) -- PRATINJAU TERBIT faktur draf, READ ONLY tanpa kunci/penomoran/tulis (pola FPB
    POST /bills/{id}/post/preview). Penentu SAMA dengan penulis (faktur_terbit_rencana: baris_jv/alokasi_baris/pilih_cabang/
    pecah_pendapatan/baris_recog; uang muka = plan_so_deposit_application + uang_muka_rencana.baris_terapkan). journal_number null.
    complete=false: HPP/pengakuan barang terkirim (kirim otomatis / Surat Jalan dari pesanan) belum direncanakan (tahap B2) -- FE
    WAJIB menampilkannya sebagai pratinjau SEBAGIAN. payload = null (POST /post tanpa badan wajib). 200 walau diblok."""
    from ..services import faktur_terbit_rencana as _ftr
    ctx = get_user_context(request)
    _raw = skip_deposit_ids if isinstance(skip_deposit_ids, (list, tuple)) else []  # panggilan langsung: default = objek Query
    _skip = [s.strip() for v in _raw for s in str(v).split(",") if s.strip()]
    pool = await get_pool()
    pra_blok = []
    try:
        await _ensure_role_preconditions(pool, ctx["tenant_id"])  # == POST /post (di luar transaksi)
    except Exception as e:  # noqa: BLE001 -- penulis: galat ini -> 500 "Gagal memposting faktur."
        pra_blok.append({"code": "PERAN_AKUN_BELUM_DIPETAKAN", "message": str(e), "status": 500})
    async with pool.acquire() as conn:
        tr = conn.transaction(readonly=True)
        await tr.start()
        try:
            await conn.execute("SELECT set_config('app.tenant_id', $1, true)", ctx["tenant_id"])
            r = await _ftr.rencana_terbit_ro(conn, ctx, invoice_id, _skip)
            _peringatan = await JB.peringatan_tersimpan(conn, ctx["tenant_id"], request.state.user, "faktur", invoice_id)  # BUG-207
            _peringatan = _peringatan + await HMN.peringatan_tersimpan(conn, ctx["tenant_id"], "faktur", invoice_id)  # BUG-040
        finally:
            await tr.rollback()  # pratinjau tak pernah menulis
    if r is None:
        raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
    blocks = pra_blok + r["blocks"]
    inv = r["invoice"]
    return {"success": True, "data": {
        "invoice_id": str(invoice_id), "invoice_number": inv["invoice_number"], "action": "post",
        "can_proceed": not blocks, "blocks": [{k: v for k, v in b.items() if k != "status"} for b in blocks],
        "status_sesudah": "posted", "complete": r["complete"], "notes": r["notes"], "warnings": r["warnings"],
        "journals": r["journals"], "deposit_applications": r["deposit_applications"],
        "deposit_application_journals": r["deposit_application_journals"], "skip_deposit_ids": _skip,
        "ringkas_per_akun": r["ringkas_per_akun"], "akun_nol_netto": r["akun_nol_netto"],  # BUG-169: neto per akun (tampilan); journals = rincian
        "peringatan": _peringatan,  # BUG-207: jual di bawah HPP (konfirmasi, bukan blok)
        "payload": None, "preview": True}}


@router.post("/{invoice_id}/void/preview")
async def preview_void_invoice(request: Request, invoice_id: UUID, body: VoidInvoicePreviewRequest = None):
    """PRATINJAU void (halaman CW): rencana (_rencana_void_faktur, SEMUA blok) + tulisan void NYATA
    (_tulis_void_faktur, isi yang SAMA dengan /void) di savepoint, lalu jurnal pembalik dibaca; transaksi SELALU
    di-ROLLBACK (nomor REV/COGS-REV tak terbakar). 200 walau diblok. Tulis = POST /{id}/void dengan `payload`."""
    try:
        ctx = get_user_context(request)
        body = body or VoidInvoicePreviewRequest()
        alasan = (body.reason or "").strip()
        pool = await get_pool()
        async with pool.acquire() as conn:
            tr = conn.transaction()
            await tr.start()
            try:
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"]))
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"INVOICE_VOID:{str(invoice_id)}")
                r = await _rencana_void_faktur(conn, ctx, invoice_id)
                data = await _pratinjau_void_faktur(conn, ctx, invoice_id, r, alasan)
            finally:
                await tr.rollback()  # SELALU: pratinjau tak pernah menulis
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing void invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau pembatalan.")


@router.post("/{invoice_id}/void", response_model=InvoiceResponse)
async def void_invoice(request: Request, invoice_id: UUID, body: VoidInvoiceRequest, response: _Response = None):
    """
    Void an invoice following Iron Laws + 3-Event Revenue Recognition:
    - Law 2: Journal Immutability - creates REVERSAL journals, not delete
    - Law 3: Append-Only - inventory restored via new ledger entry
    - Law 4: Double-Entry - all reversals must balance
    - Fulfillment cascade: void fulfillments (reverse chrono) before billing reversal
    Aturan = _rencana_void_faktur (dipakai juga /void/preview), dibaca DI BAWAH kunci INVOICE_VOID (dulu dibaca
    sebelum kunci -> dua void bersamaan bisa sama-sama lolos); penghalang pertama -> status + detail lama.
    Tulisan = _tulis_void_faktur.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # AS-G8: idempotensi (SI_VOID; alasan beda = 409) SEBELUM kunci advisory INVOICE_VOID
                kp, sidik, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "SI_VOID", invoice_id,
                                                             lambda: body.model_dump(mode="json"), response)
                if lama is not None:
                    return lama
                # Law 13: Advisory lock
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"INVOICE_VOID:{str(invoice_id)}",
                )
                r = await _rencana_void_faktur(conn, ctx, invoice_id)
                if r["blocks"]:
                    b = r["blocks"][0]
                    raise HTTPException(status_code=b["status"], detail=b["detail"])
                resp = await _tulis_void_faktur(conn, ctx, invoice_id, r, body)
                return (await idem_buat.simpan(conn, ctx, kp, sidik, "SI_VOID", resp, invoice_id)) if kp else resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan faktur.")


# =============================================================================
# FIX_P3_BRIDGE 2026-06-16: applicable customer deposits for an invoice
# =============================================================================
@router.get("/{invoice_id}/applicable-deposits")
async def get_applicable_deposits(request: Request, invoice_id: UUID):
    """List customer deposits with available balance applicable to this invoice.

    P3 read endpoint. ZERO new accounting: the apply itself stays the existing
    P1 POST /api/customer-deposits/{id}/apply (separate, idempotent txn).

    available       : journal-derived (Law 1/16) net movement on
                      CUSTOMER_DEPOSIT_LIABILITY per deposit, is_effective only
                      (NOT the amount/amount_applied cache columns).
    invoice_remaining : journal-derived via compute_ar_outstanding().
    suggested_amount  : min(available, invoice_remaining).
    match_type        : 'spine' if the deposit's quote_id/sales_order_id matches
                        the invoice's quote_id/sales_order_id, else 'customer'.
                        Spine matches are sorted first (auto-suggest order).
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            invoice = await conn.fetchrow(
                """
                SELECT id, customer_id, customer_name, quote_id, sales_order_id, status
                FROM sales_invoices
                WHERE id = $1 AND tenant_id = $2
                """,
                invoice_id,
                ctx["tenant_id"],
            )
            if not invoice:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
            if invoice["customer_id"] is None:
                return {"items": [], "total": 0}

            # invoice_remaining — journal-derived. Use the P1 deposit-aware
            # helper get_invoice_remaining_from_journal (counts INVOICE debit
            # minus receive-payment, credit-note AND DEPOSIT_APPLICATION credits,
            # is_effective only). NOTE (2026-06-19): compute_ar_outstanding() DOES
            # now recognise customer_deposit_applications as AR settlements (Branch 3:
            # joins customer_deposit_applications on source_type='DEPOSIT_APPLICATION'
            # and subtracts the Cr RECEIVABLE credits) — the earlier 'latent
            # over-state' P3 finding is RESOLVED. This helper is kept here for the
            # single-invoice fast path; both agree on partial-apply remaining.
            from .customer_deposits import get_invoice_remaining_from_journal

            invoice_remaining = await get_invoice_remaining_from_journal(
                conn, ctx["tenant_id"], invoice_id
            )
            invoice_remaining = Decimal(str(invoice_remaining or 0))  # 6b: sen tidak dipotong

            # CUSTOMER_DEPOSIT_LIABILITY CoA — net-movement = available.
            deposit_account_id = await resolve_account_id_by_role(
                conn, ctx["tenant_id"], AccountRole.CUSTOMER_DEPOSIT_LIABILITY
            )

            # Posted, non-void deposits for this customer, with journal-derived
            # available > 0. Net movement (Cr - Dr) on the liability account,
            # is_effective journals only => correct after un-apply/refund by
            # construction. Multiple deposits per order are each listed with
            # their own available (the sum is therefore correct).
            rows = await conn.fetch(
                """
                SELECT
                    cd.id            AS deposit_id,
                    cd.deposit_number,
                    cd.customer_id,
                    cd.deposit_date,
                    cd.quote_id,
                    cd.sales_order_id,
                    cd.status
                FROM customer_deposits cd
                WHERE cd.tenant_id = $1
                  AND cd.customer_id = $2
                  AND cd.status NOT IN ('draft', 'void', 'voided')
                """,
                ctx["tenant_id"],
                str(invoice["customer_id"]),  # BATCH1 A1: cd.customer_id is VARCHAR (lone drift) -> bind str, not UUID
            )
            # "available" = THE single deposit derivation (compute_deposit_remaining_many: journals sourced on
            # the deposit + the receive payment that created it + LEPAS PEMBAYARAN credit, V299). The old inline
            # SQL counted only je.source_id = cd.id -> overpayment deposits and LPS credits read 0 and vanished
            # from "Pakai saldo"; int() also dropped sen.
            from .customer_deposits import compute_deposit_remaining_many
            _avail = await compute_deposit_remaining_many(conn, ctx["tenant_id"], [r["deposit_id"] for r in rows])

            inv_quote_id = invoice["quote_id"]
            inv_so_id = invoice["sales_order_id"]
            items = []
            for r in rows:
                available = float(_avail.get(str(r["deposit_id"]), 0))
                if available <= 0:
                    continue
                is_spine = (
                    inv_quote_id is not None and r["quote_id"] == inv_quote_id
                ) or (inv_so_id is not None and r["sales_order_id"] == inv_so_id)
                items.append(
                    {
                        "deposit_id": str(r["deposit_id"]),
                        "deposit_number": r["deposit_number"],
                        "available": available,
                        "suggested_amount": min(available, invoice_remaining),
                        "match_type": "spine" if is_spine else "customer",
                        "quote_id": str(r["quote_id"]) if r["quote_id"] else None,
                        "sales_order_id": (
                            str(r["sales_order_id"]) if r["sales_order_id"] else None
                        ),
                        # V247: str() -- customer_deposits.customer_id menjadi uuid
                        "customer_id": str(r["customer_id"]) if r["customer_id"] is not None else None,
                        "deposit_date": (
                            r["deposit_date"].isoformat() if r["deposit_date"] else None
                        ),
                    }
                )

            # Spine matches first, then by deposit_date (oldest first).
            items.sort(
                key=lambda x: (
                    0 if x["match_type"] == "spine" else 1,
                    x["deposit_date"] or "",
                )
            )

            return {
                "items": items,
                "total": len(items),
                "invoice_remaining": invoice_remaining,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing applicable deposits: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Gagal memuat daftar uang muka yang bisa diterapkan."
        )


# =============================================================================
# DELETE INVOICE (Draft only)
# =============================================================================
def penjaga_hapus_faktur(invoice) -> None:
    """Penjaga status DELETE faktur (penulis DAN aksi_tersedia `hapusdraf` detail SI, gelombang 3 J1b)."""
    if invoice["status"] == "void":
        raise HTTPException(
            status_code=400,
            detail="Faktur berstatus Batal tidak bisa dihapus.",
        )
    if invoice["status"] != "draft":
        raise HTTPException(
            status_code=400,
            detail="Faktur yang sudah diterbitkan tidak bisa dihapus. Batalkan fakturnya.",
        )


@router.delete("/{invoice_id}", response_model=InvoiceResponse)
async def delete_invoice(request: Request, invoice_id: UUID, response: _Response = None):
    """Delete a draft invoice.

    AS-G8 (24 Okt 2026): idempotensi SI_DELETE + RACE ditutup. Dulu status dibaca di LUAR transaksi tanpa kunci baris lalu
    `DELETE ... WHERE id = $1` TANPA syarat status/tenant -> posting bersamaan di antaranya bisa membuat faktur yang BARU diposting
    ikut terhapus (atau gagal FK). Kini: idem -> baris faktur FOR UPDATE -> pagar yang sama (teks lama) -> DELETE bersyarat
    tenant + status draft -> 409 bila berubah. Objek berkas tetap dihapus SESUDAH commit (replay tak menjalankannya ulang)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # V230: siapa yang menghapus. Trigger `trg_log_deletion` membaca
            # `app.user_id`, dan GUC itu HANYA hidup di dalam transaksi —
            # terukur 2026-09-03: `SET LOCAL` sebagai statement lepas
            # menghasilkan WARNING "SET LOCAL can only be used in transaction
            # blocks" dan statement berikutnya membaca kosong. Karena itu SET
            # dan DELETE dibungkus SATU transaksi. `set_config(...)` dipakai
            # alih-alih `SET LOCAL` karena nilainya bisa diparameterkan,
            # sehingga tak ada interpolasi string ke dalam SQL.
            async with conn.transaction():
                kp, sidik, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "SI_DELETE", invoice_id, {}, response)
                if lama is not None:
                    return lama
                invoice = await conn.fetchrow(
                    """
                    SELECT id, invoice_number, status
                    FROM sales_invoices
                    WHERE id = $1 AND tenant_id = $2
                    FOR UPDATE
                """,
                    invoice_id,
                    ctx["tenant_id"],
                )

                if not invoice:
                    raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

                penjaga_hapus_faktur(invoice)

                await conn.execute(
                    "SELECT set_config('app.user_id', $1, true)",
                    str(ctx["user_id"] or ""),
                )
                # Delete (cascade will handle items)
                await conn.execute(
                    # 8a: lepaskan qty SO milik draf ini SEBELUM dihapus (cermin void V271).
                    # Dulu draf dari SO dihapus -> baris SO macet "sudah difakturkan":
                    # terukur 23 Sep grapgrap INV-2609-0001 (SO 001-09-26, 63 pcs).
                    "UPDATE sales_order_items soi "
                    "SET quantity_invoiced = GREATEST(0, soi.quantity_invoiced - v.qty) "
                    f"FROM ({SO_RELEASE_SQL}) v "
                    "WHERE soi.id = v.soi_id",
                    invoice_id,
                )
                # #30: berkas MILIK faktur (sales_invoice_attachments tanpa FK) ikut dihapus
                # barisnya di transaksi ini; objeknya SESUDAH commit. Tautan hub -> trigger V308.
                berkas = await lepas_berkas_milik(conn, "sales_invoices", invoice_id)
                if not await conn.fetchval(
                    "DELETE FROM sales_invoices WHERE id = $1 AND tenant_id = $2 AND status = 'draft' RETURNING id",
                    invoice_id, ctx["tenant_id"],
                ):
                    raise HTTPException(status_code=409, detail="Faktur sudah berubah status. Muat ulang halaman.")
                resp = {
                    "success": True,
                    "message": "Faktur dihapus",
                    "data": {
                        "status": "draft",
                        "id": str(invoice_id),
                        "invoice_number": invoice["invoice_number"],
                    },
                }
                if kp:
                    resp = await idem_buat.simpan(conn, ctx, kp, sidik, "SI_DELETE", resp, invoice_id)

            await hapus_objek_sesudah_commit(berkas, f"hapus draf faktur {invoice_id}")
            logger.info(f"Invoice deleted: {invoice_id}")
            return resp

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghapus faktur.")


# =============================================================================
# INVOICE HISTORY (Audit Trail)
# =============================================================================
@router.get("/{invoice_id}/history")
async def get_invoice_history(
    request: Request,
    invoice_id: UUID,
    limit: int = Query(50, ge=1, le=200),
    format: Optional[str] = Query(None, pattern="^events$",
                                  description="'events' = bentuk riwayat SO (events[], omitted[]); kosong = bentuk lama"),
):
    """Get audit history for a sales invoice.

    ?format=events (30 Sep, halaman CW detail faktur): bentuk SAMA dengan GET /sales-orders/{id}/history lewat
    services/so_riwayat.riwayat_faktur (pemetaan faktur/SJ/pembayaran BERSAMA riwayat SO + uang muka diterapkan,
    nota kredit, SO asal); dokumen terkait disaring izin BACA -> omitted[]. Tanpa format = bentuk lama (klien lama)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        if format == "events":
            from ..services.dashboard_izin import boleh_baca
            async with pool.acquire() as conn:
                data = await riwayat_faktur(conn, ctx["tenant_id"], invoice_id, lambda m: boleh_baca(request, m), limit)
            if data is None:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
            return {"success": True, "data": data}

        async with pool.acquire() as conn:
            # Verify invoice exists and belongs to tenant
            invoice = await conn.fetchrow(
                """
                SELECT id, invoice_number FROM sales_invoices
                WHERE id = $1 AND tenant_id = $2
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            if not invoice:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

            # Get history from audit_logs
            # Note: audit_logs table uses camelCase columns and metadata JSONB
            rows = await conn.fetch(
                """
                SELECT id, "createdAt", "eventType", "userId", metadata
                FROM audit_logs
                WHERE metadata->>'entity_type' = 'SALES_INVOICE'
                  AND metadata->>'entity_id' = $1::text
                  AND tenant_id = $3  -- sapuan tenant 26 Sep 2026 (pengerasan)
                ORDER BY "createdAt" DESC
                LIMIT $2
            """,
                str(invoice_id),
                limit,
                ctx["tenant_id"],
            )

            history = []
            for row in rows:
                metadata = row["metadata"] or {}
                changes = metadata.get("changes")

                history.append(
                    {
                        "id": str(row["id"]),
                        "action": row["eventType"] or metadata.get("action", "UNKNOWN"),
                        "user": {
                            "id": row["userId"] or "",
                            "name": metadata.get("user_name", "System"),
                        },
                        "changes": changes,
                        "created_at": row["createdAt"].isoformat()
                        if row["createdAt"]
                        else None,
                    }
                )

            return {"success": True, "data": history}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting invoice history {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat riwayat faktur.")


# =============================================================================
# GENERATE PDF
# =============================================================================
from io import BytesIO  # noqa: E402  # pre-existing mid-file import
from datetime import datetime, timedelta  # noqa: E402  # pre-existing mid-file import
from fastapi.responses import StreamingResponse  # noqa: E402  # pre-existing mid-file import
from ..services.pdf_service import (
    TemplateTidakDikenal,
    get_pdf_service,
    pilih_template,
)  # noqa: E402  # pre-existing mid-file import
from ..services.storage_service import get_storage_service  # noqa: E402  # pre-existing mid-file import


@router.get("/{invoice_id}/delete-impact")
async def get_invoice_delete_impact(request: Request, invoice_id: UUID):
    """Unit 8 -- READ-ONLY: apa yang terjadi bila draf faktur ini DIHAPUS. Angka pelepasan SO
    berasal dari SO_RELEASE_SQL -- SQL yang SAMA yang dijalankan DELETE. Uang muka SO
    ditampilkan karena TETAP utuh (penghapusan tidak menyentuhnya). FE menampilkan
    `message` dan angka ini apa adanya, tanpa menghitung sendiri."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        inv = await conn.fetchrow(
            "SELECT id, invoice_number, status, sales_order_id FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
            invoice_id, ctx["tenant_id"],
        )
        if not inv:
            raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
        can_delete = inv["status"] == "draft"
        blocked = None
        if not can_delete:
            blocked = ("Faktur void tidak bisa dihapus." if inv["status"] == "void"
                       else "Faktur yang sudah diterbitkan tidak bisa dihapus. Gunakan void.")
        so_row, release, deposits = None, [], []
        if inv["sales_order_id"]:
            so_row = await conn.fetchrow(
                "SELECT id, order_number FROM sales_orders WHERE id = $1 AND tenant_id = $2",
                inv["sales_order_id"], ctx["tenant_id"],
            )
            rows = await conn.fetch(
                f"""SELECT v.soi_id, v.qty, soi.description, soi.quantity, soi.quantity_invoiced
                    FROM ({SO_RELEASE_SQL}) v
                    JOIN sales_order_items soi ON soi.id = v.soi_id
                    ORDER BY soi.sort_order, soi.id""",
                invoice_id,
            )
            release = [{
                "sales_order_item_id": str(r["soi_id"]),
                "description": r["description"],
                "quantity_ordered": float(r["quantity"]),
                "quantity_invoiced_now": float(r["quantity_invoiced"]),
                "quantity_released": float(r["qty"]),
                "quantity_invoiced_after": float(max(r["quantity_invoiced"] - r["qty"], 0)),
            } for r in rows]
            from .customer_deposits import linked_so_deposits, compute_deposit_remaining
            for d in await linked_so_deposits(conn, ctx["tenant_id"], inv["sales_order_id"]):
                deposits.append({
                    "deposit_id": str(d["id"]),
                    "deposit_number": d["deposit_number"],
                    "remaining": float(await compute_deposit_remaining(conn, ctx["tenant_id"], d["id"])),
                })
    def _n(v):
        return f"{v:g}".replace(".", ",")
    if blocked:
        message = blocked
    elif so_row and release:
        message = (
            f"Menghapus draf {inv['invoice_number']} mengembalikan "
            + ", ".join(f"{_n(x['quantity_released'])} {x['description']}" for x in release)
            + f" ke SO {so_row['order_number']}, sehingga bisa difakturkan ulang."
            + (" Uang muka " + ", ".join(
                f"{x['deposit_number']} (sisa {tg.rp(x['remaining'])})" for x in deposits
            ) + " tetap utuh." if deposits else "")
        )
    else:
        message = f"Menghapus draf {inv['invoice_number']} tidak memengaruhi dokumen lain."
    return {
        "success": True,
        "data": {
            "invoice_id": str(invoice_id),
            "invoice_number": inv["invoice_number"],
            "status": inv["status"],
            "can_delete": can_delete,
            "blocked_reason": blocked,
            "sales_order": {"id": str(so_row["id"]), "order_number": so_row["order_number"]} if so_row else None,
            "release": release,
            "deposits_intact": deposits,
            "message": message,
        },
    }


@router.get("/{invoice_id}/deposit-plan")
async def get_invoice_deposit_plan(
    request: Request,
    invoice_id: UUID,
    skip_deposit_ids: List[str] = Query(default=[], description="Berulang atau dipisah koma"),
):
    """Unit 6 -- READ-ONLY: which of the SO's deposits posting would apply to this invoice,
    and how much (same planner posting uses). Draft: against the invoice total; posted:
    against the journal-derived outstanding."""
    from .customer_deposits import plan_so_deposit_application, get_invoice_remaining_from_journal
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        inv = await conn.fetchrow(
            "SELECT id, status, total_amount, sales_order_id FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
            invoice_id, ctx["tenant_id"],
        )
        if not inv:
            raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")
        outstanding = (
            Decimal(str(inv["total_amount"] or 0)) if inv["status"] == "draft"
            else await get_invoice_remaining_from_journal(conn, ctx["tenant_id"], invoice_id)
        )
        # Rencana SEOLAH uang muka ini dilewati -- perencana yang SAMA dengan POST /post.
        # Dipanggil langsung (bukan lewat HTTP) nilai bawaannya objek Query, bukan list.
        _raw = skip_deposit_ids if isinstance(skip_deposit_ids, (list, tuple)) else []
        _skip = [s.strip() for v in _raw for s in str(v).split(",") if s.strip()]
        plan = await plan_so_deposit_application(conn, ctx["tenant_id"], invoice_id, outstanding, _skip)
    return {
        "success": True,
        "data": {
            "invoice_id": str(invoice_id),
            "sales_order_id": str(inv["sales_order_id"]) if inv["sales_order_id"] else None,
            "skip_deposit_ids": _skip,
            "outstanding": outstanding,
            "total_planned": sum(p["planned_amount"] for p in plan),
            "deposits": plan,
        },
    }


async def muat_pdf_faktur(conn, ctx, invoice_id, template=None) -> dict:
    """Konteks PDF faktur (P3 SO-dokumen: SATU sumber). Dipindah VERBATIM dari get_invoice_pdf
    (blok acquire + cetak/rekening/has_cents/pilih template). -> {invoice_data, tpl, invoice}."""
    # Fetch invoice with full details
    invoice = await conn.fetchrow(
        """
        SELECT si.*, so.order_number AS sales_order_number,
               c.alamat  AS pelanggan_alamat,
               c.telepon AS pelanggan_telepon,
               c.tax_id  AS pelanggan_npwp
          FROM sales_invoices si
          LEFT JOIN sales_orders so ON so.id = si.sales_order_id AND so.tenant_id = si.tenant_id
          LEFT JOIN customers c ON c.id = si.customer_id
         WHERE si.id = $1 AND si.tenant_id = $2
    """,
        invoice_id,
        ctx["tenant_id"],
    )

    if not invoice:
        raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

    # Cabang dan alamat bank untuk blok pembayaran.
    #
    # Faktur TIDAK menyimpan tautan ke rekening -- hanya tiga medan
    # teks payment_bank_name/account_number/account_holder. Jadi
    # cabangnya diturunkan dengan mencocokkan NOMOR REKENING di dalam
    # tenant yang sama. Kalau tak ketemu, medan teks faktur dicetak apa
    # adanya: faktur lama tetap tercetak seperti sebelumnya, tidak
    # tiba-tiba kehilangan blok banknya.
    bank_row = None
    if invoice["payment_account_number"]:
        bank_row = await conn.fetchrow(
            """
            SELECT bank_branch, bank_address FROM bank_accounts
             WHERE tenant_id = $1 AND account_number = $2
             ORDER BY is_default DESC, updated_at DESC LIMIT 1
            """,
            ctx["tenant_id"],
            invoice["payment_account_number"],
        )

    # Nomor surat jalan untuk cetakan.
    #
    # ARAHNYA TERBALIK dari dugaan awal: pengiriman lahir DARI faktur
    # (invoice_fulfillments.invoice_id -> faktur), bukan faktur dari
    # pengiriman. Jadi saat faktur DIBUAT nomor DO memang belum ada,
    # dan pengisian otomatis saat create mustahil. Yang bisa: saat
    # MENCETAK, faktur yang sudah dikirim sudah punya nomornya.
    #
    # Nilai yang ditulis pengguna MENANG; turunan ini hanya mengisi
    # kekosongan, dan TIDAK disalin ke kolom -- kalau pengiriman
    # kemudian di-void, cetakan berikutnya ikut berubah sendiri.
    no_surat_jalan = invoice["delivery_order_no"]
    if not no_surat_jalan:
        no_surat_jalan = await conn.fetchval(
            """
            SELECT fulfillment_number FROM invoice_fulfillments
             WHERE invoice_id = $1 AND tenant_id = $2 AND voided_at IS NULL
             ORDER BY fulfillment_date DESC, created_at DESC LIMIT 1
            """,
            invoice_id,
            ctx["tenant_id"],
        )

    # Fetch items
    items = await conn.fetch(
        """
        SELECT * FROM sales_invoice_items
        WHERE invoice_id = $1 ORDER BY line_number
    """,
        invoice_id,
    )

    # Pure Ledger: derive amount_paid via compute_ar_outstanding() DB function
    pdf_ar_row = await conn.fetchrow(
        """
        SELECT paid_amount, outstanding
        FROM compute_ar_outstanding($1)
        WHERE invoice_id = $2
    """,
        ctx["tenant_id"],
        invoice_id,
    )
    # If no row from function: invoice is fully paid (outstanding=0) or draft/void
    if pdf_ar_row:
        pdf_amount_paid = float(
            invoice["total_amount"] - pdf_ar_row["outstanding"]
        )
    elif invoice["status"] in ("paid",):
        pdf_amount_paid = float(invoice["total_amount"])
    else:
        pdf_amount_paid = 0

    # Cetak per status pembayaran (pemilik 27 Sep): riwayat = cabang compute_ar_outstanding yang sama;
    # tanggal cetak = tanggal bisnis tenant (bukan jam server UTC).
    from ..services import faktur_cetak as _fc
    from ..utils.tanggal_tenant import tanggal_dokumen as _tanggal_dokumen
    _riwayat_cetak = await _fc.riwayat_pembayaran(conn, ctx["tenant_id"], invoice_id)
    _rek_cetak = await _fc.muat_rekening(conn, ctx["tenant_id"])
    _tanggal_cetak = await _tanggal_dokumen(conn, ctx["tenant_id"])
    from ..utils.tanggal_tenant import zona_tenant as _zona_tenant
    _zona_cetak = await _zona_tenant(conn, ctx["tenant_id"])

    # Kop = muat_kop SATU sumber (nama/alamat/telepon/NPWP/logo) + setelan templat B: is_pkp (baris "Tax 11%"), workshop_address &
    # signatory_name (V239; kosong = baris tak dicetak), pdf_template (bawaan tenant, V237).
    from ..services.rekap_pesanan import muat_kop
    tenant_info = await muat_kop(conn, ctx["tenant_id"], "is_pkp", "workshop_address", "signatory_name", "pdf_template")
    # Convert to dict for template
    invoice_data = {
        "id": str(invoice["id"]),
        "invoice_number": invoice["invoice_number"],
        "customer_id": str(invoice["customer_id"])
        if invoice["customer_id"]
        else None,
        "customer_name": invoice["customer_name"],
        "invoice_date": invoice["invoice_date"].isoformat()
        if invoice["invoice_date"]
        else None,
        "due_date": invoice["due_date"].isoformat()
        if invoice["due_date"]
        else None,
        "ref_no": invoice["ref_no"],
        "purchase_order_no": invoice["purchase_order_no"],
        # Nomor pesanan milik KITA (SO tertaut) -- beda dari ref_no (ketikan) dan
        # purchase_order_no (PO pelanggan). Dicetak hanya bila tertaut.
        "sales_order_number": invoice["sales_order_number"],
        # Alamat/telepon/NPWP pelanggan diambil dari kartu pelanggan
        # kalau faktur tidak menyimpannya sendiri.
        #
        # CACAT YANG DITUTUP: rute ini hanya `SELECT si.*` tanpa JOIN
        # ke `customers`, jadi alamat dan telepon pelanggan TIDAK
        # PERNAH sampai ke cetakan -- padahal datanya ada. Terukur
        # pada PT. USAHA LOKA: alamat dan telepon terisi di kartu
        # pelanggan, tapi fakturnya tercetak tanpa keduanya. Bukan
        # data kosong, melainkan medan yang tak pernah diambil.
        "customer_address": invoice["pelanggan_alamat"],
        "customer_phone": invoice["pelanggan_telepon"],
        # Nilai di faktur MENANG (ia potret saat faktur dibuat);
        # kartu pelanggan hanya mengisi kekosongan.
        "customer_npwp": invoice["customer_npwp"] or invoice["pelanggan_npwp"],
        # Nilai CETAK: kolom kalau diisi, kalau tidak nomor pengiriman.
        "delivery_order_no": no_surat_jalan,
        "notes": invoice["notes"],
        "payment_bank_name": invoice["payment_bank_name"],
        "payment_bank_branch": bank_row["bank_branch"] if bank_row else None,
        "payment_bank_address": bank_row["bank_address"] if bank_row else None,
        "payment_account_number": invoice["payment_account_number"],
        "payment_account_holder": invoice["payment_account_holder"],
        "subtotal": invoice["subtotal"],
        "discount_percent": float(invoice["discount_percent"] or 0),
        "discount_amount": invoice["discount_amount"],
        "tax_rate": float(invoice["tax_rate"] or 0),
        "tax_amount": invoice["tax_amount"],
        "total_amount": invoice["total_amount"],
        # V290 ongkir baris sendiri: dicetak sebagai baris "Ongkos kirim"; PPN-nya
        # sudah termasuk di tax_amount. item_discount_total dikirim supaya baris
        # "Diskon item" template A tercetak -- tanpa itu, faktur berdiskon baris
        # mencetak Subtotal - Diskon + PPN != Total.
        "shipping_amount": invoice.get("shipping_amount") or 0,
        "shipping_tax_amount": invoice.get("shipping_tax_amount") or 0,
        "shipping_tax_rate": float(invoice.get("shipping_tax_rate") or 0),
        "item_discount_total": sum((it["discount_amount"] or 0) for it in items),
        **_pdf_dpp_rows(invoice, items),
        "amount_paid": pdf_amount_paid,
        "amount_due": float(pdf_ar_row["outstanding"])
        if pdf_ar_row
        else (
            0
            if invoice["status"] in ("paid",)
            else float(invoice["total_amount"])
        ),
        "status": invoice["status"],
        # tanggal + alasan pembatalan -> baris tanda DIBATALKAN (pdf_service._tanda_batal)
        "voided_at": invoice["voided_at"],
        "voided_reason": invoice["voided_reason"],
        "tenant": tenant_info,
        "items": [
            {
                "id": str(item["id"]),
                "item_code": item["item_code"],
                "description": item["description"],
                "quantity": float(item["quantity"]),
                "unit": item["unit"],
                "unit_price": item["unit_price"],
                "discount_percent": float(item["discount_percent"] or 0),
                "discount_amount": item["discount_amount"],
                "tax_rate": float(item["tax_rate"] or 0),
                "tax_amount": item["tax_amount"],
                "subtotal": item["subtotal"],
                "total": item["total"],
                "line_number": item["line_number"],
                "batch_no": item["batch_no"],
                "exp_date": item["exp_date"],
                "product_name": item["description"],
            }
            for item in items
        ],
    }
    invoice_data["cetak"] = _fc.keadaan_cetak(invoice_data, _tanggal_cetak, _riwayat_cetak, _zona_cetak)
    if invoice_data["cetak"]["selisih_riwayat"] != 0:
        logger.warning("[PDF] faktur %s: Σ riwayat != dibayar (selisih %s)", invoice_id, invoice_data["cetak"]["selisih_riwayat"])
    invoice_data["rekening_pemilik_cetak"] = _fc.pemilik_dari(
        _rek_cetak, invoice_data["payment_bank_name"], invoice_data["payment_account_number"],
        invoice_data["payment_account_holder"])
    invoice_data["catatan_transfer"] = (
        f"Cantumkan nomor faktur {invoice_data['invoice_number']} pada berita transfer."
        if invoice_data["invoice_number"] else None)

    # Generate PDF
    pdf_service = get_pdf_service()
    # 3f: template A mencetak dua desimal HANYA bila faktur ini bersen. Dicetak bulat per
    # baris, faktur bersen (mis. PPN 12% @11/12) menampilkan baris yang tak menjumlah ke Total.
    invoice_data["has_cents"] = pdf_service.money_has_cents(
        *[invoice_data.get(k) for k in (
            "subtotal", "item_discount_total", "discount_amount", "shipping_amount",
            "shipping_tax_amount", "tax_amount", "total_amount", "amount_paid", "amount_due",
            "dpp_harga_jual_total", "dpp_nilai_lain_total",
        )],
        *[it.get(k) for it in invoice_data["items"] for k in ("unit_price", "subtotal", "total")],
    )
    try:
        tpl = pilih_template(
            tenant_info["pdf_template"] or "a", template
        )
    except TemplateTidakDikenal as _e:
        # 422, bukan diam-diam jatuh ke 'a': pengguna yang salah ketik
        # akan menerima faktur bergaya LAIN tanpa tanda apa pun, dan
        # faktur adalah dokumen yang dikirim ke pelanggan.
        raise HTTPException(status_code=422, detail=str(_e))
    # P3 SO-dokumen (03-DOKUMEN): faktur ber-SO -> "Rincian n pembayaran ada di Rekap Pesanan SO-…" (template A);
    # n dari pemuat Rekap yang SAMA dengan dokumen Rekap (bukan hitungan sendiri).
    if invoice["sales_order_id"] and invoice_data.get("sales_order_number"):
        from ..services.rekap_pesanan import muat_rekap_pesanan
        _rk = (await muat_rekap_pesanan(conn, ctx, invoice["sales_order_id"]))["rekap"]
        invoice_data["rekap_pembayaran"] = len(_rk["pembayaran"])
    # 12 Okt 2026 (putusan pemilik, pola SAP/NetSuite/Accurate): No. SPK/kode order = nomor INTERNAL produksi, TIDAK dicetak di dokumen konsumen.
    return {"invoice_data": invoice_data, "tpl": tpl, "invoice": invoice}


@router.get("/{invoice_id}/pdf")
async def get_invoice_pdf(
    request: Request,
    invoice_id: UUID,
    format: Literal["url", "inline"] = Query(
        "url",
        description="Response format: 'url' returns gateway path to the inline PDF (Unit 2), 'inline' returns PDF bytes",
    ),
    template: Optional[str] = Query(
        None,
        description=(
            "Template cetak: 'a' (bawaan lama) atau 'b' (gaya faktur industri). "
            "Kalau tidak dikirim, dipakai setelan tenant `Tenant.pdf_template`. "
            "Parameter ini MENANG atas setelan tenant supaya faktur lama bisa "
            "dicetak ulang dengan tampilan aslinya."
        ),
    ),
):
    """
    Generate PDF for a sales invoice.

    **Format options:**
    - url (default): Returns gateway path (?format=inline) for download/share; needs Bearer auth, no expiry (Unit 2)
    - inline: Returns PDF bytes directly for browser preview

    **Usage:**
    - For download button: use ?format=url and redirect to returned URL
    - For inline preview: use ?format=inline and embed in iframe/viewer
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            _m = await muat_pdf_faktur(conn, ctx, invoice_id, template)
        invoice_data, tpl, invoice = _m["invoice_data"], _m["tpl"], _m["invoice"]

        pdf_service = get_pdf_service()
        pdf_bytes = pdf_service.generate_sales_invoice_pdf(invoice_data, template=tpl)

        # Generate filename
        invoice_num = invoice["invoice_number"] or str(invoice_id)[:8]
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        filename = sanitize_filename(invoice_num) + ".pdf"

        if format == "inline":
            return StreamingResponse(
                BytesIO(pdf_bytes),
                media_type="application/pdf",
                headers={
                    "Content-Disposition": pdf_content_disposition(invoice_num),
                    "Cache-Control": "no-store",  # FIX_LOGO_CACHEBUST 2026-06-16
                },
            )

        # Unit 2: path relatif gateway, BUKAN presign MinIO (mati sejak port
        # publik ditutup 23 Sep) dan tanpa salinan PDF di bucket.
        from ..utils.pdf_url import respons_pdf_url
        return respons_pdf_url("sales-invoices", invoice_id, filename, template)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error generating PDF for invoice {invoice_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal membuat PDF.")


# =============================================================================
# INVOICE ACTIVITY LOG (Tab Aktivitas)
# =============================================================================
@router.get("/{invoice_id}/activity")
async def get_invoice_activity(
    request: Request,
    invoice_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(50, ge=1, le=200),
):
    """Get activity log for a sales invoice — matches Bills pattern exactly."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        offset = (page - 1) * limit

        async with pool.acquire() as conn:
            invoice = await conn.fetchrow(
                """
                SELECT id, invoice_number, status, total_amount, created_at, posted_at, voided_at,
                       voided_reason, created_by, posted_by
                FROM sales_invoices
                WHERE id = $1 AND tenant_id = $2
            """,
                invoice_id,
                ctx["tenant_id"],
            )
            if not invoice:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

            # Helper: resolve user name from user_id (table is "User" with capital U)
            async def resolve_actor(user_id):
                if not user_id:
                    return None
                try:
                    return (await nama_untuk(conn, [user_id], cadangan_email=False)).get(str(user_id)) or None  # 7 Okt: rantai SATU
                except Exception:
                    return None

            activities = []

            # 1. Created
            created_actor = await resolve_actor(invoice["created_by"])
            activities.append(
                {
                    "id": f"{invoice_id}-created",
                    "type": "created",
                    "description": "Faktur dibuat",
                    "actor_name": created_actor,
                    "timestamp": invoice["created_at"].isoformat()
                    if invoice["created_at"]
                    else None,
                    "amount": float(invoice["total_amount"])
                    if invoice["total_amount"]
                    else None,
                    "details": f"Invoice #{invoice['invoice_number']}",
                }
            )

            # 2. Posted (diterbitkan)
            if invoice["posted_at"]:
                posted_actor = await resolve_actor(invoice["posted_by"])
                activities.append(
                    {
                        "id": f"{invoice_id}-posted",
                        "type": "status_changed",
                        "description": "Faktur diterbitkan",
                        "actor_name": posted_actor,
                        "timestamp": invoice["posted_at"].isoformat(),
                        "old_value": "draft",
                        "new_value": "posted",
                    }
                )

            # 3. Voided (dibatalkan)
            if invoice["voided_at"]:
                activities.append(
                    {
                        "id": f"{invoice_id}-voided",
                        "type": "voided",
                        "description": "Faktur dibatalkan",
                        "actor_name": None,
                        "timestamp": invoice["voided_at"].isoformat(),
                        "details": invoice["voided_reason"] or None,
                    }
                )

            # 4. Payments from receive_payments (not deprecated sales_invoice_payments)
            payments = await conn.fetch(
                """
                SELECT rp.id, rp.total_amount as amount, rp.payment_date, rp.payment_method,
                       rp.created_at, rp.created_by,
                       ba.account_name as bank_account_name
                FROM receive_payments rp
                LEFT JOIN receive_payment_allocations rpa ON rpa.payment_id = rp.id
                LEFT JOIN LATERAL (
                    -- rp.bank_account_id = bank_accounts.id (jalur faktur lama) ATAU CoA id (inti create, 29 Sep)
                    SELECT b.account_name FROM bank_accounts b
                    WHERE b.tenant_id = rp.tenant_id AND (b.id = rp.bank_account_id OR b.coa_id = rp.bank_account_id)
                    ORDER BY (b.id = rp.bank_account_id) DESC LIMIT 1
                ) ba ON true
                WHERE rpa.invoice_id = $1 AND rp.status = 'posted'
                ORDER BY rp.created_at DESC
            """,
                invoice_id,
            )
            for p in payments:
                p_actor = await resolve_actor(p["created_by"])
                activities.append(
                    {
                        "id": f"payment-{p['id']}",
                        "type": "payment",
                        "description": f"Pembayaran {label_metode(p['payment_method']).lower()}",
                        "actor_name": p_actor,
                        "timestamp": p["created_at"].isoformat()
                        if p["created_at"]
                        else None,
                        "amount": float(p["amount"]) if p["amount"] else None,
                        "payment_method": p["payment_method"],
                        "bank_account_name": p["bank_account_name"],
                    }
                )

            # Sort by timestamp descending
            activities.sort(key=lambda x: x["timestamp"] or "", reverse=True)

            total = len(activities)  # noqa: F841  # pre-existing unused local
            paginated = activities[offset : offset + limit]

            return {
                "activities": paginated,
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting invoice activity {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat aktivitas faktur.")


# =============================================================================
# INVOICE JOURNAL ENTRIES (Tab Jurnal)
# =============================================================================
@router.get("/{invoice_id}/journals")
async def get_invoice_journals(
    request: Request,
    invoice_id: UUID,
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """Get journal entries related to a sales invoice."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        offset = (page - 1) * limit

        async with pool.acquire() as conn:
            # Verify invoice exists and belongs to tenant
            invoice = await conn.fetchrow(
                """
                SELECT id, invoice_number, journal_id, cogs_journal_id
                FROM sales_invoices
                WHERE id = $1 AND tenant_id = $2
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            if not invoice:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

            # Get journal entries that reference this invoice
            entries = await conn.fetch(
                """
                SELECT
                    je.id,
                    je.journal_number,
                    je.journal_date,
                    je.description,
                    je.source_type,
                    je.status,
                    je.total_debit,
                    je.total_credit,
                    je.created_at,
                    je.reversal_of_id,
                    je.reversed_by_id
                FROM journal_entries je
                WHERE je.tenant_id = $1
                    AND (je.source_id = $2 OR je.id = $3 OR je.id = $4)
                    AND je.status IN ('POSTED', 'VOID')
                ORDER BY je.journal_date DESC, je.created_at DESC
                LIMIT $5 OFFSET $6
                """,
                ctx["tenant_id"],
                invoice_id,
                invoice["journal_id"],
                invoice["cogs_journal_id"],
                limit,
                offset,
            )

            # Get total count
            total = await conn.fetchval(
                """
                SELECT COUNT(*)
                FROM journal_entries je
                WHERE je.tenant_id = $1
                    AND (je.source_id = $2 OR je.id = $3 OR je.id = $4)
                    AND je.status IN ('POSTED', 'VOID')
                """,
                ctx["tenant_id"],
                invoice_id,
                invoice["journal_id"],
                invoice["cogs_journal_id"],
            )

            # Build response with lines for each entry
            result_entries = []
            for entry in entries:
                # Get lines for this journal entry
                lines = await conn.fetch(
                    """
                    SELECT
                        jl.line_number,
                        a.account_code,
                        a.name as account_name,
                        jl.memo,
                        jl.debit,
                        jl.credit
                    FROM journal_lines jl
                    INNER JOIN chart_of_accounts a ON a.id = jl.account_id
                    WHERE jl.journal_id = $1
                    ORDER BY jl.line_number
                    """,
                    entry["id"],
                )

                result_entries.append(
                    {
                        "id": str(entry["id"]),
                        "journal_number": entry["journal_number"],
                        "date": entry["journal_date"].isoformat(),
                        "description": entry["description"],
                        "source_type": entry["source_type"],
                        "status": entry["status"],
                        "total_debit": float(entry["total_debit"]),
                        "total_credit": float(entry["total_credit"]),
                        "is_reversal": entry["reversal_of_id"] is not None,
                        "is_reversed": entry["reversed_by_id"] is not None,
                        "lines": [
                            {
                                "line_number": line["line_number"],
                                "account_code": line["account_code"],
                                "account_name": line["account_name"],
                                "memo": line["memo"],
                                "debit": float(line["debit"]),
                                "credit": float(line["credit"]),
                            }
                            for line in lines
                        ],
                    }
                )

            return {
                "success": True,
                "data": result_entries,
                "total": total or 0,
                "page": page,
                "limit": limit,
                "has_more": (offset + limit) < (total or 0),
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting invoice journals {invoice_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat jurnal.")


# =============================================================================
# SALES INVOICE ATTACHMENTS
# =============================================================================

from ..utils.lampiran_unduh import (  # noqa: E402
    stream_lampiran,
    url_unduh_lampiran,
)

# Unit 1b: url lampiran = path relatif rute download di bawah (stream lewat
# gateway). Presign MinIO mati sejak port publik ditutup (23 Sep).
_SI_ATT_MODUL_URL = "sales-invoices"

# Pagar rute download: lampiran HARUS milik faktur INI dan fakturnya milik
# tenant JWT (predikat eksplisit -- gateway memakai peran BYPASSRLS). Tabel
# sales_invoice_attachments hanya ditulis unggah->storage.upload_file (MinIO),
# jadi storage_type-nya 's3' secara konstruksi; stream_lampiran tetap menolak
# file_path kosong / objek hilang -> 404.
_SI_ATT_SQL_UNDUH = """
    SELECT sa.filename AS file_name, sa.file_path, sa.mime_type AS file_type,
           's3' AS storage_type
    FROM sales_invoice_attachments sa
    JOIN sales_invoices si ON si.id = sa.invoice_id
    WHERE sa.id = $1
      AND sa.invoice_id = $2
      AND si.tenant_id = $3
"""

# #22 (25 Sep 2026): sumber KEDUA = documents yang tertaut lewat
# document_attachments entity_type='sales_invoice' (hub /api/documents attach,
# form lama). Dulu daftar SI hanya membaca sales_invoice_attachments -> baris
# ini tak terlihat di mana pun (kaos INV-2609-0005: 1 baris local), sementara
# beban menampilkannya sebagai `tersedia: false`. Pola sama dengan bills
# (_BILL_ATT_SQL_UNDUH_DOKUMEN): memaku faktur INI + tenant JWT di ketiga
# tabel; tak cocok -> 404.
_SI_ATT_SQL_UNDUH_DOKUMEN = """
    SELECT d.file_name, d.file_path, d.file_type, d.storage_type
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    JOIN sales_invoices si ON si.id = da.entity_id
    WHERE d.id = $1
      AND da.entity_id = $2
      AND da.entity_type = 'sales_invoice'
      AND si.tenant_id = $3
      AND da.tenant_id = $3
      AND d.tenant_id = $3
      AND d.deleted_at IS NULL
"""
_SI_ATT_SQL_DAFTAR_DOKUMEN = """
    SELECT d.id, d.file_name, d.file_size, d.file_type, d.storage_type,
           d.uploaded_at
    FROM document_attachments da
    JOIN documents d ON d.id = da.document_id
    WHERE da.tenant_id = $1 AND da.entity_type = 'sales_invoice'
      AND da.entity_id = $2 AND d.tenant_id = $1 AND d.deleted_at IS NULL
    ORDER BY da.display_order, da.attached_at DESC
"""


def _si_lampiran_tersedia(storage_type) -> bool:
    """Berkasnya bisa diunduh? Hanya baris s3; baris local lama berkasnya
    hilang saat gateway di-recreate (23 Sep) -> FE memberi label, bukan
    tautan mati. Sama dengan `tersedia` beban."""
    return (storage_type or "").lower() == "s3"


@router.post("/{invoice_id}/attachments", status_code=201)
async def upload_invoice_attachment(
    request: Request,
    invoice_id: UUID,
    file: UploadFile = File(..., description="Image or PDF file (max 5MB)"),
):
    """Upload an attachment to a sales invoice (stored in MinIO)."""
    try:
        ctx = get_user_context(request)
        if not ctx["user_id"]:
            raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")

        from ..attachment_limits import baca_lampiran_atau_400

        # L2: satu sumber aturan lampiran (ekstensi + byte awal + 10 MB).
        tipe, content = await baca_lampiran_atau_400(file)

        tenant_id = ctx["tenant_id"]
        user_id = ctx["user_id"]
        pool = await get_pool()

        async with pool.acquire() as conn:
            await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

            inv = await conn.fetchrow(
                "SELECT id FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                invoice_id,
                tenant_id,
            )
            if not inv:
                raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

            storage = get_storage_service()
            result = await storage.upload_file(
                file=file,
                tenant_id=tenant_id,
                category="invoice-attachments",
            )

            import uuid as uuid_mod

            attachment_id = uuid_mod.uuid4()
            await conn.execute(
                """INSERT INTO sales_invoice_attachments (id, invoice_id, tenant_id, filename, file_path, file_size, mime_type, uploaded_by)
                   VALUES ($1, $2, $3, $4, $5, $6, $7, $8)""",
                attachment_id,
                invoice_id,
                tenant_id,
                file.filename,
                result.file_path,
                len(content),
                tipe,
                user_id,
            )

            return {
                "success": True,
                "data": {
                    "id": str(attachment_id),
                    "filename": file.filename,
                    # Unit 1b: path relatif gateway, BUKAN result.url (presign).
                    "url": url_unduh_lampiran(
                        _SI_ATT_MODUL_URL, invoice_id, attachment_id
                    ),
                    "size": len(content),
                    "mime_type": tipe,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(
            f"Error uploading attachment for invoice {invoice_id}: {e}", exc_info=True
        )
        raise HTTPException(status_code=500, detail="Gagal mengunggah lampiran.")


@router.get("/{invoice_id}/attachments")
async def list_invoice_attachments(
    request: Request,
    invoice_id: UUID,
):
    """List attachments for a sales invoice."""
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

        inv = await conn.fetchrow(
            "SELECT id FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
            invoice_id,
            tenant_id,
        )
        if not inv:
            raise HTTPException(status_code=404, detail="Faktur tidak ditemukan.")

        rows = await conn.fetch(
            """SELECT sa.id, sa.filename, sa.file_path, sa.file_size, sa.mime_type, sa.uploaded_at, sa.uploaded_by, COALESCE(NULLIF(trim(up.display_name), ''), NULLIF(trim(u.fullname), ''), NULLIF(trim(u.name), ''), u.email) AS uploaded_by_name FROM sales_invoice_attachments sa LEFT JOIN "User" u ON u.id = sa.uploaded_by::text LEFT JOIN user_profiles up ON up.user_id = u.id WHERE sa.invoice_id = $1 ORDER BY sa.uploaded_at DESC""",
            invoice_id,
        )

        attachments = []
        for r in rows:
            attachments.append(
                {
                    "id": str(r["id"]),
                    "filename": r["filename"],
                    # Unit 1b: path relatif rute download (stream lewat gateway).
                    "url": url_unduh_lampiran(
                        _SI_ATT_MODUL_URL, invoice_id, r["id"]
                    ),
                    "size": r["file_size"],
                    "mime_type": r["mime_type"],
                    "uploaded_at": r["uploaded_at"].isoformat()
                    if r["uploaded_at"]
                    else None,
                    "uploaded_by_name": r["uploaded_by_name"],
                    # sales_invoice_attachments = MinIO secara konstruksi.
                    "tersedia": True,
                }
            )

        # #22: sumber kedua. Galat TIDAK ditelan (beda dengan bills): daftar
        # separuh yang tampak lengkap lebih buruk daripada gagal-muat.
        _seen_ids = {a["id"] for a in attachments}
        for r in await conn.fetch(_SI_ATT_SQL_DAFTAR_DOKUMEN, tenant_id, invoice_id):
            if str(r["id"]) in _seen_ids:
                continue
            attachments.append(
                {
                    "id": str(r["id"]),
                    "filename": r["file_name"],
                    "url": url_unduh_lampiran(
                        _SI_ATT_MODUL_URL, invoice_id, r["id"]
                    ),
                    "size": r["file_size"],
                    "mime_type": r["file_type"],
                    "uploaded_at": r["uploaded_at"].isoformat()
                    if r["uploaded_at"]
                    else None,
                    "uploaded_by_name": None,
                    "tersedia": _si_lampiran_tersedia(r["storage_type"]),
                }
            )

        return {"attachments": attachments}


@router.delete("/{invoice_id}/attachments/{attachment_id}")
async def delete_invoice_attachment(
    request: Request,
    invoice_id: UUID,
    attachment_id: UUID,
):
    """Delete a sales invoice attachment."""
    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]
    pool = await get_pool()

    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{tenant_id}'")

        row = await conn.fetchrow(
            """SELECT sa.id, sa.file_path FROM sales_invoice_attachments sa
               JOIN sales_invoices si ON si.id = sa.invoice_id
               WHERE sa.id = $1 AND sa.invoice_id = $2 AND si.tenant_id = $3""",
            attachment_id,
            invoice_id,
            tenant_id,
        )
        if not row:
            # #22: lampiran sumber kedua (document_attachments) -> LEPAS
            # TAUTAN saja (pola beban): baris `documents` + objek tetap, karena
            # dokumen hub bisa tertaut ke entitas lain. Pagar: faktur INI +
            # tenant di kedua tabel.
            lepas = await conn.fetchval(
                """DELETE FROM document_attachments da
                   USING sales_invoices si
                   WHERE da.document_id = $1 AND da.entity_id = $2
                     AND da.entity_type = 'sales_invoice'
                     AND si.id = da.entity_id AND si.tenant_id = $3
                     AND da.tenant_id = $3
                   RETURNING da.id""",
                attachment_id,
                invoice_id,
                tenant_id,
            )
            if not lepas:
                raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")
            return {"success": True, "message": "Attachment unlinked"}

        storage = get_storage_service()
        try:
            await storage.delete_file(row["file_path"])
        except Exception:
            pass

        await conn.execute(
            "DELETE FROM sales_invoice_attachments WHERE id = $1", attachment_id
        )

        return {"success": True, "message": "Lampiran dihapus"}


@router.get("/{invoice_id}/attachments/{attachment_id}/download")
async def download_invoice_attachment(
    request: Request,
    invoice_id: UUID,
    attachment_id: UUID,
):
    """Stream satu lampiran faktur penjualan lewat gateway (Unit 1b).

    Izin: pola READ `sales_invoice` di permission_middleware (modul yang sama
    dengan GET .../attachments). Objek hilang -> 404 (dulu 500); nama berkas
    disanitasi sebelum masuk header (dulu disalin mentah).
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
                _SI_ATT_SQL_UNDUH, attachment_id, invoice_id, tenant_id
            )
            if not row:
                # #22: sumber kedua; baris local -> stream_lampiran 404
                # "Berkas tidak tersedia".
                row = await conn.fetchrow(
                    _SI_ATT_SQL_UNDUH_DOKUMEN, attachment_id, invoice_id, tenant_id
                )
    if not row:
        raise HTTPException(status_code=404, detail="Lampiran tidak ditemukan.")

    return stream_lampiran(row, get_storage_service())


async def _akui_pendapatan_nonstok(conn, tenant_id: str, invoice_id, user_id, journal_date=None) -> dict:
    """Q-018 (26 Sep 2026): akui pendapatan TERTUNDA untuk baris yang produknya kini NON-STOK.

    Latar terukur: INV-2609-0009 grapgrap di-post saat produknya dilacak stok dengan WAC=0 -> cabang
    "WAC=0 -> revenue deferred"; produk lalu diubah ke non-stok (sebelum penjaga E2b 20 Sep) -> tak ada jalur
    pengiriman -> Rp 1,5 jt terkunci di Pendapatan Diterima Dimuka selamanya.
    Aksi: untuk baris (allocated_amount - recognized_amount) > 0 yang produknya TIDAK dilacak stok, satu jurnal
    INVOICE_REVENUE Dr Pendapatan Diterima Dimuka / Cr Penjualan (akun & nomor RECOG sama dengan jalur /fulfill),
    DRAFT->POSTED (Law 20), cek periode (400), kunci sama dengan /fulfill (Law 13), idempoten (klik kedua 409),
    tercatat di audit_logs. Baris BERSTOK tak disentuh (tetap lewat pengiriman). Pemanggil wajib di dalam transaksi.
    """
    import json
    import uuid

    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))", tenant_id, f"INVOICE_FULFILL:{str(invoice_id)}"
    )
    inv = await conn.fetchrow(
        """SELECT id, invoice_number, invoice_date, status, revenue_status, customer_name
           FROM sales_invoices WHERE id = $1 AND tenant_id = $2""",
        invoice_id, tenant_id,
    )
    if not inv:
        raise HTTPException(404, "Faktur tidak ditemukan")
    if inv["status"] not in ("posted", "partial", "paid"):
        raise HTTPException(409, f"Faktur berstatus {tg.status_id('si', inv['status'])} — hanya faktur terbit yang bisa diakui pendapatannya")
    baris = await conn.fetch(
        """SELECT sii.id, sii.allocated_amount, sii.recognized_amount, sii.description
           FROM sales_invoice_items sii
           LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
           WHERE sii.invoice_id = $1
             AND COALESCE(sii.allocated_amount, 0) - COALESCE(sii.recognized_amount, 0) > 0.005
             AND COALESCE(p.track_inventory, false) = false""",
        invoice_id, tenant_id,
    )
    if not baris:
        raise HTTPException(409, "Tidak ada baris non-stok yang pendapatannya masih tertunda (sudah diakui atau barisnya berstok)")
    jumlah = sum((Decimal(str(b["allocated_amount"])) - Decimal(str(b["recognized_amount"] or 0)) for b in baris), Decimal("0"))
    tgl = journal_date or inv["invoice_date"]
    if await conn.fetchval("SELECT is_period_closed($1, $2)", tenant_id, tgl):
        raise HTTPException(400, f"Periode tanggal {tgl} sudah ditutup/dikunci — pilih tanggal di periode yang masih OPEN")
    deferred_rev_account_id = await _resolve_unearned_revenue(conn, tenant_id)
    sales_account_id = await resolve_account_id_by_role(conn, tenant_id, AccountRole.REVENUE_SALES_GOODS)
    jid = uuid.uuid4()
    nomor = await conn.fetchval("SELECT get_next_journal_number($1, $2, $3)", tenant_id, "RECOG", tgl)
    await conn.execute(
        """INSERT INTO journal_entries (
               id, tenant_id, journal_number, journal_date, description, source_type, source_id, trace_id,
               total_debit, total_credit, status, created_by
           ) VALUES ($1, $2, $3, $4, $5, 'INVOICE_REVENUE', $6, $7, $8, $8, 'DRAFT', $9)""",
        jid, tenant_id, nomor, tgl,
        f"Pengakuan pendapatan baris non-stok {inv['invoice_number']} - {inv['customer_name']}",
        invoice_id, str(uuid.uuid4()), str(jumlah), user_id,
    )
    await conn.execute(
        """INSERT INTO journal_lines (id, journal_id, account_id, memo, debit, credit, line_number) VALUES
           ($1, $2, $3, 'Pendapatan Diterima Dimuka', $5, 0, 1),
           ($4, $2, $6, 'Penjualan', 0, $5, 2)""",
        uuid.uuid4(), jid, deferred_rev_account_id, uuid.uuid4(), str(jumlah), sales_account_id,
    )
    await conn.execute("UPDATE journal_entries SET status = 'POSTED' WHERE id = $1", jid)
    await conn.execute(
        "UPDATE sales_invoice_items SET recognized_amount = allocated_amount WHERE id = ANY($1::uuid[])",
        [b["id"] for b in baris],
    )
    await _update_invoice_fulfillment_status(conn, invoice_id, tenant_id)
    # Tanpa baris BERSTOK tersisa = tak ada yang perlu dikirim -> not_applicable (sama dengan faktur non-stok
    # yang di-post normal); kalau tidak, hitungan qty membuatnya tampil "menunggu pengiriman" selamanya.
    await conn.execute(
        """UPDATE sales_invoices SET fulfillment_status = 'not_applicable'
           WHERE id = $1 AND tenant_id = $2 AND NOT EXISTS (
               SELECT 1 FROM sales_invoice_items sii LEFT JOIN products p ON p.id = sii.item_id AND p.tenant_id = $2
               WHERE sii.invoice_id = $1 AND COALESCE(sii.perlu_kirim, p.track_inventory, false) = true)""",
        invoice_id, tenant_id,
    )
    await conn.execute(
        """INSERT INTO audit_logs (id, "userId", "eventType", entity_type, entity_id, entity_number, tenant_id, source, metadata, success, "createdAt")
           VALUES ($1, $2, 'REVENUE_RECOGNIZED_NON_STOCK', 'sales_invoice', $3, $4, $5, 'api', $6::jsonb, true, NOW())""",
        str(uuid.uuid4()), str(user_id) if user_id else None, str(invoice_id), inv["invoice_number"], tenant_id,
        json.dumps({"journal_id": str(jid), "journal_number": nomor, "amount": str(jumlah), "journal_date": str(tgl),
                    "lines": [str(b["id"]) for b in baris]}),
    )
    return {"invoice_number": inv["invoice_number"], "journal_id": str(jid), "journal_number": nomor,
            "journal_date": str(tgl), "amount": float(jumlah), "lines": len(baris)}


@router.post("/{invoice_id}/recognize-non-stock-revenue")
async def recognize_non_stock_revenue(request: Request, invoice_id: UUID):
    """Q-018: akui pendapatan tertunda baris NON-STOK (lihat _akui_pendapatan_nonstok). Body opsional
    {"journal_date": "YYYY-MM-DD"}; bawaan = tanggal faktur."""
    try:
        from datetime import date as dt_date
        ctx = get_user_context(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        tgl = dt_date.fromisoformat(body["journal_date"]) if (body or {}).get("journal_date") else None
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                hasil = await _akui_pendapatan_nonstok(conn, ctx["tenant_id"], invoice_id, ctx.get("user_id"), tgl)
        return {"success": True, "data": hasil}
    except HTTPException:
        raise
    except ValueError:
        raise HTTPException(400, "journal_date harus YYYY-MM-DD")
    except Exception as e:
        logger.error(f"Error recognize non-stock revenue: {e}", exc_info=True)
        raise HTTPException(500, "Gagal mengakui pendapatan")


def penjaga_kirim_faktur(invoice) -> None:
    """Penjaga status POST /{id}/fulfill (penulis DAN aksi_tersedia `kirim` detail SI tanpa SO, gelombang 3 J1b)."""
    if invoice["status"] not in _so_kirim.FAKTUR_TERBIT_KIRIM:
        raise HTTPException(400, "Hanya faktur terbit (belum lunas, sebagian, atau lunas) yang bisa dikirim.")
    if invoice["fulfillment_status"] not in _so_kirim.KIRIM_TERBUKA:
        raise HTTPException(
            400,
            f"Status pengiriman: {invoice['fulfillment_status']}, tidak bisa dikirim lagi",
        )


from datetime import date as _dt_date_kirim  # noqa: E402


class _KirimBaris(BaseModel):
    model_config = ConfigDict(extra="forbid")
    invoice_item_id: UUID
    quantity: Decimal
    batch_id: Optional[UUID] = None
    serials: Optional[List[str]] = None
    unit: Optional[str] = None   # BUG-451: satuan ketikan ("peti"); kosong = satuan baris faktur

    @model_validator(mode="before")
    @classmethod
    def _arah(cls, v):
        if isinstance(v, dict) and "allocations" in v:
            raise ValueError("allocations: pilih batch per kiriman dengan batch_id; untuk dua batch, kirim dua baris dengan invoice_item_id yang sama.")
        return v


class _KirimBadan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    warehouse_id: Optional[UUID] = None
    fulfillment_date: Optional[_dt_date_kirim] = None
    recognize_revenue: Optional[bool] = True
    idempotency_key: Optional[str] = None
    notes: Optional[str] = None
    items: List[_KirimBaris] = Field(default_factory=list)


def _validasi_kirim(body) -> None:
    """Skema tegas POST /{id}/fulfill: hanya MEMVALIDASI (badan asli tetap dipakai pemanggil). Galat -> 422 VALIDASI_GAGAL berbahasa Indonesia."""
    from pydantic import ValidationError
    if not isinstance(body, dict):
        raise RequestValidationError([{"type": "dict_type", "loc": ("body",), "msg": "Badan harus objek.", "input": None}])
    try:
        _KirimBadan.model_validate(body)
    except ValidationError as e:
        raise RequestValidationError([{**x, "loc": ("body", *x["loc"])} for x in e.errors()])


@router.post("/{invoice_id}/fulfill/preview")
async def preview_fulfill_invoice(request: Request, invoice_id: UUID):
    """PRATINJAU "Kirim barang" faktur (BUG-430): badan = POST /fulfill; inti SAMA di transaksi yang SELALU di-ROLLBACK. 200 walau diblok
    (blocks[] berkode). Kontrak backend/docs/KONTRAK-fulfill-preview-faktur-20261128.md; services/faktur_kirim_pratinjau.py."""
    try:
        from ..services.faktur_kirim_pratinjau import pratinjau_kirim_faktur
        ctx = get_user_context(request)
        try:
            body = await request.json()
        except ValueError:
            body = {}
        _validasi_kirim(body)   # skema tegas SAMA dengan POST /fulfill (d0c7d5bf9): kolom asing/allocations = 422 berarah
        pool = await get_pool()
        async with pool.acquire() as conn:
            tr = conn.transaction()
            await tr.start()
            try:
                await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(ctx["tenant_id"]))

                async def _kunci(c, tid, iid):
                    await c.execute("SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))", tid, f"INVOICE_FULFILL:{str(iid)}")
                data = await pratinjau_kirim_faktur(conn, ctx, invoice_id, body if isinstance(body, dict) else {}, _execute_fulfillment,
                                                    penjaga_kirim_faktur, check_period_is_open, _kunci)
            finally:
                await tr.rollback()  # SELALU: pratinjau tak pernah menulis
        return {"success": True, "data": data}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing fulfill invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(500, "Gagal menampilkan pratinjau pengiriman.")


@router.post("/{invoice_id}/fulfill")
async def fulfill_invoice(request: Request, invoice_id: UUID):
    """
    Fulfill (ship) invoice items — creates COGS journal + inventory outbound + revenue recognition.
    Used for make-to-order after stock is available.
    """
    try:
        from hashlib import sha256
        from datetime import date as dt_date

        ctx = get_user_context(request)
        pool = await get_pool()

        # Badan dibaca manual (hash/idempotensi), tapi DIVALIDASI skema tegas dulu: isian asing (mis. 'allocations') = 422, bukan diabaikan.
        body = await request.json()
        _validasi_kirim(body)
        warehouse_id_str = body.get("warehouse_id")
        # t10b-3b: default = tanggal bisnis tenant, diisi di dalam conn di bawah
        fulfillment_date_str = body.get("fulfillment_date")
        recognize_revenue = body.get("recognize_revenue", True)
        # AS-G12 (23 Okt 2026): dulu HANYA badan (header diabaikan -> agen/Asisten yang mengirim header tak terlindung).
        # Kini SATU pembaca bersama: header dulu, badan cadangan, beda -> 422 IDEMPOTENCY_KEY_MISMATCH.
        from ..services.idem_buat import kunci_dari as _kunci_dari
        client_idempotency_key = _kunci_dari(request, body.get("idempotency_key"))
        notes = body.get("notes")
        req_items = body.get("items", [])

        if not req_items:
            raise HTTPException(400, "Barang wajib diisi.")

        # GUDANG-NONSTOK (2 Nov 2026): gudang wajib HANYA bila ada baris ber-stok -- pagar di _execute_fulfillment (inti,
        # SEMUA pemanggil). Semua baris non-stok (V318) -> tanpa gudang.
        warehouse_id = UUID(warehouse_id_str) if warehouse_id_str else None
        fulfillment_date = (
            dt_date.fromisoformat(fulfillment_date_str) if fulfillment_date_str else None
        )

        async with pool.acquire() as conn:
            if fulfillment_date is None:
                # t10b-3b: tanggal bisnis tenant, bukan UTC
                fulfillment_date = await tanggal_dokumen(conn, ctx["tenant_id"])
                fulfillment_date_str = fulfillment_date.isoformat()
            # BUG-451: satuan ketikan -> satuan baris (penentu SATU dengan pratinjau); diblok = 422 berkode, nol tulis
            from ..services import satuan_kirim as _SK
            req_items, _, _bk = await _SK.terapkan(conn, ctx["tenant_id"], invoice_id,
                                                   [{**i, "quantity": Decimal(str(i["quantity"]))} for i in req_items])
            if _bk:
                from ..services.galat_berkode import GalatBerkode as _GB
                raise _GB(422, _bk[0]["code"], _bk[0]["message"], "items")
            async with conn.transaction():
                # Dual-int advisory lock (Law 13)
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1), hashtext($2))",
                    ctx["tenant_id"],
                    f"INVOICE_FULFILL:{str(invoice_id)}",
                )

                # Validate invoice
                invoice = await conn.fetchrow(
                    """SELECT id, invoice_number, customer_name, total_amount, invoice_date,
                             status, fulfillment_status, warehouse_id
                       FROM sales_invoices WHERE id=$1 AND tenant_id=$2""",
                    invoice_id,
                    ctx["tenant_id"],
                )
                if not invoice:
                    raise HTTPException(404, "Faktur tidak ditemukan.")

                # C5 (26 Sep 2026): hash + idempotensi SEBELUM guard status — replay sesudah terkirim penuh
                # (fulfillment_status 'fulfilled') mengembalikan hasil lama, bukan 400.
                # Compute payload hash
                payload_for_hash = canonical_json(
                    {
                        "warehouse_id": str(warehouse_id) if warehouse_id else None,
                        "fulfillment_date": fulfillment_date_str,
                        "recognize_revenue": recognize_revenue,
                        "items": sorted(
                            [
                                {
                                    "invoice_item_id": str(i["invoice_item_id"]),
                                    "qty": str(i["quantity"]),
                                }
                                for i in req_items
                            ],
                            key=lambda x: x["invoice_item_id"],
                        ),
                    }
                )
                p_hash = sha256(payload_for_hash.encode()).hexdigest()

                # Idempotency check
                idem_key = None
                if client_idempotency_key:
                    idem_key = f"MANUAL_FULFILL:{client_idempotency_key}"
                    existing = await conn.fetchrow(
                        "SELECT id, payload_hash, status, invoice_id FROM invoice_fulfillments WHERE tenant_id=$1 AND idempotency_key=$2 AND status='posted'",
                        ctx["tenant_id"],
                        idem_key,
                    )
                    # C5 (26 Sep 2026): kunci TERIKAT ke faktur — dipakai ulang di faktur lain = 409, bukan
                    # "sudah dikirim" palsu milik faktur lain.
                    if existing and str(existing["invoice_id"]) != str(invoice_id):
                        raise HTTPException(409, "Kunci idempotensi sudah dipakai untuk pengiriman faktur lain")
                    if existing:
                        if existing["payload_hash"] != p_hash:
                            raise HTTPException(
                                409, "Idempotency key conflict: payload berbeda"
                            )
                        return {
                            "success": True,
                            "data": {
                                "fulfillment_id": str(existing["id"]),
                                "message": "Sudah dikirim sebelumnya",
                            },
                        }

                # 26 Sep 2026: faktur yang sudah dibayar sebagian/lunas (DP/pelunasan -> partial/paid) TETAP harus
                # bisa dikirim — pembayaran tak mengubah kewajiban menyerahkan barang (PSAK 72: pendapatan diakui saat
                # serah terima). Dulu hanya 'posted' -> faktur ber-DP tak pernah bisa dikirim.
                penjaga_kirim_faktur(invoice)

                # Period check
                await check_period_is_open(conn, ctx["tenant_id"], fulfillment_date)

                # Build items list
                items_to_fulfill = [
                    {
                        "invoice_item_id": UUID(i["invoice_item_id"]),
                        "quantity": Decimal(str(i["quantity"])),
                        "serials": i.get("serials"),   # Serial S2 (flag serial_v1): nomor seri keluar per baris
                        "batch_id": UUID(str(i["batch_id"])) if i.get("batch_id") else None,   # butir 9: batch pilihan saat kirim
                    }
                    for i in req_items
                ]

                # Execute shared fulfillment
                result = await _execute_fulfillment(
                    conn,
                    ctx["tenant_id"],
                    ctx["user_id"],
                    dict(invoice),
                    items_to_fulfill,
                    warehouse_id,
                    fulfillment_date,
                    recognize_revenue=recognize_revenue,
                    idempotency_key=idem_key,
                    notes=notes,
                    payload_hash=p_hash,
                )

                return {"success": True, "data": result}

    except RequestValidationError:
        raise
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fulfilling invoice {invoice_id}: {e}", exc_info=True)
        raise HTTPException(500, "Gagal mengirim faktur.")


@router.get("/{invoice_id}/fulfillments")
async def get_invoice_fulfillments(request: Request, invoice_id: UUID):
    """Get fulfillment history + per-item summary for an invoice."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Verify invoice exists
            invoice = await conn.fetchrow(
                "SELECT id, fulfillment_status, revenue_status, total_fulfilled_qty, total_recognized_amount FROM sales_invoices WHERE id=$1 AND tenant_id=$2",
                invoice_id,
                ctx["tenant_id"],
            )
            if not invoice:
                raise HTTPException(404, "Faktur tidak ditemukan.")

            # Get fulfillments
            fulfillments = await conn.fetch(
                """
                SELECT f.id, f.fulfillment_number, f.fulfillment_date, f.warehouse_id,
                       w.name AS warehouse_name, f.journal_id, f.revenue_journal_id,
                       f.status, f.notes, f.created_at, f.voided_at, f.voided_reason
                FROM invoice_fulfillments f
                LEFT JOIN warehouses w ON w.id = f.warehouse_id
                WHERE f.invoice_id = $1 AND f.tenant_id = $2
                ORDER BY f.created_at DESC
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            fulfillment_list = []
            for f in fulfillments:
                # Get items per fulfillment
                f_items = await conn.fetch(
                    """
                    SELECT fi.id, fi.invoice_item_id, fi.product_id, sii.description AS product_name,
                           fi.quantity, fi.unit_cost, fi.total_cost, sii.recognized_amount AS revenue_amount
                    FROM invoice_fulfillment_items fi
                    LEFT JOIN sales_invoice_items sii ON sii.id = fi.invoice_item_id
                    WHERE fi.fulfillment_id = $1
                """,
                    f["id"],
                )

                fulfillment_list.append(
                    {
                        **dict(f),
                        "id": str(f["id"]),
                        "warehouse_id": str(f["warehouse_id"])
                        if f["warehouse_id"]
                        else None,
                        "journal_id": str(f["journal_id"]) if f["journal_id"] else None,
                        "revenue_journal_id": str(f["revenue_journal_id"])
                        if f["revenue_journal_id"]
                        else None,
                        "items": [
                            {
                                **dict(fi),
                                "id": str(fi["id"]),
                                "invoice_item_id": str(fi["invoice_item_id"]),
                                "product_id": str(fi["product_id"])
                                if fi["product_id"]
                                else None,
                                "quantity": float(fi["quantity"]),
                                "unit_cost": float(fi["unit_cost"])
                                if fi["unit_cost"]
                                else None,
                                "total_cost": float(fi["total_cost"])
                                if fi["total_cost"]
                                else None,
                                "revenue_amount": float(fi["revenue_amount"])
                                if fi["revenue_amount"]
                                else None,
                            }
                            for fi in f_items
                        ],
                    }
                )

            # Per-item summary
            item_summary = await conn.fetch(
                """
                SELECT si.id, si.description, si.quantity, si.fulfilled_qty,
                       si.allocated_amount, si.recognized_amount,
                       (si.quantity - COALESCE(si.fulfilled_qty, 0)) AS remaining_qty,
                       (COALESCE(si.allocated_amount, 0) - COALESCE(si.recognized_amount, 0)) AS deferred_amount,
                       COALESCE(si.perlu_kirim, p.track_inventory, false) AS requires_fulfillment,
                       COALESCE(p.track_inventory, false) AS dilacak_stok
                FROM sales_invoice_items si
                LEFT JOIN products p ON p.id = si.item_id AND p.tenant_id = $2
                WHERE si.invoice_id = $1
                ORDER BY si.id
            """,
                invoice_id,
                ctx["tenant_id"],
            )

            return {
                "success": True,
                "data": {
                    "invoice_id": str(invoice_id),
                    "fulfillment_status": invoice["fulfillment_status"],
                    "revenue_status": invoice["revenue_status"],
                    "total_fulfilled_qty": float(invoice["total_fulfilled_qty"] or 0),
                    "total_recognized_amount": float(
                        invoice["total_recognized_amount"] or 0
                    ),
                    "fulfillments": fulfillment_list,
                    "item_summary": [
                        {
                            "id": str(s["id"]),
                            "description": s["description"],
                            "quantity": float(s["quantity"]),
                            "fulfilled_qty": float(s["fulfilled_qty"] or 0),
                            "remaining_qty": float(s["remaining_qty"] or 0),
                            "allocated_amount": float(s["allocated_amount"] or 0),
                            "recognized_amount": float(s["recognized_amount"] or 0),
                            "deferred_amount": float(s["deferred_amount"] or 0),
                            # V318: baris ini dikirim lewat Surat Jalan? (stok ATAU non-stok ber-flag saat dibuat)
                            "requires_fulfillment": bool(s["requires_fulfillment"]),
                            # false + requires_fulfillment = kirim TANPA jurnal/stok (non-stok)
                            "tracks_inventory": bool(s["dilacak_stok"]),
                        }
                        for s in item_summary
                    ],
                },
            }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting fulfillments for {invoice_id}: {e}", exc_info=True)
        raise HTTPException(500, "Gagal memuat pengiriman.")


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL FAKTUR PENJUALAN (gelombang 3 J1b, kontrak KONTRAK-jualbeli-aksi-standar-so §2/§5/§6/§8; kunci = KUNCI-aksi-detail-per-modul
# §4, hanya jenis tulis/tulis·kilat, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail);
# isian wajib (alasan, nominal, rekening, tujuan) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_SI = ("terbit", "hapusdraf", "bayar", "kirim", "nk", "void")
KEADAAN_BAYAR_SI = ("RP_INVOICE_DRAFT", "RP_INVOICE_VOID", "RP_NOTHING_DUE", "RP_CUSTOMER_MISSING")


async def aksi_tersedia_si(conn, ctx: dict, invoice) -> dict:
    """{kunci: {tersedia, alasan}} detail faktur. `kirim` ber-SO = penentu kirim SO (FE menavigasi ke kirim SO).
    Pemanggil TIDAK di dalam transaksi."""
    from ..services import aksi_detail as AD
    from ..services import faktur_terbit_rencana as _ftr
    from ..services.pihak_helpers import penjaga_faktur_nk
    from ..services.so_pelunasan import rencana_pelunasan_faktur
    iid = invoice["id"]

    async def terbit(c):  # draf saja menjalankan penentu terbit penuh (bukan draf = penjaga status penulis)
        a = await AD.alasan_galat(lambda: penjaga_terbit_faktur(invoice))
        if a:
            return a
        r = await _ftr.rencana_terbit_ro(c, ctx, iid, [])
        return AD.alasan_blok(r["blocks"], None) if r else None

    async def hapusdraf(c):
        return await AD.alasan_galat(lambda: penjaga_hapus_faktur(invoice))

    async def bayar(c):  # rekening/nominal/tanggal = isian
        return AD.alasan_blok((await rencana_pelunasan_faktur(c, ctx, iid, SIReceivePaymentPreviewRequest()))["blocks"], KEADAAN_BAYAR_SI)

    async def kirim(c):
        if invoice["sales_order_id"]:
            from .sales_orders import alasan_kirim_so
            return await alasan_kirim_so(c, ctx, invoice["sales_order_id"])
        return await AD.alasan_galat(lambda: penjaga_kirim_faktur(invoice))

    async def nk(c):  # barang/nominal/alasan = isian
        return await AD.alasan_galat(lambda: penjaga_faktur_nk(invoice))

    async def void(c):
        return AD.alasan_blok((await _rencana_void_faktur(c, ctx, iid))["blocks"], None)

    fn = {"terbit": terbit, "hapusdraf": hapusdraf, "bayar": bayar, "kirim": kirim, "nk": nk, "void": void}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_SI])

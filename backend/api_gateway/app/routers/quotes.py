"""
Quotes (Penawaran) Router
Pre-sale quotes before conversion to Invoice or Sales Order.
NO journal entries - accounting impact happens on conversion.
"""
from fastapi import APIRouter, HTTPException, Request, Query
from fastapi import Response as _Response
from typing import Optional, Literal
from datetime import date, datetime

from ..utils.tanggal_tenant import tanggal_dokumen
from ..services.pihak_helpers import pelanggan_kanonik_tenant  # pelanggan WAJIB satu tenant (30 Sep)
from ..services import faktur_cetak as _fc_snap
from ..services import uang_presisi as UP  # pembulatan rupiah per tenant (putusan pemilik 4 Nov 2026)
from ..services import teks_galat as tg
from ..services import nomor_dokumen as NOMOR  # BUG-149: nomor dokumen SATU aturan
from ..services.termin_bayar import tentukan_jatuh_tempo
from ..services.penawaran_kedaluwarsa import kedaluwarsa, sql_kedaluwarsa, sql_menunggu_aktif
from ..services.penawaran_kedaluwarsa import AKSI, AMBANG_SEGERA_HABIS, aksi_penawaran, sql_aksi, sql_aksi_berparam
from ..services.sales_doc_calc import (
    LineAmountError, harga_json as _harga_json,
    compute_document, line_net, q2 as _q2, DocumentDiscountError,
)
from ..services.tax_factor import attach_dpp_factors, effective_shipping_code, resolve_shipping_tax, turunkan_tarif_baris
from ..services.pkp_guard import tolak_ppn_bila_non_pkp
from decimal import Decimal, ROUND_HALF_UP
import asyncpg
import logging
import uuid as uuid_module

from ..schemas.quotes import (
    CreateQuoteRequest,
    UpdateQuoteRequest,
    SendQuoteRequest,
    DeclineQuoteRequest,
    VoidQuoteRequest,
    ConvertToInvoiceRequest,
    ConvertToOrderRequest,
    DuplicateQuoteRequest,
    QuoteListResponse,
    QuoteDetailResponse,
    QuoteResponse,
    QuoteSummaryResponse,
    ExpiringQuotesResponse,
    QuoteListItem,
    QuoteDetail,
    QuoteItemResponse,
)

logger = logging.getLogger(__name__)
from ..services import sum_total_berlaku as SG  # BUG-196: satu penentu status berlaku untuk Σ
router = APIRouter()

# Connection pool


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    """Extract user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Perlu masuk (login).")

    user = request.state.user
    tenant_id = user.get("tenant_id")
    user_id = user.get("user_id") or user.get("id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Konteks pengguna tidak sah.")

    return {
        "tenant_id": tenant_id,
        "user_id": uuid_module.UUID(user_id) if user_id else None,
    }


async def _quote_calc(conn, tenant_id, lines, discount_type, discount_value, fixed_amount=None,
                      shipping_amount=0, shipping_tax_code_id=None, quote_id=None) -> dict:
    """3h -- SATU jalan hitung Penawaran: create, update, dan konversi (3g) semuanya lewat
    kalkulator bersama (sama dengan Faktur/SO). Arti kolom Penawaran dipertahankan:
    subtotal = SIGMA neto baris (sesudah diskon baris), line_total = neto baris + PPN baris.
    percentage -> persen atas neto; fixed -> nilainya (atau `fixed_amount` bila diberikan).
    #39: tarif baris diturunkan SERVER dari kode pajak (sama dengan SO #34) -- di sini, jadi
    create, PATCH (termasuk hitung-ulang baris tersimpan), dan konversi ikut semuanya.
    V467: ongkir lewat resolve_shipping_tax YANG SAMA dengan SO/faktur (kode eksplisit; None = ikut barang);
    ongkir TIDAK menerima alokasi diskon dokumen. Ongkir 0 = hasil identik dengan sebelum V467."""
    await turunkan_tarif_baris(conn, tenant_id, lines, "tax_id")
    await attach_dpp_factors(conn, tenant_id, lines, "tax_id")
    _ship = await resolve_shipping_tax(conn, tenant_id, shipping_tax_code_id, lines, shipping_amount or 0, "tax_id")
    dval = Decimal(str(discount_value or 0))
    amt, pct = Decimal("0"), Decimal("0")
    if dval > 0 and discount_type == "percentage":
        pct = dval
    elif dval > 0:
        amt = dval if fixed_amount is None else fixed_amount
    try:
        # presisi: Penawaran baru = presisi tenant; ubah / konversi Penawaran tersimpan bersen = 2 (data lama tak diubah)
        presisi = await (UP.presisi_dari(conn, tenant_id, "quotes", quote_id) if quote_id else UP.presisi_tenant(conn, tenant_id))
        doc = compute_document(lines, doc_discount_amount=amt, doc_discount_percent=pct,
                               shipping_amount=shipping_amount or 0, shipping_tax=_ship, presisi=presisi)
    except DocumentDiscountError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except LineAmountError as e:
        raise HTTPException(status_code=422, detail=str(e))
    for ln in doc["items"]:
        ln["line_total"] = ln["total"]
    return doc


def _ada_ongkir(shipping_amount, shipping_tax_code_id) -> bool:
    return bool(shipping_amount) or bool(shipping_tax_code_id)


async def _tulis_ongkir(conn, quote_id, doc: dict, shipping_tax_code_id) -> None:
    """V467: kolom ongkir ditulis TERPISAH dari INSERT/UPDATE utama dan hanya bila ongkir dipakai (atau pernah
    dipakai): penawaran tanpa ongkir tak menyentuh kolom baru sama sekali."""
    await conn.execute(
        """UPDATE quotes SET shipping_amount = $2, shipping_tax_code_id = $3, shipping_tax_rate = $4,
               shipping_tax_amount = $5, shipping_dpp = $6 WHERE id = $1""",
        quote_id, doc["shipping_amount"],
        uuid_module.UUID(str(shipping_tax_code_id)) if shipping_tax_code_id else None,
        doc["shipping_tax_rate"], doc["shipping_tax_amount"], doc["shipping_dpp"],
    )


async def _salin_ongkir_konversi(conn, tabel: str, doc_id, doc: dict, quote) -> None:
    """V467: dokumen hasil konversi (SO/faktur) menerima ongkir + pilihan kode pajak ongkir Penawaran APA ADANYA
    (kolom V290 yang sama dengan create SO/faktur). Tanpa ongkir di Penawaran -> tidak ada yang ditulis."""
    _ongkir, _kode = _ongkir_tersimpan(quote)
    if not _ada_ongkir(_ongkir, _kode):
        return
    tabel = {"sales_orders": "sales_orders", "sales_invoices": "sales_invoices"}[tabel]
    await conn.execute(
        f"""UPDATE {tabel} SET shipping_amount = $2, shipping_tax_code_id = $3, shipping_tax_rate = $4,
               shipping_tax_amount = $5, shipping_dpp = $6 WHERE id = $1""",
        doc_id, doc["shipping_amount"], uuid_module.UUID(_kode) if _kode else None,
        doc["shipping_tax_rate"], doc["shipping_tax_amount"], doc["shipping_dpp"],
    )


def _ongkir_tersimpan(quote) -> tuple:
    """(ongkir, kode eksplisit) dari baris quotes; aman sebelum V467 (kolom belum ada -> 0/None)."""
    g = quote.get if hasattr(quote, "get") else (lambda k, d=None: d)
    kode = g("shipping_tax_code_id")
    return Decimal(str(g("shipping_amount") or 0)), (str(kode) if kode else None)


def _quote_line(r) -> dict:
    """Baris quote_items tersimpan -> masukan kalkulator."""
    return {
        "item_id": str(r["item_id"]) if r["item_id"] else None,
        "description": r["description"],
        "quantity": r["quantity"],
        "unit": r["unit"],
        "unit_price": r["unit_price"],
        "discount_percent": r["discount_percent"] or 0,
        "tax_id": str(r["tax_id"]) if r["tax_id"] else None,
        "tax_rate": r["tax_rate"] or 0,
        "group_name": r.get("group_name"),
        "sort_order": r.get("sort_order"),
        "jumlah_baris": r.get("jumlah_baris"),  # JUMLAH BARIS (V427)
    }


def _warisi_jumlah_baris_quote(items: list, lama: list) -> None:
    """Suntingan yang mengirim ulang baris TANPA line_amount mewarisi jumlah_baris tersimpan selama qty & harga sama.
    Cocok menurut `id` bila ada; bila tak ada id (form kirim-ulang), menurut keterangan+qty+harga yang sama (sekali pakai).
    qty/harga berubah -> warisan dilepas (kembali qty x harga)."""
    from decimal import Decimal as _D
    by_id = {str(r["id"]): r for r in lama if r.get("jumlah_baris") is not None}
    pakai = set()
    for it in items:
        if it.get("line_amount") is not None or it.get("jumlah_baris") is not None:
            continue
        r = by_id.get(str(it.get("id"))) if it.get("id") else None
        if r is None and not it.get("id"):
            for k, c in by_id.items():
                if k in pakai:
                    continue
                if c["description"] == it.get("description") and _D(str(c["quantity"])) == _D(str(it.get("quantity") or 0)) \
                        and _D(str(c["unit_price"])) == _D(str(it.get("unit_price") if it.get("unit_price") is not None else -1)):
                    r = c
                    pakai.add(k)
                    break
        if r is None:
            continue
        if _D(str(it.get("quantity", r["quantity"]))) == _D(str(r["quantity"])) and \
                _D(str(it.get("unit_price", r["unit_price"]))) == _D(str(r["unit_price"])):
            it["jumlah_baris"] = r["jumlah_baris"]


async def _quote_converted_doc(conn, tenant_id, quote, items) -> dict:
    """3g -- dokumen hasil konversi Penawaran (Faktur ATAU SO) dihitung ulang lewat kalkulator
    bersama, SAMA dengan create Faktur/SO: faktor DPP per kode, diskon dokumen dialokasikan
    SEBELUM PPN, Decimal 2dp. Dulu konversi MENYALIN pajak baris Penawaran (int(), sebelum
    diskon dokumen, tanpa faktor DPP) dan MEMBUANG diskon dokumen Penawaran -- faktur menagih
    lebih dari yang ditawarkan.

    Diskon dokumen Penawaran: 'percentage' -> persen yang sama atas neto baris yang dikonversi;
    'fixed' -> nilainya, dibagi pro rata neto baris bila hanya sebagian baris dikonversi
    (Penawaran berstatus 'converted' sesudahnya, jadi sisanya tak pernah ditagih).

    V467: ongkir Penawaran dibawa UTUH beserta pilihan kode pajaknya apa adanya (NONE tetap NONE, None tetap
    ikut barang) -- juga pada konversi sebagian baris (sesudahnya Penawaran 'converted', ongkir tak ditagih dua kali)."""
    sel = [_quote_line(r) for r in items]
    _ongkir, _kode_ongkir = _ongkir_tersimpan(quote)
    dtype, dval = quote["discount_type"], Decimal(str(quote["discount_value"] or 0))
    fixed = None
    if dval > 0 and dtype != "percentage":
        all_rows = await conn.fetch("SELECT * FROM quote_items WHERE quote_id = $1", quote["id"])
        if len(sel) != len(all_rows):
            presisi = await UP.presisi_dari(conn, tenant_id, "quotes", quote["id"])
            net_all = sum((line_net(_quote_line(r), presisi)["net"] for r in all_rows), Decimal("0"))
            net_sel = sum((line_net(ln, presisi)["net"] for ln in sel), Decimal("0"))
            fixed = dval if net_all == 0 else UP.bulat(dval * net_sel / net_all, presisi)
    return await _quote_calc(conn, tenant_id, sel, dtype, dval, fixed_amount=fixed,
                             shipping_amount=_ongkir, shipping_tax_code_id=_kode_ongkir, quote_id=quote["id"])


def resolve_dp(
    total_amount: int,
    dp_amount: Optional[int],
    dp_percent: Optional[float],
) -> dict:
    """FIX_P2_QUOTEDP 2026-06-16 — resolve canonical down-payment.

    NO-LEDGER: this is purely a number stored on the non-posting quote document.
    Canonical rule: dp_amount is authoritative.
    - If only dp_percent is provided -> dp_amount = round(total * pct / 100, 2).
    - If dp_amount is provided -> keep it, derive dp_percent for display.
    - If neither -> both None (block absent in PDF; byte-identical to pre-change).
    Returns ints for amount (rupiah convention) and float for percent.
    """
    if dp_amount is None and dp_percent is None:
        return {"dp_amount": None, "dp_percent": None}

    total = Decimal(str(total_amount or 0))

    if dp_amount is not None:
        amount = Decimal(str(dp_amount)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
        # derive percent for display (only when total > 0)
        if total > 0:
            pct = (amount / total * 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        else:
            pct = Decimal(str(dp_percent)) if dp_percent is not None else None
        return {
            "dp_amount": int(amount),
            "dp_percent": float(pct) if pct is not None else None,
        }

    # Only dp_percent provided -> compute dp_amount = round(total * pct / 100, 2)
    pct = Decimal(str(dp_percent))
    amount = (total * pct / 100).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return {
        "dp_amount": int(amount.quantize(Decimal("1"), rounding=ROUND_HALF_UP)),
        "dp_percent": float(pct),
    }


# ============================================================================
# LIST & DETAIL ENDPOINTS
# ============================================================================


@router.get("", response_model=QuoteListResponse)
async def list_quotes(
    request: Request,
    # Kosakata = CHECK constraint tabel (hidup di MIGRASI, jadi ia KODE) UNION
    # nilai khusus yang punya CABANG SENDIRI di handler ini. Mengambilnya dari
    # `SELECT DISTINCT status` akan MEMBEKUKAN DRIFT jadi spesifikasi: `posted`
    # ada di constraint sales_invoices tapi nol baris memakainya, dan
    # `unpaid`/`active`/`overdue`/`all` tak pernah tersimpan sebagai nilai kolom
    # sama sekali -- mereka dihitung. Sebelum ini `status` adalah str polos,
    # jadi nilai asing dijawab 200 daftar kosong dan pemanggil tak bisa
    # membedakan "tidak ada data" dari "parameter tidak dimengerti".
    status: Optional[
        Literal["all", "draft", "sent", "viewed", "accepted", "declined",
                "expired", "converted", "void", "invoiced"]
    ] = Query("all"),
    # 13 Okt 2026: pill AKSI -- keanggotaan ditentukan SERVER (tanggal bisnis), nilai asing = 422
    aksi: Optional[Literal["perlu_dikirim", "tunggu_jawaban", "segera_habis", "lewat_masa", "perlu_dipesan"]] = Query(None),
    customer_id: Optional[str] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    search: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(20, ge=1, le=100),
    page: int = Query(1, ge=1),
    offset: int = Query(0, ge=0),
    # 21 Okt 2026 (paginasi seragam, aditif): per_page = alias limit
    per_page: Optional[int] = Query(None, ge=1, le=100),
    # 17 Okt 2026 (PENJUALAN-SERAGAM): sum_total atas SEMUA hasil filter, opt-in (FE: muat pertama saja)
    with_totals: bool = Query(False),
):
    """List quotes with filters."""
    if isinstance(per_page, int):
        limit = per_page
    # Terima 3 konvensi paginasi: skip (warisan) + page/offset (dulu DIABAIKAN diam —
    # hanya skip bekerja). Prioritas: offset > page > skip -> satu OFFSET efektif.
    eff_offset = offset if offset > 0 else ((page - 1) * limit if page > 1 else skip)
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Build query
            conditions = ["tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            # Q-017: SATU aturan (services/penawaran_kedaluwarsa) di tanggal BISNIS tenant -- sekali per permintaan
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])

            # Map frontend status aliases
            if status == "invoiced":
                status = "converted"
            if status == "expired":
                # V421 (14 Okt 2026): kedaluwarsa = TURUNAN tanggal, tak pernah status tersimpan -> alias predikat
                conditions.append(sql_kedaluwarsa(f"${param_idx}"))
                params.append(hari_ini)
                param_idx += 1
            elif status != "all":
                conditions.append(f"status = ${param_idx}")
                params.append(status)
                param_idx += 1
            if aksi in AKSI:  # FastAPI memvalidasi Literal; panggilan langsung tanpa aksi = Query(None)
                _pred, _par = sql_aksi_berparam(aksi, param_idx, hari_ini)
                conditions.append(_pred)
                params.extend(_par)
                param_idx += len(_par)

            if customer_id:
                conditions.append(f"customer_id = ${param_idx}")
                params.append(uuid_module.UUID(customer_id))
                param_idx += 1

            if start_date:
                conditions.append(f"quote_date >= ${param_idx}")
                params.append(start_date)
                param_idx += 1

            if end_date:
                conditions.append(f"quote_date <= ${param_idx}")
                params.append(end_date)
                param_idx += 1

            # U1e: ?search= juga mencocokkan nomor/kode/judul SO HASIL konversi (helper sama dgn 6 modul lain);
            # 17 Okt 2026: predikat dipindah ke services/penawaran_daftar.syarat_cari -- SATU sumber dgn /summary?search=
            from ..services.penawaran_daftar import syarat_cari as _syarat_cari
            _pred_cari, _par_cari = _syarat_cari(search, param_idx)
            if _pred_cari:
                conditions.append(_pred_cari)
                params.extend(_par_cari)
                param_idx += len(_par_cari)

            where_clause = " AND ".join(conditions)

            # Count
            count_query = f"SELECT COUNT(*) FROM quotes WHERE {where_clause}"
            total = await conn.fetchval(count_query, *params)
            jumlah = {}
            if with_totals is True:  # panggilan langsung (uji) = objek Query -> mati; agregat atas WHERE yang SAMA dgn COUNT
                jumlah = {"sum_total": float(await conn.fetchval(
                    f"SELECT COALESCE(SUM(total_amount), 0) FROM quotes WHERE {where_clause} AND {SG.sql_berlaku('quote', 'status', f'${len(params) + 1}')}", *params, hari_ini))}

            # List
            list_query = f"""
                SELECT id, quote_number, quote_date, expiry_date, customer_id, customer_name,
                       subject, subtotal, discount_amount, tax_amount, total_amount,
                       dp_amount, dp_percent, status,
                       converted_to_type, converted_to_id, created_at
                FROM quotes
                WHERE {where_clause}
                ORDER BY created_at DESC, id
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([limit, eff_offset])
            rows = await conn.fetch(list_query, *params)
            from ..services.kode_order import so_hasil_penawaran as _so_hasil
            so_hasil = await _so_hasil(conn, ctx["tenant_id"], [r["id"] for r in rows])  # batch, nol N+1
            from ..services.penawaran_daftar import dokumen_penawaran as _dok_pn, kedaluwarsa_fakta as _kead, position_text as _pos_pn
            dok_pn = await _dok_pn(conn, ctx["tenant_id"], {k: v.get("sales_order_id") for k, v in so_hasil.items()})  # batch, nol N+1

            items = []
            for row in rows:
                is_expired = kedaluwarsa(row["status"], row["expiry_date"], hari_ini)
                items.append(
                    QuoteListItem(
                        id=str(row["id"]),
                        quote_number=row["quote_number"],
                        quote_date=row["quote_date"].isoformat(),
                        expiry_date=row["expiry_date"].isoformat()
                        if row["expiry_date"]
                        else None,
                        customer_id=str(row["customer_id"]),
                        customer_name=row["customer_name"],
                        subject=row["subject"],
                        subtotal=row["subtotal"],
                        discount_amount=row["discount_amount"],
                        tax_amount=row["tax_amount"],
                        total_amount=row["total_amount"],
                        # FIX_P2_QUOTEDP 2026-06-16
                        dp_amount=int(row["dp_amount"]) if row["dp_amount"] is not None else None,
                        dp_percent=float(row["dp_percent"]) if row["dp_percent"] is not None else None,
                        status=row["status"],
                        converted_to_type=row["converted_to_type"],
                        converted_to_id=str(row["converted_to_id"])
                        if row["converted_to_id"]
                        else None,
                        created_at=row["created_at"].isoformat(),
                        is_expired=is_expired,
                        aksi=aksi_penawaran(row["status"], row["expiry_date"], hari_ini, row["converted_to_id"]),
                        **_kead(row["status"], row["expiry_date"], hari_ini),
                        position_text=_pos_pn(row["status"], row["expiry_date"], hari_ini),
                        documents=dok_pn[str(row["id"])], doc_count=len(dok_pn[str(row["id"])]),
                        **so_hasil[str(row["id"])],
                    )
                )

            page = (eff_offset // limit) + 1 if limit > 0 else 1
            total_pages = (total + limit - 1) // limit if limit > 0 else 1

            return QuoteListResponse(
                items=items,
                total=total,
                has_more=(eff_offset + limit) < total,
                page=page,
                limit=limit,
                total_pages=total_pages,
                **jumlah,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing quotes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat daftar penawaran.")


@router.get("/next-number")
async def nomor_penawaran_berikut(request: Request, tanggal: Optional[str] = Query(None, alias="date", max_length=10)):
    """BUG-149: nomor otomatis BERIKUTNYA untuk form (PERKIRAAN: hanya baca, seri tak dimakan; penulis paralel bisa mengambilnya dulu)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        return {"success": True, "data": {"number": await NOMOR.pratinjau(conn, ctx["tenant_id"], "quote", tanggal), "estimated": True}}


@router.get("/defaults")
async def get_quote_defaults(request: Request, customer_id: Optional[str] = None):
    """Q6 (3 Okt 2026): default form Penawaran CW -- bentuk SAMA dengan /sales-orders/defaults (dp_percent,
    receiving_account; null = tak ada default) + opening_text/closing_text {value, source} + validity_days
    {value, source, expiry_date}. Nol tulis."""
    from ..services.default_dokumen import default_penawaran
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await default_penawaran(conn, ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]),
                                       customer_id)
    return {"success": True, "data": data}


@router.get("/expiring", response_model=ExpiringQuotesResponse)
async def get_expiring_quotes(
    request: Request, days: int = Query(7, ge=1, le=30, description="Days until expiry")
):
    """Get quotes expiring within specified days."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Q-017: menunggu jawaban (sent/viewed), BELUM kedaluwarsa, habis dalam `days` hari — tanggal BISNIS
            hari_ini = await tanggal_dokumen(conn, ctx["tenant_id"])
            query = f"""
                SELECT id, quote_number, customer_name, expiry_date, total_amount
                FROM quotes
                WHERE tenant_id = $1
                AND {sql_menunggu_aktif("$3")}
                AND expiry_date IS NOT NULL
                AND expiry_date <= $3::date + ($2::INTEGER)
                ORDER BY expiry_date ASC
            """
            rows = await conn.fetch(query, ctx["tenant_id"], days, hari_ini)

            items = []
            for row in rows:
                days_until = (row["expiry_date"] - hari_ini).days
                items.append(
                    {
                        "id": str(row["id"]),
                        "quote_number": row["quote_number"],
                        "customer_name": row["customer_name"],
                        "expiry_date": row["expiry_date"].isoformat(),
                        "total_amount": row["total_amount"],
                        "days_until_expiry": days_until,
                    }
                )

            return ExpiringQuotesResponse(success=True, data=items, total=len(items))

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting expiring quotes: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat penawaran yang segera kedaluwarsa.")


@router.get("/summary", response_model=QuoteSummaryResponse)
async def get_quote_summary(request: Request, search: Optional[str] = Query(None)):
    """Get quote statistics summary. ?search= (17 Okt 2026, chip dalam konteks cari): predikat SAMA dgn daftar
    (services/penawaran_daftar.syarat_cari); membatasi SEMUA hitungan/nilai (semuanya berbasis baris penawaran)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            from ..services.penawaran_daftar import syarat_cari as _syarat_cari
            _pred_cari, _par_cari = _syarat_cari(search, 4)  # $1 tenant, $2 hari ini, $3 ambang
            query = """
                SELECT
                    COUNT(*) as total_quotes,
                    COUNT(*) FILTER (WHERE status = 'draft') as draft_count,
                    COUNT(*) FILTER (WHERE status = 'sent') as sent_count,
                    COUNT(*) FILTER (WHERE status = 'accepted') as accepted_count,
                    COUNT(*) FILTER (WHERE status = 'declined') as declined_count,
                    COUNT(*) FILTER (WHERE {lewat}) as expired_count,  -- V421: turunan tanggal (= expired_pending_count)
                    COUNT(*) FILTER (WHERE status = 'converted') as converted_count,
                    COUNT(*) FILTER (WHERE status = 'viewed') as viewed_count,
                    COUNT(*) FILTER (WHERE status = 'void') as void_count,
                    COALESCE(SUM(total_amount), 0) as total_value,
                    COALESCE(SUM(total_amount) FILTER (WHERE status = 'accepted'), 0) as accepted_value,
                    COALESCE(SUM(total_amount) FILTER (WHERE status = 'sent'), 0) as pending_value,
                    COALESCE(SUM(total_amount) FILTER (WHERE status <> 'void'), 0) as active_value,
                    COALESCE(SUM(total_amount) FILTER (WHERE status = 'void'), 0) as void_value,
                    -- Q-017: medan BARU dengan SATU aturan (services/penawaran_kedaluwarsa); medan lama tetap artinya
                    COUNT(*) FILTER (WHERE {aktif}) as pending_active_count,
                    COALESCE(SUM(total_amount) FILTER (WHERE {aktif}), 0) as pending_active_value,
                    COUNT(*) FILTER (WHERE {lewat}) as expired_pending_count,
                    COALESCE(SUM(total_amount) FILTER (WHERE {lewat}), 0) as expired_pending_value,
                    -- 13 Okt 2026: pill AKSI (sql_aksi, sama dengan ?aksi= daftar)
                    {aksi_kolom}
                FROM quotes
                WHERE tenant_id = $1{cari}
            """.format(aktif=sql_menunggu_aktif("$2"), lewat=sql_kedaluwarsa("$2"), cari=(f" AND {_pred_cari}" if _pred_cari else ""),
                       aksi_kolom=",\n".join(
                           f"COUNT(*) FILTER (WHERE {sql_aksi(k, '$2', '$3')}) as {k}_count, "
                           f"COALESCE(SUM(total_amount) FILTER (WHERE {sql_aksi(k, '$2', '$3')}), 0) as {k}_value"
                           for k in AKSI))
            row = await conn.fetchrow(query, ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]),
                                      AMBANG_SEGERA_HABIS, *_par_cari)

            return QuoteSummaryResponse(
                success=True,
                data={
                    "total_quotes": row["total_quotes"],
                    "draft_count": row["draft_count"],
                    "sent_count": row["sent_count"],
                    "accepted_count": row["accepted_count"],
                    "declined_count": row["declined_count"],
                    "expired_count": row["expired_count"],
                    "converted_count": row["converted_count"],
                    "viewed_count": row["viewed_count"],
                    "void_count": row["void_count"],
                    "total_value": row["total_value"],
                    "accepted_value": row["accepted_value"],
                    "pending_value": row["pending_value"],
                    "active_value": row["active_value"],
                    "void_value": row["void_value"],
                    "pending_active_count": row["pending_active_count"],
                    "pending_active_value": row["pending_active_value"],
                    "expired_pending_count": row["expired_pending_count"],
                    "expired_pending_value": row["expired_pending_value"],
                    **{f"{k}_{m}": row[f"{k}_{m}"] for k in AKSI for m in ("count", "value")},
                },
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting quote summary: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat ringkasan penawaran.")


@router.get("/{quote_id}", response_model=QuoteDetailResponse)
async def get_quote_detail(request: Request, quote_id: str):
    """Get quote detail with items."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            # Get quote header
            quote_query = """
                SELECT * FROM quotes
                WHERE id = $1 AND tenant_id = $2
            """
            quote = await conn.fetchrow(
                quote_query, uuid_module.UUID(quote_id), ctx["tenant_id"]
            )

            if not quote:
                raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

            # Get items
            items_query = """
                SELECT qi.*, p.nama_produk AS product_name
                FROM quote_items qi
                LEFT JOIN products p ON p.id = qi.item_id AND p.tenant_id = $2
                WHERE qi.quote_id = $1
                ORDER BY qi.sort_order, qi.id
            """
            items = await conn.fetch(items_query, uuid_module.UUID(quote_id), ctx["tenant_id"])

            # Q-017: SATU aturan (services/penawaran_kedaluwarsa) di tanggal BISNIS tenant
            from ..services.penawaran_daftar import kedaluwarsa_fakta as _kead_detail, position_text as _pos_detail
            _hari_detail = await tanggal_dokumen(conn, ctx["tenant_id"])
            is_expired = kedaluwarsa(quote["status"], quote["expiry_date"], _hari_detail)
            # Q5 (3 Okt): kontak + nama usaha untuk pesan Kirim -- sumber & aturan SAMA dgn bundel SO /documents
            _telp = await conn.fetchval(
                """SELECT COALESCE(mobile_phone, phone, telepon) FROM customers WHERE id = $1 AND tenant_id = $2""",
                quote["customer_id"], ctx["tenant_id"]) if quote["customer_id"] else None
            _usaha = (await conn.fetchval('SELECT display_name FROM "Tenant" WHERE id = $1', ctx["tenant_id"])) \
                or ctx["tenant_id"]
            from ..services.kode_order import so_hasil_penawaran as _so_hasil
            _so = (await _so_hasil(conn, ctx["tenant_id"], [quote["id"]]))[str(quote["id"])]
            from ..services.penawaran_daftar import dokumen_penawaran as _dok_pn_d
            _dok = (await _dok_pn_d(conn, ctx["tenant_id"], {str(quote["id"]): _so.get("sales_order_id")}))[str(quote["id"])]

            return QuoteDetailResponse(
                success=True,
                data=QuoteDetail(
                    aksi_tersedia=await aksi_tersedia_pn(conn, ctx, quote),  # gelombang 3 J1b: satu transaksi READ ONLY
                    id=str(quote["id"]),
                    quote_number=quote["quote_number"],
                    quote_date=quote["quote_date"].isoformat(),
                    expiry_date=quote["expiry_date"].isoformat()
                    if quote["expiry_date"]
                    else None,
                    customer_id=str(quote["customer_id"]),
                    customer_name=quote["customer_name"],
                    customer_email=quote["customer_email"],
                    reference=quote["reference"],
                    subject=quote["subject"],
                    subtotal=quote["subtotal"],
                    discount_type=quote["discount_type"],
                    discount_value=float(quote["discount_value"]),
                    discount_amount=quote["discount_amount"],
                    tax_amount=quote["tax_amount"],
                    total_amount=quote["total_amount"],
                    # V467: ongkir; pilihan eksplisit vs kode efektif = dua kunci (pola SO GET)
                    shipping_amount=int(_ongkir_tersimpan(quote)[0]),
                    shipping_tax_code_id=_ongkir_tersimpan(quote)[1],
                    shipping_tax_amount=int(quote.get("shipping_tax_amount") or 0),
                    shipping_tax_code_id_effective=effective_shipping_code(
                        _ongkir_tersimpan(quote)[1], [dict(i) for i in items], "tax_id", _ongkir_tersimpan(quote)[0]),
                    # FIX_P2_QUOTEDP 2026-06-16 — down-payment (NO-LEDGER, display only)
                    dp_amount=int(quote["dp_amount"]) if quote["dp_amount"] is not None else None,
                    dp_percent=float(quote["dp_percent"]) if quote["dp_percent"] is not None else None,
                    status=quote["status"],
                    converted_to_type=quote["converted_to_type"],
                    converted_to_id=str(quote["converted_to_id"])
                    if quote["converted_to_id"]
                    else None,
                    converted_at=quote["converted_at"].isoformat()
                    if quote["converted_at"]
                    else None,
                    notes=quote["notes"],
                    terms=quote["terms"],
                    footer=quote["footer"],
                    opening_text=quote["opening_text"],
                    closing_text=quote["closing_text"],
                    # BATCH1 B1: quote IS the DP tagih instrument -> surface the transfer rekening
                    payment_bank_name=quote["payment_bank_name"],
                    payment_account_number=quote["payment_account_number"],
                    payment_account_holder=quote["payment_account_holder"],
                    # 4 medan teks lama sudah dioper eksplisit di atas -> jangan dobel (TypeError, ditangkap nyata kaos)
                    **{k: v for k, v in _surat_keluaran(quote).items() if k not in _TEKS_LAMA},
                    items=[
                        QuoteItemResponse(
                            id=str(item["id"]),
                            item_id=str(item["item_id"]) if item["item_id"] else None,
                            description=item["description"],
                            product_name=item["product_name"],
                            quantity=float(item["quantity"]),
                            unit=item["unit"],
                            unit_price=_harga_json(item["unit_price"]),
                            line_amount=float(item["jumlah_baris"]) if item.get("jumlah_baris") is not None else None,
                            discount_percent=float(item["discount_percent"]),
                            tax_id=str(item["tax_id"]) if item["tax_id"] else None,
                            tax_rate=float(item["tax_rate"]),
                            tax_amount=item["tax_amount"],
                            line_total=item["line_total"],
                            group_name=item["group_name"],
                            sort_order=item["sort_order"],
                        )
                        for item in items
                    ],
                    created_at=quote["created_at"].isoformat(),
                    updated_at=quote["updated_at"].isoformat(),
                    created_by=str(quote["created_by"])
                    if quote["created_by"]
                    else None,
                    sent_at=quote["sent_at"].isoformat() if quote["sent_at"] else None,
                    viewed_at=quote["viewed_at"].isoformat()
                    if quote["viewed_at"]
                    else None,
                    accepted_at=quote["accepted_at"].isoformat()
                    if quote["accepted_at"]
                    else None,
                    declined_at=quote["declined_at"].isoformat()
                    if quote["declined_at"]
                    else None,
                    declined_reason=quote["declined_reason"],
                    is_expired=is_expired,
                    **_kead_detail(quote["status"], quote["expiry_date"], _hari_detail),
                    aksi=aksi_penawaran(quote["status"], quote["expiry_date"], _hari_detail, quote["converted_to_id"]),
                    position_text=_pos_detail(quote["status"], quote["expiry_date"], _hari_detail),
                    documents=_dok, doc_count=len(_dok),
                    customer_phone=_telp or None,
                    business_name=_usaha,
                    **_so,
                ),
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting quote detail: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memuat detail penawaran.")


# ============================================================================
# CREATE, UPDATE, DELETE ENDPOINTS
# ============================================================================


_TEKS_LAMA = ("opening_text", "closing_text", "notes", "terms")


def _surat_keluaran(quote) -> dict:
    """6 Okt 2026: medan surat + `<medan>_source` + terbilang total untuk GET detail."""
    from ..services.penawaran_surat import keluaran
    from ..utils.terbilang import terbilang
    out = keluaran(quote)
    out["total_in_words"] = terbilang(int(quote["total_amount"] or 0))  # sudah berakhiran "Rupiah"
    return out


@router.post("", response_model=QuoteResponse)
async def create_quote(request: Request, body: CreateQuoteRequest, response: _Response = None):
    """Create a new quote (draft status).
    X-Idempotency-Key opsional (4 Okt 2026, MASTER GO): klik ganda = 1 draf; badan beda = 409 (services/idem_buat)."""
    try:
        ctx = get_user_context(request)
        from ..services import idem_buat
        _kunci = idem_buat.kunci_dari(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                _kp, _sd, _lama = await idem_buat.mulai(conn, ctx, _kunci, "QUOTE_CREATE", body, "quotes", "quote",
                                                        response)
                if _lama is not None:
                    return _lama
                quote_id, data = await buat_penawaran_inti(conn, ctx, body)
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_CREATE", QuoteResponse(
                    success=True, message="Penawaran dibuat", data=data), quote_id)

    except HTTPException:
        raise
    except Exception as e:
        galat_nomor = NOMOR.dari_pelanggaran_unik(e)
        if galat_nomor:
            raise galat_nomor from e
        logger.error(f"Error creating quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat penawaran.")


async def buat_penawaran_inti(conn, ctx: dict, body: CreateQuoteRequest) -> tuple:
    """Tulis SATU penawaran draf di transaksi PEMANGGIL (POST /quotes dan Milkybook v2 buat atomik, 1 Nov 2026):
    nomor, hitung, PPN non-PKP, DP, pelanggan milik tenant, ongkir V467, isian surat, baris. -> (quote_id, data respons)."""
    # Generate quote number
    quote_number = await NOMOR.tetapkan_nomor(conn, ctx["tenant_id"], "quote", getattr(body, "quote_number", None), tanggal=getattr(body, "quote_date", None))

    # 3h: kalkulator bersama (sales_doc_calc; HALF_UP 2dp).
    _doc = await _quote_calc(
        conn, ctx["tenant_id"], [item.model_dump() for item in body.items],
        body.discount_type, body.discount_value,
        shipping_amount=body.shipping_amount, shipping_tax_code_id=body.shipping_tax_code_id,
    )
    # #39: tenant non-PKP tak boleh menawarkan PPN (sama dengan SO #34 / faktur).
    await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], _doc["tax_amount"])
    calculated_items = _doc["items"]
    totals = {
        "subtotal": _doc["net_subtotal"],
        "discount_amount": _doc["doc_discount"],
        "tax_amount": _doc["tax_amount"],
        "total_amount": _doc["total_amount"],
    }

    # FIX_P2_QUOTEDP 2026-06-16 — resolve canonical down-payment (NO-LEDGER)
    dp = resolve_dp(
        totals["total_amount"], body.dp_amount, body.dp_percent
    )

    # Pelanggan WAJIB milik tenant ini (30 Sep 2026; dulu hanya format UUID).
    body.customer_id = await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], body.customer_id)
    # Auto-resolve customer_name if not provided
    if not body.customer_name and body.customer_id:
        cust = await conn.fetchrow(
            "SELECT nama FROM customers WHERE id = $1 AND tenant_id = $2",
            uuid_module.UUID(body.customer_id),
            ctx["tenant_id"],
        )
        if cust:
            body.customer_name = cust["nama"]

    # Create quote
    quote_id = uuid_module.uuid4()
    await conn.execute(
        """
        INSERT INTO quotes (
            id, tenant_id, quote_number, quote_date, expiry_date,
            customer_id, customer_name, customer_email,
            reference, subject,
            subtotal, discount_type, discount_value, discount_amount,
            tax_amount, total_amount, status,
            notes, terms, footer, opening_text, closing_text,
            payment_bank_name, payment_account_number, payment_account_holder, created_by,
            dp_amount, dp_percent
        ) VALUES (
            $1, $2, $3, $4, $5,
            $6, $7, $8,
            $9, $10,
            $11, $12, $13, $14,
            $15, $16, 'draft',
            $17, $18, $19, $20, $21,
            $22, $23, $24, $25,
            $26, $27
        )
    """,
        quote_id,
        ctx["tenant_id"],
        quote_number,
        body.quote_date,
        body.expiry_date,
        uuid_module.UUID(body.customer_id),
        body.customer_name,
        body.customer_email,
        body.reference,
        body.subject,
        totals["subtotal"],
        body.discount_type,
        body.discount_value,
        totals["discount_amount"],
        totals["tax_amount"],
        totals["total_amount"],
        body.notes,
        body.terms,
        body.footer,
        body.opening_text,
        body.closing_text,
        body.payment_bank_name,
        body.payment_account_number,
        await _fc_snap.pemilik_cetak(conn, ctx["tenant_id"], body.payment_bank_name, body.payment_account_number, body.payment_account_holder),  # 28 Sep: snapshot pemilik rekening, bukan nama akun
        ctx["user_id"],
        # FIX_P2_QUOTEDP 2026-06-16 (NUMERIC columns expect Decimal/None)
        Decimal(str(dp["dp_amount"])) if dp["dp_amount"] is not None else None,
        Decimal(str(dp["dp_percent"])) if dp["dp_percent"] is not None else None,
    )
    if _ada_ongkir(body.shipping_amount, body.shipping_tax_code_id):
        await _tulis_ongkir(conn, quote_id, _doc, body.shipping_tax_code_id)  # V467

    # 6 Okt 2026: isian SURAT (up., pembuka/penutup, catatan khusus, S&K, penanda tangan) -- SNAPSHOT dari
    # bawaan (default_penawaran) untuk medan yang tak dikirim; sumber per medan (services/penawaran_surat).
    from ..services import penawaran_surat as _surat
    from ..services.default_dokumen import default_penawaran as _bawaan_pnw
    await _surat.terapkan(conn, ctx["tenant_id"], quote_id, body, await _bawaan_pnw(
        conn, ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]), body.customer_id), buat=True)

    from ..utils.urutan_baris import urutan_isian
    _urut = urutan_isian(body.items)
    # Create items
    for idx, item in enumerate(calculated_items):
        await conn.execute(
            """
            INSERT INTO quote_items (
                id, quote_id, item_id, description,
                quantity, unit, unit_price, discount_percent,
                tax_id, tax_rate, tax_amount, line_total,
                group_name, sort_order, jumlah_baris
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
            )
        """,
            uuid_module.uuid4(),
            quote_id,
            uuid_module.UUID(item["item_id"])
            if item.get("item_id")
            else None,
            item["description"],
            item["quantity"],
            item.get("unit"),
            item["unit_price"],
            item.get("discount_percent", 0),
            uuid_module.UUID(item["tax_id"])
            if item.get("tax_id")
            else None,
            item.get("tax_rate", 0),
            item["tax_amount"],
            item["line_total"],
            item.get("group_name"),
            _urut[idx],  # 6 Okt 2026: indeks bila klien tak mengirim sort_order (bawaan skema 0)
            item["line_amount"] if item.get("line_amount") is not None else item.get("jumlah_baris"),  # JUMLAH BARIS (V427)
        )

    return quote_id, {
        "id": str(quote_id),
        "quote_number": quote_number,
        "total_amount": totals["total_amount"],
        # FIX_P2_QUOTEDP 2026-06-16
        "dp_amount": dp["dp_amount"],
        "dp_percent": dp["dp_percent"],
    }


@router.post("/calculate")
async def calculate_quote(request: Request, body: CreateQuoteRequest):
    """Pratinjau Penawaran TANPA menyimpan: _quote_calc + resolve_dp + penjaga PPN non-PKP YANG SAMA dengan create
    (pola SO /calculate). KONTRAK: mengembalikan PERSIS yang akan disimpan create. Nol tulis."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        _doc = await _quote_calc(conn, ctx["tenant_id"], [item.model_dump() for item in body.items],
                                 body.discount_type, body.discount_value,
                                 shipping_amount=body.shipping_amount, shipping_tax_code_id=body.shipping_tax_code_id)
        from ..services.pkp_guard import tolak_ppn_bila_non_pkp as _non_pkp
        await _non_pkp(conn, ctx["tenant_id"], _doc["tax_amount"])
        from ..services import harga_minimum as HMN
        from ..services import jual_bawah_hpp as JB
        _peringatan = await JB.peringatan_jual(conn, ctx["tenant_id"], request.state.user, JB.baris_dari_hasil(_doc["items"]))  # BUG-207
        _peringatan = _peringatan + await HMN.peringatan_jual(conn, ctx["tenant_id"], body.customer_id, body.quote_date, HMN.baris_dari_hasil(_doc["items"]))  # BUG-040
        from ..services import dimensi_barang as DIMB
        _peringatan = _peringatan + await DIMB.peringatan_baris(conn, ctx["tenant_id"], [i.model_dump() for i in body.items], "jual")  # V517
    dp = resolve_dp(_doc["total_amount"], body.dp_amount, body.dp_percent)
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    return {"success": True, "data": {
        "peringatan": _peringatan,  # BUG-207: jual di bawah HPP (konfirmasi, bukan blok)
        "subtotal": f(_doc["net_subtotal"]), "discount_amount": f(_doc["doc_discount"]),
        "tax_amount": f(_doc["tax_amount"]), "total_amount": f(_doc["total_amount"]),
        # V467: ongkir (pola SO /calculate: eksplisit vs efektif = dua kunci, dua arti)
        "shipping_amount": f(_doc["shipping_amount"]), "shipping_tax_amount": f(_doc["shipping_tax_amount"]),
        "shipping_dpp": f(_doc["shipping_dpp"]), "shipping_tax_code_id": body.shipping_tax_code_id or None,
        "shipping_tax_code_id_effective": _doc["shipping_tax_code_id_effective"],
        "dp_amount": f(dp["dp_amount"]), "dp_percent": f(dp["dp_percent"]),
        "items": [{"line_number": i + 1, "description": ln.get("description"), "quantity": f(ln.get("quantity")),
                   "unit_price": f(ln.get("unit_price")), "discount_percent": f(ln.get("discount_percent") or 0),
                   "line_amount": f(ln["line_amount"]) if ln.get("line_amount") is not None else f(ln.get("jumlah_baris")),
                   "tax_rate": f(ln.get("tax_rate") or 0), "tax_amount": f(ln["tax_amount"]),
                   "line_total": f(ln["line_total"]), "dpp": f(ln.get("dpp"))}
                  for i, ln in enumerate(_doc["items"])],
    }}


@router.get("/{quote_id}/history")
async def get_quote_history(request: Request, quote_id: str, limit: int = Query(200, ge=1, le=500),
                            format: Optional[str] = Query(None, pattern="^events$")):
    """Riwayat penawaran bentuk SAMA dengan GET /sales-orders/{id}/history (services/so_riwayat.riwayat_penawaran).
    Pesanan hasil konversi disaring izin baca -> omitted[]."""
    ctx = get_user_context(request)
    try:
        qid = uuid_module.UUID(quote_id)
    except ValueError:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")
    from ..services.dashboard_izin import boleh_baca
    from ..services.so_riwayat import riwayat_penawaran
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await riwayat_penawaran(conn, ctx["tenant_id"], qid, lambda m: boleh_baca(request, m), limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")
    return {"success": True, "data": data}


def _hasil_ubah(quote_id: str, status: str, sesudah_kirim: bool, ubah: list, beda: dict,
                pesan: str = "Quote updated successfully") -> QuoteResponse:
    """SATU pembangun respons PATCH /quotes/{id} + pratinjau, untuk jalur ubah penuh DAN perpanjang (14 Okt 2026,
    W-20261014-QUOTE-PRATINJAU-BENTUK): badan apa pun -> kunci sama {id, status, after_sent, fields, diff, lines, total}."""
    return QuoteResponse(success=True, message=pesan,
                         data={"id": quote_id, "status": status, "after_sent": sesudah_kirim, "fields": ubah, **beda})


async def _perpanjang_penawaran(conn, ctx: dict, quote_id: str, body, quote) -> QuoteResponse:
    """Perpanjang (2 Okt 2026, MASTER): HANYA expiry_date pada penawaran sent/viewed. Fungsi terpisah dari
    update_quote supaya penjaga pelanggan-satu-tenant tetap mendahului UPDATE quotes di jalur ubah penuh.
    14 Okt 2026: UPDATE sempit + riwayat QUOTE_EXPIRY_EXTENDED tetap; respons = _hasil_ubah (bentuk jalur penuh)."""
    status = quote["status"]
    _sebelum = await _potret_penawaran(conn, ctx["tenant_id"], quote["id"])
    quote = await conn.fetchrow(
        "SELECT id, quote_number, quote_date, expiry_date FROM quotes WHERE id = $1 AND tenant_id = $2",
        quote["id"], ctx["tenant_id"])
    baru = body.expiry_date
    if baru is None:
        raise HTTPException(status_code=422, detail="Tanggal berlaku wajib diisi.")
    if quote["quote_date"] and baru < quote["quote_date"]:
        raise HTTPException(status_code=422, detail="Tanggal berlaku tidak boleh sebelum tanggal penawaran.")
    from ..utils.tanggal_tenant import tanggal_dokumen as _hari_ini
    if baru < await _hari_ini(conn, ctx["tenant_id"]):
        raise HTTPException(status_code=422, detail="Tanggal berlaku baru tidak boleh di masa lalu.")
    await conn.execute(
        "UPDATE quotes SET expiry_date = $3, updated_at = NOW() WHERE id = $1 AND tenant_id = $2",
        quote["id"], ctx["tenant_id"], baru)
    await catat_riwayat(
        conn, ctx["tenant_id"], "quotes", quote["id"], quote["quote_number"], "QUOTE_EXPIRY_EXTENDED",
        ctx.get("user_id"), f"Masa berlaku penawaran {quote['quote_number']} diperpanjang sampai "
        f"{baru.isoformat()}", {"old": quote["expiry_date"].isoformat() if quote["expiry_date"] else None,
                                "new": baru.isoformat()}, source="api:quotes")
    _sesudah = await _potret_penawaran(conn, ctx["tenant_id"], quote["id"])
    return _hasil_ubah(quote_id, status, True, ["expiry_date"], beda_penawaran(_sebelum, _sesudah, ["expiry_date"]),
                       "Quote validity extended")


@router.patch("/{quote_id}", response_model=QuoteResponse)
async def update_quote(request: Request, quote_id: str, body: UpdateQuoteRequest, response: _Response = None):
    """Ubah penawaran: draf, terkirim, dilihat, kedaluwarsa (STATUS_BOLEH_UBAH). Isi + aturan: _ubah_penawaran
    (juga dipakai pratinjau POST /{id}/edit/preview).
    AS-G1b (24 Okt 2026): If-Match diperiksa SESUDAH replay idem QUOTE_UPDATE dan SESUDAH kunci QUOTE (dulu sebelum keduanya: ulang ber-kunci
    dengan If-Match lama = 412 alih-alih jawaban pertama -- jalur PATCH Milkybook "ubah penawaran" -- dan If-Match berpacu tanpa kunci)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services.optimistic_concurrency import assert_if_match_row

        from ..services import idem_buat
        _kunci = idem_buat.kunci_dari(request)  # AS-G1 (Milkybook T0, 24 Okt 2026): X-Idempotency-Key opsional
        async with pool.acquire() as conn:
            async with conn.transaction():
                # sidik = badan exclude_unset (pola SO_UPDATE): medan yang TIDAK dikirim tak ikut sidik
                _kp, _sd, _lama = await idem_buat.mulai_aksi(
                    conn, ctx, _kunci, "QUOTE_UPDATE", quote_id, lambda: body.model_dump(mode="json", exclude_unset=True), response)
                if _lama is not None:
                    return _lama
                # Optimistic concurrency (opt-in If-Match): reject a stale write -- sesudah replay & kunci QUOTE (kunci SAMA dengan
                # _ubah_penawaran / konversi AS-G15; kunci xact boleh diambil ulang oleh sesi yang sama)
                await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}")
                await assert_if_match_row(request, "quotes", quote_id)
                _hasil = await _ubah_penawaran(conn, ctx, quote_id, body)
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_UPDATE", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal memperbarui penawaran.")


async def _ubah_penawaran(conn, ctx: dict, quote_id: str, body: UpdateQuoteRequest) -> QuoteResponse:
    """Inti PATCH /quotes/{id}, di transaksi PEMANGGIL (PATCH = commit, pratinjau = ROLLBACK)."""
    # Check quote exists and is draft
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}"
    )
    quote = await conn.fetchrow(
        """
        SELECT id, status FROM quotes
        WHERE id = $1 AND tenant_id = $2
        FOR UPDATE
    """,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    # 2 Okt 2026 (MASTER, praktik umum): "Perpanjang" = HANYA expiry_date, pada penawaran terkirim/
    # dilihat. Field lain tetap hanya draf (penjaga di bawah).
    if body.model_fields_set == {"expiry_date"} and quote["status"] in ("sent", "viewed"):
        return await _perpanjang_penawaran(conn, ctx, quote_id, body, quote)

    _new_num = NOMOR.bersihkan(getattr(body, "quote_number", None))
    if _new_num is None:
        body.__pydantic_fields_set__.discard("quote_number")
    else:
        if quote["status"] != "draft":
            raise HTTPException(status_code=400, detail="Nomor dokumen yang sudah terbit tidak dapat diubah")
        await NOMOR.pastikan_bebas(conn, ctx["tenant_id"], "quote", _new_num, uuid_module.UUID(quote_id))
        body.quote_number = _new_num

    # 13 Okt 2026 (MASTER, pola estimate Xero/Zoho/NetSuite): penawaran yang BELUM DIJAWAB boleh diubah, termasuk
    # yang sudah dikirim/dilihat/kedaluwarsa; status TETAP. Terjawab/jadi dokumen/batal = terkunci -> Duplikat.
    penjaga_ubah_penawaran(quote["status"])
    _sesudah_kirim = quote["status"] != "draft"
    if _sesudah_kirim:
        await _tolak_bila_sudah_jadi_dokumen(conn, ctx["tenant_id"], quote["id"])
    _sebelum = await _potret_penawaran(conn, ctx["tenant_id"], quote["id"])
    if _sesudah_kirim:
        _periksa_tanggal_terkirim(body, _sebelum["kepala"], await tanggal_dokumen(conn, ctx["tenant_id"]))

    # Build update query
    updates = []
    params = []
    param_idx = 1

    # `exclude_unset=True` adalah pembedanya: Pydantic mencatat
    # field mana yang BENAR-BENAR dikirim (`model_fields_set`), jadi
    # null eksplisit ikut terbawa sementara yang absen tidak.
    #
    # Yang lama, `if value is not None`, membuat TIGA bentuk
    # permintaan tak bisa dibedakan sama sekali:
    #   kunci absen -> tak diubah        (benar)
    #   null        -> DIABAIKAN, 200    (SALAH: pengguna meminta
    #                                     mengosongkan, dijawab
    #                                     "berhasil", nilainya tetap)
    #   ""          -> tersimpan sebagai string kosong
    # Akibatnya Pesanan menyimpan NULL dan Penawaran menyimpan ''
    # untuk makna yang sama. Sekarang keduanya seragam:
    # absen = jangan ubah, null ATAU "" = NULL.
    #
    # Sama dengan PATCH Pesanan (f1ce3564) dan faktur (fd5a9dc5).
    # `items` dan field DP ditangani blok tersendiri di bawah.
    from ..services import penawaran_surat as _surat
    update_data = body.model_dump(
        exclude_unset=True, exclude={"items", "dp_amount", "dp_percent", "signer_user_id",
                                     "shipping_amount", "shipping_tax_code_id",  # V467: lewat blok hitung ulang
                                     *_surat.MEDAN, *(m + "_source" for m in _surat.MEDAN)}
    )

    for field, value in update_data.items():
        if field == "customer_id" and value is not None:
            _c = await pelanggan_kanonik_tenant(conn, ctx["tenant_id"], value)  # satu tenant
            value = uuid_module.UUID(_c) if _c else None
        updates.append(f"{field} = ${param_idx}")
        params.append(value)
        param_idx += 1

    # 3h: hitung ulang bila BARIS atau DISKON berubah. Dulu suntingan diskon-saja
    # menulis discount_type/value tapi membiarkan discount_amount/tax/total basi.
    _ubah_ongkir = {"shipping_amount", "shipping_tax_code_id"} & body.model_fields_set  # V467
    _recalc = body.items is not None or bool(
        {"discount_type", "discount_value"} & body.model_fields_set
    ) or bool(_ubah_ongkir)
    _tulis_ongkir_nanti = None
    if _recalc:
        if body.items is not None:
            _lines = [item.model_dump() for item in body.items]
            # JUMLAH BARIS (V427): kirim-ulang tanpa line_amount mewarisi jumlah tersimpan (qty/harga sama)
            _warisi_jumlah_baris_quote(_lines, [dict(r) for r in await conn.fetch(
                "SELECT id, description, quantity, unit_price, jumlah_baris FROM quote_items WHERE quote_id = $1",
                uuid_module.UUID(quote_id))])
        else:
            _lines = [_quote_line(r) for r in await conn.fetch(
                "SELECT * FROM quote_items WHERE quote_id = $1 ORDER BY sort_order, id",
                uuid_module.UUID(quote_id),
            )]
        # Delete existing items
        await conn.execute(
            "DELETE FROM quote_items WHERE quote_id = $1",
            uuid_module.UUID(quote_id),
        )

        discount_type = body.discount_type or "fixed"
        discount_value = body.discount_value or 0

        # Get current discount info if not provided
        if body.discount_type is None or body.discount_value is None:
            current = await conn.fetchrow(
                "SELECT discount_type, discount_value FROM quotes WHERE id = $1",
                uuid_module.UUID(quote_id),
            )
            discount_type = body.discount_type or current["discount_type"]
            discount_value = (
                body.discount_value
                if body.discount_value is not None
                else float(current["discount_value"])
            )

        # V467: ongkir tersimpan dipakai ulang kecuali dikirim (kunci shipping_tax_code_id + null = kembali ikut barang).
        _lama_ongkir, _lama_kode = _ongkir_tersimpan(await conn.fetchrow(
            "SELECT * FROM quotes WHERE id = $1", uuid_module.UUID(quote_id)))
        _ongkir = body.shipping_amount if "shipping_amount" in _ubah_ongkir and body.shipping_amount is not None \
            else _lama_ongkir
        _kode_ongkir = body.shipping_tax_code_id if "shipping_tax_code_id" in _ubah_ongkir else _lama_kode
        _doc = await _quote_calc(conn, ctx["tenant_id"], _lines, discount_type, discount_value,
                                 shipping_amount=_ongkir, shipping_tax_code_id=_kode_ongkir, quote_id=uuid_module.UUID(quote_id))
        if _ada_ongkir(_ongkir, _kode_ongkir) or _ada_ongkir(_lama_ongkir, _lama_kode):
            _tulis_ongkir_nanti = (_doc, _kode_ongkir)
        await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], _doc["tax_amount"])  # #39
        calculated_items = _doc["items"]
        totals = {
            "subtotal": _doc["net_subtotal"],
            "discount_amount": _doc["doc_discount"],
            "tax_amount": _doc["tax_amount"],
            "total_amount": _doc["total_amount"],
        }

        # Add totals to update
        updates.append(f"subtotal = ${param_idx}")
        params.append(totals["subtotal"])
        param_idx += 1

        updates.append(f"discount_amount = ${param_idx}")
        params.append(totals["discount_amount"])
        param_idx += 1

        updates.append(f"tax_amount = ${param_idx}")
        params.append(totals["tax_amount"])
        param_idx += 1

        updates.append(f"total_amount = ${param_idx}")
        params.append(totals["total_amount"])
        param_idx += 1

        # Insert new items
        for idx, item in enumerate(calculated_items):
            await conn.execute(
                """
                INSERT INTO quote_items (
                    id, quote_id, item_id, description,
                    quantity, unit, unit_price, discount_percent,
                    tax_id, tax_rate, tax_amount, line_total,
                    group_name, sort_order, jumlah_baris
                ) VALUES (
                    $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                )
            """,
                uuid_module.uuid4(),
                uuid_module.UUID(quote_id),
                uuid_module.UUID(item["item_id"])
                if item.get("item_id")
                else None,
                item["description"],
                item["quantity"],
                item.get("unit"),
                item["unit_price"],
                item.get("discount_percent") or 0,
                uuid_module.UUID(item["tax_id"])
                if item.get("tax_id")
                else None,
                item.get("tax_rate") or 0,
                item["tax_amount"],
                item["line_total"],
                item.get("group_name"),
                item.get("sort_order") if item.get("sort_order") is not None else idx,
                item["line_amount"] if item.get("line_amount") is not None else item.get("jumlah_baris"),  # JUMLAH BARIS (V427)
            )

    # FIX_P2_QUOTEDP 2026-06-16 — resolve canonical down-payment (NO-LEDGER).
    # dp_amount is authoritative. Recompute against the effective total
    # (new total if items changed this update, else the stored total).
    # Only touch dp columns when the client actually sent a dp_* field.
    if body.dp_amount is not None or body.dp_percent is not None:
        if _recalc:
            effective_total = totals["total_amount"]
        else:
            eff = await conn.fetchrow(
                "SELECT total_amount FROM quotes WHERE id = $1",
                uuid_module.UUID(quote_id),
            )
            effective_total = eff["total_amount"] if eff else 0

        dp = resolve_dp(effective_total, body.dp_amount, body.dp_percent)

        updates.append(f"dp_amount = ${param_idx}")
        params.append(
            Decimal(str(dp["dp_amount"]))
            if dp["dp_amount"] is not None
            else None
        )
        param_idx += 1

        updates.append(f"dp_percent = ${param_idx}")
        params.append(
            Decimal(str(dp["dp_percent"]))
            if dp["dp_percent"] is not None
            else None
        )
        param_idx += 1

    if updates:
        params.append(uuid_module.UUID(quote_id))
        params.append(ctx["tenant_id"])
        update_query = f"""
            UPDATE quotes SET {', '.join(updates)}
            WHERE id = ${param_idx} AND tenant_id = ${param_idx + 1}
        """
        await conn.execute(update_query, *params)
    if _tulis_ongkir_nanti:
        await _tulis_ongkir(conn, uuid_module.UUID(quote_id), *_tulis_ongkir_nanti)

    # 6 Okt 2026: isian surat (snapshot + sumber); bawaan dibaca HANYA bila ada `_source:'default'` tanpa nilai
    _perlu = any(getattr(body, m + "_source") == "default" and m not in body.model_fields_set for m in _surat.MEDAN)
    _bwn = {}
    if _perlu:
        from ..services.default_dokumen import default_penawaran as _bawaan_pnw
        _cid = await conn.fetchval("SELECT customer_id::text FROM quotes WHERE id = $1 AND tenant_id = $2",
                                   uuid_module.UUID(quote_id), ctx["tenant_id"])
        _bwn = await _bawaan_pnw(conn, ctx["tenant_id"], await tanggal_dokumen(conn, ctx["tenant_id"]), _cid)
    _ubah_surat = await _surat.terapkan(conn, ctx["tenant_id"], uuid_module.UUID(quote_id), body, _bwn, buat=False)

    _ubah = sorted(set(update_data) | set(_ubah_surat) | ({"items"} if body.items is not None else set()) | _ubah_ongkir
                   | {f for f in ("dp_amount", "dp_percent") if getattr(body, f) is not None})
    _sesudah = await _potret_penawaran(conn, ctx["tenant_id"], quote["id"])
    _beda = beda_penawaran(_sebelum, _sesudah, _ubah)
    if _ubah:
        # 3 Okt 2026 (MASTER): riwayat Penawaran 'diubah' -- pola SO (SALES_ORDER_UPDATED): tak punya kolom
        # aktor -> audit_logs di transaksi YANG SAMA (gagal mencatat = suntingan batal). 'Dibuat' tetap
        # dari kolom created_at/created_by (beraktor) seperti SO -- tak perlu QUOTE_CREATED.
        # 13 Okt: + diff medan/baris/total; sesudah dikirim -> "diubah sesudah dikirim" (status tetap).
        _nomor = await conn.fetchval("SELECT quote_number FROM quotes WHERE id = $1 AND tenant_id = $2",
                                     uuid_module.UUID(quote_id), ctx["tenant_id"])
        _judul = "Penawaran diubah sesudah dikirim" if _sesudah_kirim else "Penawaran diubah"
        await catat_riwayat(
            conn, ctx["tenant_id"], "quotes", uuid_module.UUID(quote_id), _nomor, "QUOTE_UPDATED",
            ctx.get("user_id"), _judul + " (" + ", ".join(_ubah) + ")",
            {"fields": _ubah, "after_sent": _sesudah_kirim, "status": quote["status"], **_beda},
            source="api:quotes.update",
        )

    return _hasil_ubah(quote_id, quote["status"], _sesudah_kirim, _ubah, _beda)


class _BatalkanUbahPenawaran(Exception):
    def __init__(self, hasil: QuoteResponse):
        self.hasil = hasil


@router.post("/{quote_id}/edit/preview", response_model=QuoteResponse)
async def preview_edit_quote(request: Request, quote_id: str, body: UpdateQuoteRequest):
    """Pratinjau ubah penawaran (pola /sales-orders/{id}/edit/preview): jalur _ubah_penawaran YANG SAMA lalu ROLLBACK
    (nol tulis). Galat = galat yang sama dengan PATCH; data = diff medan/baris/total yang AKAN tercatat."""
    ctx = get_user_context(request)
    pool = await get_pool()
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                raise _BatalkanUbahPenawaran(await _ubah_penawaran(conn, ctx, quote_id, body))
    except _BatalkanUbahPenawaran as b:
        return QuoteResponse(success=True, message="Pratinjau ubah penawaran",
                             data={**(b.hasil.data or {}), "preview": True})
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing quote edit: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau ubah penawaran.")


# ---- ubah penawaran: penjaga + potret + diff (13 Okt 2026) ----
STATUS_BOLEH_UBAH = ("draft", "sent", "viewed")  # belum dijawab pelanggan; kedaluwarsa = turunan tanggal (V421)
_KEPALA_DIFF = ("quote_date", "expiry_date", "customer_id", "customer_name", "customer_email", "reference", "subject",
                "discount_type", "discount_value", "notes", "terms", "footer", "opening_text", "closing_text",
                "payment_bank_name", "payment_account_number", "payment_account_holder", "dp_amount", "dp_percent",
                "attention_name", "attention_title", "signer_user_id", "signer_name", "signer_title", "signer_phone",
                "signer_email", "shipping_amount", "shipping_tax_code_id")
_TOTAL_DIFF = ("subtotal", "discount_amount", "tax_amount", "total_amount")
_BARIS_DIFF = ("item_id", "description", "quantity", "unit", "unit_price", "discount_percent", "tax_id", "tax_rate",
               "line_total", "group_name", "jumlah_baris")


def penjaga_ubah_penawaran(status: str) -> None:
    """Penjaga status PATCH penawaran (penulis DAN aksi_tersedia `perpanjang` detail penawaran: PATCH {expiry_date} lolos untuk draf
    lewat jalur ubah penuh dan sent/viewed lewat _perpanjang_penawaran; status lain ditolak di sini)."""
    if status not in STATUS_BOLEH_UBAH:
        raise HTTPException(
            status_code=400,
            detail=f"Penawaran berstatus {tg.status_id('quote', status)} tidak bisa diubah. "
                   "Duplikat untuk membuat penawaran baru.",
        )


def penjaga_konversi_penawaran(quote) -> None:
    """Penjaga status to-order / to-invoice (kedua penulis) DAN aksi_tersedia `pesanan` detail penawaran. Penawaran yang sudah jadi
    pesanan dijawab penulis lebih dulu sebagai already_converted (idempoten), sebelum penjaga ini."""
    if quote["status"] not in ("sent", "accepted", "viewed"):
        raise HTTPException(
            status_code=400,
            detail=tg.tak_bisa_status("quote", quote["status"], "dijadikan pesanan", quote["quote_number"]),
        )


async def _tolak_bila_sudah_jadi_dokumen(conn, tenant_id: str, qid) -> None:
    """Pertahanan: penawaran terkirim yang sudah dirujuk pesanan/faktur (seharusnya berstatus converted) tetap terkunci."""
    if await conn.fetchval(
        """SELECT 1 FROM sales_orders WHERE tenant_id = $1 AND quote_id = $2
           UNION ALL SELECT 1 FROM sales_invoices WHERE tenant_id = $1 AND quote_id = $2 LIMIT 1""", tenant_id, qid):
        raise HTTPException(status_code=409, detail="Penawaran sudah dijadikan pesanan/faktur; tidak bisa diubah. "
                                                    "Duplikat untuk membuat penawaran baru.")


def _periksa_tanggal_terkirim(body, kepala: dict, hari_ini: date) -> None:
    """Penawaran yang sudah keluar: tanggal berlaku tak boleh sebelum tanggal penawaran, dan tanggal berlaku BARU
    (yang memang berubah) tak boleh di masa lalu -- aturan Perpanjang yang sama."""
    fs = body.model_fields_set
    tgl = body.quote_date if "quote_date" in fs and body.quote_date else kepala.get("quote_date")
    exp = body.expiry_date if "expiry_date" in fs else kepala.get("expiry_date")
    if "expiry_date" in fs and body.expiry_date is None:
        raise HTTPException(status_code=422, detail="Tanggal berlaku wajib diisi.")
    if tgl and exp and exp < tgl:
        raise HTTPException(status_code=422, detail="Tanggal berlaku tidak boleh sebelum tanggal penawaran.")
    if "expiry_date" in fs and exp != kepala.get("expiry_date") and exp < hari_ini:
        raise HTTPException(status_code=422, detail="Tanggal berlaku baru tidak boleh di masa lalu.")


async def _potret_penawaran(conn, tenant_id: str, qid) -> dict:
    kepala = await conn.fetchrow("SELECT * FROM quotes WHERE id = $1 AND tenant_id = $2", qid, tenant_id)
    baris = await conn.fetch("SELECT * FROM quote_items WHERE quote_id = $1 ORDER BY sort_order, id", qid)
    return {"kepala": dict(kepala) if kepala else {}, "baris": [dict(b) for b in baris]}


def _js(v):
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, (date, datetime)):
        return v.isoformat()
    if isinstance(v, uuid_module.UUID):
        return str(v)
    return v


def _sama(a, b) -> bool:
    if isinstance(a, (int, float, Decimal)) and isinstance(b, (int, float, Decimal)) \
            and not isinstance(a, bool) and not isinstance(b, bool):
        return Decimal(str(a)) == Decimal(str(b))
    return (str(a) if isinstance(a, uuid_module.UUID) else a) == (str(b) if isinstance(b, uuid_module.UUID) else b)


def beda_penawaran(sebelum: dict, sesudah: dict, medan) -> dict:
    """Diff yang tercatat di riwayat: medan kepala yang BENAR-BENAR berubah {medan: [lama, baru]}, baris per urutan
    (added/removed/changed), total [lama, baru]. Medan yang dikirim tapi nilainya sama tidak masuk diff."""
    k0, k1 = sebelum["kepala"], sesudah["kepala"]
    kepala = {m: [_js(k0.get(m)), _js(k1.get(m))] for m in _KEPALA_DIFF + _TOTAL_DIFF
              if (m in medan or m in _TOTAL_DIFF) and m in k1 and not _sama(k0.get(m), k1.get(m))}
    b0, b1 = sebelum["baris"], sesudah["baris"]
    berubah = []
    for i in range(min(len(b0), len(b1))):
        ch = {k: [_js(b0[i].get(k)), _js(b1[i].get(k))] for k in _BARIS_DIFF if not _sama(b0[i].get(k), b1[i].get(k))}
        if ch:
            berubah.append({"line": i + 1, "description": b1[i].get("description"), "changes": ch})
    return {"diff": kepala,
            "lines": {"added": [b.get("description") for b in b1[len(b0):]],
                      "removed": [b.get("description") for b in b0[len(b1):]],
                      "changed": berubah},
            "total": [_js(k0.get("total_amount")), _js(k1.get("total_amount"))]}


async def alasan_tak_bisa_hapus(conn, tenant_id: str, quote) -> Optional[str]:
    """Pola Xero/NetSuite (pemilik 3 Okt, "ikuti pola SaaS mapan"): yang boleh DIHAPUS hanya draf yang belum pernah
    keluar -- sent_at kosong, 0 tautan dokumen, tak dirujuk pesanan. Selain itu jejaknya harus tinggal: Batalkan.
    -> None (boleh) atau kalimat alasan."""
    n = quote["quote_number"]
    if quote["status"] != "draft":
        return f"Penawaran {n} berstatus {tg.status_id('quote', quote['status'])}; hanya draf yang bisa dihapus. Batalkan saja."
    if quote["sent_at"] is not None:
        return f"Penawaran {n} sudah pernah ditandai terkirim. Batalkan saja."
    if await conn.fetchval("""SELECT 1 FROM document_shares WHERE tenant_id = $1 AND kind = 'quotation' AND doc_id = $2
                              LIMIT 1""", tenant_id, quote["id"]):
        return f"Penawaran {n} sudah pernah dibagikan ke pelanggan. Batalkan saja."
    if await conn.fetchval("SELECT 1 FROM sales_orders WHERE tenant_id = $1 AND quote_id = $2 LIMIT 1",
                           tenant_id, quote["id"]):
        return f"Penawaran {n} sudah dijadikan pesanan. Batalkan saja."
    return None


async def rencana_hapus_penawaran(conn, ctx: dict, quote_id) -> list:
    """Penentu BACA hapus penawaran (U1b F3, pratinjau massal): tak ada tulisan. Aturan = alasan_tak_bisa_hapus (pola Xero:
    hanya draf yang belum pernah keluar). -> [] bila boleh, selain itu blok {code,status,message}."""
    quote = await conn.fetchrow(
        "SELECT id, status, quote_number, sent_at FROM quotes WHERE id = $1 AND tenant_id = $2",
        uuid_module.UUID(str(quote_id)), ctx["tenant_id"])
    if not quote:
        return [{"code": "QUOTE_TAK_ADA", "status": 404, "message": "Penawaran tidak ditemukan."}]
    alasan = await alasan_tak_bisa_hapus(conn, ctx["tenant_id"], quote)
    return [{"code": "QUOTE_NOT_DELETABLE", "status": 409, "message": alasan}] if alasan else []


async def hapus_penawaran_core(conn, ctx: dict, quote_id) -> dict:
    """Inti DELETE /quotes/{id}, di transaksi PEMANGGIL: rute tunggal DAN hapus massal (U1b F3). Isi = isi rute lama tanpa
    perubahan (hanya dipindah dari handler). -> {quote_number}."""
    quote_id = str(quote_id)
    # V230: siapa yang menghapus. Trigger `trg_log_deletion` membaca `app.user_id`, dan GUC itu HANYA hidup di
    # dalam transaksi -- set_config + DELETE di SATU transaksi. 3 Okt: kunci QUOTE + FOR UPDATE di transaksi
    # yang sama (dulu status dibaca tanpa kunci -> bisa berpacu dengan kirim/bagikan bersamaan).
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}"
    )
    quote = await conn.fetchrow(
        """
        SELECT id, status, quote_number, sent_at FROM quotes
        WHERE id = $1 AND tenant_id = $2
        FOR UPDATE
    """,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    alasan = await alasan_tak_bisa_hapus(conn, ctx["tenant_id"], quote)
    if alasan:
        raise HTTPException(status_code=409, detail={"code": "QUOTE_NOT_DELETABLE", "message": alasan})

    await conn.execute(
        "SELECT set_config('app.user_id', $1, true)",
        str(ctx["user_id"] or ""),
    )
    # Delete (cascade deletes items)
    await conn.execute(
        "DELETE FROM quotes WHERE id = $1 AND tenant_id = $2",
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )
    return {"quote_number": quote["quote_number"]}


def _blok_galat(e: HTTPException, code: str) -> dict:
    """QA-AGEN (25 Okt 2026): galat penentu (HTTPException rute tulis) -> blok pratinjau {code, message}; teks = teks rute tulis."""
    d = e.detail
    if isinstance(d, dict):
        return {"code": d.get("code") or code, "message": d.get("message") or str(d)}
    return {"code": code, "message": str(d)}


async def _pratinjau_baca(request: Request, quote_id: str, penentu, kode: str) -> tuple:
    """QA-AGEN: pratinjau = penentu YANG SAMA dengan rute tulis, kunci=False, transaksi READ ONLY (pola AS-G7a). 404 tetap 404;
    galat lain -> blok. -> (baris penawaran | None, blocks)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        try:
            return await penentu(conn, ctx), []
        except HTTPException as e:
            if e.status_code == 404:
                raise
            q = await conn.fetchrow("SELECT id, status, quote_number FROM quotes WHERE id = $1 AND tenant_id = $2",
                                    uuid_module.UUID(str(quote_id)), ctx["tenant_id"])
            return q, [_blok_galat(e, kode)]


@router.post("/{quote_id}/delete/preview")
async def preview_delete_quote(request: Request, quote_id: str):
    """QA-AGEN (25 Okt 2026, Milkybook): pratinjau hapus SATU penawaran = penentu rencana_hapus_penawaran (dipakai juga pratinjau hapus
    massal), transaksi READ ONLY, NOL tulisan. 200 walau diblok; 404 bila tak ada."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True):
            blok = await rencana_hapus_penawaran(conn, ctx, quote_id)
            if blok and blok[0]["code"] == "QUOTE_TAK_ADA":
                raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")
            q = await conn.fetchrow("SELECT status, quote_number FROM quotes WHERE id = $1 AND tenant_id = $2",
                                    uuid_module.UUID(str(quote_id)), ctx["tenant_id"])
        return {"success": True, "data": {
            "ok": not blok, "can_delete": not blok, "quote_number": q["quote_number"], "status": q["status"], "status_after": "deleted",
            "blocks": [{"code": b["code"], "message": b["message"]} for b in blok]}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing delete quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau penghapusan.")


@router.delete("/{quote_id}", response_model=QuoteResponse)
async def delete_quote(request: Request, quote_id: str, response: _Response = None):
    """Hapus penawaran: HANYA draf yang belum pernah keluar (alasan_tak_bisa_hapus); selain itu 409
    QUOTE_NOT_DELETABLE. Hapus keras; jejak = trigger trg_log_deletion (audit DOCUMENT_DELETED beraktor + nomor).
    Isi + aturan: hapus_penawaran_core (juga dipakai hapus massal).
    QA-AGEN (25 Okt 2026): idem QUOTE_DELETE (X-Idempotency-Key opsional) -- ulang ber-kunci sesudah sukses = jawaban pertama, bukan 404."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat

        async with pool.acquire() as conn:
            async with conn.transaction():
                _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "QUOTE_DELETE", quote_id, {}, response)
                if _lama is not None:
                    return _lama
                data = await hapus_penawaran_core(conn, ctx, quote_id)
                _hasil = QuoteResponse(
                    success=True,
                    message="Penawaran dihapus",
                    data=data,
                )
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_DELETE", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menghapus penawaran.")


# ============================================================================
# WORKFLOW ENDPOINTS
# ============================================================================


async def rencana_kirim_penawaran(conn, ctx: dict, quote_id, kunci: bool, send_email: bool = False):
    """AS-G7-M2: SATU penentu kirim penawaran -- PENULIS (kirim_penawaran_core, kunci=True: kunci QUOTE + FOR UPDATE) DAN PRATINJAU kirim
    massal (kunci=False, transaksi READ ONLY). Urutan & teks galat = kode lama: 404 / status (400) / penentu V421 (409) / surel (422).
    -> baris penawaran."""
    quote_id = str(quote_id)
    if kunci:
        # 2 Okt 2026: kunci QUOTE + FOR UPDATE -- dua klik/tab tak lagi saling menimpa status
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}")
    # Check quote
    quote = await conn.fetchrow(
        "SELECT id, status, quote_number, expiry_date FROM quotes WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""),
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    if quote["status"] not in ("draft", "sent"):
        raise HTTPException(
            status_code=400,
            detail=tg.tak_bisa_status("quote", quote["status"], "dikirim", quote["quote_number"]),
        )
    # 14 Okt 2026 (V421, MASTER): lewat masa -> 409 QUOTE_NOT_SHAREABLE, penentu YANG SAMA dengan bagikan. Dulu kirim ulang
    # penawaran terkirim yang lewat masa dibalik trigger jadi 'expired' -> terdampar (terima/tolak/batal/konversi menolak).
    from ..services.penawaran_bagikan import penentu
    _p = penentu(quote["status"], quote["quote_number"], quote["expiry_date"],
                 await tanggal_dokumen(conn, ctx["tenant_id"]))
    if not _p["boleh"]:
        raise HTTPException(status_code=409, detail={"code": _p["code"], "message": _p["message"]})

    # SUREL PENAWARAN BELUM ADA -- DAN JALUR INI DULU BERPURA-PURA.
    # Sampai 12 Sep 2026, `send_email=true` mengubah status jadi
    # 'sent', mencatat log "Quote email notification queued", lalu
    # menjawab "Quote sent successfully" -- tanpa satu surel pun keluar
    # (panggilan pengirimnya dikomentari; `email_service` tak punya
    # pengirim penawaran). Pemilik bisa mengira pelanggannya sudah
    # menerima penawaran. Kepura-puraan lebih buruk daripada fitur yang
    # tak ada.
    #
    # Penolakan diletakkan SEBELUM `UPDATE status`: permintaan yang
    # ditolak tak boleh diam-diam menandai penawaran "terkirim".
    # Fitur surel sungguhan = tiket terpisah (kunci Resend terpasang di
    # produksi; yang belum ada templat, lampiran PDF, domain pengirim).
    if send_email:
        raise HTTPException(
            status_code=422,
            detail=(
                "Pengiriman penawaran lewat surel belum tersedia. "
                "Penawaran TIDAK ditandai terkirim. Kirim tanpa surel "
                "(send_email=false) untuk menandainya terkirim, lalu "
                "bagikan PDF-nya lewat saluran lain."
            ),
        )
    return quote


async def kirim_penawaran_core(conn, ctx: dict, quote_id, send_email: bool = False) -> dict:
    """Inti POST /quotes/{id}/send ("tandai terkirim"), di transaksi PEMANGGIL: rute tunggal DAN kirim massal (U1b F3).
    AS-G7-M2: pemeriksaan = rencana_kirim_penawaran(kunci=True) (kunci QUOTE + FOR UPDATE di tempat yang sama), lalu tandai.
    -> {quote_number, status}."""
    quote = await rencana_kirim_penawaran(conn, ctx, quote_id, kunci=True, send_email=send_email)

    # 3 Okt (Q5): penanda bersama dengan POST /documents/quotation/{id}/share
    from ..services.penawaran_bagikan import tandai_terkirim
    await tandai_terkirim(conn, ctx["tenant_id"], quote["id"], quote["quote_number"], ctx.get("user_id"),
                          "api:quotes")
    return {"quote_number": quote["quote_number"], "status": "sent"}


@router.post("/{quote_id}/send/preview")
async def preview_send_quote(request: Request, quote_id: str, body: SendQuoteRequest = None):
    """QA-AGEN (25 Okt 2026, Milkybook): pratinjau kirim SATU penawaran = rencana_kirim_penawaran(kunci=False), transaksi READ ONLY, NOL
    tulisan. Badan SAMA dengan /send. 200 walau diblok (teks blok = teks galat /send); 404 bila tak ada."""
    try:
        kirim_surel = bool(body and body.send_email)
        _peringatan = []

        async def _rencana(conn, ctx):
            hasil = await rencana_kirim_penawaran(conn, ctx, quote_id, kunci=False, send_email=kirim_surel)
            from ..services import harga_minimum as HMN
            from ..services import jual_bawah_hpp as JB
            _peringatan.extend(await JB.peringatan_tersimpan(conn, ctx["tenant_id"], request.state.user, "penawaran", quote_id))  # BUG-207
            _peringatan.extend(await HMN.peringatan_tersimpan(conn, ctx["tenant_id"], "penawaran", quote_id))  # BUG-040
            return hasil
        q, blok = await _pratinjau_baca(request, quote_id, _rencana, "QUOTE_TAK_BISA_DIKIRIM")
        return {"success": True, "data": {
            "ok": not blok, "quote_number": q["quote_number"], "status": q["status"], "status_after": "sent",
            "send_email": kirim_surel, "blocks": blok, "peringatan": _peringatan}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing send quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau pengiriman.")


@router.post("/{quote_id}/send", response_model=QuoteResponse)
async def send_quote(request: Request, quote_id: str, body: SendQuoteRequest = None, response: _Response = None):
    """Mark quote as sent. Isi + aturan: kirim_penawaran_core (juga dipakai kirim massal).
    QA-AGEN (25 Okt 2026): idem QUOTE_SEND (X-Idempotency-Key opsional) -- ulang ber-kunci = jawaban pertama, tanpa tandai/riwayat kedua."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat

        async with pool.acquire() as conn, conn.transaction():
            _kp, _sd, _lama = await idem_buat.mulai_aksi(
                conn, ctx, idem_buat.kunci_dari(request), "QUOTE_SEND", quote_id, lambda: (body.model_dump(mode="json") if body else {}), response)
            if _lama is not None:
                return _lama
            data = await kirim_penawaran_core(conn, ctx, quote_id, bool(body and body.send_email))
            _hasil = QuoteResponse(
                success=True,
                message="Penawaran dikirim",
                data=data,
            )
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_SEND", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error sending quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal mengirim penawaran.")


async def rencana_terima_tolak(conn, ctx: dict, quote_id, aksi: str, kunci: bool):
    """QA-AGEN (25 Okt 2026): SATU penentu terima/tolak penawaran -- PENULIS (/accept, /decline; kunci=True: kunci QUOTE + FOR UPDATE)
    DAN PRATINJAU (/accept/preview, /decline/preview; kunci=False, transaksi READ ONLY). Isi DIPINDAH apa adanya dari kedua rute:
    404 / status bukan sent|viewed (400) / [tolak] uang muka aktif. aksi = 'diterima' | 'ditolak'. -> baris penawaran."""
    if kunci:
        # 2 Okt 2026: kunci QUOTE + FOR UPDATE -- dua klik/tab tak lagi saling menimpa status
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}")
    quote = await conn.fetchrow(
        "SELECT id, status, quote_number FROM quotes WHERE id = $1 AND tenant_id = $2" + (" FOR UPDATE" if kunci else ""),
        uuid_module.UUID(str(quote_id)),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    if quote["status"] not in ("sent", "viewed"):
        raise HTTPException(
            status_code=400,
            detail=tg.tak_bisa_status("quote", quote["status"], aksi, quote["quote_number"]),
        )
    if aksi == "ditolak":
        await _tolak_bila_ada_uang_muka_aktif(
            conn, uuid_module.UUID(str(quote_id)), ctx["tenant_id"], "ditolak"
        )
    return quote


async def _pratinjau_terima_tolak(request: Request, quote_id: str, aksi: str, status_after: str):
    q, blok = await _pratinjau_baca(request, quote_id, lambda conn, ctx: rencana_terima_tolak(conn, ctx, quote_id, aksi, kunci=False),
                                    "QUOTE_TAK_BISA_DITERIMA" if aksi == "diterima" else "QUOTE_TAK_BISA_DITOLAK")
    return {"success": True, "data": {
        "ok": not blok, "quote_number": q["quote_number"], "status": q["status"], "status_after": status_after, "blocks": blok}}


@router.post("/{quote_id}/accept/preview")
async def preview_accept_quote(request: Request, quote_id: str):
    """QA-AGEN (25 Okt 2026, Milkybook): pratinjau terima = rencana_terima_tolak(kunci=False), READ ONLY, NOL tulisan. 200 walau diblok."""
    try:
        return await _pratinjau_terima_tolak(request, quote_id, "diterima", "accepted")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing accept quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau penerimaan.")


@router.post("/{quote_id}/decline/preview")
async def preview_decline_quote(request: Request, quote_id: str, body: DeclineQuoteRequest = None):
    """QA-AGEN (25 Okt 2026, Milkybook): pratinjau tolak = rencana_terima_tolak(kunci=False), READ ONLY, NOL tulisan. Badan SAMA dengan
    /decline (alasan tak memengaruhi blok). 200 walau diblok."""
    try:
        return await _pratinjau_terima_tolak(request, quote_id, "ditolak", "declined")
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing decline quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau penolakan.")


@router.post("/{quote_id}/accept", response_model=QuoteResponse)
async def accept_quote(request: Request, quote_id: str, response: _Response = None):
    """Mark quote as accepted. QA-AGEN (25 Okt 2026): penentu rencana_terima_tolak (== /accept/preview) + idem QUOTE_ACCEPT
    (X-Idempotency-Key opsional) -- ulang ber-kunci sesudah sukses = jawaban pertama, bukan 400 status."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat

        async with pool.acquire() as conn, conn.transaction():
            _kp, _sd, _lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "QUOTE_ACCEPT", quote_id, {}, response)
            if _lama is not None:
                return _lama
            quote = await rencana_terima_tolak(conn, ctx, quote_id, "diterima", kunci=True)

            await conn.execute(
                """
                UPDATE quotes SET status = 'accepted', accepted_at = NOW()
                WHERE id = $1 AND tenant_id = $2
            """,
                uuid_module.UUID(quote_id),
                ctx["tenant_id"],
            )

            await catat_riwayat(
                conn, ctx["tenant_id"], "quotes", quote["id"], quote["quote_number"], "QUOTE_ACCEPTED", ctx.get("user_id"),
                f"Penawaran {quote['quote_number']} disetujui pelanggan", source="api:quotes",
            )

            _hasil = QuoteResponse(
                success=True,
                message="Penawaran diterima",
                data={"quote_number": quote["quote_number"], "status": "accepted"},
            )
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_ACCEPT", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error accepting quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menerima penawaran.")


# ═════════════════════════════════════════════════════════════════════════
# GUARD UANG MUKA — definisinya PINDAH ke services/dp_guard.py.
#
# Alasannya bukan kerapian: `customer_deposits` menempel ke TIGA dokumen
# lewat tiga kolom (`quote_id`, `sales_order_id`, `proforma_id`), jadi guard
# yang sama dibutuhkan di router lain. Terukur 2026-09-03: Pesanan Penjualan
# bocor di DUA jalur (cancel dan delete), sementara Proforma sudah punya
# penjagaan sendiri lewat `compute_paid_amount`.
# ═════════════════════════════════════════════════════════════════════════

from ..services.dp_guard import tolak_bila_ada_uang_muka_aktif
from ..services.so_riwayat import catat_riwayat


async def _tolak_bila_ada_uang_muka_aktif(conn, quote_id, tenant_id, aksi: str):
    """Selubung tipis supaya pemanggil di berkas ini tetap ringkas."""
    await tolak_bila_ada_uang_muka_aktif(
        conn, "quote_id", quote_id, tenant_id, aksi, "Penawaran"
    )


@router.post("/{quote_id}/decline", response_model=QuoteResponse)
async def decline_quote(request: Request, quote_id: str, body: DeclineQuoteRequest, response: _Response = None):
    """Mark quote as declined. QA-AGEN (25 Okt 2026): penentu rencana_terima_tolak (== /decline/preview) + idem QUOTE_DECLINE
    (X-Idempotency-Key opsional) -- ulang ber-kunci sesudah sukses = jawaban pertama, bukan 400 status."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat

        async with pool.acquire() as conn, conn.transaction():
            _kp, _sd, _lama = await idem_buat.mulai_aksi(
                conn, ctx, idem_buat.kunci_dari(request), "QUOTE_DECLINE", quote_id, lambda: body.model_dump(mode="json"), response)
            if _lama is not None:
                return _lama
            quote = await rencana_terima_tolak(conn, ctx, quote_id, "ditolak", kunci=True)

            await conn.execute(
                """
                UPDATE quotes SET status = 'declined', declined_at = NOW(), declined_reason = $3
                WHERE id = $1 AND tenant_id = $2
            """,
                uuid_module.UUID(quote_id),
                ctx["tenant_id"],
                body.reason,
            )

            await catat_riwayat(
                conn, ctx["tenant_id"], "quotes", quote["id"], quote["quote_number"], "QUOTE_DECLINED", ctx.get("user_id"),
                f"Penawaran {quote['quote_number']} ditolak" + (f": {body.reason}" if body.reason else ""), source="api:quotes",
            )

            _hasil = QuoteResponse(
                success=True,
                message="Penawaran ditolak",
                data={"quote_number": quote["quote_number"], "status": "declined"},
            )
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_DECLINE", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error declining quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menolak penawaran.")


# ============================================================================
# VOID QUOTE
# ============================================================================


# 22 Okt 2026 (MASTER, pola NetSuite: estimate yang belum dikonversi boleh ditutup kapan saja): void diizinkan juga untuk 'accepted'
# (Diterima) SELAMA belum jadi pesanan/faktur. Yang sudah dikonversi tetap ditolak ("sudah jadi pesanan SO-xxx"). Alasan WAJIB untuk
# accepted, opsional untuk draft/sent. Alasan dicatat di RIWAYAT berakor (catat_riwayat QUOTE_VOIDED: aktor + teks) -- tabel quotes tak punya
# kolom alasan batal (hanya declined_reason, makna lain), jadi tanpa migrasi.
VOID_STATUS = ("draft", "sent", "viewed", "accepted")  # viewed = dilihat pelanggan (decline menerimanya juga); alasan opsional kecuali accepted


async def _turunan_penawaran(conn, tenant_id: str, quote) -> Optional[str]:
    """Nomor dokumen turunan (pesanan/faktur) penawaran ini, atau None. Dibaca DI DALAM lock penawaran."""
    so = await conn.fetchrow(
        "SELECT order_number FROM sales_orders WHERE tenant_id = $1 AND quote_id = $2 AND status <> 'cancelled' ORDER BY created_at LIMIT 1",
        tenant_id, quote["id"])
    if so:
        return so["order_number"]
    fk = await conn.fetchrow(
        "SELECT invoice_number FROM sales_invoices WHERE tenant_id = $1 AND quote_id = $2 AND status <> 'void' ORDER BY created_at LIMIT 1",
        tenant_id, quote["id"])
    if fk:
        return fk["invoice_number"]
    if quote["status"] == "converted" and quote["converted_to_id"]:
        if quote["converted_to_type"] in ("sales_order", "order", "so"):
            r = await conn.fetchrow("SELECT order_number FROM sales_orders WHERE tenant_id = $1 AND id = $2", tenant_id, quote["converted_to_id"])
            return r["order_number"] if r else None
        r = await conn.fetchrow("SELECT invoice_number FROM sales_invoices WHERE tenant_id = $1 AND id = $2", tenant_id, quote["converted_to_id"])
        return r["invoice_number"] if r else None
    return None


async def _rencana_void_penawaran(conn, tenant_id: str, quote, reason) -> list:
    """SATU penentu void (rute + pratinjau): -> daftar blok [{code, message, status}]. Kosong = boleh."""
    blok = []
    nomor = quote["quote_number"]
    if quote["status"] == "void":
        blok.append({"code": "QUOTE_SUDAH_BATAL", "message": f"Penawaran {nomor} sudah dibatalkan.", "status": 400})
        return blok
    if quote["status"] not in VOID_STATUS:
        turunan = await _turunan_penawaran(conn, tenant_id, quote) if quote["status"] == "converted" else None
        pesan = (f"Penawaran {nomor} sudah jadi pesanan {turunan}." if turunan
                 else tg.tak_bisa_status("quote", quote["status"], "dibatalkan", nomor)
                 + " Hanya penawaran berstatus Draf, Terkirim, atau Diterima (belum jadi pesanan) yang bisa dibatalkan.")
        blok.append({"code": "QUOTE_SUDAH_DIKONVERSI" if turunan else "QUOTE_STATUS_TAK_BOLEH_BATAL", "message": pesan, "status": 400})
        return blok
    if quote["status"] == "accepted":
        turunan = await _turunan_penawaran(conn, tenant_id, quote)
        if turunan:
            blok.append({"code": "QUOTE_SUDAH_DIKONVERSI", "message": f"Penawaran {nomor} sudah jadi pesanan {turunan}.", "status": 400})
        if not (reason or "").strip():
            blok.append({"code": "ALASAN_WAJIB", "message": "Alasan pembatalan wajib diisi untuk penawaran yang sudah diterima.", "status": 422})
    try:
        await _tolak_bila_ada_uang_muka_aktif(conn, quote["id"], tenant_id, "dibatalkan")
    except HTTPException as e:
        blok.append({"code": "QUOTE_ADA_UANG_MUKA", "message": e.detail if isinstance(e.detail, str) else str(e.detail), "status": e.status_code})
    return blok


async def _ambil_penawaran_void(conn, tenant_id: str, quote_id: str, kunci: bool = True):
    """Kunci QUOTE + FOR UPDATE (2 Okt 2026) lalu baca; semua pemeriksaan sesudahnya DI DALAM lock. kunci=False (aksi_tersedia detail,
    transaksi READ ONLY): baca saja -- penulis & pratinjau tetap kunci=True."""
    if kunci:
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{tenant_id}:{quote_id}")
    quote = await conn.fetchrow(
        """
        SELECT id, status, quote_number, total_amount, customer_name, converted_to_type, converted_to_id
        FROM quotes
        WHERE id = $1 AND tenant_id = $2
    """ + ("FOR UPDATE" if kunci else ""),
        uuid_module.UUID(quote_id),
        tenant_id,
    )
    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")
    return quote


@router.post("/{quote_id}/void/preview")
async def preview_void_quote(request: Request, quote_id: str, body: VoidQuoteRequest = None):
    """Pratinjau batal penawaran: penentu YANG SAMA dgn /void, NOL tulisan (transaksi SELALU di-ROLLBACK). 200 walau diblok."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            tr = conn.transaction()
            await tr.start()
            try:
                quote = await _ambil_penawaran_void(conn, ctx["tenant_id"], quote_id)
                blok = await _rencana_void_penawaran(conn, ctx["tenant_id"], quote, body.reason if body else None)
            finally:
                await tr.rollback()
        return {"success": True, "data": {
            "ok": not blok, "quote_number": quote["quote_number"], "status": quote["status"],
            "alasan_wajib": quote["status"] == "accepted",
            "blocks": [{"code": b["code"], "message": b["message"]} for b in blok]}}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error previewing void quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menampilkan pratinjau pembatalan.")


@router.post("/{quote_id}/void", response_model=QuoteResponse)
async def void_quote(request: Request, quote_id: str, body: VoidQuoteRequest = None, response: _Response = None):
    """
    Batalkan penawaran. Boleh untuk Draf, Terkirim, dan Diterima (selama belum jadi pesanan/faktur; alasan WAJIB untuk Diterima).
    Penawaran tak berdampak akuntansi (nol jurnal). Alasan -> riwayat berakor.
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        from ..services import idem_buat
        _kunci = idem_buat.kunci_dari(request)  # AS-G1 (Milkybook T0, 24 Okt 2026): X-Idempotency-Key opsional

        async with pool.acquire() as conn, conn.transaction():
            _kp, _sd, _lama = await idem_buat.mulai_aksi(
                conn, ctx, _kunci, "QUOTE_VOID", quote_id, lambda: (body.model_dump(mode="json") if body else {}), response)
            if _lama is not None:
                return _lama
            quote = await _ambil_penawaran_void(conn, ctx["tenant_id"], quote_id)
            alasan = (body.reason.strip() if body and body.reason else None)
            blok = await _rencana_void_penawaran(conn, ctx["tenant_id"], quote, alasan)
            if blok:
                b = blok[0]
                raise HTTPException(status_code=b["status"], detail=b["message"] if b["code"] != "ALASAN_WAJIB"
                                    else {"code": b["code"], "message": b["message"]})

            await conn.execute(
                """
                UPDATE quotes SET status = 'void', updated_at = NOW()
                WHERE id = $1 AND tenant_id = $2
            """,
                uuid_module.UUID(quote_id),
                ctx["tenant_id"],
            )

            logger.info(
                f"Quote voided: {quote['quote_number']} "
                f"(customer={quote['customer_name']}, amount={quote['total_amount']}, "
                f"dari={quote['status']}, alasan={alasan or '-'})"
            )

            await catat_riwayat(
                conn, ctx["tenant_id"], "quotes", quote["id"], quote["quote_number"], "QUOTE_VOIDED", ctx.get("user_id"),
                f"Penawaran {quote['quote_number']} dibatalkan" + (f": {alasan}" if alasan else ""), source="api:quotes",
            )

            _hasil = QuoteResponse(
                success=True,
                message="Penawaran dibatalkan",
                data={
                    "quote_id": quote_id,
                    "quote_number": quote["quote_number"],
                    "status": "void",
                    "previous_status": quote["status"],
                },
            )
            return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_VOID", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error voiding quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membatalkan penawaran.")


@router.post("/{quote_id}/duplicate", response_model=QuoteResponse)
async def duplicate_quote(
    request: Request, quote_id: str, body: DuplicateQuoteRequest = None
):
    """Duplicate a quote."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                # Get original quote
                quote = await conn.fetchrow(
                    """
                    SELECT * FROM quotes
                    WHERE id = $1 AND tenant_id = $2
                """,
                    uuid_module.UUID(quote_id),
                    ctx["tenant_id"],
                )

                if not quote:
                    raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

                # Get original items
                items = await conn.fetch(
                    """
                    SELECT * FROM quote_items WHERE quote_id = $1 ORDER BY sort_order, id
                """,
                    uuid_module.UUID(quote_id),
                )

                # Generate new number
                new_number = await conn.fetchval(
                    "SELECT generate_quote_number($1, 'QUO')", ctx["tenant_id"]
                )

                # Create new quote
                new_id = uuid_module.uuid4()
                new_date = (
                    body.quote_date
                    if body and body.quote_date
                    else await tanggal_dokumen(conn, ctx["tenant_id"])
                )
                new_expiry = (
                    body.expiry_date
                    if body and body.expiry_date
                    else quote["expiry_date"]
                )

                await conn.execute(
                    """
                    INSERT INTO quotes (
                        id, tenant_id, quote_number, quote_date, expiry_date,
                        customer_id, customer_name, customer_email,
                        reference, subject,
                        subtotal, discount_type, discount_value, discount_amount,
                        tax_amount, total_amount, status,
                        notes, terms, footer, opening_text, closing_text, created_by
                    ) VALUES (
                        $1, $2, $3, $4, $5,
                        $6, $7, $8,
                        $9, $10,
                        $11, $12, $13, $14,
                        $15, $16, 'draft',
                        $17, $18, $19, $20, $21, $22
                    )
                """,
                    new_id,
                    ctx["tenant_id"],
                    new_number,
                    new_date,
                    new_expiry,
                    str(quote["customer_id"]),
                    quote["customer_name"],
                    quote["customer_email"],
                    quote["reference"],
                    quote["subject"],
                    quote["subtotal"],
                    quote["discount_type"],
                    quote["discount_value"],
                    quote["discount_amount"],
                    quote["tax_amount"],
                    quote["total_amount"],
                    quote["notes"],
                    quote["terms"],
                    quote["footer"],
                    quote["opening_text"],
                    quote["closing_text"],
                    ctx["user_id"],
                )
                if _ada_ongkir(*_ongkir_tersimpan(quote)):  # V467: total yang disalin sudah memuat ongkir -> salin kolomnya
                    await conn.execute(
                        """UPDATE quotes q SET shipping_amount = a.shipping_amount, shipping_tax_code_id = a.shipping_tax_code_id,
                               shipping_tax_rate = a.shipping_tax_rate, shipping_tax_amount = a.shipping_tax_amount,
                               shipping_dpp = a.shipping_dpp
                           FROM quotes a WHERE q.id = $1 AND a.id = $2 AND a.tenant_id = q.tenant_id""",
                        new_id, quote["id"])
                # 6 Okt 2026: salin isian surat + sumbernya (snapshot dokumen asal, bukan bawaan saat ini)
                await conn.execute(
                    """UPDATE quotes q SET attention_name = s.attention_name, attention_title = s.attention_title,
                              signer_user_id = s.signer_user_id, signer_name = s.signer_name, signer_title = s.signer_title,
                              signer_phone = s.signer_phone, signer_email = s.signer_email, field_sources = s.field_sources
                       FROM quotes s WHERE q.id = $1 AND q.tenant_id = $3 AND s.id = $2 AND s.tenant_id = $3""",
                    new_id, quote["id"], ctx["tenant_id"])

                # Copy items
                for item in items:
                    await conn.execute(
                        """
                        INSERT INTO quote_items (
                            id, quote_id, item_id, description,
                            quantity, unit, unit_price, discount_percent,
                            tax_id, tax_rate, tax_amount, line_total,
                            group_name, sort_order, jumlah_baris
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
                        )
                    """,
                        uuid_module.uuid4(),
                        new_id,
                        item["item_id"],
                        item["description"],
                        item["quantity"],
                        item["unit"],
                        item["unit_price"],
                        item["discount_percent"],
                        item["tax_id"],
                        item["tax_rate"],
                        item["tax_amount"],
                        item["line_total"],
                        item["group_name"],
                        item["sort_order"],
                        item.get("jumlah_baris"),  # JUMLAH BARIS (V427): duplikat membawa jumlah
                    )

                return QuoteResponse(
                    success=True,
                    message="Penawaran digandakan",
                    data={
                        "id": str(new_id),
                        "quote_number": new_number,
                        "original_quote_number": quote["quote_number"],
                    },
                )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error duplicating quote: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menggandakan penawaran.")


# ============================================================================
# CONVERSION ENDPOINTS
# ============================================================================


def _rek_eksplisit(body, nama: str):
    """Nilai rekening yang dikirim EKSPLISIT di body convert, kalau ada.

    `body` boleh None (kedua endpoint convert memberinya default None), dan
    string kosong diperlakukan sama dengan tidak mengirim -- keduanya jatuh ke
    nilai warisan lewat `or` di sisi pemanggil.
    """
    nilai = getattr(body, nama, None) if body is not None else None
    if isinstance(nilai, str):
        nilai = nilai.strip() or None
    return nilai



@router.post("/{quote_id}/to-invoice", response_model=QuoteResponse)
async def convert_to_invoice(
    request: Request, quote_id: str, body: ConvertToInvoiceRequest = None, response: _Response = None
):
    """Convert quote to invoice.
    AS-G15 (24 Okt 2026, temuan pemindai idem AST): dulu TANPA kunci -- SELECT biasa + cek status, dua permintaan BERSAMAAN keduanya lolos
    = DUA faktur dari satu penawaran (kelas bug to-order 2 Okt). Kini pola _konversi_penawaran: kunci QUOTE:{tenant}:{id} (SAMA dengan
    to-order -> to-order x to-invoice pada satu penawaran ikut berurutan) + FOR UPDATE; sudah jadi faktur yang MASIH ADA = faktur yang sama
    (already_converted, idempoten alami); X-Idempotency-Key opsional (QUOTE_TO_INVOICE). converted_to_id menggantung (faktur dihapus) tetap
    400 seperti dulu (putusan pemilik AS-G15a)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        from ..services import idem_buat
        _kunci = idem_buat.kunci_dari(request)

        async with pool.acquire() as conn:
            async with conn.transaction():
                _kp, _sd, _lama = await idem_buat.mulai_aksi(
                    conn, ctx, _kunci, "QUOTE_TO_INVOICE", quote_id,
                    lambda: (body.model_dump(mode="json", exclude_unset=True) if body else {}), response)
                if _lama is not None:
                    return _lama
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}"
                )
                quote = await conn.fetchrow(
                    """
                    SELECT * FROM quotes
                    WHERE id = $1 AND tenant_id = $2
                    FOR UPDATE
                """,
                    uuid_module.UUID(quote_id),
                    ctx["tenant_id"],
                )

                if not quote:
                    raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

                if (quote["status"] == "converted" and quote.get("converted_to_type") == "invoice"
                        and quote.get("converted_to_id")):
                    faktur_lama = await conn.fetchrow(
                        "SELECT id, invoice_number, due_date FROM sales_invoices WHERE id = $1 AND tenant_id = $2",
                        quote["converted_to_id"], ctx["tenant_id"],
                    )
                    if faktur_lama:  # permintaan ulang (klik ganda / bersamaan) = faktur YANG SAMA, bukan galat dan bukan faktur kedua
                        _hasil = QuoteResponse(
                            success=True,
                            message="Penawaran sudah dijadikan faktur",
                            data={"quote_id": quote_id, "invoice_id": str(faktur_lama["id"]),
                                  "invoice_number": faktur_lama["invoice_number"],
                                  "due_date": faktur_lama["due_date"].isoformat() if faktur_lama["due_date"] else None,
                                  "already_converted": True},
                        )
                        return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_TO_INVOICE", _hasil, quote_id) if _kp else _hasil

                penjaga_konversi_penawaran(quote)

                # Get items
                items_query = "SELECT * FROM quote_items WHERE quote_id = $1"
                if body and body.item_ids:
                    items_query += " AND id = ANY($2)"
                    items = await conn.fetch(
                        items_query,
                        uuid_module.UUID(quote_id),
                        [uuid_module.UUID(id) for id in body.item_ids],
                    )
                else:
                    items = await conn.fetch(items_query, uuid_module.UUID(quote_id))

                if not items:
                    raise HTTPException(status_code=400, detail="Penawaran tidak punya barang untuk dijadikan pesanan.")

                # Generate invoice number
                invoice_number = await conn.fetchval(
                    "SELECT generate_sales_invoice_number($1, 'INV')", ctx["tenant_id"]
                )

                # Create invoice
                invoice_id = uuid_module.uuid4()
                invoice_date = (
                    body.invoice_date
                    if body and body.invoice_date
                    else await tanggal_dokumen(conn, ctx["tenant_id"])
                )
                # F3 (26 Sep 2026, putusan pemilik via MASTER): SATU aturan termin untuk semua faktur — isian
                # menang; "NET <n>" di syarat penawaran; termin pelanggan; selain itu tanggal faktur. Dulu +30 hardcode.
                due_date, due_date_source = await tentukan_jatuh_tempo(
                    conn, ctx["tenant_id"], invoice_date, body.due_date if body else None,
                    quote["terms"], quote["customer_id"],
                )

                # 3g: kalkulator bersama (lihat _quote_converted_doc), bukan salinan angka Penawaran.
                _doc = await _quote_converted_doc(conn, ctx["tenant_id"], quote, items)

                await conn.execute(
                    """
                    INSERT INTO sales_invoices (
                        id, tenant_id, invoice_number, invoice_date, due_date,
                        customer_id, customer_name,
                        subtotal, tax_amount, total_amount,
                        status, quote_id, created_by,
                        payment_bank_name, payment_account_number, payment_account_holder,
                        discount_percent, discount_amount
                    ) VALUES (
                        $1, $2, $3, $4, $5,
                        $6, $7,
                        $8, $9, $10,
                        'draft', $11, $12, $13, $14, $15, $16, $17
                    )
                """,
                    invoice_id,
                    ctx["tenant_id"],
                    invoice_number,
                    invoice_date,
                    due_date,
                    str(quote["customer_id"]),
                    quote["customer_name"],
                    _doc["gross_subtotal"],
                    _doc["tax_amount"],
                    _doc["total_amount"],
                    uuid_module.UUID(quote_id),
                    ctx["user_id"],
                    # Pewarisan rekening tujuan cetak (tiket MASTER). Yang
                    # EKSPLISIT di body menang; kalau absen, warisi dari
                    # Penawaran. Preseden persis ini sudah ada di T199
                    # (quote -> Sales Order).
                    _rek_eksplisit(body, "payment_bank_name")
                    or quote["payment_bank_name"],
                    _rek_eksplisit(body, "payment_account_number")
                    or quote["payment_account_number"],
                    _rek_eksplisit(body, "payment_account_holder")
                    or quote["payment_account_holder"],
                    Decimal(str(quote["discount_value"] or 0)) if quote["discount_type"] == "percentage" else Decimal("0"),
                    _doc["doc_discount"],
                )
                await _salin_ongkir_konversi(conn, "sales_invoices", invoice_id, _doc, quote)  # V467

                # Baris faktur = baris kalkulator (kolom sama dengan create Faktur).
                for line_no, ln in enumerate(_doc["items"], start=1):
                    await conn.execute(
                        """
                        INSERT INTO sales_invoice_items (
                            id, invoice_id, item_id, description,
                            quantity, unit, unit_price, discount_percent, discount_amount,
                            tax_code, tax_rate, tax_amount, subtotal, total,
                            line_number, tax_code_id, dpp, dpp_harga_jual, jumlah_baris
                        ) VALUES (
                            $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19
                        )
                    """,
                        uuid_module.uuid4(),
                        invoice_id,
                        uuid_module.UUID(ln["item_id"]) if ln["item_id"] else None,
                        ln["description"],
                        ln["quantity"],
                        ln["unit"],
                        ln["unit_price"],
                        ln["discount_percent"],
                        ln["discount_amount"],
                        "PPN",
                        ln["tax_rate"],
                        ln["tax_amount"],
                        ln["subtotal"],
                        ln["total"],
                        line_no,
                        uuid_module.UUID(ln["tax_id"]) if ln["tax_id"] else None,
                        ln["dpp"],
                        ln["dpp_harga_jual"],
                        ln.get("jumlah_baris"),  # JUMLAH BARIS (V427): faktur membawa jumlah baris Penawaran
                    )

                # Update quote status
                await conn.execute(
                    """
                    UPDATE quotes SET
                        status = 'converted',
                        converted_to_type = 'invoice',
                        converted_to_id = $3,
                        converted_at = NOW()
                    WHERE id = $1 AND tenant_id = $2
                """,
                    uuid_module.UUID(quote_id),
                    ctx["tenant_id"],
                    invoice_id,
                )

                _hasil = QuoteResponse(
                    success=True,
                    message="Penawaran dijadikan faktur",
                    data={
                        "quote_id": quote_id,
                        "invoice_id": str(invoice_id),
                        "invoice_number": invoice_number,
                        "due_date": due_date.isoformat(),
                        "due_date_source": due_date_source,
                    },
                )
                return await idem_buat.simpan(conn, ctx, _kp, _sd, "QUOTE_TO_INVOICE", _hasil, quote_id) if _kp else _hasil

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error converting quote to invoice: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Gagal mengubah penawaran menjadi faktur."
        )


async def _konversi_penawaran(conn, ctx: dict, quote_id: str, body) -> QuoteResponse:
    """SATU jalan konversi Penawaran -> SO (to-order DAN pratinjaunya). Pemanggil membuka transaksi.

    2 Okt 2026 (MASTER, bug nyata): dulu TANPA kunci -- klik ganda = dua SO dari satu penawaran (cek status di luar
    kunci, keduanya lolos). Kini kunci QUOTE:{tenant}:{id} + FOR UPDATE; satu penawaran = paling banyak SATU SO,
    jadi permintaan ulang (klik ganda / coba-ulang jaringan) MENGEMBALIKAN SO yang sama (idempoten alami), bukan
    galat dan bukan SO kedua."""
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtext($1))", f"QUOTE:{ctx['tenant_id']}:{quote_id}"
    )
    # Get quote
    quote = await conn.fetchrow(
        """
        SELECT * FROM quotes
        WHERE id = $1 AND tenant_id = $2
        FOR UPDATE
    """,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    if (quote["status"] == "converted" and quote.get("converted_to_type") == "sales_order"
            and quote.get("converted_to_id")):
        so_lama = await conn.fetchrow(
            "SELECT id, order_number FROM sales_orders WHERE id = $1 AND tenant_id = $2",
            quote["converted_to_id"], ctx["tenant_id"],
        )
        if so_lama:
            return QuoteResponse(
                success=True,
                message="Penawaran sudah dijadikan pesanan",
                data={"quote_id": quote_id, "sales_order_id": str(so_lama["id"]),
                      "order_number": so_lama["order_number"], "already_converted": True},
            )

    penjaga_konversi_penawaran(quote)

    # Get items
    items_query = "SELECT * FROM quote_items WHERE quote_id = $1"
    if body and body.item_ids:
        items_query += " AND id = ANY($2)"
        items = await conn.fetch(
            items_query,
            uuid_module.UUID(quote_id),
            [uuid_module.UUID(id) for id in body.item_ids],
        )
    else:
        items = await conn.fetch(items_query, uuid_module.UUID(quote_id))

    if not items:
        raise HTTPException(status_code=400, detail="Penawaran tidak punya barang untuk dijadikan pesanan.")

    # Generate SO number
    so_number = await conn.fetchval(
        "SELECT generate_sales_order_number($1, 'SO')", ctx["tenant_id"]
    )

    # Create sales order
    so_id = uuid_module.uuid4()
    order_date = (
        body.order_date
        if body and body.order_date
        else await tanggal_dokumen(conn, ctx["tenant_id"])
    )

    # 3g: kalkulator bersama. Arti kolom SO: subtotal = SIGMA neto baris (lihat _so_doc).
    _doc = await _quote_converted_doc(conn, ctx["tenant_id"], quote, items)
    # #34: SO ber-PPN untuk tenant non-PKP ditolak di SEMUA jalur pembuat SO (faktur dari
    # penawaran tetap draf dan dijaga saat posting).
    from ..services.pkp_guard import tolak_ppn_bila_non_pkp
    await tolak_ppn_bila_non_pkp(conn, ctx["tenant_id"], _doc["tax_amount"])

    # T199 (2026-09-01): syarat DP terbawa dari Penawaran ke Sales Order.
    # SEBELUMNYA keenam kolom DP quote (dp_percent, dp_amount, terms,
    # payment_bank_name, payment_account_number, payment_account_holder)
    # LENYAP tanpa peringatan saat konversi -- Proforma (Tahap 3) tidak
    # punya sumber untuk tahu berapa yang ditagih.
    # `notes` adalah bagian dari PERBAIKAN YANG SAMA: kolomnya sudah ADA
    # di sales_orders sejak awal, tapi tidak pernah disalin.
    # Pemetaan nama: quotes.terms -> sales_orders.payment_terms (V224).
    # Tetap TIDAK menjurnal: konversi quote->SO nol journal_entries.
    await conn.execute(
        """
        INSERT INTO sales_orders (
            id, tenant_id, order_number, order_date, expected_ship_date,
            customer_id, customer_name,
            subtotal, tax_amount, total_amount, discount_amount,
            status, quote_id, created_by,
            notes,
            dp_percent, dp_amount, payment_terms,
            payment_bank_name, payment_account_number,
            payment_account_holder, dp_amount_source
        ) VALUES (
            $1, $2, $3, $4, $5,
            $6, $7,
            $8, $9, $10, $20,
            'draft', $11, $12,
            $13,
            $14, $15, $16,
            $17, $18,
            $19, $21
        )
    """,
        so_id,
        ctx["tenant_id"],
        so_number,
        order_date,
        body.expected_ship_date if body else None,
        str(quote["customer_id"]),
        quote["customer_name"],
        _doc["net_subtotal"],
        _doc["tax_amount"],
        _doc["total_amount"],
        uuid_module.UUID(quote_id),
        ctx["user_id"],
        quote["notes"],
        quote["dp_percent"],
        quote["dp_amount"],
        quote["terms"],
        quote["payment_bank_name"],
        quote["payment_account_number"],
        quote["payment_account_holder"],
        _doc["doc_discount"],
        # 11 Okt (Pergatsi): resolve_dp Penawaran = nominal SUMBER KEBENARAN, persen turunan tampilan -> SO menandai
        # nominalnya 'manual' (dulu NULL: tak jelas mana yang mengikat; proforma lalu menghitung ulang dari persen).
        "manual" if quote["dp_amount"] is not None else None,
    )
    await _salin_ongkir_konversi(conn, "sales_orders", so_id, _doc, quote)  # V467

    for idx, ln in enumerate(_doc["items"]):
        await conn.execute(
            """
            INSERT INTO sales_order_items (
                id, sales_order_id, item_id, description,
                quantity, unit, unit_price, discount_percent,
                tax_id, tax_rate, tax_amount, line_total, sort_order, dpp, jumlah_baris
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15
            )
        """,
            uuid_module.uuid4(),
            so_id,
            uuid_module.UUID(ln["item_id"]) if ln["item_id"] else None,
            ln["description"],
            ln["quantity"],
            ln["unit"],
            ln["unit_price"],
            ln["discount_percent"],
            uuid_module.UUID(ln["tax_id"]) if ln["tax_id"] else None,
            ln["tax_rate"],
            ln["tax_amount"],
            ln["total"],
            idx,
            ln["dpp"],
            ln.get("jumlah_baris"),  # JUMLAH BARIS (V427): SO membawa jumlah baris Penawaran
        )

    # FIX_P3_BRIDGE 2026-06-16: propagate the new sales_order_id to
    # any customer deposit already taken at the quote stage. WAJIB:
    # a DP taken against the quote must spine-match the invoice that
    # is later created from this SO (sales_order_id linkage).
    # Tenant-scoped; only stamp deposits that aren't already linked.
    propagated = await conn.execute(
        """
        UPDATE customer_deposits
        SET sales_order_id = $1, updated_at = NOW()
        WHERE quote_id = $2
          AND tenant_id = $3
          AND sales_order_id IS NULL
        """,
        so_id,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )
    logger.info(
        f"Quote->SO convert {quote_id}->{so_id}: deposit propagation {propagated}"
    )

    # Update quote status
    await conn.execute(
        """
        UPDATE quotes SET
            status = 'converted',
            converted_to_type = 'sales_order',
            converted_to_id = $3,
            converted_at = NOW()
        WHERE id = $1 AND tenant_id = $2
    """,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
        so_id,
    )

    await catat_riwayat(
        conn, ctx["tenant_id"], "quotes", quote["id"], quote.get("quote_number"), "QUOTE_CONVERTED",
        ctx.get("user_id"), f"Penawaran {quote.get('quote_number') or ''} dijadikan pesanan {so_number}",
        {"sales_order_id": str(so_id), "order_number": so_number}, source="api:quotes",
    )

    return QuoteResponse(
        success=True,
        message="Penawaran dijadikan pesanan",
        data={
            "quote_id": quote_id,
            "sales_order_id": str(so_id),
            "order_number": so_number,
        },
    )


@router.post("/{quote_id}/to-order", response_model=QuoteResponse)
async def convert_to_sales_order(
    request: Request, quote_id: str, body: ConvertToOrderRequest = None
):
    """Convert quote to sales order (lihat _konversi_penawaran)."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            async with conn.transaction():
                return await _konversi_penawaran(conn, ctx, quote_id, body)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error converting quote to sales order: {e}", exc_info=True)
        raise HTTPException(
            status_code=500, detail="Gagal mengubah penawaran menjadi pesanan."
        )


class _Batalkan(Exception):
    """Pembatal transaksi pratinjau (membawa hasilnya keluar)."""

    def __init__(self, isi):
        self.isi = isi


@router.post("/{quote_id}/to-order/preview")
async def preview_convert_to_sales_order(
    request: Request, quote_id: str, body: ConvertToOrderRequest = None
):
    """Pratinjau to-order: menjalankan _konversi_penawaran YANG SAMA di dalam transaksi lalu MEMBATALKANNYA -> nol
    tulis (nomor SO dari tabel penghitung ikut kembali), angka PERSIS yang akan disimpan. `payload` = badan POST
    to-order apa adanya. Penawaran yang sudah jadi pesanan -> already_converted + SO-nya."""
    ctx = get_user_context(request)
    pool = await get_pool()
    payload = body.model_dump(mode="json", exclude_none=True) if body else {}
    try:
        async with pool.acquire() as conn:
            async with conn.transaction():
                r = await _konversi_penawaran(conn, ctx, quote_id, body)
                so_id = uuid_module.UUID(r.data["sales_order_id"])
                so = await conn.fetchrow(
                    """SELECT order_number, order_date, expected_ship_date, customer_id, customer_name, subtotal,
                              discount_amount, tax_amount, total_amount, notes, dp_percent, dp_amount, payment_terms,
                              payment_bank_name, payment_account_number, payment_account_holder
                       FROM sales_orders WHERE id = $1 AND tenant_id = $2""", so_id, ctx["tenant_id"])
                baris = await conn.fetch(
                    """SELECT description, quantity, unit, unit_price, discount_percent, tax_rate, tax_amount,
                              line_total, dpp FROM sales_order_items WHERE sales_order_id = $1 ORDER BY sort_order, id""",
                    so_id)
                dep = await conn.fetchval(
                    """SELECT count(*) FROM customer_deposits WHERE tenant_id = $1 AND quote_id = $2
                         AND status <> 'void'""", ctx["tenant_id"], uuid_module.UUID(quote_id))
                raise _Batalkan((r, so, baris, dep))
    except _Batalkan as b:
        r, so, baris, dep = b.isi
    f = lambda v: float(v) if v is not None else None  # noqa: E731
    if r.data.get("already_converted"):
        return {"success": True, "data": {"already_converted": True, "sales_order_id": r.data["sales_order_id"],
                                          "order_number": r.data["order_number"], "payload": payload}}
    return {"success": True, "data": {
        "already_converted": False,
        "payload": payload,
        "sales_order": {
            "order_number_preview": so["order_number"],
            "order_date": so["order_date"].isoformat() if so["order_date"] else None,
            "expected_ship_date": so["expected_ship_date"].isoformat() if so["expected_ship_date"] else None,
            "customer_id": str(so["customer_id"]) if so["customer_id"] else None,
            "customer_name": so["customer_name"],
            "subtotal": f(so["subtotal"]), "discount_amount": f(so["discount_amount"]),
            "tax_amount": f(so["tax_amount"]), "total_amount": f(so["total_amount"]),
            "notes": so["notes"],
            "dp_percent": f(so["dp_percent"]), "dp_amount": f(so["dp_amount"]), "payment_terms": so["payment_terms"],
            "payment_bank_name": so["payment_bank_name"], "payment_account_number": so["payment_account_number"],
            "payment_account_holder": so["payment_account_holder"],
            "items": [{"description": x["description"], "quantity": f(x["quantity"]), "unit": x["unit"],
                       "unit_price": f(x["unit_price"]), "discount_percent": f(x["discount_percent"] or 0),
                       "tax_rate": f(x["tax_rate"] or 0), "tax_amount": f(x["tax_amount"]),
                       "line_total": f(x["line_total"]), "dpp": f(x["dpp"])} for x in baris],
        },
        "deposits_to_link": int(dep or 0),
    }}

# =============================================================================
# GENERATE PDF
# =============================================================================
from io import BytesIO
from fastapi.responses import StreamingResponse
from ..services.pdf_service import get_pdf_service


async def _alamat_pelanggan_cetak(conn, tenant_id: str, customer_id) -> dict:
    if not customer_id:
        return {"customer_alamat": None, "customer_address": None, "customer_city": None}
    r = await conn.fetchrow("SELECT alamat, address, city FROM customers WHERE id = $1::uuid AND tenant_id = $2",
                            str(customer_id), tenant_id)
    return {"customer_alamat": r["alamat"] if r else None, "customer_address": r["address"] if r else None,
            "customer_city": r["city"] if r else None}


async def muat_pdf_penawaran(conn, ctx, quote_id: str) -> dict:
    """Konteks PDF penawaran (P3 SO-dokumen: SATU sumber). Dipindah VERBATIM dari get_quote_pdf
    (+ has_cents). -> {quote_data, tenant_info, quote}."""
    pdf_service = get_pdf_service()
    # Fetch quote header
    quote = await conn.fetchrow(
        """
        SELECT * FROM quotes
        WHERE id = $1 AND tenant_id = $2
        """,
        uuid_module.UUID(quote_id),
        ctx["tenant_id"],
    )

    if not quote:
        raise HTTPException(status_code=404, detail="Penawaran tidak ditemukan.")

    # Fetch items
    items = await conn.fetch(
        """
        SELECT * FROM quote_items
        WHERE quote_id = $1
        ORDER BY sort_order, id
        """,
        uuid_module.UUID(quote_id),
    )

    # Kop = muat_kop SATU sumber (nama/alamat/telepon/NPWP/logo)
    from ..services.rekap_pesanan import muat_kop
    tenant_info = await muat_kop(conn, ctx["tenant_id"])

    # Build quote data dict for template
    from ..services import faktur_cetak as _fc
    _rek_cetak = await _fc.muat_rekening(conn, ctx["tenant_id"])
    quote_data = {
        "id": str(quote["id"]),
        "quote_number": quote["quote_number"],
        "quote_date": quote["quote_date"].isoformat()
        if quote["quote_date"]
        else None,
        "expiry_date": quote["expiry_date"].isoformat()
        if quote["expiry_date"]
        else None,
        "customer_id": str(quote["customer_id"])
        if quote["customer_id"]
        else None,
        "customer_name": quote["customer_name"],
        "customer_email": quote["customer_email"],
        "reference": quote["reference"],
        "subject": quote["subject"],
        "status": quote["status"],
        "subtotal": quote["subtotal"],
        "discount_type": quote["discount_type"],
        "discount_value": float(quote["discount_value"] or 0),
        "discount_amount": quote["discount_amount"],
        "tax_amount": quote["tax_amount"],
        "total_amount": quote["total_amount"],
        # FIX_P2_QUOTEDP 2026-06-16 — down-payment block (NO-LEDGER, display only)
        "dp_amount": quote["dp_amount"],
        "dp_percent": float(quote["dp_percent"]) if quote["dp_percent"] is not None else None,
        # 3h: Decimal, bukan int() -- sisa dari total bersen tak boleh terpotong.
        "dp_remaining": (
            quote["total_amount"] - quote["dp_amount"]
            if quote["dp_amount"] is not None
            else None
        ),
        # V467: data ongkir sudah ada; BARIS ongkir di templat pdf/quote.html = unit PDF (P4 paket Milkybook v2)
        "shipping_charges": _ongkir_tersimpan(quote)[0] or None,
        # P4 (1 Nov 2026): baris "Ongkos kirim" di ringkasan. tax_amount SUDAH memuat PPN ongkir (compute_document),
        # jadi Subtotal - Diskon + Ongkos kirim + PPN = Total tanpa baris pajak kedua.
        "shipping_amount": _ongkir_tersimpan(quote)[0],
        "shipping_tax_amount": Decimal(str(quote.get("shipping_tax_amount") or 0)),
        "shipping_tax_rate": Decimal(str(quote.get("shipping_tax_rate") or 0)),
        "adjustment": None,
        "adjustment_label": None,
        "opening_text": quote["opening_text"],
        "closing_text": quote["closing_text"],
        "notes": quote["notes"],
        "terms": quote["terms"],
        "footer": quote["footer"],
        # 6 Okt 2026: surat Penawaran -- up., penanda tangan/kontak (SNAPSHOT dokumen), terbilang total
        **_surat_keluaran(quote),
        # 7 Okt 2026 (templat baru): alamat pelanggan untuk "Kepada Yth." -- baca saja, tenant eksplisit
        **(await _alamat_pelanggan_cetak(conn, ctx["tenant_id"], quote["customer_id"])),
        "payment_bank_name": quote.get("payment_bank_name"),
        "payment_account_number": quote.get("payment_account_number"),
        "payment_account_holder": quote.get("payment_account_holder"),
        "rekening_pemilik_cetak": _fc.pemilik_dari(
            _rek_cetak, quote.get("payment_bank_name"), quote.get("payment_account_number"),
            quote.get("payment_account_holder")),
        "items": [
            {
                "id": str(item["id"]),
                "item_id": str(item["item_id"]) if item["item_id"] else None,
                "description": item["description"],
                "quantity": float(item["quantity"]),
                "unit": item["unit"],
                "unit_price": item["unit_price"],
                "discount_percent": float(item["discount_percent"] or 0),
                "tax_rate": float(item["tax_rate"] or 0),
                "tax_amount": item["tax_amount"],
                "line_total": item["line_total"],
                "group_name": item["group_name"],
                "sort_order": item["sort_order"],
            }
            for item in items
        ],
    }
    # 3h: dua desimal hanya bila Penawaran ini bersen (lihat filter `rupiah`).
    quote_data["has_cents"] = pdf_service.money_has_cents(
        quote_data["subtotal"], quote_data["discount_amount"], quote_data["tax_amount"],
        quote_data["total_amount"], quote_data["dp_amount"], quote_data["dp_remaining"], quote_data["shipping_amount"],
        *[v for it in quote_data["items"] for v in (it["unit_price"], it["tax_amount"], it["line_total"])],
    )
    return {"quote_data": quote_data, "tenant_info": tenant_info, "quote": quote}


@router.get("/{quote_id}/pdf")
async def get_quote_pdf(
    request: Request,
    quote_id: str,
    format: Literal["url", "inline"] = Query(
        "inline",
        description="Response format: 'inline' returns PDF bytes, 'url' returns gateway path to the inline PDF (Unit 2)",
    ),
):
    """
    Generate PDF for a quote (penawaran harga).

    Format options:
    - inline (default): Returns PDF bytes directly for browser preview
    - url: Returns gateway path (?format=inline) for download/share; needs Bearer auth, no expiry (Unit 2)
    """
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:
            _m = await muat_pdf_penawaran(conn, ctx, quote_id)
        quote_data, tenant_info, quote = _m["quote_data"], _m["tenant_info"], _m["quote"]

        # Generate PDF
        pdf_service = get_pdf_service()
        pdf_bytes = pdf_service.generate_quote_pdf(quote_data, tenant_info)

        # Generate filename
        quote_num = quote["quote_number"] or str(quote_id)[:8]
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        filename = sanitize_filename(quote_num) + ".pdf"

        if format == "inline":
            return StreamingResponse(
                BytesIO(pdf_bytes),
                media_type="application/pdf",
                headers={
                    "Content-Disposition": pdf_content_disposition(quote_num),
                    "Cache-Control": "no-store",  # FIX_LOGO_CACHEBUST 2026-06-16
                },
            )

        # Unit 2: path relatif gateway, BUKAN presign MinIO (mati sejak port
        # publik ditutup 23 Sep) dan tanpa salinan PDF di bucket.
        from ..utils.pdf_url import respons_pdf_url
        return respons_pdf_url("quotes", quote_id, filename)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error generating PDF for quote {quote_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat PDF.")


# ═════════════════════════════════════════════════════════════════════════
# aksi_tersedia DETAIL PENAWARAN (gelombang 3 J1b, kontrak KONTRAK-jualbeli-aksi-standar-so §2/§5/§6/§8; kunci = KUNCI-aksi-detail-per-modul
# §2, hanya jenis tulis/tulis·kilat, nama persis). Tiap kunci = penentu tulis aksi itu, SATU transaksi READ ONLY (services/aksi_detail);
# isian wajib (alasan, nominal, rekening, tujuan) bukan "tak tersedia": hanya blok KEADAAN.
# ═════════════════════════════════════════════════════════════════════════
AKSI_DETAIL_PN = ("kirim", "kirimdok", "terima", "pesanan", "tolak", "perpanjang", "batal", "hapus")


async def aksi_tersedia_pn(conn, ctx: dict, quote) -> dict:
    """{kunci: {tersedia, alasan}} detail penawaran. Pemanggil TIDAK di dalam transaksi."""
    from ..services import aksi_detail as AD
    from ..services import penawaran_bagikan as PB
    from ..utils import tanggal_tenant as TT
    tid, qid = ctx["tenant_id"], str(quote["id"])

    async def kirim(c):  # tandai terkirim (kilat)
        return await AD.alasan_galat(lambda: rencana_kirim_penawaran(c, ctx, qid, kunci=False))

    async def kirimdok(c):  # penentu share (rencana_bagikan quotation)
        p = PB.penentu(quote["status"], quote["quote_number"], quote["expiry_date"], await TT.tanggal_dokumen(c, tid))
        return None if p["boleh"] else p["message"]

    async def terima(c):
        return await AD.alasan_galat(lambda: rencana_terima_tolak(c, ctx, qid, "diterima", kunci=False))

    async def tolak(c):  # alasan = isian
        return await AD.alasan_galat(lambda: rencana_terima_tolak(c, ctx, qid, "ditolak", kunci=False))

    async def pesanan(c):  # sudah jadi pesanan = idempoten penulis (already_converted), sebelum penjaga status
        if quote["status"] == "converted" and quote["converted_to_type"] == "sales_order" and quote["converted_to_id"] and \
                await c.fetchval("SELECT 1 FROM sales_orders WHERE id = $1 AND tenant_id = $2", quote["converted_to_id"], tid):
            return None
        return await AD.alasan_galat(lambda: penjaga_konversi_penawaran(quote))

    async def perpanjang(c):  # tanggal = isian
        return await AD.alasan_galat(lambda: penjaga_ubah_penawaran(quote["status"]))

    async def batal(c):
        q = await _ambil_penawaran_void(c, tid, qid, kunci=False)
        return AD.alasan_blok(await _rencana_void_penawaran(c, tid, q, None), None, kecuali=("ALASAN_WAJIB",))

    async def hapus(c):
        return AD.alasan_blok(await rencana_hapus_penawaran(c, ctx, qid), None)

    fn = {"kirim": kirim, "kirimdok": kirimdok, "terima": terima, "pesanan": pesanan, "tolak": tolak, "perpanjang": perpanjang,
          "batal": batal, "hapus": hapus}
    return await AD.nilai(conn, [(k, fn[k]) for k in AKSI_DETAIL_PN])

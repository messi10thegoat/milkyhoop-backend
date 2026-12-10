"""
Journals Router - Manual Journal Entry Management

CRUD endpoints for manual journal entries with double-entry validation.
"""

from fastapi import APIRouter, HTTPException, Request, Query, Response
from typing import Optional
from uuid import UUID
import logging
import asyncpg
from datetime import date
from decimal import Decimal

from ..services import teks_galat as tg
from ..services import kasbank_tulis as KT
from ..services import jurnal_daftar as JD  # standar SO (7 Nov): satu penentu kunci aksi/teks posisi/aksi tersedia
from ..services import jurnal_riwayat as JRW
from ..services import jurnal_draf as JDR
from ..utils.idempotency import ambil_replay_klien, hash_payload, kunci_idempotensi_klien, simpan_replay_klien
from ..utils.tanggal_tenant import tanggal_dokumen
from ..schemas.journals import (
    CreateJournalRequest,
    ReverseJournalRequest,
    JournalResponse,
    JournalLineResponse,
    JournalListItem,
    JournalListResponse,
    JournalSummary,
    JournalDetailResponse,
    JournalKunciSummaryResponse,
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
    user_id = user.get("user_id")

    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")

    return {"tenant_id": tenant_id, "user_id": UUID(user_id) if user_id else None}


async def get_next_journal_number(
    conn, tenant_id: str, prefix: str = "JV", p_date=None
) -> str:
    """Get next journal number via the canonical self-healing DB function.

    Delegates to get_next_journal_number(tenant, prefix, p_date) (V176), which
    bumps the prefix's own counter AND self-heals against the actual emitted max
    (no drift, concurrency-safe). p_date defaults to today; callers should pass
    the journal_date so the YYMM segment tracks the document date.
    """
    if p_date is None:
        p_date = await tanggal_dokumen(conn, tenant_id)  # t10-tanggal-bisnis
    return await conn.fetchval(
        "SELECT get_next_journal_number($1, $2, $3)",
        tenant_id,
        prefix,
        p_date,
    )


# =============================================================================
# GUARD: Block manual journal from touching derived-layer accounts (Law 31 Gate 4)
# =============================================================================
async def validate_no_derived_layer_accounts(conn, tenant_id: str, lines: list):
    """
    Block manual journal from touching accounts that have derived layers.
    These accounts MUST be accessed via their proper modules to maintain
    dual-layer sync (Law 31 Gate 4).

    - RECEIVABLE/PAYABLE -> use Payment/Settlement module
    - Persediaan/HPP -> use Stock Adjustment module
    - Bank CoA -> ALLOWED (not blocked here)
    """
    account_ids = [UUID(line.account_id) for line in lines]

    # 5 Okt 2026: isi pagar dipindah ke services/pagar_akun_modul (dipakai juga oleh jalur legacy chat intake)
    from ..services.pagar_akun_modul import pagar_akun_modul
    await pagar_akun_modul(conn, tenant_id, account_ids)

# =============================================================================
# LIST JOURNALS
# =============================================================================
@router.get("", response_model=JournalListResponse)
async def list_journals(
    request: Request,
    period_id: Optional[UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None, description="draft, posted, reversed"),
    source_type: Optional[str] = Query(None),
    journal_type: Optional[str] = Query(None, description="manual | adjustment (V543)"),
    account_id: Optional[UUID] = Query(None, description="Filter by account in lines"),
    search: Optional[str] = Query(None, description="Search description"),
    sort_by: Optional[str] = Query(
        None,
        description="Sort field: created_at, journal_date, total_debit, description",
    ),
    sort_order: Optional[str] = Query("desc", description="Sort order: asc or desc"),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
    aksi: Optional[str] = Query(None, description="Kunci: tidak_seimbang, draf, manual, dibalik, pembalik, dibatalkan, bulan_ini"),
    with_totals: bool = Query(False, description="Sertakan sum_debit/sum_kredit dari BARIS jurnal (Law 1)"),
):
    """List journal entries with filters."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            conditions = ["je.tenant_id = $1"]
            params = [ctx["tenant_id"]]
            param_idx = 2

            if period_id:
                conditions.append(f"je.period_id = ${param_idx}")
                params.append(period_id)
                param_idx += 1

            if start_date:
                conditions.append(f"je.journal_date >= ${param_idx}")
                params.append(start_date)
                param_idx += 1

            if end_date:
                conditions.append(f"je.journal_date <= ${param_idx}")
                params.append(end_date)
                param_idx += 1

            if isinstance(status, str) and status.lower() == "reversed":  # skema lama menjanjikan 'reversed' -> dulu selalu 0
                conditions.append(JD.sql_aksi("dibalik", ""))
            elif status:
                conditions.append(f"je.status = ${param_idx}")
                params.append(status.upper())
                param_idx += 1

            if source_type:
                conditions.append(f"je.source_type = ${param_idx}")
                params.append(source_type.upper())
                param_idx += 1

            if isinstance(journal_type, str) and journal_type:   # panggilan langsung (by-account/ekspor) memberi objek Query, bukan str
                conditions.append(f"je.journal_type = ${param_idx}")
                params.append(journal_type.lower())
                param_idx += 1

            if account_id:
                conditions.append(
                    f"""
                    EXISTS (SELECT 1 FROM journal_lines jl
                            WHERE jl.journal_id = je.id AND jl.account_id = ${param_idx})
                """
                )
                params.append(account_id)
                param_idx += 1

            cari_sql, cari_params = _syarat_cari(search, param_idx)
            if cari_sql:
                conditions.append(cari_sql)
                params.extend(cari_params)
                param_idx += len(cari_params)

            if isinstance(aksi, str) and aksi:
                if aksi not in JD.SEMUA_KUNCI:
                    raise HTTPException(status_code=422, detail=f"aksi tidak dikenal: {aksi}")
                conditions.append(JD.sql_aksi(aksi, f"${param_idx}"))
                if aksi == "bulan_ini":
                    params.append(await tanggal_dokumen(conn, ctx["tenant_id"]))
                    param_idx += 1

            where_clause = " AND ".join(conditions)

            # Count totals
            # Dihitung atas SELURUH himpunan terfilter, bukan halaman ini.
            # `total_amount` ditambahkan 3 Sep 2026 karena FE menghitungnya dari
            # array halaman: layar menunjukkan 299 jurnal sementara rupiahnya
            # hanya mencakup 20, dan angkanya berubah saat digulir.
            #
            # Nilai diambil dari `total_debit` di header. Diverifikasi 3 Sep
            # 2026 bahwa header = SUM(journal_lines.debit) persis
            # (193.064.615,00 keduanya), jadi ini tetap turunan jurnal, bukan
            # SUM tabel pembungkus.
            #
            # `void_count` dipisahkan supaya ketiganya SALING LEPAS dan
            # berjumlah tepat `total`. `reversed_count` kini berarti "sudah
            # DIBALIK" (`reversed_by_id`), bukan "ia adalah jurnal pembalik"
            # (`reversal_of_id`) -- lihat catatan panjang di JournalSummary.
            count_query = f"""
                SELECT
                    COUNT(*) as total,
                    COUNT(*) FILTER (WHERE status = 'DRAFT')  as draft_count,
                    COUNT(*) FILTER (WHERE status = 'POSTED') as posted_count,
                    COUNT(*) FILTER (WHERE status = 'VOID')   as void_count,
                    COUNT(*) FILTER (WHERE reversed_by_id IS NOT NULL) as reversed_count,
                    COALESCE(SUM(jb.d), 0) as total_amount,
                    COALESCE(SUM(jb.k), 0) as total_kredit
                FROM journal_entries je
                {JD.SQL_BARIS}
                WHERE {where_clause}
            """
            counts = await conn.fetchrow(count_query, *params)

            # Get data with pagination
            offset = (page - 1) * limit
            params.extend([limit, offset])

            # Dynamic sort
            ALLOWED_SORT_FIELDS = {
                "created_at": "je.created_at",
                "journal_date": "je.journal_date",
                "date": "je.journal_date",
                "total_debit": "je.total_debit",
                "amount": "je.total_debit",
                "description": "je.description",
            }
            sort_col = ALLOWED_SORT_FIELDS.get(sort_by or "created_at", "je.created_at")
            sort_dir = "ASC" if sort_order and sort_order.lower() == "asc" else "DESC"
            order_clause = f"{sort_col} {sort_dir}"

            query = f"""
                SELECT je.id, je.journal_number, je.journal_date, je.description,
                       je.source_type, je.journal_type, je.total_debit, je.total_credit, je.status, je.created_at,
                       je.reversed_by_id, je.reversal_of_id, jb.d AS baris_debit, jb.k AS baris_kredit,
                       rb.journal_number AS nomor_pembalik, ro.journal_number AS nomor_asal
                FROM journal_entries je
                {JD.SQL_BARIS}
                {JD.SQL_TAUTAN}
                WHERE {where_clause}
                ORDER BY {order_clause}
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """

            rows = await conn.fetch(query, *params)

            items = [
                JournalListItem(
                    id=str(row["id"]),
                    journal_number=row["journal_number"],
                    entry_date=row["journal_date"],
                    description=row["description"],
                    source_type=row["source_type"].lower()
                    if row["source_type"]
                    else "manual",
                    journal_type=(row["journal_type"] if "journal_type" in row.keys() else None) or "manual",
                    total_debit=row["total_debit"] or Decimal("0"),
                    total_credit=row["total_credit"] or Decimal("0"),
                    status=row["status"].lower() if row["status"] else "draft",
                    created_at=row["created_at"],
                    aksi_semua=JD.aksi_semua(row),
                    position_text=JD.position_text(row),
                )
                for row in rows
            ]

            return JournalListResponse(
                data=items,
                summary=JournalSummary(
                    total_count=counts["total"],
                    draft_count=counts["draft_count"],
                    posted_count=counts["posted_count"],
                    void_count=counts["void_count"],
                    reversed_count=counts["reversed_count"],
                    total_amount=counts["total_amount"] or Decimal("0"),
                ),
                pagination={
                    "page": page,
                    "limit": limit,
                    "total": counts["total"],
                    "has_more": offset + len(items) < counts["total"],
                },
                sum_debit=counts["total_amount"] if with_totals is True else None,
                sum_kredit=counts["total_kredit"] if with_totals is True else None,
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"List journals error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to list journals")


def _syarat_cari(search, idx: int):
    """Cari keterangan ATAU nomor jurnal; SATU predikat untuk daftar dan /summary -> (sql, params)."""
    if not isinstance(search, str) or not search.strip():
        return "", []
    return f"(je.description ILIKE ${idx} OR je.journal_number ILIKE ${idx})", [f"%{search.strip()}%"]


@router.get("/summary", response_model=JournalKunciSummaryResponse)
async def journals_summary(request: Request, search: Optional[str] = Query(None)):
    """Ringkasan kunci: {k}_count/_value (Σ debit BARIS) dengan predikat + pencarian SAMA dengan GET /api/journals?aksi=k.
    pill_tampil = urutan pill yang ditampilkan: tidak_seimbang HANYA bila > 0 (putusan MASTER P1), draf selalu."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        hari = await tanggal_dokumen(conn, ctx["tenant_id"])
        cari_sql, cari_params = _syarat_cari(search, 3)
        kolom = ",\n".join(f"COUNT(*) FILTER (WHERE {JD.sql_aksi(k, '$2')}) AS {k}_count, "
                           f"COALESCE(SUM(jb.d) FILTER (WHERE {JD.sql_aksi(k, '$2')}), 0) AS {k}_value" for k in JD.SEMUA_KUNCI)
        row = await conn.fetchrow(f"""
            SELECT COUNT(*) AS total, {kolom}
            FROM journal_entries je
            {JD.SQL_BARIS}
            WHERE je.tenant_id = $1 {"AND " + cari_sql if cari_sql else ""}""", ctx["tenant_id"], hari, *cari_params)
    data = {"total": row["total"]}
    for k in JD.SEMUA_KUNCI:
        data[f"{k}_count"] = row[f"{k}_count"]
        data[f"{k}_value"] = row[f"{k}_value"]
    data["pill_tampil"] = [k for k in JD.AKSI_JURNAL if k == "draf" or row[f"{k}_count"] > 0]
    return {"success": True, "data": data}


# =============================================================================
# GET JOURNAL DETAIL
# =============================================================================
@router.get("/export")
async def ekspor_journals(
    request: Request,
    format: str = Query("xlsx"),
    period_id: Optional[UUID] = Query(None),
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    status: Optional[str] = Query(None),
    source_type: Optional[str] = Query(None),
    account_id: Optional[UUID] = Query(None),
    search: Optional[str] = Query(None),
    sort_by: Optional[str] = Query(None),
    sort_order: Optional[str] = Query("desc"),
    aksi: Optional[str] = Query(None),
):
    """Ekspor xlsx/csv daftar jurnal; filter + loader SAMA dgn GET /api/journals (halaman digabung). Flag gelap ekspor_laporan_akuntansi_v1. Baca saja.
    Izin = salinan persis GET /api/journals (butir 6, GO MASTER 2 Des)."""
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
    f = dict(period_id=period_id, start_date=start_date, end_date=end_date, status=status, source_type=source_type, account_id=account_id,
             search=search, sort_by=sort_by, sort_order=sort_order, aksi=aksi, with_totals=True)
    hal = await list_journals(request, page=1, limit=100, **f)
    if hal.summary.total_count > ELP.MAKS_BARIS:
        raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {ELP.MAKS_BARIS} baris per ekspor; persempit periode."})
    items, n = list(hal.data), 2
    while hal.pagination["has_more"]:
        hal = await list_journals(request, page=n, limit=100, **f)
        items += hal.data
        n += 1
    kolom, baris, bawah = ELA.tabel_jurnal(items, hal.sum_debit, hal.sum_kredit, presisi)
    if format == "csv":
        isi, mt = ELP.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = ELP.bangun_xlsx("jurnal", kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=laporan-jurnal-{(end_date or hari).isoformat()}.{format}",
                                                           "X-Ekspor-Jumlah": str(len(baris))})


@router.get("/{journal_id}", response_model=JournalDetailResponse)
async def get_journal(request: Request, journal_id: UUID):
    """Get journal entry detail with lines."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            # Get journal header
            je_row = await conn.fetchrow(
                f"""
                SELECT je.*, fp.period_name, jb.d AS baris_debit, jb.k AS baris_kredit,
                       rb.journal_number AS nomor_pembalik, ro.journal_number AS nomor_asal, rb.reversal_reason AS alasan_pembalik,
                       (SELECT p.status FROM fiscal_periods p WHERE p.tenant_id = je.tenant_id
                         AND je.journal_date BETWEEN p.start_date AND p.end_date ORDER BY p.start_date DESC LIMIT 1) AS status_periode
                FROM journal_entries je
                LEFT JOIN fiscal_periods fp ON fp.id = je.period_id
                {JD.SQL_BARIS}
                {JD.SQL_TAUTAN}
                WHERE je.id = $1 AND je.tenant_id = $2
            """,
                journal_id,
                ctx["tenant_id"],
            )

            if not je_row:
                raise HTTPException(status_code=404, detail="Journal not found")

            # Get lines with account info
            lines = await conn.fetch(
                """
                SELECT jl.*, coa.account_code, coa.name as account_name
                FROM journal_lines jl
                JOIN chart_of_accounts coa ON coa.id = jl.account_id
                WHERE jl.journal_id = $1
                ORDER BY jl.line_number
            """,
                journal_id,
            )

            line_responses = [
                JournalLineResponse(
                    id=str(line["id"]),
                    line_number=line["line_number"],
                    account_id=str(line["account_id"]),
                    account_code=line["account_code"],
                    account_name=line["account_name"],
                    description=line.get("memo") or line.get("description", ""),
                    debit=line["debit"] or Decimal("0"),
                    credit=line["credit"] or Decimal("0"),
                )
                for line in lines
            ]

            asal = await JD.dokumen_asal(conn, ctx["tenant_id"], je_row["source_type"], je_row["source_id"])
            je_row = {**dict(je_row), "dokumen_asal": asal}

            return {
                "success": True,
                "data": JournalResponse(
                    id=str(je_row["id"]),
                    dokumen_asal=asal,
                    journal_number=je_row["journal_number"],
                    entry_date=je_row["journal_date"],
                    period_id=str(je_row["period_id"]) if je_row["period_id"] else None,
                    period_name=je_row["period_name"],
                    source_type=je_row["source_type"].lower()
                    if je_row["source_type"]
                    else "manual",
                    journal_type=je_row.get("journal_type") or "manual",
                    source_id=str(je_row["source_id"]) if je_row["source_id"] else None,
                    description=je_row["description"],
                    lines=line_responses,
                    total_debit=je_row["total_debit"] or Decimal("0"),
                    total_credit=je_row["total_credit"] or Decimal("0"),
                    is_balanced="tidak_seimbang" not in JD.aksi_semua(je_row),  # dulu header saja; kini baris vs header (Law 4)
                    status=je_row["status"].lower() if je_row["status"] else "draft",
                    reversal_of_id=str(je_row["reversal_of_id"])
                    if je_row["reversal_of_id"]
                    else None,
                    reversed_by_id=str(je_row["reversed_by_id"])
                    if je_row["reversed_by_id"]
                    else None,
                    created_by=str(je_row["created_by"])
                    if je_row["created_by"]
                    else None,
                    created_at=je_row["created_at"],
                    posted_at=je_row["updated_at"]
                    if je_row["status"] == "POSTED"
                    else None,
                    posted_by=None,
                    reversed_at=je_row.get("reversed_at") if je_row["reversed_by_id"] else None,
                    reversal_reason=je_row.get("alasan_pembalik") or je_row.get("reversal_reason"),
                    aksi_semua=JD.aksi_semua(je_row),
                    position_text=JD.position_text(je_row),
                    aksi_tersedia=JD.aksi_tersedia(je_row, je_row["status_periode"] in ("CLOSED", "LOCKED")),
                ),
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get journal")


@router.get("/{journal_id}/history")
async def get_journal_history(request: Request, journal_id: UUID, limit: int = Query(200, ge=1, le=500)):
    """Riwayat jurnal, bentuk SAMA dgn /sales-orders/{id}/history (services/jurnal_riwayat)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await JRW.riwayat(conn, ctx["tenant_id"], journal_id, limit)
    if data is None:
        raise HTTPException(status_code=404, detail="Jurnal tidak ditemukan.")
    return {"success": True, "data": data}


@router.get("/{journal_id}/documents")
async def get_journal_documents(request: Request, journal_id: UUID):
    """Bundel dokumen {anchor, default, groups}: jurnal ini + jurnal asal/pembaliknya."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        data = await JRW.dokumen(conn, ctx["tenant_id"], journal_id)
    if data is None:
        raise HTTPException(status_code=404, detail="Jurnal tidak ditemukan.")
    return {"success": True, "data": data}


@router.put("/{journal_id}", response_model=JournalDetailResponse)
async def update_draft_journal(request: Request, journal_id: UUID, body: CreateJournalRequest):
    """BUG-526: ubah jurnal MANUAL berstatus DRAFT (nomor tetap, tetap draf). Terposting → 409; koreksi lewat /reverse."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()
        async with pool.acquire() as conn:
            async with conn.transaction():
                await JDR.ubah(conn, ctx, journal_id, body)
        return await get_journal(request, journal_id)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Update draft journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyimpan jurnal.")


# =============================================================================
# CREATE JOURNAL
# =============================================================================
@router.post("", response_model=JournalDetailResponse, status_code=201)
async def create_journal(request: Request, body: CreateJournalRequest, response: Response = None):
    """Create a manual journal entry."""
    try:
        ctx = get_user_context(request)
        try:
            kunci_klien = kunci_idempotensi_klien(request)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        pool = await get_pool()

        async with pool.acquire() as conn:

            # Check period is open
            period = await conn.fetchrow(
                """
                SELECT id, status FROM fiscal_periods
                WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
                ORDER BY start_date DESC LIMIT 1
            """,
                ctx["tenant_id"],
                body.entry_date,
            )

            if period and period["status"] in ("CLOSED", "LOCKED"):
                raise HTTPException(
                    status_code=403,
                    detail=tg.periode_tertutup(None, period['status']),
                )

            # Check approval requirement
            settings_row = await conn.fetchrow(
                """
                SELECT journal_approval_required FROM accounting_settings
                WHERE tenant_id = $1
            """,
                ctx["tenant_id"],
            )

            needs_approval = settings_row and settings_row["journal_approval_required"]
            initial_status = (
                "DRAFT" if body.save_as_draft or needs_approval else "POSTED"
            )

            async with conn.transaction():
                # Law 13: Advisory lock on manual journal creation
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"MANUAL_CREATE:{ctx['tenant_id']}",
                )
                # Law 14 (Jurnal standar SO, 7 Nov): X-Idempotency-Key OPSIONAL (sekali per buka form). Lock di atas hanya
                # men-serialkan (tap 2x = 2 jurnal); kunci sama + isi sama = replay jurnal yang sama, isi beda = 409.
                kunci_penuh = sidik = lama = None
                if kunci_klien:
                    kunci_penuh = f"JOURNAL_CREATE:{ctx['user_id']}:{kunci_klien}"
                    sidik = hash_payload(body.model_dump(mode="json"))
                    try:
                        lama = await ambil_replay_klien(conn, ctx["tenant_id"], kunci_penuh, sidik)
                    except LookupError as e:
                        asli = (getattr(e, "respons", None) or {})
                        raise HTTPException(status_code=409, detail={
                            "code": "IDEMPOTENCY_KEY_REUSED",
                            "message": "Kunci idempotensi sudah dipakai untuk jurnal dengan isi berbeda. Muat ulang formulir.",
                            "journal_id": asli.get("id")})
                    if lama is not None and response is not None:
                        response.headers["X-Idempotent-Replay"] = "true"

                if lama is not None:
                    journal_id = UUID(str(lama["id"]))
                else:
                    journal_id = await _tulis_jurnal_manual(conn, ctx, body, period, initial_status)
                    if kunci_penuh:
                        await simpan_replay_klien(conn, ctx["tenant_id"], kunci_penuh, "JOURNAL_CREATE", sidik,
                                                  {"id": str(journal_id)}, result_id=journal_id)

        # Law 32: koneksi pertama DILEPAS dulu (get_journal mengambil koneksi pool sendiri; dulu 10 permintaan
        # jurnal bersamaan = pool 10 habis, semua menunggu koneksi kedua -> gateway beku, 28 Sep journey V323).
        return await get_journal(request, journal_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Create journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to create journal")


async def _tulis_jurnal_manual(conn, ctx: dict, body: CreateJournalRequest, period, initial_status: str) -> UUID:
    """Tulis jurnal MANUAL di transaksi pemanggil (sesudah lock): nomor -> pagar lapisan turunan -> DRAFT -> baris -> POSTED."""
    total_debit = sum(line.debit for line in body.lines)
    total_credit = sum(line.credit for line in body.lines)

    # Law 23: Generate journal number inside transaction
    journal_number = await get_next_journal_number(
        conn, ctx["tenant_id"], "JV", body.entry_date
    )

    # Law 31 Gate 4: Block derived-layer accounts in manual journal
    await validate_no_derived_layer_accounts(
        conn, ctx["tenant_id"], body.lines
    )

    # Law 20: Always INSERT as DRAFT first
    journal_id = await conn.fetchval(
        """
        INSERT INTO journal_entries (
            tenant_id, journal_number, journal_date, description,
            source_type, total_debit, total_credit, status,
            period_id, created_by, journal_type
        )
        VALUES ($1, $2, $3, $4, 'MANUAL', $5, $6, 'DRAFT', $7, $8, $9)
        RETURNING id
    """,
        ctx["tenant_id"],
        journal_number,
        body.entry_date,
        body.description,
        total_debit,
        total_credit,
        period["id"] if period else None,
        ctx["user_id"],
        body.journal_type or "manual",   # V543 PONTE-013: label saja; source_type tetap 'MANUAL'
    )

    # Create journal lines
    for i, line in enumerate(body.lines, 1):
        await conn.execute(
            """
            INSERT INTO journal_lines (
                journal_id, line_number, account_id, memo, debit, credit
            )
            VALUES ($1, $2, $3, $4, $5, $6)
        """,
            journal_id,
            i,
            UUID(line.account_id),
            line.description,
            line.debit,
            line.credit,
        )

    # Law 20: If intended status is POSTED, update after lines (triggers hash chain)
    if initial_status == "POSTED":
        # K2 kas-negatif: jurnal MANUAL yang mengkredit rekening KAS tak boleh membuatnya minus (koreksi = hitung fisik)
        await KT.tolak_kas_minus_baris(conn, ctx["tenant_id"], [(UUID(ln.account_id), ln.debit, ln.credit) for ln in body.lines])
        await conn.execute(
            "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1 AND tenant_id = $2",
            journal_id, ctx["tenant_id"],
        )
    return journal_id


# =============================================================================
# POST DRAFT JOURNAL
# =============================================================================
@router.post("/{journal_id}/post", response_model=JournalDetailResponse)
async def post_journal(request: Request, journal_id: UUID):
    """Post a draft journal entry."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            # Check journal exists and is draft
            journal = await conn.fetchrow(
                """
                SELECT id, status, journal_date, source_type FROM journal_entries
                WHERE id = $1 AND tenant_id = $2
            """,
                journal_id,
                ctx["tenant_id"],
            )

            if not journal:
                raise HTTPException(status_code=404, detail="Journal not found")

            if journal["status"] == "DRAFT" and journal["source_type"] == "MANUAL":
                # 5 Okt 2026: pagar yang sama dengan saat membuat -- draf lama (dibuat sebelum pagar ada) tak lolos
                # lewat posting. Diukur: 0 draf manual di semua tenant.
                class _L:
                    def __init__(self, aid):
                        self.account_id = str(aid)
                _baris = await conn.fetch("SELECT account_id FROM journal_lines WHERE journal_id = $1", journal_id)
                await validate_no_derived_layer_accounts(conn, ctx["tenant_id"], [_L(b["account_id"]) for b in _baris])

            if journal["status"] != "DRAFT":
                raise HTTPException(
                    status_code=409,
                    detail=f"Cannot post journal with status: {journal['status']}",
                )

            # Check period is open
            period = await conn.fetchrow(
                """
                SELECT id, status FROM fiscal_periods
                WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
            """,
                ctx["tenant_id"],
                journal["journal_date"],
            )

            if period and period["status"] in ("CLOSED", "LOCKED"):
                raise HTTPException(
                    status_code=403,
                    detail=tg.periode_tertutup(None, period['status']),
                )

            async with conn.transaction():
                # Law 13: Advisory lock on journal posting
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"MANUAL_POST:{str(journal_id)}",
                )
                # T2 (7 Nov): status diperiksa ULANG sesudah lock -- dua "Posting" bersamaan: yang kedua 409 berkata-kata
                kini = await conn.fetchval("SELECT status FROM journal_entries WHERE id = $1 AND tenant_id = $2 FOR UPDATE",
                                           journal_id, ctx["tenant_id"])
                if kini != "DRAFT":
                    raise HTTPException(status_code=409, detail="Jurnal sudah diposting.")
                await JD.tolak_timpang(conn, ctx["tenant_id"], journal_id)
                if journal["source_type"] == "MANUAL":  # K2 kas-negatif: sama dgn jalur buat-langsung-posting
                    await KT.tolak_kas_minus_baris(conn, ctx["tenant_id"], [tuple(b) for b in await conn.fetch(
                        "SELECT account_id, debit, credit FROM journal_lines WHERE journal_id = $1", journal_id)])

                # Post journal
                await conn.execute(
                    """
                    UPDATE journal_entries
                    SET status = 'POSTED', updated_at = NOW()
                    WHERE id = $1 AND tenant_id = $2
                """,
                    journal_id,
                    ctx["tenant_id"],
                )

        # Law 32: koneksi pertama DILEPAS dulu (get_journal mengambil koneksi pool sendiri; dulu 10 permintaan
        # jurnal bersamaan = pool 10 habis, semua menunggu koneksi kedua -> gateway beku, 28 Sep journey V323).
        return await get_journal(request, journal_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Post journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to post journal")


# =============================================================================
# REVERSE JOURNAL
# =============================================================================
REVERSAL_ALLOWLIST = JD.REVERSAL_ALLOWLIST  # dipindah ke services/jurnal_daftar (satu daftar untuk router + aksi_tersedia)


@router.post("/{journal_id}/reverse", response_model=JournalDetailResponse)
async def reverse_journal(
    request: Request, journal_id: UUID, body: ReverseJournalRequest
):
    """Create a reversal entry for a posted journal."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            # Check journal exists and is posted
            journal = await conn.fetchrow(
                """
                SELECT je.id, je.status, je.reversed_by_id, je.journal_number, je.description, je.source_type, je.source_id, je.reversal_of_id, je.journal_date,
                       rb.journal_number AS nomor_pembalik
                FROM journal_entries je
                LEFT JOIN journal_entries rb ON rb.id = je.reversed_by_id AND rb.tenant_id = je.tenant_id
                WHERE je.id = $1 AND je.tenant_id = $2
            """,
                journal_id,
                ctx["tenant_id"],
            )

            if not journal:
                raise HTTPException(status_code=404, detail="Journal not found")

            # SATU penentu dengan aksi_tersedia.balik (kalimat sama); sudah dibalik = 409, lainnya 400
            asal = await JD.dokumen_asal(conn, ctx["tenant_id"], journal["source_type"], journal["source_id"])
            alasan = JD.alasan_tak_bisa_balik({**dict(journal), "dokumen_asal": asal})
            if alasan:
                raise HTTPException(status_code=409 if journal["reversed_by_id"] else 400, detail=alasan)

            # Get original lines
            lines = await conn.fetch(
                """
                SELECT account_id, memo, debit, credit FROM journal_lines
                WHERE journal_id = $1 ORDER BY line_number
            """,
                journal_id,
            )

            # BUG-354 (putusan pemilik LANGSUNG 23 Nov): tanggal pembalik bawaan = TANGGAL JURNAL ASLI (pola Accurate); FE lama hanya kirim reason
            tgl_balik = body.reversal_date or journal["journal_date"]

            # Check reversal period is open
            period = await conn.fetchrow(
                """
                SELECT id, status, period_name FROM fiscal_periods
                WHERE tenant_id = $1 AND $2 BETWEEN start_date AND end_date
            """,
                ctx["tenant_id"],
                tgl_balik,
            )

            if period and period["status"] in ("CLOSED", "LOCKED"):
                raise HTTPException(
                    status_code=409,
                    detail=tg.periode_tertutup(period["period_name"], period["status"])
                    + (f" Jurnal pembalik bertanggal {tgl_balik.isoformat()} (tanggal jurnal asli); kirim reversal_date di periode yang terbuka bila perlu."
                       if body.reversal_date is None else ""),
                )

            # Gate 5: pagar lapisan-turunan yang ada di jalur PEMBUATAN (baris ~483) kini juga di jalur PEMBALIKAN —
            # sebuah pembalikan manual pun tak boleh baru menyentuh AR/PAYABLE/Persediaan/HPP.
            class _L:  # validate_no_derived_layer_accounts mengakses .account_id (str)
                def __init__(self, aid):
                    self.account_id = str(aid)
            await validate_no_derived_layer_accounts(conn, ctx["tenant_id"], [_L(ln["account_id"]) for ln in lines])

            total_debit = sum(line["credit"] for line in lines)  # Swap debit/credit
            total_credit = sum(line["debit"] for line in lines)

            async with conn.transaction():
                # Law 13: Advisory lock on journal reversal
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"MANUAL_REVERSE:{str(journal_id)}",
                )
                # T2 (7 Nov): diperiksa ULANG sesudah lock -- dua "Balik" bersamaan dulu menabrak idx_je_single_reversal (500)
                kini = await conn.fetchrow(
                    """SELECT je.status, je.journal_number, je.reversed_by_id, je.reversal_of_id, je.source_type, rb.journal_number AS nomor_pembalik
                       FROM journal_entries je LEFT JOIN journal_entries rb ON rb.id = je.reversed_by_id AND rb.tenant_id = je.tenant_id
                       WHERE je.id = $1 AND je.tenant_id = $2 FOR UPDATE OF je""", journal_id, ctx["tenant_id"])
                alasan = JD.alasan_tak_bisa_balik({**dict(kini), "dokumen_asal": asal})
                if alasan:
                    raise HTTPException(status_code=409 if kini["reversed_by_id"] else 400, detail=alasan)

                # Law 23: Generate journal number inside transaction
                reversal_number = await get_next_journal_number(
                    conn, ctx["tenant_id"], "JV", tgl_balik
                )

                # Law 20: Create reversal journal as DRAFT first
                reversal_id = await conn.fetchval(
                    """
                    INSERT INTO journal_entries (
                        tenant_id, journal_number, journal_date, description,
                        source_type, total_debit, total_credit, status,
                        period_id, reversal_of_id, reversal_reason, created_by
                    )
                    VALUES ($1, $2, $3, $4, 'MANUAL', $5, $6, 'DRAFT', $7, $8, $9, $10)
                    RETURNING id
                """,
                    ctx["tenant_id"],
                    reversal_number,
                    tgl_balik,
                    f"Pembalik {journal['journal_number']} — {body.reason}",  # teks Indonesia (tampil di mutasi Kas&Bank); pembalik lama tak diubah
                    total_debit,
                    total_credit,
                    period["id"] if period else None,
                    journal_id,
                    body.reason,
                    ctx["user_id"],
                )

                # Create reversed lines (swap debit/credit)
                for i, line in enumerate(lines, 1):
                    await conn.execute(
                        """
                        INSERT INTO journal_lines (journal_id, line_number, account_id, memo, debit, credit)
                        VALUES ($1, $2, $3, $4, $5, $6)
                    """,
                        reversal_id,
                        i,
                        line["account_id"],
                        line.get("memo", ""),
                        line["credit"],
                        line["debit"],
                    )  # Swapped

                # Law 20: DRAFT -> POSTED after lines (triggers hash chain)
                await conn.execute(
                    "UPDATE journal_entries SET status = 'POSTED' WHERE id = $1 AND tenant_id = $2",
                    reversal_id, ctx["tenant_id"],
                )

                # Link original to reversal
                await conn.execute(
                    """
                    UPDATE journal_entries
                    SET reversed_by_id = $3, reversed_at = NOW()
                    WHERE id = $1 AND tenant_id = $2
                """,
                    journal_id,
                    ctx["tenant_id"],
                    reversal_id,
                )

        # Law 32: koneksi pertama DILEPAS dulu (get_journal mengambil koneksi pool sendiri; dulu 10 permintaan
        # jurnal bersamaan = pool 10 habis, semua menunggu koneksi kedua -> gateway beku, 28 Sep journey V323).
        return await get_journal(request, reversal_id)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Reverse journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to reverse journal")


# =============================================================================
# DELETE DRAFT JOURNAL
# =============================================================================
@router.delete("/{journal_id}", response_model=dict)
async def delete_journal(request: Request, journal_id: UUID):
    """Delete a draft journal entry."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            # Check journal exists and is draft
            journal = await conn.fetchrow(
                """
                SELECT id, status FROM journal_entries
                WHERE id = $1 AND tenant_id = $2
            """,
                journal_id,
                ctx["tenant_id"],
            )

            if not journal:
                raise HTTPException(status_code=404, detail="Journal not found")

            if journal["status"] != "DRAFT":
                raise HTTPException(
                    status_code=409, detail="Only draft journals can be deleted"
                )

            # Delete lines first, then header
            async with conn.transaction():
                await conn.execute(
                    "DELETE FROM journal_lines WHERE journal_id = $1", journal_id
                )
                await conn.execute(
                    """
                    DELETE FROM journal_entries WHERE id = $1 AND tenant_id = $2
                """,
                    journal_id,
                    ctx["tenant_id"],
                )

            return {"success": True, "message": "Journal deleted"}

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Delete journal error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to delete journal")


# =============================================================================
# GET JOURNALS BY ACCOUNT
# =============================================================================
@router.get("/by-account/{account_id}", response_model=JournalListResponse)
async def get_journals_by_account(
    request: Request,
    account_id: UUID,
    start_date: Optional[date] = Query(None),
    end_date: Optional[date] = Query(None),
    page: int = Query(1, ge=1),
    limit: int = Query(20, ge=1, le=100),
):
    """Get all journals containing a specific account."""
    # Reuse list_journals with account_id filter
    return await list_journals(
        request=request,
        account_id=account_id,
        start_date=start_date,
        end_date=end_date,
        page=page,
        limit=limit,
    )


# =============================================================================
# GET JOURNAL BY SOURCE
# =============================================================================
@router.get("/by-source/{source_type}/{source_id}", response_model=JournalDetailResponse)
async def get_journal_by_source(
    request: Request,
    source_type: str,
    source_id: UUID,
):
    """Get journal entry for a specific source document."""
    try:
        ctx = get_user_context(request)
        pool = await get_pool()

        async with pool.acquire() as conn:

            journal = await conn.fetchrow(
                """
                SELECT id FROM journal_entries
                WHERE tenant_id = $1 AND source_type = $2 AND source_id = $3
                ORDER BY created_at DESC LIMIT 1
            """,
                ctx["tenant_id"],
                source_type.upper(),
                source_id,
            )

            if not journal:
                return {"success": True, "data": None}

        # Law 32: koneksi pertama DILEPAS dulu (get_journal mengambil koneksi pool sendiri; dulu 10 permintaan
        # jurnal bersamaan = pool 10 habis, semua menunggu koneksi kedua -> gateway beku, 28 Sep journey V323).
        return await get_journal(request, journal["id"])

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get journal by source error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to get journal")


# =============================================================================
# RECLASSIFY_BILL_INVENTORY (S14/S1) — reklas debit Persediaan (1-10600) yang
# SALAH dari BILL non-inventori (dual-ledger putus: tak ada inventory_ledger) ke
# HPP. JALUR TERPISAH dari Jurnal Manual: Law 31 Gate 4
# (validate_no_derived_layer_accounts) SENGAJA tidak berlaku di sini karena
# server sendiri yang menghitung nominal dari jurnal BILL (bukan input klien),
# hanya membalik debit Persediaan yang mispost, dan idempoten. Law 20 DRAFT->
# POSTED, Law 13 advisory lock, Law 2 (jurnal baru, nol edit). Audited.
# =============================================================================
from pydantic import BaseModel as _RBIBaseModel

RECLASSIFY_BILL_INVENTORY_SOURCE = "RECLASSIFY_BILL_INVENTORY"


class ReclassifyBillInventoryRequest(_RBIBaseModel):
    target_account_code: str = "5-10100"
    reason: str = ""
    ticket: str = ""
    bill_ids: Optional[list] = None
    dry_run: bool = False


async def reclassify_bill_inventory(
    conn, tenant_id: str, user_id, target_account_code: str = "5-10100",
    reason: str = "", ticket: str = "", bill_ids=None, dry_run: bool = False,
    entry_date=None,
):
    """Server-computed, idempotent reclass of mis-posted Persediaan bill debits."""
    entry_date = entry_date or await tanggal_dokumen(conn, tenant_id)  # t10-tanggal-bisnis
    async with conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext($1))",
            f"{RECLASSIFY_BILL_INVENTORY_SOURCE}:{tenant_id}",
        )
        already = await conn.fetchval(
            "SELECT COUNT(*) FROM journal_entries WHERE tenant_id=$1 "
            "AND source_type=$2 AND status='POSTED' AND reversed_by_id IS NULL",
            tenant_id, RECLASSIFY_BILL_INVENTORY_SOURCE,
        )
        if already and already > 0 and not dry_run:
            return {"status": "already_reclassified", "posted": 0, "amount": 0}
        src = await conn.fetchrow(
            "SELECT id FROM chart_of_accounts WHERE tenant_id=$1 AND account_code='1-10600'",
            tenant_id)
        tgt = await conn.fetchrow(
            "SELECT id FROM chart_of_accounts WHERE tenant_id=$1 AND account_code=$2",
            tenant_id, target_account_code)
        if not src or not tgt:
            raise ValueError(f"Akun tak ditemukan (1-10600 / {target_account_code})")
        params = [tenant_id, src["id"]]
        bill_filter = ""
        if bill_ids:
            params.append(bill_ids)
            bill_filter = f" AND je.source_id::uuid = ANY(${len(params)}::uuid[])"
        rows = await conn.fetch(
            f"""
            SELECT je.source_id::uuid AS bill_id, b.invoice_number, SUM(jl.debit) AS amt
            FROM journal_lines jl
            JOIN journal_entries je ON je.id = jl.journal_id
            JOIN bills b ON b.id = je.source_id::uuid
            WHERE je.tenant_id = $1 AND je.status='POSTED' AND je.reversed_by_id IS NULL
              AND je.source_type='BILL' AND jl.account_id = $2 AND jl.debit > 0
              AND NOT EXISTS (
                  SELECT 1 FROM inventory_ledger il
                  WHERE il.tenant_id = je.tenant_id AND il.source_id = je.source_id
              ){bill_filter}
            GROUP BY je.source_id, b.invoice_number
            ORDER BY b.invoice_number
            """,
            *params,
        )
        total = sum((r["amt"] for r in rows), Decimal("0"))
        bills = [{"bill_id": str(r["bill_id"]), "invoice_number": r["invoice_number"],
                  "amount": float(r["amt"])} for r in rows]
        if total <= 0:
            return {"status": "nothing_to_reclassify", "posted": 0, "amount": 0, "bills": []}
        if dry_run:
            return {"status": "dry_run", "amount": float(total), "bill_count": len(bills),
                    "bills": bills, "already_reclassified": bool(already)}
        period = await conn.fetchrow(
            "SELECT id, status FROM fiscal_periods WHERE tenant_id=$1 "
            "AND $2 BETWEEN start_date AND end_date ORDER BY start_date DESC LIMIT 1",
            tenant_id, entry_date)
        if period and period["status"] in ("CLOSED", "LOCKED"):
            raise ValueError(tg.periode_tertutup(None, period["status"]))  # PERIODE-TEKS
        jnum = await get_next_journal_number(conn, tenant_id, "JV", entry_date)
        desc = (f"Reklasifikasi Persediaan 1-10600 -> {target_account_code} untuk "
                f"{len(bills)} bill non-inventori (dual-ledger putus). {ticket}. {reason}").strip()
        journal_id = await conn.fetchval(
            """
            INSERT INTO journal_entries (
                tenant_id, journal_number, journal_date, description,
                source_type, total_debit, total_credit, status, period_id, created_by
            ) VALUES ($1,$2,$3,$4,$5,$6,$6,'DRAFT',$7,$8) RETURNING id
            """,
            tenant_id, jnum, entry_date, desc, RECLASSIFY_BILL_INVENTORY_SOURCE,
            total, period["id"] if period else None, str(user_id) if user_id else None,
        )
        ln = 0
        for r in rows:
            ln += 1
            await conn.execute(
                "INSERT INTO journal_lines (journal_id,line_number,account_id,memo,debit,credit)"
                " VALUES ($1,$2,$3,$4,$5,0)",
                journal_id, ln, tgt["id"],
                f"Reklas {r['invoice_number']} Persediaan->{target_account_code}", r["amt"])
            ln += 1
            await conn.execute(
                "INSERT INTO journal_lines (journal_id,line_number,account_id,memo,debit,credit)"
                " VALUES ($1,$2,$3,$4,0,$5)",
                journal_id, ln, src["id"],
                f"Reklas {r['invoice_number']} keluar Persediaan", r["amt"])
        await conn.execute("UPDATE journal_entries SET status='POSTED' WHERE id=$1 AND tenant_id=$2", journal_id, tenant_id)
        return {"status": "posted", "posted": float(total), "amount": float(total),
                "journal_number": jnum, "journal_id": str(journal_id),
                "bill_count": len(bills), "bills": bills}


@router.post("/reclassify-bill-inventory", response_model=dict)
async def reclassify_bill_inventory_endpoint(
    request: Request, body: ReclassifyBillInventoryRequest
):
    """OWNER-only. Reklas debit Persediaan salah (BILL non-inventori) -> HPP."""
    ctx = get_user_context(request)
    user = request.state.user
    from ..services.policy_engine_client import get_policy_engine
    pol = get_policy_engine()
    uctx = await pol.get_user_context(
        user_id=str(ctx["user_id"]), tenant_id=ctx["tenant_id"],
        subscription_role=user.get("role", "USER"),
    )
    if getattr(uctx, "business_role_code", None) != "OWNER":
        raise HTTPException(status_code=403, detail="Hanya OWNER yang boleh reklasifikasi.")
    pool = await get_pool()
    async with pool.acquire() as conn:
        try:
            res = await reclassify_bill_inventory(
                conn, ctx["tenant_id"], ctx["user_id"], body.target_account_code,
                body.reason, body.ticket, body.bill_ids, body.dry_run)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    return {"success": True, "data": res}

# =============================================================================
# RECLASS-COGS-CLASS (30 Okt 2026; aturan + koreksi riwayat disetujui LANGSUNG pemilik) -- kembar reclassify-bill-inventory: reklas
# KELAS beban pembelian (COGS_SALES <-> COGS_SERVICE) dgn calon DITURUNKAN server (services/reklas_kelas_beban: penentu
# tagihan_aksi.hitung_debit vs posisi jurnal efektif). Jalur terpisah dari Jurnal Manual karena pagar_akun_modul menolak HPP; nominal
# BUKAN input klien. dry_run = pratinjau baris persis; idempoten (409 SUDAH_DIREKLAS). Pembalik = rute INI dgn reverse_journal_id
# (/journals/{id}/reverse menolak akun HPP -- pagar Gate 5 -- jadi jalur umum tak bisa membaliknya; yang dibalik di sini hanya jurnal berpenanda).
# =============================================================================
class ReclassifyBillCogsClassRequest(_RBIBaseModel):
    dry_run: bool = True
    reason: str = ""
    reverse_journal_id: Optional[str] = None   # isi -> balik jurnal reklas berpenanda itu (dry_run diabaikan)


@router.post("/reclassify-bill-cogs-class", response_model=dict)
async def reclassify_bill_cogs_class_endpoint(request: Request, body: ReclassifyBillCogsClassRequest):
    """OWNER-only (sama dgn reclassify-bill-inventory). Bawaan dry_run=True: tulis hanya bila klien mengirim dry_run=false."""
    from ..services import reklas_kelas_beban as RKB
    from ..services.policy_engine_client import get_policy_engine
    ctx = get_user_context(request)
    uctx = await get_policy_engine().get_user_context(
        user_id=str(ctx["user_id"]), tenant_id=ctx["tenant_id"], subscription_role=request.state.user.get("role", "USER"))
    if getattr(uctx, "business_role_code", None) != "OWNER":
        raise HTTPException(status_code=403, detail="Hanya OWNER yang boleh reklasifikasi.")
    pool = await get_pool()
    async with pool.acquire() as conn:
        if body.reverse_journal_id:
            res = await RKB.balik(conn, ctx["tenant_id"], ctx["user_id"], body.reverse_journal_id, body.reason)
        else:
            res = await RKB.jalankan(conn, ctx["tenant_id"], ctx["user_id"], dry_run=body.dry_run, alasan=body.reason)
    return {"success": True, "data": res}

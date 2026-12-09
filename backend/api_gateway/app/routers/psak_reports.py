"""
PSAK Financial Statements API — Journal-Derived (Law 1).
Generates Balance Sheet, Income Statement, Cash Flow + auto-validation.

Gelombang 4 L1 (10 Nov 2026): pool bersama (Law 32; dulu asyncpg.connect per permintaan) + transaksi READ ONLY; SET LOCAL f-string
DIBUANG (dulu di luar transaksi = tak berefek; tiap kueri report_engine menyaring tenant_id eksplisit, Law 24); 500 tanpa str(e) (dulu
membocorkan galat internal); tiap laporan + baris[] tampil server dengan nilai_tampil dari SATU pemformat teks_galat.angka_laporan
(presisi tenant: services/uang_presisi).
"""
from io import BytesIO
from fastapi import APIRouter, HTTPException, Request, Query
from fastapi.responses import StreamingResponse
from datetime import datetime
import logging
import asyncpg

from ..services.pdf_service import get_pdf_service

logger = logging.getLogger(__name__)
router = APIRouter(tags=["psak-reports"])


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def _tampil(laporan: dict, presisi: int, jenis: str = None) -> dict:
    """nilai_tampil per baris (SATU pemformat; gaya teks_galat.GAYA_ANGKA_LAPORAN diputus belakangan). jenis (laba_rugi|neraca|arus_kas) ->
    SATU footing: baris akun dibulatkan, total = Σ tampil (laporan-fix-2 (b), pola Accurate)."""
    from ..services import teks_galat as tg
    if jenis:
        from ..services.report_engine.footing import footing
        footing(jenis, laporan.get("baris", []), presisi)
    for b in laporan.get("baris", []):
        b["nilai_tampil"] = None if b["nilai"] is None else tg.angka_laporan(b["nilai"], presisi)
    return laporan


def get_user_context(request: Request) -> dict:
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    user = request.state.user
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
    return {"tenant_id": tenant_id}


@router.get("/financial-statements")
async def get_financial_statements(
    request: Request,
    as_of: str = Query(..., description="Tanggal neraca, format YYYY-MM-DD"),
    period_start: str = Query(None, description="Awal periode P&L, default 1 Jan tahun as_of"),
    basis: str = Query("accrual", description="Accounting basis: accrual or cash"),
):
    """
    Generate 3 PSAK financial statements + auto-validation.
    All amounts derive from journal_lines (Law 1).

    Returns:
      - balance_sheet: Neraca per as_of
      - income_statement: Laba Rugi period_start..as_of
      - cash_flow: Arus Kas period_start..as_of (direct method)
      - validation_errors: [] if all 4 checks pass
    """
    from ..services.report_engine.balance_sheet import generate_balance_sheet
    from ..services.report_engine.income_statement import generate_income_statement
    from ..services.report_engine.cash_flow import generate_cash_flow
    from ..services.report_engine.validation import validate_reports

    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]

    if not period_start:
        period_start = as_of[:4] + "-01-01"

    from ..services.uang_presisi import presisi_tenant
    try:
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True):
            bs = await generate_balance_sheet(conn, tenant_id, as_of, period_start, basis=basis)
            pl = await generate_income_statement(conn, tenant_id, period_start, as_of, basis=basis)
            cf = await generate_cash_flow(conn, tenant_id, period_start, as_of)
            errors = await validate_reports(bs, pl, cf)
            presisi = await presisi_tenant(conn, tenant_id)

        return {
            "balance_sheet": _tampil(bs, presisi, "neraca"),
            "income_statement": _tampil(pl, presisi, "laba_rugi"),
            "cash_flow": _tampil(cf, presisi, "arus_kas"),
            "validation_errors": errors,
            "generated_at": datetime.utcnow().isoformat(),
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Financial statements error: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal menyusun laporan keuangan.")


@router.get("/financial-statements/compare")
async def bandingkan_financial_statements(
    request: Request,
    as_of: str = Query(..., description="Tanggal akhir periode kini, YYYY-MM-DD"),
    bandingkan: str = Query("tahun_lalu", description="bulan_lalu | tahun_lalu"),
    period_start: str = Query(None, description="Awal periode kini (tahun_lalu; default 1 Jan = YTD)"),
    basis: str = Query("accrual", description="accrual | cash"),
):
    """Laporan PSAK periode kini vs pembanding (flag gelap laporan_pembanding_v1). Loader SAMA dgn GET /financial-statements. Baca saja."""
    from ..services.galat_berkode import GalatBerkode
    from ..services.report_engine import pembanding as PB
    from ..services.report_engine import baris as B
    from ..services.uang_presisi import presisi_tenant
    from ..services import teks_galat as tg
    if bandingkan not in PB.JENIS_BANDING:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "bandingkan: bulan_lalu atau tahun_lalu.", "field": "bandingkan"})
    try:
        (mk, ak), (mb, ab) = PB.rentang(bandingkan, as_of, period_start)
    except ValueError:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "Tanggal tidak sah.", "field": "as_of"})
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", ctx["tenant_id"], PB.FLAG):
            raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Laporan pembanding belum diaktifkan untuk usaha ini.")
        presisi = await presisi_tenant(conn, ctx["tenant_id"])
    kini = await get_financial_statements(request, as_of=ak, period_start=mk, basis=basis)
    lalu = await get_financial_statements(request, as_of=ab, period_start=mb, basis=basis)
    fmt = lambda x: tg.angka_laporan(x, presisi)
    laporan = {}
    for k in ("balance_sheet", "income_statement", "cash_flow"):
        laporan[k] = {kk: v for kk, v in kini[k].items() if kk != "baris"}
        laporan[k]["baris"] = PB.gabung(kini[k].get("baris", []), lalu[k].get("baris", []), fmt)
    return {
        "bandingkan": bandingkan,
        "periode_kini": {"mulai": mk, "akhir": ak, "label": B.periode_rentang(mk, ak)},
        "periode_pembanding": {"mulai": mb, "akhir": ab, "label": B.periode_rentang(mb, ab)},
        "laporan": laporan,
        "validation_errors": {"kini": kini["validation_errors"], "pembanding": lalu["validation_errors"]},
        "generated_at": datetime.utcnow().isoformat(),
    }


@router.get("/financial-statements/export")
async def ekspor_financial_statements(
    request: Request,
    report: str = Query(..., description="laba_rugi | neraca | arus_kas"),
    as_of: str = Query(..., description="Tanggal neraca / akhir periode, YYYY-MM-DD"),
    period_start: str = Query(None, description="Awal periode (default 1 Jan tahun as_of)"),
    basis: str = Query("accrual", description="accrual | cash"),
    format: str = Query("xlsx"),
):
    """Ekspor xlsx/csv SATU laporan PSAK; loader = GET /financial-statements (berkas == layar). Flag gelap ekspor_laporan_akuntansi_v1. Baca saja."""
    from fastapi.responses import Response
    from ..services import ekspor_laporan_akuntansi as ELA
    from ..services import ekspor_laporan_persediaan as ELP
    from ..services.galat_berkode import GalatBerkode
    if report not in ELA.JENIS_PSAK:
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "report: laba_rugi, neraca, atau arus_kas.", "field": "report"})
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)", ctx["tenant_id"], ELA.FLAG):
            raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Ekspor laporan akuntansi belum diaktifkan untuk usaha ini.")
    semua = await get_financial_statements(request, as_of=as_of, period_start=period_start, basis=basis)
    kunci, nama = ELA.JENIS_PSAK[report]
    kolom, baris, bawah = ELA.tabel_psak(semua[kunci])
    if format == "csv":
        isi, mt = ELP.bangun_csv(kolom, baris, bawah), "text/csv; charset=utf-8"
    else:
        isi, mt = ELP.bangun_xlsx(nama, kolom, baris, bawah), "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    return Response(content=isi, media_type=mt, headers={"Content-Disposition": f"attachment; filename=laporan-{nama}-{as_of[:10]}.{format}",
                                                           "X-Ekspor-Jumlah": str(len(baris))})


@router.get("/financial-statements/pdf")
async def get_financial_statements_pdf(
    request: Request,
    report: str = Query(..., description="Report type: laba_rugi, neraca, arus_kas"),
    as_of: str = Query(..., description="Balance sheet date / period end (YYYY-MM-DD)"),
    period_start: str = Query(None, description="Period start (YYYY-MM-DD)"),
    company_name: str = Query(None, description="Company name for PDF header"),
    basis: str = Query("accrual", description="Accounting basis: accrual or cash"),
):
    """
    Generate PDF for a single PSAK financial statement.
    Uses WeasyPrint + HTML templates. All amounts from journal_lines (Law 1).
    """
    from ..services.report_engine.balance_sheet import generate_balance_sheet
    from ..services.report_engine.income_statement import generate_income_statement
    from ..services.report_engine.cash_flow import generate_cash_flow

    ctx = get_user_context(request)
    tenant_id = ctx["tenant_id"]

    if not period_start:
        period_start = as_of[:4] + "-01-01"

    if report not in ("laba_rugi", "neraca", "arus_kas"):
        raise HTTPException(status_code=400, detail=f"Unknown report type: {report}")
    try:
        from ..utils.content_disposition import pdf_content_disposition, sanitize_filename
        pool = await get_pool()
        async with pool.acquire() as conn, conn.transaction(readonly=True):
            # Nama perusahaan di laporan resmi SELALU dari Tenant.display_name saat render;
            # param query `company_name` DIABAIKAN — nama resmi tak boleh diubah lewat URL.
            _dn = await conn.fetchval('SELECT display_name FROM "Tenant" WHERE id = $1', tenant_id)
            if report == "laba_rugi":
                data = await generate_income_statement(conn, tenant_id, period_start, as_of, basis=basis)
            elif report == "neraca":
                data = await generate_balance_sheet(conn, tenant_id, as_of, period_start, basis=basis)
            else:
                data = await generate_cash_flow(conn, tenant_id, period_start, as_of)
        company_name = _dn or tenant_id.replace("-", " ").title()
        pdf_service = get_pdf_service()  # render DI LUAR koneksi (tak menahan koneksi pool selama WeasyPrint)
        basis_label = "Akrual" if basis == "accrual" else "Kas"
        if report == "laba_rugi":
            pdf_bytes = pdf_service.generate_income_statement_pdf(data, company_name, basis=basis_label)
            report_base = sanitize_filename(f"Laba-Rugi_{company_name}_{period_start}-{as_of}")
        elif report == "neraca":
            pdf_bytes = pdf_service.generate_balance_sheet_pdf(data, company_name, basis=basis_label)
            report_base = sanitize_filename(f"Posisi-Keuangan_{company_name}_{as_of}")
        else:
            pdf_bytes = pdf_service.generate_cash_flow_pdf(data, company_name, basis="Kas")
            report_base = sanitize_filename(f"Arus-Kas_{company_name}_{period_start}-{as_of}")

        return StreamingResponse(
            BytesIO(pdf_bytes),
            media_type="application/pdf",
            headers={"Content-Disposition": pdf_content_disposition(report_base)},
        )
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"PDF generation error for {report}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Gagal membuat PDF laporan.")

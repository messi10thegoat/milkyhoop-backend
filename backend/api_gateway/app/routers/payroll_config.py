"""
Payroll Config Router — BPJS rates + Monthly Recap
"""

from fastapi import APIRouter, HTTPException, Request, Query
from datetime import date as date_type
from typing import Optional
from uuid import UUID
import logging
import asyncpg

from ..schemas.payroll import UpdateBpjsConfigRequest

logger = logging.getLogger(__name__)
router = APIRouter()


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    user = request.state.user
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
    return {"tenant_id": tenant_id, "user_id": user.get("user_id")}


@router.get("")
@router.get("/")
async def get_payroll_config(request: Request):
    """Get combined payroll configuration (BPJS + general settings)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        rows = await conn.fetch(
            """SELECT DISTINCT ON (component) *
               FROM bpjs_config WHERE tenant_id = $1 AND is_active = true
               ORDER BY component, effective_date DESC""",
            ctx["tenant_id"],
        )
        return {"success": True, "data": {"bpjs": [dict(r) for r in rows]}}


@router.get("/bpjs")
async def get_bpjs_config(request: Request):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        rows = await conn.fetch(
            """SELECT DISTINCT ON (component) *
               FROM bpjs_config WHERE tenant_id = $1 AND is_active = true
               ORDER BY component, effective_date DESC""",
            ctx["tenant_id"],
        )
        return {"success": True, "data": [dict(r) for r in rows]}


@router.put("/bpjs")
async def update_bpjs_config(request: Request, body: UpdateBpjsConfigRequest):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        from ..services import payroll_validasi as VAL  # BG-5 (flag gaji_validasi_v1): skema + tolak tanggal efektif mundur
        if await VAL.aktif(conn, ctx["tenant_id"]):
            await VAL.validasi_bpjs(conn, ctx["tenant_id"], body.configs)
        async with conn.transaction():
            for cfg in body.configs:
                await conn.execute(
                    """INSERT INTO bpjs_config
                       (tenant_id, component, employer_rate, employee_rate, ceiling_amount, effective_date)
                       VALUES ($1, $2, $3, $4, $5, $6)
                       ON CONFLICT (tenant_id, component, effective_date)
                       DO UPDATE SET employer_rate = $3, employee_rate = $4, ceiling_amount = $5""",
                    ctx["tenant_id"],
                    cfg["component"],
                    cfg["employer_rate"],
                    cfg["employee_rate"],
                    cfg.get("ceiling_amount"),
                    date_type.fromisoformat(cfg["effective_date"])
                    if isinstance(cfg["effective_date"], str)
                    else cfg["effective_date"],
                )
        return {"success": True, "message": "Pengaturan BPJS tersimpan"}


async def _run_bulan(conn, ctx, year: int, month: int):
    """Run TERBIT bulan itu + saringan grup gaji pemanggil -> (runs, params, potongan_sql)."""
    from ..services import payroll_rekap_bulanan as RB
    from ..services.pay_group_access import accessible_pay_group_filter
    runs = await conn.fetch(RB.SQL_RUN, ctx["tenant_id"], year, month)
    if not runs:
        return [], [], ""
    isall, acc = await accessible_pay_group_filter(conn, ctx["tenant_id"], ctx["user_id"])
    params = [ctx["tenant_id"], [r["id"] for r in runs]]
    if isall:
        return runs, params, ""
    return runs, params + [acc or []], RB.SARING


@router.get("/reports/monthly-recap")
async def monthly_recap(
    request: Request,
    year: int = Query(...),
    month: int = Query(..., ge=1, le=12),
):
    from ..services import payroll_rekap_bulanan as RB
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        runs, params, saring = await _run_bulan(conn, ctx, year, month)
        if not runs:
            return {
                "success": True,
                "data": None,
                "message": "Belum ada penggajian terbit pada periode ini.",
            }
        employees = await conn.fetch(RB.SQL_KARYAWAN.format(saring=saring), *params)
        totals = dict(await conn.fetchrow(RB.SQL_TOTAL.format(saring=saring), *params))
        jumlah = totals.pop("jumlah_karyawan")
        return {
            "success": True,
            "data": {
                "payroll_number": ", ".join(r["payroll_number"] for r in runs),
                "payroll_numbers": [r["payroll_number"] for r in runs],
                "period": f"{year}-{month:02d}",
                # satu run: angka run apa adanya (perilaku lama); lebih dari satu: karyawan unik
                "employee_count": runs[0]["employee_count"] if len(runs) == 1 else jumlah,
                "employees": [dict(e) for e in employees],
                "totals": totals,
            },
        }


async def _rincian(request: Request, year: int, month: int) -> dict:
    from ..services import payroll_rekap_bulanan as RB
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if await conn.fetchval(RB.SQL_FLAG, ctx["tenant_id"], RB.FLAG_RINCIAN) is not True:
            raise HTTPException(status_code=404, detail="Tidak ditemukan.")
        runs, params, saring = await _run_bulan(conn, ctx, year, month)
        rows = await conn.fetch(RB.SQL_KOMPONEN.format(saring=saring), *params) if runs else []
    return {**RB.susun_rincian(rows, year, month), "payroll_numbers": [r["payroll_number"] for r in runs]}


@router.get("/reports/rincian-bulanan")
async def rincian_bulanan(request: Request, year: int = Query(..., ge=2000, le=2100), month: int = Query(..., ge=1, le=12)):
    """Rincian gaji per komponen (flag gelap gaji_rincian_v1)."""
    return {"success": True, "data": await _rincian(request, year, month)}


@router.get("/reports/rincian-bulanan/export")
async def rincian_bulanan_export(request: Request, year: int = Query(..., ge=2000, le=2100), month: int = Query(..., ge=1, le=12),
                                 format: str = Query("xlsx")):
    from ..services import ekspor_kasbank as EK
    from ..services import payroll_rekap_bulanan as RB
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    lap = await _rincian(request, year, month)
    kolom, baris, bawah = RB.tabel_rincian(lap)
    return EK.respons_ekspor(format, "rincian-gaji", f"rincian-gaji-{lap['periode']}", kolom, baris, bawah)


@router.get("/reports/rekap-tahunan")
async def rekap_tahunan(request: Request, year: int = Query(..., ge=2000, le=2100), employee_id: Optional[UUID] = Query(None)):
    """BG-8: rekap tahunan per karyawan dari run TERBIT (pendapatan, potongan, PPh21, BPJS, bersih) + total, *_text."""
    from ..services import payroll_laporan_tahunan as LT
    from ..services.pay_group_access import accessible_pay_group_filter, employee_in_scope
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        params = [ctx["tenant_id"], year]
        saring = ""
        isall, acc = await accessible_pay_group_filter(conn, ctx["tenant_id"], ctx["user_id"])
        if employee_id is not None:      # per karyawan: pagar by-id (404 sama dengan tak ada)
            if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
                raise HTTPException(status_code=404, detail="Karyawan tidak ditemukan")
            params.append(employee_id)
            saring = LT.SARING_PEGAWAI.format(n=len(params))
        if not isall:
            params.append(acc or [])
            saring += f" AND e.pay_group_id = ANY(${len(params)}::uuid[])"
        rows = await conn.fetch(LT.SQL_REKAP.format(saring=saring), *params)
        return {"success": True, "data": LT.susun_rekap(rows, year)}


@router.get("/reports/pembayaran-gaji")
async def pembayaran_gaji(request: Request, date_from: Optional[date_type] = Query(None), date_to: Optional[date_type] = Query(None),
                          limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    """BG-8: daftar pembayaran gaji TERBIT lintas run + total (semua dalam filter). Non OWNER/ADMIN: hanya run yang seluruh karyawannya dalam cakupan."""
    from ..services import payroll_laporan_tahunan as LT
    from ..services.pay_group_access import accessible_pay_group_filter
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        isall, acc = await accessible_pay_group_filter(conn, ctx["tenant_id"], ctx["user_id"])
        p = [ctx["tenant_id"], date_from, date_to]
        pt = list(p)
        saring_t = ""
        if not isall:
            saring_t = LT.SARING_RUN.replace("$6", "$4")
            pt.append(acc or [])
        pl = p + [limit, offset] + ([acc or []] if not isall else [])
        rows = await conn.fetch(LT.SQL_PEMBAYARAN.format(saring="" if isall else LT.SARING_RUN), *pl)
        tot = await conn.fetchrow(LT.SQL_PEMBAYARAN_TOTAL.format(saring=saring_t), *pt)
        return {"success": True, **LT.susun_pembayaran(rows, tot["jumlah"], tot["total"], limit, offset)}


async def _wajib_ekspor_laporan(request: Request, format: str) -> None:
    from ..services import payroll_laporan_ekspor as LE
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if (await conn.fetchval(LE.SQL_FLAG, ctx["tenant_id"], LE.FLAG)) is not True:
            raise HTTPException(status_code=404, detail="Tidak ditemukan.")


@router.get("/reports/rekap-tahunan/export")
async def rekap_tahunan_export(request: Request, year: int = Query(..., ge=2000, le=2100), employee_id: Optional[UUID] = Query(None),
                               format: str = Query("xlsx")):
    from ..services import ekspor_kasbank as EK
    from ..services import payroll_laporan_ekspor as LE
    await _wajib_ekspor_laporan(request, format)
    lap = (await rekap_tahunan(request, year=year, employee_id=employee_id))["data"]
    kolom, baris, bawah = LE.tabel_rekap(lap)
    return EK.respons_ekspor(format, "rekap-gaji", f"rekap-gaji-{year}", kolom, baris, bawah)


@router.get("/reports/pembayaran-gaji/export")
async def pembayaran_gaji_export(request: Request, date_from: Optional[date_type] = Query(None), date_to: Optional[date_type] = Query(None),
                                 format: str = Query("xlsx")):
    from ..services import ekspor_kasbank as EK
    from ..services import payroll_laporan_ekspor as LE
    await _wajib_ekspor_laporan(request, format)
    data, offset = [], 0
    while True:
        h = await pembayaran_gaji(request, date_from=date_from, date_to=date_to, limit=200, offset=offset)
        if h["jumlah"] > EK.MAKS_BARIS:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {EK.MAKS_BARIS} baris per ekspor; persempit periode."})
        data += h["data"]
        offset += 200
        if offset >= h["jumlah"] or not h["data"]:
            break
    kolom, baris, bawah = LE.tabel_pembayaran(data, h["total_text"])
    return EK.respons_ekspor(format, "pembayaran-gaji", "pembayaran-gaji", kolom, baris, bawah)

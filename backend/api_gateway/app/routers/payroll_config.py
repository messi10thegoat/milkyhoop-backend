"""
Payroll Config Router — BPJS rates + Monthly Recap
"""

from fastapi import APIRouter, HTTPException, Request, Query
from datetime import date as date_type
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
        return {"success": True, "message": "BPJS config updated"}


@router.get("/reports/monthly-recap")
async def monthly_recap(
    request: Request,
    year: int = Query(...),
    month: int = Query(..., ge=1, le=12),
):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        run = await conn.fetchrow(
            """SELECT id, payroll_number, period_start, period_end, status,
                      total_basic_salary, total_net_salary, employee_count
               FROM payroll_runs
               WHERE tenant_id = $1 AND EXTRACT(YEAR FROM period_start) = $2
                 AND EXTRACT(MONTH FROM period_start) = $3 AND status = 'posted'
               LIMIT 1""",
            ctx["tenant_id"],
            year,
            month,
        )
        if not run:
            return {
                "success": True,
                "data": None,
                "message": "No posted payroll for this period",
            }

        from ..services.pay_group_access import accessible_pay_group_filter
        _isall, _acc = await accessible_pay_group_filter(conn, ctx["tenant_id"], ctx["user_id"])
        _acc = _acc or []
        _pgf = "" if _isall else " AND e.pay_group_id = ANY($2::uuid[])"
        _pgp = [run["id"]] if _isall else [run["id"], _acc]
        # Per-employee breakdown
        employees = await conn.fetch(
            f"""SELECT e.name, e.employee_code, e.position, e.department,
                      SUM(CASE WHEN psl.component_type = 'earning' THEN psl.amount ELSE 0 END) as gross,
                      SUM(CASE WHEN psl.component_type = 'deduction' THEN psl.amount ELSE 0 END) as deductions,
                      SUM(CASE WHEN psl.component_category = 'pph21' THEN psl.amount ELSE 0 END) as pph21,
                      SUM(CASE WHEN psl.component_type = 'employer_cost' THEN psl.amount ELSE 0 END) as employer_cost
               FROM payroll_slip_lines psl
               JOIN employees e ON e.id = psl.employee_id
               WHERE psl.payroll_id = $1""" + _pgf + """
               GROUP BY e.id, e.name, e.employee_code, e.position, e.department
               ORDER BY e.name""",
            *_pgp,
        )

        # Totals
        totals = await conn.fetchrow(
            """SELECT
                  SUM(CASE WHEN component_type = 'earning' THEN amount ELSE 0 END) as total_gross,
                  SUM(CASE WHEN component_type = 'deduction' THEN amount ELSE 0 END) as total_deductions,
                  SUM(CASE WHEN component_category = 'pph21' THEN amount ELSE 0 END) as total_pph21,
                  SUM(CASE WHEN component_type = 'employer_cost' THEN amount ELSE 0 END) as total_employer_cost
               FROM payroll_slip_lines WHERE payroll_id = $1""" + ("" if _isall else " AND employee_id IN (SELECT id FROM employees WHERE tenant_id = '' AND pay_group_id = ANY($2::uuid[]))").replace("tenant_id = \'\'", "tenant_id = $3") ,
            *( [run["id"]] if _isall else [run["id"], _acc, ctx["tenant_id"]] ),
        )

        return {
            "success": True,
            "data": {
                "payroll_number": run["payroll_number"],
                "period": f"{year}-{month:02d}",
                "employee_count": run["employee_count"],
                "employees": [dict(e) for e in employees],
                "totals": dict(totals) if totals else {},
            },
        }

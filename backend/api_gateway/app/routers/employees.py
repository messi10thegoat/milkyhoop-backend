"""
Employees Router — Karyawan Master Data CRUD
"""

from fastapi import APIRouter, File, HTTPException, Request, Query, Response, UploadFile
from typing import Optional, List
from pydantic import BaseModel
from uuid import UUID
import logging
import asyncpg

from ..services.audit_setelan import catat_audit_setelan, ringkas_konfigurasi_gaji
from ..utils.tanggal_tenant import tanggal_dokumen
from ..schemas.employees import (
    CreateEmployeeRequest,
    UpdateEmployeeRequest,
    SetSalaryConfigRequest,
)
from ..services.pay_group_access import get_accessible_pay_group_ids, get_user_role_code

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


# ========== LIST ==========


@router.get("")
async def list_employees(
    request: Request,
    search: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    employee_type: Optional[str] = Query(None),
    is_active: Optional[bool] = Query(None),
    page: int = Query(1, ge=1),
    page_size: int = Query(50, ge=1, le=200),
):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        # Pay group filtering
        role_code = await get_user_role_code(
            str(ctx["user_id"]), str(ctx["tenant_id"]), conn
        )
        accessible_ids = await get_accessible_pay_group_ids(
            str(ctx["user_id"]), str(ctx["tenant_id"]), role_code, conn
        )

        conditions = ["tenant_id = $1"]
        params = [ctx["tenant_id"]]
        idx = 2

        if role_code not in ("OWNER", "ADMIN"):
            if not accessible_ids:
                return {
                    "success": True,
                    "data": [],
                    "total": 0,
                    "page": page,
                    "page_size": page_size,
                }
            conditions.append(f"pay_group_id = ANY(${idx}::uuid[])")
            params.append(accessible_ids)
            idx += 1

        if search:
            conditions.append(
                f"(name ILIKE ${idx} OR employee_code ILIKE ${idx} OR email ILIKE ${idx})"
            )
            params.append(f"%{search}%")
            idx += 1
        if department:
            conditions.append(f"department = ${idx}")
            params.append(department)
            idx += 1
        if employee_type:
            conditions.append(f"employee_type = ${idx}")
            params.append(employee_type)
            idx += 1
        if is_active is not None:
            conditions.append(f"is_active = ${idx}")
            params.append(is_active)
            idx += 1

        where = " AND ".join(conditions)
        total = await conn.fetchval(
            f"SELECT COUNT(*) FROM employees WHERE {where}", *params
        )

        offset = (page - 1) * page_size
        rows = await conn.fetch(
            f"""SELECT id, employee_code, name, email, department, position, employee_type,
                       ptkp_status, is_active, join_date, resign_date, phone,
                       is_bpjs_kes, is_bpjs_jht, is_bpjs_jp, pay_group_id, created_at
                FROM employees WHERE {where}
                ORDER BY name ASC
                LIMIT {page_size} OFFSET {offset}""",
            *params,
        )

        return {
            "success": True,
            "data": [dict(r) for r in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        }


@router.get("/export")
async def ekspor_employees(
    request: Request,
    format: str = Query("xlsx"),
    search: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    employee_type: Optional[str] = Query(None),
    is_active: Optional[bool] = Query(None),
):
    """Ekspor daftar karyawan sesuai saringan layar (flag gelap karyawan_ekspor_v1); tercatat di audit."""
    from ..services import ekspor_kasbank as EK
    from ..services import karyawan_ekspor as KE
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv."})
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if (await conn.fetchval(KE.SQL_FLAG, ctx["tenant_id"], KE.FLAG)) is not True:
            raise HTTPException(status_code=404, detail="Tidak ditemukan.")
    ids, page = [], 1
    while True:
        h = await list_employees(request, search=search, department=department, employee_type=employee_type, is_active=is_active, page=page, page_size=200)
        if h["total"] > EK.MAKS_BARIS:
            raise HTTPException(status_code=422, detail={"code": "TERLALU_BANYAK", "message": f"Maksimal {EK.MAKS_BARIS} baris per ekspor; persempit saringan."})
        ids += [r["id"] for r in h["data"]]
        if len(ids) >= h["total"] or not h["data"]:
            break
        page += 1
    async with pool.acquire() as conn:
        rows = await conn.fetch(KE.SQL_RINCI, ctx["tenant_id"], ids)
        kolom, baris, bawah = KE.tabel(rows)
        await catat_audit_setelan(conn, ctx["tenant_id"], ctx["user_id"], "EMPLOYEE_EXPORT", "employee", None,
                                  {"jumlah": len(baris), "format": format,
                                   "saringan": {k: v for k, v in (("search", search), ("department", department), ("employee_type", employee_type), ("is_active", is_active)) if v is not None}})
    return EK.respons_ekspor(format, "karyawan", "daftar-karyawan", kolom, baris, bawah)


# ========== IMPOR (flag gelap karyawan_impor_v1) ==========


async def _siap_impor(conn, ctx: dict):
    """Flag + cakupan grup gaji: None = OWNER/ADMIN, selain itu himpunan grup yang dapat diakses."""
    from ..services import karyawan_impor as KI
    if (await conn.fetchval(KI.SQL_FLAG, ctx["tenant_id"], KI.FLAG)) is not True:
        raise HTTPException(status_code=403, detail={"code": "KARYAWAN_IMPOR_NONAKTIF", "message": "Impor karyawan belum diaktifkan untuk usaha ini."})
    peran = await get_user_role_code(str(ctx["user_id"]), str(ctx["tenant_id"]), conn)
    if peran in ("OWNER", "ADMIN"):
        return None
    return {str(i) for i in await get_accessible_pay_group_ids(str(ctx["user_id"]), str(ctx["tenant_id"]), peran, conn)}


def _isi_impor(body: dict) -> tuple:
    baris = body.get("baris") if isinstance(body.get("baris"), list) else []
    grup = body.get("pay_group_id")
    if grup:
        try:
            grup = UUID(str(grup))
        except ValueError:
            raise HTTPException(status_code=422, detail={"code": "GRUP_GAJI_TIDAK_DITEMUKAN", "message": "Grup gaji tidak ditemukan."})
    return baris, grup or None


@router.get("/impor/templat")
async def templat_impor_karyawan(request: Request):
    from ..services import karyawan_impor as KI
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await _siap_impor(conn, ctx)
    return Response(content=KI.templat_xlsx(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": 'attachment; filename="templat-impor-karyawan.xlsx"'})


@router.post("/impor/baca")
async def baca_impor_karyawan(request: Request, berkas: UploadFile = File(...)):
    from ..services import karyawan_impor as KI
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await _siap_impor(conn, ctx)
    isi = await berkas.read(2 * 1024 * 1024 + 1)
    if len(isi) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail={"code": "BERKAS_TERLALU_BESAR", "message": "Berkas maksimal 2 MB."})
    return {"success": True, "data": KI.baca_xlsx(isi)}


@router.post("/impor/pratinjau")
async def pratinjau_impor_karyawan(request: Request, body: dict):
    from ..services import karyawan_impor as KI
    ctx = get_user_context(request)
    baris, grup = _isi_impor(body or {})
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction(readonly=True):
            cakupan = await _siap_impor(conn, ctx)
            r = KI.bersih(await KI.rencana(conn, ctx["tenant_id"], baris, grup, cakupan))
    return {"success": True, "data": {**r, "payload": {"baris": baris, "pay_group_id": str(grup) if grup else None}}}


@router.post("/impor")
async def impor_karyawan(request: Request, body: dict, response: Response = None):
    """Tulis impor ATOMIK; badan = payload pratinjau; X-Idempotency-Key opsional."""
    from ..services import idem_buat
    from ..services import karyawan_impor as KI
    ctx = get_user_context(request)
    baris, grup = _isi_impor(body or {})
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            cakupan = await _siap_impor(conn, ctx)
            kp, sd, lama = await idem_buat.mulai_aksi(conn, ctx, idem_buat.kunci_dari(request), "EMPLOYEE_IMPORT", "batch", lambda: body, response)
            if lama is not None:
                return lama
            data = await KI.tulis(conn, ctx["tenant_id"], baris, grup, cakupan, ctx["user_id"], catat_audit_setelan)
            hasil = {"success": True, "message": f"{data['jumlah']} karyawan diimpor.", "data": data}
            if kp:
                hasil = await idem_buat.simpan(conn, ctx, kp, sd, "EMPLOYEE_IMPORT", hasil, None)
            return hasil


# ========== CREATE ==========


@router.post("")
async def create_employee(request: Request, body: CreateEmployeeRequest):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        # Audit pay-group PG3 (26 Sep 2026): pengguna ber-cakupan terbatas hanya boleh
        # membuat karyawan di grup yang dapat ia akses (tanpa grup = khusus OWNER/ADMIN,
        # sama dengan aturan baca: karyawan tanpa grup tertutup untuk staf).
        _role = await get_user_role_code(str(ctx["user_id"]), str(ctx["tenant_id"]), conn)
        if _role not in ("OWNER", "ADMIN"):
            _boleh = set(await get_accessible_pay_group_ids(str(ctx["user_id"]), str(ctx["tenant_id"]), _role, conn))
            if not body.pay_group_id or str(body.pay_group_id) not in _boleh:
                raise HTTPException(status_code=404, detail="Pay group not found")

        # Generate employee code if not provided
        code = body.employee_code
        if not code:
            count = await conn.fetchval(
                "SELECT COUNT(*) FROM employees WHERE tenant_id = $1", ctx["tenant_id"]
            )
            code = f"EMP{count + 1:04d}"

        row = await conn.fetchrow(
            """INSERT INTO employees (
                tenant_id, employee_code, name, email, department, position,
                nik, npwp, ptkp_status, tax_method, marital_status, date_of_birth,
                gender, religion, join_date, employee_type, bpjs_kes_number,
                bpjs_tk_number, bank_name, bank_account_number, bank_account_name,
                jkk_risk_level, is_bpjs_kes, is_bpjs_jht, is_bpjs_jp, phone, address,
                pay_group_id
            ) VALUES (
                $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
                $13, $14, $15, $16, $17, $18, $19, $20, $21, $22, $23, $24, $25, $26, $27,
                $28
            ) RETURNING *""",
            ctx["tenant_id"],
            code,
            body.name,
            body.email,
            body.department,
            body.position,
            body.nik,
            body.npwp,
            body.ptkp_status,
            body.tax_method,
            body.marital_status,
            body.date_of_birth,
            body.gender,
            body.religion,
            body.join_date,
            body.employee_type,
            body.bpjs_kes_number,
            body.bpjs_tk_number,
            body.bank_name,
            body.bank_account_number,
            body.bank_account_name,
            body.jkk_risk_level,
            body.is_bpjs_kes,
            body.is_bpjs_jht,
            body.is_bpjs_jp,
            body.phone,
            body.address,
            body.pay_group_id,
        )
        return {"success": True, "data": dict(row)}


# ========== BULK GROUP ASSIGNMENT ==========


class BulkAssignGroupRequest(BaseModel):
    employee_ids: List[str]
    pay_group_id: str


@router.patch("/bulk-group")
async def bulk_assign_group(request: Request, body: BulkAssignGroupRequest):
    """Bulk assign employees to a pay group. OWNER/ADMIN only."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        role_code = await get_user_role_code(
            str(ctx["user_id"]), str(ctx["tenant_id"]), conn
        )
        if role_code not in ("OWNER", "ADMIN"):
            raise HTTPException(
                status_code=403, detail="Hanya Pemilik atau Admin yang bisa memindahkan grup gaji."
            )

        # Validate pay group exists
        pg = await conn.fetchrow(
            "SELECT id FROM pay_groups WHERE id = $1 AND tenant_id = $2 AND is_active = true",
            body.pay_group_id,
            ctx["tenant_id"],
        )
        if not pg:
            raise HTTPException(status_code=404, detail="Pay group not found")

        result = await conn.execute(
            """UPDATE employees SET pay_group_id = $1, updated_at = now()
               WHERE id = ANY($2::uuid[]) AND tenant_id = $3""",
            body.pay_group_id,
            body.employee_ids,
            ctx["tenant_id"],
        )
        count = int(result.split()[-1])
        return {
            "success": True,
            "message": f"{count} employee(s) updated",
            "data": {"updated": count},
        }


# ========== GET ==========


@router.get("/{employee_id}")
async def get_employee(request: Request, employee_id: UUID):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        row = await conn.fetchrow(
            "SELECT * FROM employees WHERE id = $1 AND tenant_id = $2",
            employee_id,
            ctx["tenant_id"],
        )
        if not row:
            raise HTTPException(404, detail="Employee not found")
        from ..services.pay_group_access import employee_in_scope
        if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
            raise HTTPException(404, detail="Employee not found")
        return {"success": True, "data": dict(row)}


# ========== UPDATE ==========


@router.put("/{employee_id}")
async def update_employee(
    request: Request, employee_id: UUID, body: UpdateEmployeeRequest
):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        existing = await conn.fetchrow(
            "SELECT id FROM employees WHERE id = $1 AND tenant_id = $2",
            employee_id,
            ctx["tenant_id"],
        )
        if not existing:
            raise HTTPException(404, detail="Employee not found")
        from ..services.pay_group_access import employee_in_scope
        if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
            raise HTTPException(404, detail="Employee not found")

        updates = {}
        for field, value in body.dict(exclude_unset=True).items():
            updates[field] = value

        if not updates:
            raise HTTPException(400, detail="No fields to update")

        set_clauses = []
        params = []
        idx = 1
        for key, val in updates.items():
            set_clauses.append(f"{key} = ${idx}")
            params.append(val)
            idx += 1

        params.append(employee_id)
        params.append(ctx["tenant_id"])

        row = await conn.fetchrow(
            f"""UPDATE employees SET {', '.join(set_clauses)}, updated_at = now()
                WHERE id = ${idx} AND tenant_id = ${idx + 1}
                RETURNING *""",
            *params,
        )
        return {"success": True, "data": dict(row)}


# ========== DELETE (soft) ==========


@router.delete("/{employee_id}")
async def delete_employee(request: Request, employee_id: UUID):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        from ..services.pay_group_access import employee_in_scope
        if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
            raise HTTPException(404, detail="Employee not found")
        row = await conn.fetchrow(
            """UPDATE employees SET is_active = false, updated_at = now()
               WHERE id = $1 AND tenant_id = $2 RETURNING id, name""",
            employee_id,
            ctx["tenant_id"],
        )
        if not row:
            raise HTTPException(404, detail="Employee not found")
        return {"success": True, "data": dict(row)}


# ========== SALARY CONFIG ==========


@router.get("/{employee_id}/salary-config")
async def get_salary_config(request: Request, employee_id: UUID):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")
        from ..services.pay_group_access import employee_in_scope
        if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
            raise HTTPException(404, detail="Employee not found")
        rows = await conn.fetch(
            """SELECT esc.id, esc.component_id, sc.code as component_code,
                      sc.name as component_name, sc.type, sc.category,
                      esc.amount, esc.percentage, esc.effective_date, esc.end_date
               FROM employee_salary_config esc
               JOIN salary_components sc ON sc.id = esc.component_id
               WHERE esc.tenant_id = $1 AND esc.employee_id = $2
                 AND (esc.end_date IS NULL OR esc.end_date >= $3::date)
               ORDER BY sc.sort_order""",
            ctx["tenant_id"],
            employee_id,
            await tanggal_dokumen(conn, ctx["tenant_id"]),  # Sapuan tanggal bisnis A (26 Sep 2026): hari ini = tanggal_dokumen (zona tenant), bukan CURRENT_DATE/date.today() UTC.
        )
        return {"success": True, "data": [dict(r) for r in rows]}


@router.put("/{employee_id}/salary-config")
async def set_salary_config(
    request: Request, employee_id: UUID, body: SetSalaryConfigRequest
):
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute(f"SET LOCAL app.tenant_id = '{ctx['tenant_id']}'")

        # Verify employee exists
        emp = await conn.fetchrow(
            "SELECT id FROM employees WHERE id = $1 AND tenant_id = $2",
            employee_id,
            ctx["tenant_id"],
        )
        if not emp:
            raise HTTPException(404, detail="Employee not found")
        from ..services.pay_group_access import employee_in_scope
        if not await employee_in_scope(conn, ctx["tenant_id"], ctx["user_id"], employee_id):
            raise HTTPException(404, detail="Employee not found")

        # komponen gaji WAJIB milik usaha ini (FK saja tak membedakan tenant)
        diminta = {str(c.component_id) for c in body.configs}
        milik = {str(x["id"]) for x in await conn.fetch(
            "SELECT id FROM salary_components WHERE tenant_id = $1 AND id = ANY($2::uuid[])", ctx["tenant_id"], list(diminta))}
        if diminta - milik:
            raise HTTPException(422, detail={"code": "KOMPONEN_TIDAK_DITEMUKAN", "message": "Komponen gaji tidak ditemukan."})

        async with conn.transaction():
            lama = {}  # 7 Okt (audit gelombang 2): keadaan SEBELUM per (komponen, tanggal efektif); angka tak dicatat
            for cfg in body.configs:
                lama[(str(cfg.component_id), cfg.effective_date.isoformat())] = await conn.fetchrow(
                    """SELECT amount, percentage FROM employee_salary_config
                       WHERE tenant_id = $1 AND employee_id = $2 AND component_id = $3 AND effective_date = $4""",
                    ctx["tenant_id"], employee_id, cfg.component_id, cfg.effective_date)
            for cfg in body.configs:
                await conn.execute(
                    """INSERT INTO employee_salary_config
                       (tenant_id, employee_id, component_id, amount, percentage, effective_date)
                       VALUES ($1, $2, $3, $4, $5, $6)
                       ON CONFLICT (tenant_id, employee_id, component_id, effective_date)
                       DO UPDATE SET amount = $4, percentage = $5, updated_at = now()""",
                    ctx["tenant_id"],
                    employee_id,
                    cfg.component_id,
                    cfg.amount,
                    cfg.percentage,
                    cfg.effective_date,
                )
            ringkas = ringkas_konfigurasi_gaji(lama, body.configs)
            if ringkas:  # tanpa perubahan nyata = tanpa baris audit
                await catat_audit_setelan(conn, ctx["tenant_id"], ctx["user_id"], "SETTINGS_SALARY_CONFIG_UPDATED",
                                          "employee", employee_id, ringkas)

        return {"success": True, "message": f"{len(body.configs)} salary configs saved"}

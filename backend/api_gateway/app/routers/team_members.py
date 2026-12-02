"""
Team Members Router - User/Team Management for Tenant
Manages user_tenant_roles and provides team member CRUD operations

Tables:
- user_tenant_roles: Links users to tenants with specific roles
- roles: Role definitions with hierarchy
- User: User profile data (name, email, avatar)
- user_permission_overrides: Per-user per-module access overrides
"""
import json
import os
import secrets
from asyncpg.exceptions import UniqueViolationError
import logging
import uuid
from typing import Optional, List
from fastapi import APIRouter, Request, Query, HTTPException
from pydantic import BaseModel
import asyncpg
from ..services.nama_pengguna import nama_pengguna
from ..services.email_service import send_invitation_email, EmailDeliveryUnavailable
from ..services.tenant_features import fitur_aktif

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/team-members", tags=["team-members"])

# Access level → actions array (used by overrides endpoint)
_ACCESS_ACTIONS = {
    "full": ["C", "R", "U", "D", "V", "A", "P", "E"],
    "view": ["R", "E"],
    "none": [],
}


# === DATABASE POOL ===


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


# === SCHEMAS ===


class RoleResponse(BaseModel):
    id: str
    code: str
    name: str
    description: Optional[str] = None
    hierarchy_level: int = 0
    is_system: bool = False
    is_active: bool = True
    approval_limit: int = 0


class TeamMemberResponse(BaseModel):
    id: str
    user_id: str
    email: Optional[str] = None
    name: Optional[str] = None
    fullname: Optional[str] = None
    display_name: Optional[str] = None  # rantai satu-sumber (services/nama_pengguna)
    avatar_url: Optional[str] = None
    role_id: str
    role_code: str
    role_name: str
    hierarchy_level: int = 0
    is_primary: bool = False
    assigned_at: Optional[str] = None
    assigned_by: Optional[str] = None
    module_overrides: dict = {}


class TeamMemberListResponse(BaseModel):
    success: bool = True
    data: List[TeamMemberResponse]
    total: int
    page: int
    per_page: int
    has_more: bool


class InviteMemberRequest(BaseModel):
    email: str
    role_id: str
    name: Optional[str] = None


class UpdateRoleRequest(BaseModel):
    role_id: str


class RoleListResponse(BaseModel):
    success: bool = True
    data: List[RoleResponse]


class UpdateOverridesRequest(BaseModel):
    module_overrides: dict  # e.g. {"INVOICE": "full", "REPORT": "none", "PAYROLL": "view"}


# === HELPERS ===


def _get_user_context(request: Request) -> dict:
    """Extract user context from request state"""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    user = request.state.user
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(
            status_code=401, detail="Sesi tidak valid, silakan masuk lagi."
        )
    return user


def _validate_uuid(value: str, field_name: str = "ID") -> str:
    """Validate that a string is a valid UUID format"""
    try:
        uuid.UUID(value)
        return value
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Invalid {field_name} format")


async def _check_owner_or_manager(conn, tenant_id: str, user_id: str) -> bool:
    """Check if user has OWNER or MANAGER role in tenant"""
    result = await conn.fetchval(
        """
        SELECT EXISTS (
            SELECT 1 FROM user_tenant_roles utr
            JOIN roles r ON r.id = utr.role_id
            WHERE utr.tenant_id = $1
            AND utr.user_id = $2
            AND r.code IN ('OWNER', 'MANAGER', 'FINANCE_MGR', 'ADMIN')
            AND r.is_active = TRUE
        )
    """,
        tenant_id,
        user_id,
    )
    return result


async def _get_user_role_hierarchy(conn, tenant_id: str, user_id: str) -> int:
    """Get the highest hierarchy level of user's roles (lower = more powerful)"""
    result = await conn.fetchval(
        """
        SELECT MIN(r.hierarchy_level)
        FROM user_tenant_roles utr
        JOIN roles r ON r.id = utr.role_id
        WHERE utr.tenant_id = $1 AND utr.user_id = $2
    """,
        tenant_id,
        user_id,
    )
    return result if result is not None else 999


async def _get_user_role_code(conn, user_id: str, tenant_id: str) -> Optional[str]:
    """Kode peran utama pengguna di tenant, atau None.

    DULU: query ini TIDAK memfilter status sama sekali, sehingga keanggotaan
    yang dinonaktifkan tetap menghasilkan peran untuk pemeriksaan otorisasi di
    baris 681/705 (caller_role / target_role). Sekarang memakai query kanonik
    yang menghormati status DAN roles.is_active.
    None = tidak boleh; pemanggil sudah memperlakukannya begitu.
    """
    from ..services.role_resolution import try_resolve_business_role

    return await try_resolve_business_role(conn, user_id, tenant_id)


# Reverse map: DB module -> access level string
def _actions_to_level(actions: list) -> str:
    if not actions or len(actions) == 0:
        return "none"
    if "C" in actions:
        return "full"
    return "view"


# === ENDPOINTS ===


@router.get("")
async def list_team_members(
    request: Request,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    search: Optional[str] = Query(default=None),
    role_id: Optional[str] = Query(default=None),
):
    """List all team members in tenant with their roles."""
    try:
        user = _get_user_context(request)
        tenant_id = user["tenant_id"]

        pool = await get_pool()
        async with pool.acquire() as conn:
            params = [tenant_id]
            param_idx = 2

            where_clause = "WHERE utr.tenant_id = $1"

            if search:
                where_clause += f" AND (u.email ILIKE ${param_idx} OR u.name ILIKE ${param_idx} OR u.fullname ILIKE ${param_idx})"
                params.append(f"%{search}%")
                param_idx += 1

            if role_id:
                where_clause += f" AND utr.role_id = ${param_idx}"
                params.append(role_id)
                param_idx += 1

            count_query = f'SELECT COUNT(*) FROM user_tenant_roles utr LEFT JOIN "User" u ON u.id = utr.user_id::text {where_clause}'
            total = await conn.fetchval(count_query, *params)

            query = f"""
                SELECT
                    utr.id, utr.user_id, u.email, u.name, u.fullname, up.display_name AS profil_nama,
                    u."avatarUrl" as avatar_url, utr.role_id,
                    r.code as role_code, r.name as role_name,
                    r.hierarchy_level, utr.is_primary, utr.assigned_at, utr.assigned_by
                FROM user_tenant_roles utr
                LEFT JOIN "User" u ON u.id = utr.user_id::text
                LEFT JOIN user_profiles up ON up.user_id = u.id
                LEFT JOIN roles r ON r.id = utr.role_id
                {where_clause}
                ORDER BY r.hierarchy_level ASC, u.name ASC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([per_page, (page - 1) * per_page])

            rows = await conn.fetch(query, *params)

            # Fetch overrides for all members in one query
            user_ids = [str(row["user_id"]) for row in rows]
            override_rows = (
                await conn.fetch(
                    "SELECT user_id, module, actions FROM user_permission_overrides WHERE user_id = ANY($1) AND tenant_id = $2",
                    user_ids,
                    tenant_id,
                )
                if user_ids
                else []
            )

            # Build user_id -> {DB_MODULE: access_level} map
            user_overrides: dict = {}
            for orow in override_rows:
                uid = str(orow["user_id"])
                if uid not in user_overrides:
                    user_overrides[uid] = {}
                actions = list(orow["actions"]) if orow["actions"] else []
                user_overrides[uid][orow["module"]] = _actions_to_level(actions)

            members = [
                TeamMemberResponse(
                    id=str(row["id"]),
                    user_id=str(row["user_id"]),
                    email=row["email"],
                    name=row["name"],
                    fullname=row["fullname"],
                    display_name=nama_pengguna(row["profil_nama"], row["fullname"], row["name"]),
                    avatar_url=row["avatar_url"],
                    role_id=str(row["role_id"]),
                    role_code=row["role_code"] or "",
                    role_name=row["role_name"] or "",
                    hierarchy_level=row["hierarchy_level"] or 0,
                    is_primary=row["is_primary"] or False,
                    assigned_at=row["assigned_at"].isoformat()
                    if row["assigned_at"]
                    else None,
                    assigned_by=str(row["assigned_by"]) if row["assigned_by"] else None,
                    module_overrides=user_overrides.get(str(row["user_id"]), {}),
                )
                for row in rows
            ]

            return TeamMemberListResponse(
                data=members,
                total=total or 0,
                page=page,
                per_page=per_page,
                has_more=(page * per_page) < (total or 0),
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing team members: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to list team members: {str(e)}"
        )


@router.get("/roles/list", response_model=RoleListResponse)
async def list_roles(request: Request):
    """List all available roles for the tenant"""
    try:
        user = _get_user_context(request)
        tenant_id = user["tenant_id"]

        pool = await get_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                "SELECT id, code, name, description, hierarchy_level, is_system, is_active, approval_limit FROM roles WHERE (tenant_id = $1 OR tenant_id = '__SYSTEM__') AND is_active = TRUE ORDER BY hierarchy_level ASC, name ASC",
                tenant_id,
            )

            roles = [
                RoleResponse(
                    id=str(row["id"]),
                    code=row["code"],
                    name=row["name"],
                    description=row["description"],
                    hierarchy_level=row["hierarchy_level"] or 0,
                    is_system=row["is_system"] or False,
                    is_active=row["is_active"],
                    approval_limit=row["approval_limit"] or 0,
                )
                for row in rows
            ]

            return RoleListResponse(data=roles)

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing roles: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to list roles: {str(e)}")


# CATATAN URUTAN RUTE: ketiga endpoint /invitations HARUS berada SEBELUM
# @router.get("/{member_id}") — kalau tidak, "/invitations" akan tertangkap
# sebagai member_id dan tak pernah sampai ke sini.
@router.get("/invitations")
async def list_invitations(request: Request):
    """Undangan yang masih menunggu, dengan link-nya (email tidak dikirim)."""
    user = _get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _check_owner_or_manager(conn, user["tenant_id"], user["user_id"]):
            raise HTTPException(status_code=403, detail="Hanya Pemilik atau Manajer")
        rows = await conn.fetch(
            """SELECT ti.id, ti.email, ti.name, ti.status, ti.expires_at, ti.created_at,
                      ti.invite_token, r.code AS role_code, r.name AS role_name
               FROM team_invitations ti JOIN roles r ON r.id = ti.role_id
               WHERE ti.tenant_id = $1 AND ti.status = 'pending'
               ORDER BY ti.created_at DESC""",
            user["tenant_id"],
        )
    return {
        "success": True,
        "data": [
            {
                "id": str(r["id"]),
                "email": r["email"],
                "name": r["name"],
                "role_code": r["role_code"],
                "role_name": r["role_name"],
                "expires_at": r["expires_at"].isoformat(),
                "created_at": r["created_at"].isoformat(),
                "invite_link": _invite_link(r["invite_token"]),
            }
            for r in rows
        ],
    }


@router.delete("/invitations/{invitation_id}")
async def revoke_invitation(request: Request, invitation_id: str):
    """Batalkan undangan. Token lama langsung mati (410)."""
    _validate_uuid(invitation_id, "invitation ID")
    user = _get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _check_owner_or_manager(conn, user["tenant_id"], user["user_id"]):
            raise HTTPException(status_code=403, detail="Hanya Pemilik atau Manajer")
        async with conn.transaction():
            row = await conn.fetchrow(
                """UPDATE team_invitations SET status = 'revoked', revoked_at = NOW()
                   WHERE id = $1 AND tenant_id = $2 AND status = 'pending'
                   RETURNING id, email""",
                invitation_id,
                user["tenant_id"],
            )
            if row:
                await _tulis_audit(conn, event="INVITE_REVOKED", actor_id=user["user_id"],
                    tenant_id=user["tenant_id"], entity_type="team_invitation", entity_id=row["id"],
                    metadata={"email": row["email"], "actor_user_id": str(user["user_id"])})
    if not row:
        raise HTTPException(
            status_code=404, detail="Undangan tidak ditemukan atau sudah tidak menunggu"
        )
    return {"success": True, "data": {"id": str(row["id"]), "email": row["email"]}}


@router.post("/invitations/{invitation_id}/resend")
async def resend_invitation(request: Request, invitation_id: str):
    """Terbitkan ulang undangan: token DIPUTAR, token lama MATI.

    KENAPA DIPUTAR, bukan menampilkan ulang token yang sama:
    alasan orang menekan "kirim ulang" biasanya karena link yang lama bermasalah
    — salah kirim, diteruskan ke orang lain, tercecer di riwayat chat. Kalau
    token lama tetap hidup, tombol ini TIDAK MEMPERBAIKI APA PUN; ia hanya
    menambah satu link yang sama-sama berlaku. Memutar token membuatnya benar-
    benar sebuah pemulihan, dan namanya jujur.
    Konsekuensi yang diuji di gate: token LAMA -> 410.
    """
    _validate_uuid(invitation_id, "invitation ID")
    user = _get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _check_owner_or_manager(conn, user["tenant_id"], user["user_id"]):
            raise HTTPException(status_code=403, detail="Hanya Pemilik atau Manajer")
        row = await conn.fetchrow(
            """UPDATE team_invitations
               SET invite_token = $3, expires_at = NOW() + INTERVAL '7 days'
               WHERE id = $1 AND tenant_id = $2 AND status = 'pending'
               RETURNING id, email, expires_at""",
            invitation_id,
            user["tenant_id"],
            secrets.token_urlsafe(32)[:64],
        )
        if not row:
            raise HTTPException(
                status_code=404,
                detail="Undangan tidak ditemukan atau sudah tidak menunggu",
            )
        token = await conn.fetchval(
            "SELECT invite_token FROM team_invitations WHERE id = $1", row["id"]
        )
    _email_sent = False
    _email_message_id = None
    _email_error = None
    try:
        _email_message_id = await send_invitation_email(row["email"], _invite_link(token))
        _email_sent = True
    except EmailDeliveryUnavailable as _e:
        _email_error = str(_e)
        logger.warning(f"Resend undangan {row['email']} dibuat tetapi email GAGAL: {_e}")

    # INVITE_RESENT: notifikasi (bukan perubahan akses) -> audit POST-HOC dgn email_sent.
    try:
        _p = await get_pool()
        async with _p.acquire() as _c:
            await _tulis_audit(_c, event="INVITE_RESENT", actor_id=user["user_id"],
                tenant_id=user["tenant_id"], entity_type="team_invitation", entity_id=row["id"],
                metadata={"email": row["email"], "email_sent": _email_sent,
                          "email_message_id": _email_message_id, "actor_user_id": str(user["user_id"])})
    except Exception as _ae:  # noqa: BLE001
        logger.warning(f"audit INVITE_RESENT gagal ditulis: {_ae}")

    return {
        "success": True,
        "message": (
            f"Link undangan baru dikirim ke {row['email']}. Link lama tak berlaku."
            if _email_sent
            else "Link undangan baru dibuat (email gagal terkirim; salin link). Link lama tak berlaku."
        ),
        "data": {
            "id": str(row["id"]),
            "email": row["email"],
            "invite_link": _invite_link(token),
            "expires_at": row["expires_at"].isoformat(),
            "email_sent": _email_sent,
            "email_message_id": _email_message_id,
            "email_error": _email_error,
        },
    }


@router.get("/{member_id}")
async def get_team_member(request: Request, member_id: str):
    """Get team member detail by user_tenant_role ID"""
    _validate_uuid(member_id, "member ID")

    try:
        user = _get_user_context(request)
        tenant_id = user["tenant_id"]

        pool = await get_pool()
        async with pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT
                    utr.id, utr.user_id, u.email, u.name, u.fullname, up.display_name AS profil_nama,
                    u."avatarUrl" as avatar_url, utr.role_id,
                    r.code as role_code, r.name as role_name,
                    r.hierarchy_level, utr.is_primary, utr.assigned_at, utr.assigned_by
                FROM user_tenant_roles utr
                LEFT JOIN "User" u ON u.id = utr.user_id::text
                LEFT JOIN user_profiles up ON up.user_id = u.id
                LEFT JOIN roles r ON r.id = utr.role_id
                WHERE utr.id = $1 AND utr.tenant_id = $2
            """,
                member_id,
                tenant_id,
            )

            if not row:
                raise HTTPException(status_code=404, detail="Team member not found")

            return {
                "success": True,
                "data": TeamMemberResponse(
                    id=str(row["id"]),
                    user_id=str(row["user_id"]),
                    email=row["email"],
                    name=row["name"],
                    fullname=row["fullname"],
                    display_name=nama_pengguna(row["profil_nama"], row["fullname"], row["name"]),
                    avatar_url=row["avatar_url"],
                    role_id=str(row["role_id"]),
                    role_code=row["role_code"] or "",
                    role_name=row["role_name"] or "",
                    hierarchy_level=row["hierarchy_level"] or 0,
                    is_primary=row["is_primary"] or False,
                    assigned_at=row["assigned_at"].isoformat()
                    if row["assigned_at"]
                    else None,
                    assigned_by=str(row["assigned_by"]) if row["assigned_by"] else None,
                ),
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error getting team member: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to get team member: {str(e)}"
        )


def _invite_link(token: str) -> str:
    base = os.getenv("APP_BASE_URL", "https://milkyhoop.com").rstrip("/")
    return f"{base}/invite/{token}"


async def _tulis_audit(conn, *, event, actor_id, tenant_id, entity_type=None,
                       entity_id=None, actor_role=None, metadata=None):
    """Tulis satu baris audit_logs. DIPANGGIL DI DALAM transaksi perubahan akses:
    kalau INSERT ini gagal, transaksi (termasuk perubahannya) ikut batal — jejak
    dan perubahan hidup/mati bersama. checksum NULL (konvensi app: log_auth_event)."""
    await conn.execute(
        '''INSERT INTO audit_logs (id, "userId", "eventType", success, tenant_id,
               entity_type, entity_id, user_role, source, metadata, "createdAt")
           VALUES (gen_random_uuid()::text, $1, $2, true, $3, $4, $5, $6, 'team_members', $7::jsonb, NOW())''',
        actor_id, event, tenant_id, entity_type, entity_id, actor_role, json.dumps(metadata or {}))


async def _load_invitable_role(conn, role_id: str, tenant_id: str, current_user_id: str):
    """Peran + guard hierarki. Dipakai invite dan resend supaya tak bisa beda.

    AKAR BUG LAMA (400 Invalid role_id, sejak endpoint ini ditulis): query
    memakai `WHERE id = $1 AND tenant_id = $2` dengan tenant PEMANGGIL. Tapi
    [SQL] SELECT tenant_id, count(*) FROM roles GROUP BY 1 -> `__SYSTEM__ | 14`:
    ke-14 peran sistem hidup di '__SYSTEM__', tak satu pun di bawah tenant.
    Query itu TAK PERNAH BISA COCOK — untuk siapa pun, selamanya. Undangan tak
    pernah sekali pun berhasil.

    role_id "" / non-uuid = KARANGAN (bukan "tak dikenal yang kebetulan uuid"):
    validasi SEBELUM query supaya asyncpg tak 500 (invalid UUID). Dipakai invite;
    resend membaca role tersimpan, tak lewat sini.
    """
    _rid = (role_id or "").strip()
    if not _rid:
        raise HTTPException(status_code=400, detail="Pilih peran terlebih dahulu.")
    try:
        uuid.UUID(_rid)
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(status_code=400, detail="Peran tidak dikenal")
    row = await conn.fetchrow(
        """SELECT id, hierarchy_level, code, name, is_active FROM roles
           WHERE id = $1 AND tenant_id IN ('__SYSTEM__', $2)""",
        _rid,
        tenant_id,
    )
    if not row:
        raise HTTPException(status_code=400, detail="Peran tidak dikenal")
    if not row["is_active"]:
        raise HTTPException(status_code=400, detail="Peran sedang tidak aktif")
    if row["code"] == "OWNER":
        # OWNER = satu per tenant, NON_ASSIGNABLE. Gunakan Transfer Kepemilikan.
        raise HTTPException(
            status_code=403,
            detail="Peran Pemilik tidak dapat diberikan lewat undangan atau ubah peran. Gunakan Transfer Kepemilikan.",
        )
    user_hierarchy = await _get_user_role_hierarchy(conn, tenant_id, current_user_id)
    if row["hierarchy_level"] < user_hierarchy:
        raise HTTPException(
            status_code=403, detail="Tidak dapat memberi peran lebih tinggi dari Anda"
        )
    return row


@router.post("/invite")
async def invite_team_member(request: Request, data: InviteMemberRequest):
    """Undang anggota: TULIS UNDANGAN, JANGAN berikan keanggotaan.

    PERILAKU LAMA (diganti, bukan ditambal):
        1. INSERT "User" TANPA passwordHash  -> akun yang tak akan pernah bisa login
        2. INSERT user_tenant_roles langsung -> keanggotaan penuh TANPA persetujuan
    Nol baris team_invitations ditulis; jalur terima/tolak tak pernah dilalui.
    Yang menahan jalur itu selama ini justru galat 400 di atas — sehingga
    MEMPERBAIKI 400 SAJA berarti MENGAKTIFKAN pembuatan anggota hantu.

    Keanggotaan sekarang lahir HANYA di invite_public.accept_invite.
    Dua pagar di gate menjaga sifat itu: sesudah endpoint ini dipanggil,
    user_tenant_roles TIDAK bertambah dan NOL "User" tanpa passwordHash tercipta.

    EMAIL: tidak dikirim. RESEND_API_KEY tidak terpasang di lingkungan ini, dan
    email_service mengembalikan SUKSES saat kunci kosong (hanya mencatat
    warning) — jadi memanggilnya akan menghasilkan "terkirim" ke ruang hampa.
    Endpoint mengembalikan `invite_link` untuk disalin pemilik. Menaikkannya ke
    pengiriman email nanti = menambah satu pemanggilan; kontrak, skema, dan
    alurnya tidak berubah. Lihat BE-SIGNUP-EMAIL-NEVER-SENT-001.
    """
    user = _get_user_context(request)
    tenant_id = user["tenant_id"]
    current_user_id = user["user_id"]

    email = (data.email or "").strip().lower()
    if "@" not in email:
        raise HTTPException(status_code=400, detail="Alamat email tidak valid")

    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _check_owner_or_manager(conn, tenant_id, current_user_id):
            raise HTTPException(
                status_code=403,
                detail="Hanya Pemilik atau Manajer yang dapat mengundang anggota",
            )
        role_row = await _load_invitable_role(conn, data.role_id, tenant_id, current_user_id)

        already = await conn.fetchval(
            """SELECT 1 FROM user_tenant_roles utr
               JOIN "User" u ON u.id::uuid = utr.user_id
               WHERE lower(u.email) = $1 AND utr.tenant_id = $2""",
            email,
            tenant_id,
        )
        if already:
            raise HTTPException(
                status_code=409, detail="Orang ini sudah menjadi anggota tim"
            )

        token = secrets.token_urlsafe(32)[:64]
        try:
            async with conn.transaction():
                inv = await conn.fetchrow(
                    """INSERT INTO team_invitations
                           (tenant_id, email, name, role_id, module_overrides,
                            invite_token, expires_at, status, invited_by)
                       VALUES ($1, $2, $3, $4, $5::jsonb, $6, NOW() + INTERVAL '7 days',
                               'pending', $7)
                       RETURNING id, expires_at""",
                    tenant_id, email, data.name, role_row["id"],
                    json.dumps(getattr(data, "module_overrides", None) or {}),
                    token, current_user_id,
                )
                await _tulis_audit(conn, event="INVITE_CREATED", actor_id=current_user_id,
                    tenant_id=tenant_id, entity_type="team_invitation", entity_id=inv["id"],
                    metadata={"email": email, "role_code": role_row["code"], "actor_user_id": str(current_user_id)})
        except UniqueViolationError:
            # Indeks parsial (tenant_id, email) WHERE status='pending'.
            raise HTTPException(
                status_code=409,
                detail="Sudah ada undangan aktif untuk email ini. Batalkan dulu bila ingin mengganti perannya.",
            )

    # Kirim email undangan lewat email_service yang sama (JUJUR: gagal -> email_sent False,
    # invite_link tetap dikembalikan; jangan laporkan "terkirim" ke ruang hampa).
    _email_sent = False
    _email_message_id = None
    _email_error = None
    try:
        _email_message_id = await send_invitation_email(email, _invite_link(token), role_row["name"])
        _email_sent = True
    except EmailDeliveryUnavailable as _e:
        _email_error = str(_e)
        logger.warning(f"Undangan {email} dibuat tetapi email GAGAL terkirim: {_e}")

    return {
        "success": True,
        "message": (
            f"Undangan dikirim ke {email}."
            if _email_sent
            else "Undangan dibuat, tetapi email GAGAL terkirim. Salin dan kirimkan link di bawah."
        ),
        "data": {
            "invitation_id": str(inv["id"]),
            "email": email,
            "role_code": role_row["code"],
            "role_name": role_row["name"],
            "invite_link": _invite_link(token),
            "expires_at": inv["expires_at"].isoformat(),
            "email_sent": _email_sent,
            "email_message_id": _email_message_id,
            "email_error": _email_error,
        },
    }


@router.patch("/{member_id}/role")
async def update_member_role(request: Request, member_id: str, data: UpdateRoleRequest):
    """Update team member role. Only OWNER/MANAGER can update."""
    _validate_uuid(member_id, "member ID")

    try:
        user = _get_user_context(request)
        tenant_id = user["tenant_id"]
        current_user_id = user["user_id"]

        pool = await get_pool()
        async with pool.acquire() as conn:
            has_permission = await _check_owner_or_manager(
                conn, tenant_id, current_user_id
            )
            if not has_permission:
                raise HTTPException(
                    status_code=403,
                    detail="Hanya Pemilik atau Manajer yang bisa mengubah peran anggota.",
                )

            member_row = await conn.fetchrow(
                "SELECT utr.id, utr.user_id, r.hierarchy_level as current_level, r.code as current_code FROM user_tenant_roles utr JOIN roles r ON r.id = utr.role_id WHERE utr.id = $1 AND utr.tenant_id = $2",
                member_id,
                tenant_id,
            )

            if not member_row:
                raise HTTPException(status_code=404, detail="Team member not found")

            # DIPERBAIKI: dulu cari peran `WHERE id=$1 AND tenant_id=$2` (tenant pemanggil) —
            # tapi ke-14 peran hidup di '__SYSTEM__', jadi TAK PERNAH cocok -> endpoint mati
            # sejak lahir (selalu 400 "Invalid role_id"), dan role_id "" -> 500 asyncpg. Kini
            # lewat helper yg SAMA dgn invite: uuid guard, IN('__SYSTEM__',$2), is_active,
            # OWNER 403, hierarki peran-baru — invite & ubah-peran tak bisa beda.
            new_role = await _load_invitable_role(conn, data.role_id, tenant_id, current_user_id)

            user_hierarchy = await _get_user_role_hierarchy(
                conn, tenant_id, current_user_id
            )

            if member_row["current_level"] < user_hierarchy:
                raise HTTPException(
                    status_code=403,
                    detail="Tidak bisa mengubah anggota yang perannya lebih tinggi dari Anda.",
                )

            if member_row["current_code"] == "OWNER" and new_role["code"] != "OWNER":
                owner_count = await conn.fetchval(
                    "SELECT COUNT(*) FROM user_tenant_roles utr JOIN roles r ON r.id = utr.role_id WHERE utr.tenant_id = $1 AND r.code = 'OWNER'",
                    tenant_id,
                )
                if owner_count <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot demote the last owner. Transfer ownership first.",
                    )

            # ATOMIK: perubahan peran + audit dalam SATU transaksi (gagal audit -> role batal).
            async with conn.transaction():
                await conn.execute(
                    "UPDATE user_tenant_roles SET role_id = $1, assigned_at = NOW(), assigned_by = $2::uuid WHERE id = $3",
                    new_role["id"], current_user_id, member_id,
                )
                _actor_role = await conn.fetchval(
                    "SELECT r.code FROM user_tenant_roles utr JOIN roles r ON r.id=utr.role_id "
                    "WHERE utr.user_id=$1::uuid AND utr.tenant_id=$2 LIMIT 1",
                    current_user_id, tenant_id)
                await _tulis_audit(conn, event="ROLE_CHANGED", actor_id=current_user_id,
                    tenant_id=tenant_id, entity_type="team_member", entity_id=uuid.UUID(member_id),
                    actor_role=_actor_role, metadata={
                        "from": member_row["current_code"], "to": new_role["code"],
                        "target_user_id": str(member_row["user_id"]), "actor_user_id": str(current_user_id)})

            return {
                "success": True,
                "message": f"Successfully updated role to {new_role['name']}",
                "data": {
                    "id": member_id,
                    "user_id": str(member_row["user_id"]),
                    "new_role_code": new_role["code"],
                    "new_role_name": new_role["name"],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating member role: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to update member role: {str(e)}"
        )


@router.delete("/{member_id}")
async def remove_team_member(request: Request, member_id: str):
    """Remove team member from tenant. Only OWNER/MANAGER can remove."""
    _validate_uuid(member_id, "member ID")

    try:
        user = _get_user_context(request)
        tenant_id = user["tenant_id"]
        current_user_id = user["user_id"]

        pool = await get_pool()
        async with pool.acquire() as conn:
            has_permission = await _check_owner_or_manager(
                conn, tenant_id, current_user_id
            )
            if not has_permission:
                raise HTTPException(
                    status_code=403,
                    detail="Hanya Pemilik atau Manajer yang bisa mengeluarkan anggota tim.",
                )

            member_row = await conn.fetchrow(
                """
                SELECT utr.id, utr.user_id, r.hierarchy_level, r.code as role_code, u.email
                FROM user_tenant_roles utr
                JOIN roles r ON r.id = utr.role_id
                LEFT JOIN "User" u ON u.id = utr.user_id::text
                WHERE utr.id = $1 AND utr.tenant_id = $2
            """,
                member_id,
                tenant_id,
            )

            if not member_row:
                raise HTTPException(status_code=404, detail="Team member not found")

            if str(member_row["user_id"]) == current_user_id:
                raise HTTPException(
                    status_code=400,
                    detail="Cannot remove yourself. Use Leave Tenant instead.",
                )

            user_hierarchy = await _get_user_role_hierarchy(
                conn, tenant_id, current_user_id
            )
            if member_row["hierarchy_level"] < user_hierarchy:
                raise HTTPException(
                    status_code=403,
                    detail="Tidak bisa mengeluarkan anggota yang perannya lebih tinggi dari Anda.",
                )

            if member_row["role_code"] == "OWNER":
                owner_count = await conn.fetchval(
                    "SELECT COUNT(*) FROM user_tenant_roles utr JOIN roles r ON r.id = utr.role_id WHERE utr.tenant_id = $1 AND r.code = 'OWNER'",
                    tenant_id,
                )
                if owner_count <= 1:
                    raise HTTPException(
                        status_code=400,
                        detail="Cannot remove the last owner. Transfer ownership first.",
                    )

            async with conn.transaction():
                await conn.execute("DELETE FROM user_tenant_roles WHERE id = $1", member_id)
                await _tulis_audit(conn, event="MEMBER_REMOVED", actor_id=current_user_id,
                    tenant_id=tenant_id, entity_type="team_member", entity_id=uuid.UUID(member_id),
                    metadata={"target_user_id": str(member_row["user_id"]), "email": member_row["email"],
                              "role_code": member_row["role_code"], "actor_user_id": str(current_user_id)})

            return {
                "success": True,
                "message": f"Successfully removed {member_row['email'] or 'member'} from team",
                "data": {
                    "id": member_id,
                    "user_id": str(member_row["user_id"]),
                    "email": member_row["email"],
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing team member: {e}")
        raise HTTPException(
            status_code=500, detail=f"Failed to remove team member: {str(e)}"
        )


# =====================================================
# MODULE PERMISSION OVERRIDES (Kelola Akses)
# =====================================================


async def _set_member_status(request: Request, member_id: str, new_status: str, verb: str):
    """Inti bersama deactivate/reactivate. Satu jalur, satu set guard.

    CATATAN CACHE: `user_tenant_roles.status` TIDAK di-cache di mana pun.
    PolicyEngine membacanya lewat query langsung di `get_user_context` yang
    dipanggil PER REQUEST; `_permission_cache` hanya menyimpan role_permissions
    (kunci role_id) dan overrides (kunci user:tenant) — keduanya tak bergantung
    pada status. Karena itu perubahan di sini berlaku pada request BERIKUTNYA,
    tanpa invalidasi dan tanpa restart gateway.
    """
    _validate_uuid(member_id, "member ID")

    user = _get_user_context(request)
    tenant_id = user["tenant_id"]
    current_user_id = user["user_id"]

    pool = await get_pool()
    async with pool.acquire() as conn:
        if not await _check_owner_or_manager(conn, tenant_id, current_user_id):
            raise HTTPException(
                status_code=403,
                detail=f"Hanya Pemilik atau Manajer yang dapat {verb} anggota tim",
            )

        member_row = await conn.fetchrow(
            """
            SELECT utr.id, utr.user_id, utr.status, r.code AS role_code,
                   r.hierarchy_level, u.email
            FROM user_tenant_roles utr
            JOIN roles r ON r.id = utr.role_id
            LEFT JOIN "User" u ON u.id = utr.user_id::text
            WHERE utr.id = $1 AND utr.tenant_id = $2
            """,
            member_id,
            tenant_id,
        )
        if not member_row:
            raise HTTPException(status_code=404, detail="Anggota tim tidak ditemukan")

        # OWNER: larangan MUTLAK, bukan "kecuali dia satu-satunya".
        # Aturan bersyarat harus MENGHITUNG untuk memutuskan, dan hitungan itu
        # bisa salah (race, roles.is_active, status). Larangan tanpa syarat tak
        # punya syarat yang bisa salah. Pergantian pemilik punya jalurnya
        # sendiri: POST /transfer-ownership.
        if member_row["role_code"] == "OWNER":
            raise HTTPException(
                status_code=403,
                detail=(
                    "Pemilik bisnis tidak dapat dinonaktifkan. "
                    "Gunakan Transfer Kepemilikan bila ingin mengganti pemilik."
                ),
            )

        if str(member_row["user_id"]) == current_user_id:
            raise HTTPException(
                status_code=403,
                detail=f"Anda tidak dapat {verb} akses Anda sendiri.",
            )

        member_hierarchy = member_row["hierarchy_level"]
        user_hierarchy = await _get_user_role_hierarchy(conn, tenant_id, current_user_id)
        if member_hierarchy < user_hierarchy:
            raise HTTPException(
                status_code=403,
                detail=f"Tidak dapat {verb} anggota dengan peran lebih tinggi dari Anda",
            )

        async with conn.transaction():
            await conn.execute(
                "UPDATE user_tenant_roles SET status = $1 WHERE id = $2 AND tenant_id = $3",
                new_status, member_id, tenant_id,
            )
            await _tulis_audit(conn,
                event=("MEMBER_DEACTIVATED" if new_status != "ACTIVE" else "MEMBER_REACTIVATED"),
                actor_id=current_user_id, tenant_id=tenant_id, entity_type="team_member",
                entity_id=uuid.UUID(member_id),
                metadata={"from": member_row["status"], "to": new_status,
                          "target_user_id": str(member_row["user_id"]), "actor_user_id": str(current_user_id)})

    return {
        "success": True,
        "data": {
            "member_id": member_id,
            "email": member_row["email"],
            "status": new_status,
            "previous_status": member_row["status"],
        },
    }


@router.patch("/{member_id}/deactivate")
async def deactivate_team_member(request: Request, member_id: str):
    """Cabut akses anggota tim. Berlaku pada request BERIKUTNYA milik anggota
    itu — termasuk sesi yang sedang berjalan, bukan hanya login berikutnya."""
    return await _set_member_status(request, member_id, "SUSPENDED", "menonaktifkan")


@router.patch("/{member_id}/reactivate")
async def reactivate_team_member(request: Request, member_id: str):
    """Pulihkan akses anggota tim yang sebelumnya dinonaktifkan."""
    return await _set_member_status(request, member_id, "ACTIVE", "mengaktifkan")


@router.patch("/{member_id}/overrides")
async def update_member_overrides(
    member_id: str, body: UpdateOverridesRequest, request: Request
):
    """Update per-module permission overrides. Only OWNER can call this."""
    _validate_uuid(member_id, "member ID")
    user = _get_user_context(request)
    tenant_id = user["tenant_id"]
    current_user_id = user["user_id"]

    pool = await get_pool()
    async with pool.acquire() as conn:
        # Auth: only OWNER can modify overrides
        caller_role = await _get_user_role_code(conn, current_user_id, tenant_id)
        if caller_role != "OWNER":
            raise HTTPException(
                status_code=403, detail="Hanya Owner yang bisa mengubah akses"
            )

        # Get target member
        member_row = await conn.fetchrow(
            "SELECT id, user_id FROM user_tenant_roles WHERE id = $1 AND tenant_id = $2",
            member_id,
            tenant_id,
        )
        if not member_row:
            raise HTTPException(status_code=404, detail="Member not found")

        target_user_id = str(member_row["user_id"])

        # Cannot override own permissions
        if target_user_id == current_user_id:
            raise HTTPException(
                status_code=400, detail="Tidak bisa mengubah akses sendiri"
            )

        # Cannot override OWNER's permissions
        target_role = await _get_user_role_code(conn, target_user_id, tenant_id)
        if target_role == "OWNER":
            raise HTTPException(
                status_code=400, detail="Tidak bisa mengubah akses Owner"
            )

        # before/after untuk audit
        _ovr_before_rows = await conn.fetch(
            "SELECT module, actions FROM user_permission_overrides WHERE user_id = $1 AND tenant_id = $2",
            target_user_id, tenant_id)
        _ovr_before = {r["module"]: list(r["actions"] or []) for r in _ovr_before_rows}

        # Atomic write
        async with conn.transaction():
            await conn.execute(
                "DELETE FROM user_permission_overrides WHERE user_id = $1 AND tenant_id = $2",
                target_user_id,
                tenant_id,
            )

            for module_key, access_level in body.module_overrides.items():
                if not access_level or access_level == "default":
                    continue  # No override = inherit from role

                actions = _ACCESS_ACTIONS.get(access_level, [])
                # module_key IS the DB module name directly (1:1 mapping)
                await conn.execute(
                    """INSERT INTO user_permission_overrides
                       (id, user_id, tenant_id, module, actions, source, created_at, updated_at)
                       VALUES (gen_random_uuid(), $1, $2, $3, $4, 'manual', NOW(), NOW())""",
                    target_user_id,
                    tenant_id,
                    module_key,
                    actions,
                )

            await _tulis_audit(conn, event="PERMISSION_OVERRIDE_CHANGED", actor_id=current_user_id,
                tenant_id=tenant_id, entity_type="team_member", entity_id=uuid.UUID(member_id),
                actor_role="OWNER", metadata={"before": _ovr_before,
                    "after": {k: v for k, v in body.module_overrides.items() if v and v != "default"},
                    "target_user_id": target_user_id, "actor_user_id": str(current_user_id)})

        # Invalidate permission cache
        try:
            from ..services.policy_engine_client import get_policy_engine

            engine = get_policy_engine()
            engine.invalidate_user_cache(target_user_id, tenant_id)
        except Exception:
            pass  # Cache miss is fine

        return {"success": True, "message": "Akses berhasil diperbarui"}


# =====================================================
# PERMISSIONS ROUTER (mounted at /api/permissions)
# =====================================================

permissions_router = APIRouter(prefix="/api/permissions", tags=["permissions"])


async def _fitur_tenant(tenant_id: str) -> list:
    """W0: flag fitur AKTIF tenant (V304). Gagal ambil koneksi = [] (fitur baru mati),
    tak pernah menggagalkan /me — izin tetap terkirim."""
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            return await fitur_aktif(conn, tenant_id)
    except Exception as e:
        logger.warning("[FITUR] koneksi gagal untuk tenant %s: %s -> features=[]", tenant_id, e)
        return []


@permissions_router.get("/me")
async def get_my_permissions(request: Request):
    """Get effective permissions for the current user (role + overrides merged)."""
    user_data = getattr(request.state, "user", {})
    user_id = user_data.get("user_id")
    tenant_id = user_data.get("tenant_id")
    if not user_id or not tenant_id:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

    try:
        from ..services.policy_engine_client import get_policy_engine

        engine = get_policy_engine()
        result = await engine.get_effective_permissions(user_id, tenant_id)
        return {"success": True, **result, "features": await _fitur_tenant(tenant_id)}
    except HTTPException:
        # 409/403 dari PolicyEngine adalah JAWABAN, bukan kecelakaan.
        raise
    except RuntimeError as e:
        # Dipersempit: HANYA "engine belum ter-inisialisasi", bukan semua
        # RuntimeError. Dulu `except RuntimeError` menangkap apa pun lalu
        # membalasnya dengan success:True + izin kosong.
        if "not initialized" not in str(e):
            logger.error(f"Error getting permissions (RuntimeError): {e}")
            raise HTTPException(status_code=500, detail="Failed to get permissions")

        # Fallback memakai resolusi KANONIK yang sama (menghormati status +
        # roles.is_active), dan TIDAK lagi mengembalikan izin kosong sebagai
        # keberhasilan: izin diambil sungguhan dari role_permissions.
        # impor LOKAL (pola sama dengan _peran_pengguna di atas). Dulu nama ini TAK diimpor sejak c3a27416 ->
        # NameError -> 500 TEPAT di keadaan terdegradasi yang ingin ditolong fallback ini (temuan BACKEND 26 Sep).
        from ..services.role_resolution import resolve_business_role

        pool = await get_pool()
        async with pool.acquire() as conn:
            role_code = await resolve_business_role(conn, user_id, tenant_id)
            perm_rows = await conn.fetch(
                """
                SELECT rp.module, rp.actions
                FROM role_permissions rp
                JOIN roles r ON r.id = rp.role_id
                WHERE r.code = $1 AND r.is_active = TRUE
                  AND r.tenant_id IN ('__SYSTEM__', $2)  -- sapuan tenant 26 Sep 2026
            """,
                role_code,
                tenant_id,
            )
            effective = {
                row["module"]: {
                    "actions": [a.strip() for a in row["actions"]],
                    "source": "role",
                }
                for row in perm_rows
            }
            return {
                "success": True,
                "role_code": role_code,
                "effective_permissions": effective,
                "features": await fitur_aktif(conn, tenant_id),
            }
    except Exception as e:
        logger.error(f"Error getting permissions: {e}")
        raise HTTPException(status_code=500, detail="Failed to get permissions")


# ---- PARITAS-4b (V516): Pengguna -> Akses Gudang (flag gelap akses_gudang_v1; OWNER saja, pola /overrides) ----

class AksesGudangBody(BaseModel):
    warehouse_ids: List[str] = []   # kosong = Semua gudang


async def _akses_gudang_siap(conn, request: Request, member_id: str, tulis: bool):
    from ..services import akses_gudang as AG
    from ..services.galat_berkode import GalatBerkode
    _validate_uuid(member_id, "member ID")
    user = _get_user_context(request)
    tid = user["tenant_id"]
    if not await AG.flag_nyala(conn, tid):
        raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Fitur akses gudang per pengguna belum aktif.")
    if tulis and await _get_user_role_code(conn, user["user_id"], tid) != "OWNER":
        raise GalatBerkode(403, "HANYA_OWNER", "Hanya Owner yang bisa mengubah akses gudang.")
    m = await conn.fetchrow("SELECT user_id FROM user_tenant_roles WHERE id = $1 AND tenant_id = $2", member_id, tid)
    if not m:
        raise GalatBerkode(404, "ANGGOTA_TIDAK_DITEMUKAN", "Anggota tim tidak ditemukan.")
    target = str(m["user_id"])
    peran = await _get_user_role_code(conn, target, tid)
    return user, tid, target, peran


@router.get("/{member_id}/warehouse-access")
async def get_member_warehouse_access(member_id: str, request: Request):
    from ..services import akses_gudang as AG
    pool = await get_pool()
    async with pool.acquire() as conn:
        _u, tid, target, peran = await _akses_gudang_siap(conn, request, member_id, False)
        semua = (peran or "").upper() in AG.PERAN_SEMUA
        g = [] if semua else await AG.daftar(conn, tid, target)
        return {"success": True, "data": {"gudang": g, "semua": semua or not g, "akses_text": "Semua gudang" if semua else AG.teks_akses(g),
                                          "terkunci": semua, "terkunci_text": f"{peran} selalu dapat semua gudang." if semua else None}}


async def _rencana_akses(conn, request, member_id, body):
    from ..services import akses_gudang as AG
    user, tid, target, peran = await _akses_gudang_siap(conn, request, member_id, True)
    if (peran or "").upper() in AG.PERAN_SEMUA:
        return user, tid, target, {"ok": False, "peringatan": [], "rencana": None,
                                   "blocks": [{"code": "PERAN_SEMUA_GUDANG", "status": 409, "message": f"{peran} selalu dapat semua gudang."}]}
    return user, tid, target, await AG.rencana_ganti(conn, tid, target, body.warehouse_ids)


@router.post("/{member_id}/warehouse-access/preview")
async def preview_member_warehouse_access(member_id: str, body: AksesGudangBody, request: Request):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        _u, _t, _g, r = await _rencana_akses(conn, request, member_id, body)
        return {"success": True, "data": r}


@router.put("/{member_id}/warehouse-access")
async def update_member_warehouse_access(member_id: str, body: AksesGudangBody, request: Request):
    from ..services import akses_gudang as AG
    from ..services.galat_berkode import GalatBerkode
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        user, tid, target, r = await _rencana_akses(conn, request, member_id, body)
        if not r["ok"]:
            b = r["blocks"][0]
            raise GalatBerkode(b["status"], b["code"], b["message"], field=b.get("field"))
        await AG.ganti(conn, tid, target, r["rencana"]["gudang"], user["user_id"])
        await _tulis_audit(conn, event="WAREHOUSE_ACCESS_CHANGED", actor_id=user["user_id"], tenant_id=tid, entity_type="team_member",
                           entity_id=member_id, metadata={"target_user_id": target, "dari": r["rencana"]["dari_text"], "ke": r["rencana"]["ke_text"]})
        return {"success": True, "data": r["rencana"]}


# ---- B5 Kas & Bank (V521): Pengguna -> Akses Rekening (flag gelap akses_rekening_v1; OWNER saja; pola akses gudang) ----

class AksesRekeningBody(BaseModel):
    bank_account_ids: List[str] = []   # kosong = Semua rekening


async def _akses_rekening_siap(conn, request: Request, member_id: str, tulis: bool):
    from ..services import akses_rekening as AR
    from ..services.galat_berkode import GalatBerkode
    _validate_uuid(member_id, "member ID")
    user = _get_user_context(request)
    tid = user["tenant_id"]
    if not await AR.flag_nyala(conn, tid):
        raise GalatBerkode(404, "FITUR_BELUM_AKTIF", "Fitur akses rekening per pengguna belum aktif.")
    if tulis and await _get_user_role_code(conn, user["user_id"], tid) != "OWNER":
        raise GalatBerkode(403, "HANYA_OWNER", "Hanya Owner yang bisa mengubah akses rekening.")
    m = await conn.fetchrow("SELECT user_id FROM user_tenant_roles WHERE id = $1 AND tenant_id = $2", member_id, tid)
    if not m:
        raise GalatBerkode(404, "ANGGOTA_TIDAK_DITEMUKAN", "Anggota tim tidak ditemukan.")
    target = str(m["user_id"])
    peran = await _get_user_role_code(conn, target, tid)
    return user, tid, target, peran


@router.get("/{member_id}/bank-account-access")
async def get_member_bank_account_access(member_id: str, request: Request):
    from ..services import akses_rekening as AR
    pool = await get_pool()
    async with pool.acquire() as conn:
        _u, tid, target, peran = await _akses_rekening_siap(conn, request, member_id, False)
        semua = (peran or "").upper() in AR.PERAN_SEMUA
        r = [] if semua else await AR.daftar(conn, tid, target)
        return {"success": True, "data": {"rekening": r, "semua": semua or not r, "akses_text": "Semua rekening" if semua else AR.teks_akses(r),
                                          "terkunci": semua, "terkunci_text": f"{peran} selalu dapat semua rekening." if semua else None}}


async def _rencana_akses_rekening(conn, request, member_id, body):
    from ..services import akses_rekening as AR
    user, tid, target, peran = await _akses_rekening_siap(conn, request, member_id, True)
    if (peran or "").upper() in AR.PERAN_SEMUA:
        return user, tid, target, {"ok": False, "peringatan": [], "rencana": None,
                                   "blocks": [{"code": "PERAN_SEMUA_REKENING", "status": 409, "message": f"{peran} selalu dapat semua rekening."}]}
    return user, tid, target, await AR.rencana_ganti(conn, tid, target, body.bank_account_ids)


@router.post("/{member_id}/bank-account-access/preview")
async def preview_member_bank_account_access(member_id: str, body: AksesRekeningBody, request: Request):
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction(readonly=True):
        _u, _t, _g, r = await _rencana_akses_rekening(conn, request, member_id, body)
        return {"success": True, "data": r}


@router.put("/{member_id}/bank-account-access")
async def update_member_bank_account_access(member_id: str, body: AksesRekeningBody, request: Request):
    from ..services import akses_rekening as AR
    from ..services.galat_berkode import GalatBerkode
    pool = await get_pool()
    async with pool.acquire() as conn, conn.transaction():
        user, tid, target, r = await _rencana_akses_rekening(conn, request, member_id, body)
        if not r["ok"]:
            b = r["blocks"][0]
            raise GalatBerkode(b["status"], b["code"], b["message"], field=b.get("field"))
        await AR.ganti(conn, tid, target, r["rencana"]["rekening"], user["user_id"])
        await _tulis_audit(conn, event="BANK_ACCOUNT_ACCESS_CHANGED", actor_id=user["user_id"], tenant_id=tid, entity_type="team_member",
                           entity_id=member_id, metadata={"target_user_id": target, "dari": r["rencana"]["dari_text"], "ke": r["rencana"]["ke_text"]})
        return {"success": True, "data": r["rencana"]}

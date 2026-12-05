import logging
import uuid
import jwt
from ..services import kunci_login_akun as KLA
from ..services import mfa_login as MFAL
from typing import Dict, Any, Optional
from fastapi import APIRouter, HTTPException, status, Request
from fastapi.responses import Response
from pydantic import BaseModel
from backend.api_gateway.app.services.auth_instance import auth_client
from backend.api_gateway.app.services.audit_logger import log_auth_event, AuditEventType
from backend.api_gateway.app.services.device_service import DeviceService
from backend.api_gateway.app.services.session_manager import (
    session_manager, detect_device_type, resolve_device_type, TIPE_KE_CLIENT_KIND)
from backend.api_gateway.app.services.role_resolution import (
    has_active_membership,
    list_active_tenant_roles,
    resolve_business_role,
    try_resolve_business_role,
)
import os
import asyncpg
import hashlib
import secrets
from fastapi import Depends
from backend.api_gateway.app.utils.rahasia_jwt import jwt_secret_wajib
from backend.api_gateway.app.services.fitur_parkir import fitur_belum_tersedia
from datetime import datetime, timedelta
from backend.api_gateway.libs.milkyhoop_prisma import Prisma

logger = logging.getLogger(__name__)
router = APIRouter()

# Prisma client for device management
prisma = Prisma()


def get_client_ip(request: Request) -> str:
    """IP klien tepercaya -- lihat utils/client_ip."""
    # SATU SUMBER. Dulu `XFF.split(",")[0]` -- elemen pertama XFF, dikirim
    # klien, bisa dipalsukan; nilai ini masuk audit_logs sebagai jejak.
    from ..utils.client_ip import get_client_ip as _tepercaya

    return _tepercaya(request)


# Initialize auth client

# =====================================================
# REQUEST/RESPONSE MODELS
# =====================================================


class RegisterRequest(BaseModel):
    email: str
    password: str
    name: Optional[str] = None
    username: Optional[str] = None


class LoginRequest(BaseModel):
    email: str
    password: str
    browser_id: Optional[str] = None  # Browser profile ID for device tracking
    device_fingerprint: Optional[str] = None  # Browser fingerprint
    client_kind: Optional[str] = None  # 'web_desktop' | 'web_mobile' (dua sesi 28 Sep); kosong -> UA


class ValidateTokenRequest(BaseModel):
    access_token: str


class AuthResponse(BaseModel):
    success: bool
    message: str
    data: Optional[Dict[str, Any]] = None


# =====================================================
# DB POOL FOR TENANT QUERIES
# =====================================================


async def get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


class SwitchTenantRequest(BaseModel):
    tenant_id: str


# =====================================================
# AUTHENTICATION ENDPOINTS
# =====================================================


@router.post("/register", response_model=AuthResponse, dependencies=[Depends(fitur_belum_tersedia)])  # F4: diparkir
async def register_user(request: RegisterRequest, http_request: Request):
    """User registration endpoint"""
    try:
        logger.info(f"Registration request for email: {request.email}")

        # Connect to auth service

        # Call registration service
        result = await auth_client.register_user(
            email=request.email,
            password=request.password,
            name=request.name,
            username=request.username,
        )

        if result["success"]:
            # Log successful registration
            await log_auth_event(
                event_type=AuditEventType.REGISTER,
                user_id=result["user_id"],
                ip_address=get_client_ip(http_request),
                user_agent=http_request.headers.get("user-agent"),
                success=True,
                metadata={"email": request.email},
            )

            return AuthResponse(
                success=True,
                message="Registration successful",
                data={
                    "user_id": result["user_id"],
                    "email": request.email,
                    "access_token": result["access_token"],
                    "refresh_token": result["refresh_token"],
                },
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=result["message"]
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Registration error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Registration failed due to server error",
        )
    finally:
        await auth_client.disconnect()


async def _selesaikan_login(result: dict, request: "LoginRequest", http_request: Request, device_id: str, device_type: str) -> "AuthResponse":
    """Bagian login SESUDAH kredensial (dan MFA bila wajib) lolos: daftar perangkat, sesi, audit, resolusi tenant/peran, token.
    Dipanggil dari /login (tanpa MFA) dan /login/mfa (sesudah kode benar) -> satu jalur, perilaku sama."""
    # ===== DEVICE REGISTRATION (BLOCKING) =====
    # Register device FIRST to send WebSocket force_logout to existing sessions
    # Pass the same device_id so DB record ID matches JWT/Redis/WebSocket
    try:
        await prisma.connect()
        device_service = DeviceService(prisma)
        db_device_id = await device_service.register_device(
            user_id=result["user_id"],
            tenant_id=result["tenant_id"],
            device_type=device_type,
            browser_id=request.browser_id or str(uuid.uuid4()),
            device_fingerprint=request.device_fingerprint,
            user_agent=http_request.headers.get("User-Agent"),
            refresh_token_hash=DeviceService.hash_refresh_token(
                result["refresh_token"]
            ),
            ip_address=get_client_ip(http_request),
            device_id=device_id,  # Pass same device_id for consistent ID
        )
        logger.info(
            f"✅ Device registered in DB: {db_device_id[:8]}... (should match JWT device_id)"
        )
    except Exception as e:
        logger.error(f"Device registration failed (BLOCKING): {e}")
        # Continue even if device registration fails - session enforcement via Redis still works
    finally:
        await prisma.disconnect()

    # ===== SESSION ENFORCEMENT (per device_type) =====
    # set_active_device replaces ONLY the same device_type; phone (mobile) + desktop (web) coexist.
    session_manager.set_active_device(
        user_id=result["user_id"], device_type=device_type, device_id=device_id
    )
    logger.info(
        f"✅ Session activated: user={result['user_id'][:8]}..., device={device_id[:8]}..., type={device_type}"
    )

    # Log successful login
    await log_auth_event(
        event_type=AuditEventType.LOGIN,
        user_id=result["user_id"],
        ip_address=get_client_ip(http_request),
        user_agent=http_request.headers.get("user-agent"),
        success=True,
        metadata={
            "email": result["email"],
            "tenant_id": result.get("tenant_id"),
            "device_id": device_id,
            "device_type": device_type,
        },
    )

    # --- Resolve tenant: last_active > primary ---
    raw_tenant_id = result["tenant_id"]
    resolved_tenant_id = raw_tenant_id
    # DULU: = "OWNER". Itu membuat SETIAP kegagalan di blok bawah —
    # termasuk exception apa pun — berakhir sebagai OWNER. Jalur ini
    # gagal KE ATAS, arah yang salah untuk otorisasi.
    business_role_code = None

    try:
        _tpool = await get_pool()
        async with _tpool.acquire() as conn:
            await conn.execute("SET LOCAL app.tenant_id = 'SYSTEM'")
            user_row = await conn.fetchrow(
                'SELECT last_active_tenant_id FROM "User" WHERE id = $1',
                result["user_id"],
            )
            last_active = (
                user_row["last_active_tenant_id"] if user_row else None
            )

            if last_active and last_active != raw_tenant_id:
                # Pembaca KELIMA — ditulis tanpa prefix `utr.` sehingga
                # luput dari grep pertama. Karena predikatnya selalu
                # miss, last_active_tenant_id dihapus di SETIAP login.
                has_access = await has_active_membership(
                    conn, result["user_id"], last_active
                )
                if has_access:
                    tenant_ok = await conn.fetchval(
                        'SELECT EXISTS(SELECT 1 FROM "Tenant" WHERE id = $1 AND suspended_at IS NULL)',
                        last_active,
                    )
                    if tenant_ok:
                        resolved_tenant_id = last_active
                    else:
                        await conn.execute(
                            'UPDATE "User" SET last_active_tenant_id = NULL WHERE id = $1',
                            result["user_id"],
                        )
                else:
                    await conn.execute(
                        'UPDATE "User" SET last_active_tenant_id = NULL WHERE id = $1',
                        result["user_id"],
                    )

            # Resolusi peran — SATU sumber, NOL tebakan.
            # Cabang lama `elif resolved_tenant_id == raw_tenant_id:
            # "OWNER"` DIHAPUS, bukan diperbaiki: ia menjawab
            # "aku tak tahu" dengan hak tertinggi, dan itulah mekanisme
            # eskalasi saat anggota dihapus (User.tenantId tak ikut
            # dibersihkan, jadi syaratnya selalu terpenuhi).
            # Cabang `else: "VIEWER"` juga dihapus — menebak ke bawah
            # tetap menebak.
            business_role_code = await resolve_business_role(
                conn, result["user_id"], resolved_tenant_id
            )
    except HTTPException:
        # 409/403 dari resolve_business_role adalah JAWABAN, bukan
        # kecelakaan. Menelannya di sini akan mengembalikan
        # gagal-ke-atas lewat pintu belakang.
        raise
    except Exception as e:
        logger.warning(f"[login] Failed to resolve last_active_tenant: {e}")
        raise HTTPException(
            status_code=500,
            detail="Gagal memuat peran akun. Silakan coba lagi.",
        )

    # Re-generate tokens if tenant changed
    if resolved_tenant_id != raw_tenant_id:
        # F4: dulu AKSES dan REFRESH diganti JWT gateway; refresh itu TAK tersimpan di refresh_tokens dan
        # TAK tertaut user_devices -> pengguna multi-tenant TAK PERNAH bisa refresh. Kini hanya AKSES yang
        # ditandatangani ulang (tenant hasil resolusi + klaim perangkat); refresh gRPC dipertahankan dan
        # tenant tersimpannya disamakan (refresh berikutnya tetap di tenant ini).
        _js = jwt_secret_wajib()
        now = datetime.utcnow()
        ap = {
            "user_id": result["user_id"],
            "tenant_id": resolved_tenant_id,
            "role": result["role"],
            "email": result["email"],
            "username": result["name"] or result["email"],
            "token_type": "access",
            "device_id": device_id,
            "device_type": device_type,
            "iat": now,
            "exp": now + timedelta(days=7),
            "nbf": now,
        }
        result["access_token"] = jwt.encode(ap, _js, algorithm="HS256")
        _tp = await get_pool()
        async with _tp.acquire() as _c:
            await _c.execute(
                "UPDATE refresh_tokens SET tenant_id = $1 WHERE token_hash = $2 AND user_id = $3",
                resolved_tenant_id,
                hashlib.sha256(result["refresh_token"].encode()).hexdigest(),
                result["user_id"],
            )

    return AuthResponse(
        success=True,
        message="Login successful",
        data={
            "user_id": result["user_id"],
            "email": result["email"],
            "name": result["name"],
            "role": result["role"],
            "tenant_id": resolved_tenant_id,
            "access_token": result["access_token"],
            "refresh_token": result["refresh_token"],
            "device_id": device_id,
            "device_type": device_type,
            "client_kind": TIPE_KE_CLIENT_KIND.get(device_type, "web_desktop"),  # kelas sesi (dua sesi 28 Sep)
            "business_role_code": business_role_code,
        },
    )


@router.post("/login", response_model=AuthResponse)
async def login_user(request: LoginRequest, http_request: Request):
    """
    User login endpoint with device registration for single session enforcement.

    Mobile web login will:
    1. Authenticate user via auth_service
    2. Register device (kicks existing mobile sessions + cascade kicks web sessions)
    3. Return tokens + device_id for WebSocket connection
    """
    try:
        logger.info(f"Login request for email: {request.email}")
        await KLA.cek(request.email)  # kontrol-akun: akun terkunci -> 429 sebelum sandi diperiksa

        # Generate device_id BEFORE calling auth_service
        # This ensures device_id is embedded in JWT
        device_id = str(uuid.uuid4())
        # 21 Sep 2026: detect device_type from User-Agent (was hardcoded "mobile"). Phone+desktop coexist.
        # 28 Sep 2026: client_kind dari FE menang (HP "situs desktop"/iPadOS mengirim UA Mac -> dulu 'web').
        device_type = resolve_device_type(request.client_kind, http_request.headers.get("User-Agent"))

        # Call login service with device claims
        result = await auth_client.login_user(
            email=request.email,
            password=request.password,
            device_id=device_id,
            device_type=device_type,
        )

        if result["success"]:
            await KLA.berhasil(request.email)
            if await MFAL.wajib(result["user_id"], result["tenant_id"]):
                tok = await MFAL.simpan_tunda({"result": result, "login": request.model_dump(exclude={"password"}),
                                               "device_id": device_id, "device_type": device_type})
                return AuthResponse(success=True, message="MFA_REQUIRED",
                                    data={"mfa_required": True, "mfa_token": tok, "berlaku_dtk": MFAL.TTL_DTK,
                                          "pesan": "Masukkan kode 6 digit dari aplikasi autentikator atau kode cadangan."})
            return await _selesaikan_login(result, request, http_request, device_id, device_type)
        else:
            # Status mengikuti SEBAB, bukan satu ukuran untuk semua.
            # 401 hanya untuk kredensial yang memang salah; kegagalan layanan
            # bukan salah pengguna dan tak boleh menyuruhnya membetulkan ketikan.
            _ec = result.get("error_code")
            _status = {
                "AUTH_SERVICE_UNAVAILABLE": status.HTTP_503_SERVICE_UNAVAILABLE,
                "AUTH_INTERNAL_ERROR": status.HTTP_500_INTERNAL_SERVER_ERROR,
            }.get(_ec, status.HTTP_401_UNAUTHORIZED)
            if _status == status.HTTP_401_UNAUTHORIZED and await KLA.gagal(request.email):  # kontrol-akun: hanya kredensial salah
                await log_auth_event(  # audit: percobaan ini MENGUNCI akun (yang ditolak saat terkunci tercatat di except di bawah)
                    event_type=AuditEventType.FAILED_LOGIN, ip_address=get_client_ip(http_request),
                    user_agent=http_request.headers.get("user-agent"), success=False, error_message="ACCOUNT_LOCKED",
                    metadata={"email": request.email, "akun_dikunci": True, "durasi_dtk": KLA.KUNCI_DTK})
            raise HTTPException(
                status_code=_status,
                detail={
                    "error_code": _ec or "INVALID_CREDENTIALS",
                    "message": result["message"],
                },
            )

    except HTTPException as http_exc:
        # Log failed login (HTTP exceptions like 401)
        await log_auth_event(
            event_type=AuditEventType.FAILED_LOGIN,
            ip_address=get_client_ip(http_request),
            user_agent=http_request.headers.get("user-agent"),
            success=False,
            error_message=str(http_exc.detail),
            metadata={"email": request.email},
        )
        raise
    except Exception as e:
        # Log failed login (server errors)
        logger.error(f"Login error: {e}")
        await log_auth_event(
            event_type=AuditEventType.FAILED_LOGIN,
            ip_address=get_client_ip(http_request),
            user_agent=http_request.headers.get("user-agent"),
            success=False,
            error_message=str(e),
            metadata={"email": request.email},
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Login failed due to server error",
        )
    finally:
        await auth_client.disconnect()


class LoginMfaRequest(BaseModel):
    mfa_token: str
    code: str


@router.post("/login/mfa", response_model=AuthResponse)
async def login_mfa(body: LoginMfaRequest, http_request: Request):
    """Langkah kedua login ber-MFA (flag mfa_login_v1): kode TOTP / cadangan -> selesaikan login lewat jalur yang SAMA dgn /login."""
    data = await MFAL.ambil(body.mfa_token)
    result, login = data["result"], data["login"]
    jenis = await MFAL.cek_kode(result["user_id"], body.code)
    if not jenis:
        sisa = await MFAL.catat_salah(body.mfa_token, data)
        await log_auth_event(event_type=AuditEventType.FAILED_LOGIN, user_id=result["user_id"], ip_address=get_client_ip(http_request),
                             user_agent=http_request.headers.get("user-agent"), success=False, error_message="MFA_SALAH",
                             metadata={"email": result["email"], "sisa": sisa})
        raise HTTPException(status_code=401, detail={"error_code": "MFA_SALAH" if sisa else "MFA_KEDALUWARSA",
                                                     "message": f"Kode salah. Sisa {sisa} percobaan." if sisa else "Terlalu banyak kode salah. Silakan masuk lagi."})
    if not await MFAL.pakai(body.mfa_token):
        raise HTTPException(status_code=401, detail={"error_code": "MFA_KEDALUWARSA", "message": "Sesi verifikasi berakhir. Silakan masuk lagi."})
    try:
        return await _selesaikan_login(result, LoginRequest(password="", **login), http_request, data["device_id"], data["device_type"])
    finally:
        await auth_client.disconnect()


class LupaSandiRequest(BaseModel):
    email: str


class AturUlangSandiRequest(BaseModel):
    token: str
    password: str


@router.post("/forgot-password", response_model=AuthResponse)
async def lupa_sandi(body: LupaSandiRequest, http_request: Request):
    """Minta tautan atur ulang sandi (flag reset_sandi_v1). Jawaban SAMA untuk email ada/tidak (tanpa orakel akun)."""
    from ..services import reset_sandi as RS
    from ..services.email_service import FRONTEND_URL, EmailDeliveryUnavailable, send_password_reset_email
    pool = await get_pool()
    async with pool.acquire() as conn:
        hasil = await RS.buat_token(conn, body.email, get_client_ip(http_request))
    if hasil:
        email, tok = hasil
        try:
            await send_password_reset_email(email, f"{FRONTEND_URL}/reset-sandi?token={tok}")
        except EmailDeliveryUnavailable as e:
            logger.error(f"reset sandi: email gagal ({type(e).__name__})")   # jawaban tetap sama: tanpa orakel
        await log_auth_event(event_type=AuditEventType.PASSWORD_RESET,
                             ip_address=get_client_ip(http_request), user_agent=http_request.headers.get("user-agent"), success=True,
                             metadata={"aksi": "minta_reset_sandi", "email": email})
    return AuthResponse(success=True, message=RS.PESAN_UMUM)


@router.post("/reset-password", response_model=AuthResponse)
async def atur_ulang_sandi(body: AturUlangSandiRequest, http_request: Request):
    """Pakai token dari email -> sandi baru; semua sesi & refresh token dicabut; kunci login akun dibersihkan."""
    from ..services import reset_sandi as RS
    pool = await get_pool()
    async with pool.acquire() as conn:
        user_id, email = await RS.atur_ulang(conn, body.token, body.password)
    session_manager.revoke_all(user_id)
    await KLA.berhasil(email)
    await log_auth_event(event_type=AuditEventType.PASSWORD_RESET,
                         user_id=user_id, ip_address=get_client_ip(http_request), user_agent=http_request.headers.get("user-agent"),
                         success=True, metadata={"aksi": "reset_sandi_selesai"})
    return AuthResponse(success=True, message="Sandi berhasil diubah. Silakan masuk dengan sandi baru.")


@router.post("/validate", response_model=AuthResponse)
async def validate_token(request: ValidateTokenRequest):
    """Token validation endpoint"""
    try:
        logger.info("Token validation request")

        # Connect to auth service

        # Call token validation service
        result = await auth_client.validate_token(request.access_token)

        if result["valid"]:
            return AuthResponse(
                success=True,
                message="Token is valid",
                data={
                    "user_id": result["user_id"],
                    "tenant_id": result["tenant_id"],
                    "role": result["role"],
                    "expires_at": result["expires_at"],
                },
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail=result["message"]
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Token validation error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Token validation failed due to server error",
        )
    finally:
        await auth_client.disconnect()


# Audit izin usul B (25 Sep 2026): profil HANYA milik diri sendiri. Dulu login
# apa pun membaca email/nama/role pengguna LAIN (tenant mana pun) asal tahu
# UUID-nya (rute SKIP izin; FE 0 pemakai). Jawaban untuk "orang lain" SAMA
# PERSIS dengan "tak ada" -- dan layanan auth tak dipanggil untuk orang lain --
# supaya rute ini tak bisa dipakai sebagai oracle keberadaan pengguna.
PROFIL_TAK_DITEMUKAN = "Profil tidak ditemukan"


@router.get("/profile/{user_id}", response_model=AuthResponse)
async def get_user_profile(user_id: str, request: Request):
    """Profil pengguna yang sedang login (hanya diri sendiri)."""
    try:
        pemanggil = (getattr(request.state, "user", None) or {}).get("user_id")
        if not pemanggil or str(user_id) != str(pemanggil):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=PROFIL_TAK_DITEMUKAN
            )

        # Call profile service
        result = await auth_client.get_user_profile(user_id)

        if result["success"]:
            return AuthResponse(
                success=True,
                message="Profile retrieved successfully",
                data={
                    "user_id": result["user_id"],
                    "email": result["email"],
                    "name": result["name"],
                    "username": result["username"],
                    "role": result["role"],
                },
            )
        else:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail=PROFIL_TAK_DITEMUKAN
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Get profile error: {e}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Get profile failed due to server error",
        )
    finally:
        await auth_client.disconnect()


@router.get("/health")
async def auth_health_check():
    """Auth service health check"""
    try:
        await auth_client.disconnect()
        return {"status": "healthy", "service": "auth"}
    except Exception as e:
        logger.error(f"Auth health check failed: {e}")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Auth service unavailable",
        )


@router.get("/verify", status_code=204)
async def verify_session(request: Request):
    """
    Lightweight session verification endpoint (204 No Content).

    Used by frontend visibilitychange listener to check if session is still valid.
    Auth middleware handles the actual validation:
    - Validates JWT signature & expiration
    - Checks device_id in JWT against Redis session authority
    - Returns 401 SESSION_REPLACED if session was taken over

    If request reaches this endpoint, session is valid.
    Returns 204 (no body) for minimal overhead.
    """
    logger.debug(
        f"Session verify ping from user: {getattr(request.state, 'user', {}).get('user_id', 'unknown')[:8]}..."
    )
    return Response(status_code=204)


# =====================================================
# MULTI-TENANT ENDPOINTS
# =====================================================



@router.get("/tenants")
async def list_user_tenants(request: Request):
    user_data = getattr(request.state, "user", {})
    user_id = user_data.get("user_id")
    tenant_id = user_data.get("tenant_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("SET LOCAL app.tenant_id = 'SYSTEM'")
        user_row = await conn.fetchrow(
            'SELECT "tenantId" FROM "User" WHERE id = $1', user_id
        )
        primary_tenant_id = user_row["tenantId"] if user_row else None
        # Tebakan KEDUA (dulu): tenant utama tanpa baris peran diberi "OWNER".
        # Dihapus — daftar tenant harus mencerminkan keanggotaan NYATA.
        tenant_roles = await list_active_tenant_roles(conn, user_id)
        tenant_ids = list(tenant_roles.keys())
        if not tenant_ids:
            return {"tenants": [], "current_tenant_id": tenant_id}
        tenant_rows = await conn.fetch(
            'SELECT id, display_name, logo_url FROM "Tenant" '
            "WHERE id = ANY($1) AND suspended_at IS NULL",
            tenant_ids,
        )
        tenants = []
        for t in tenant_rows:
            tenants.append(
                {
                    "tenant_id": t["id"],
                    "display_name": t["display_name"],
                    "logo_url": t["logo_url"],
                    "role_code": tenant_roles.get(t["id"], "VIEWER"),
                    "is_active": t["id"] == tenant_id,
                }
            )
        tenants.sort(key=lambda x: (not x["is_active"], x["display_name"]))
        return {"tenants": tenants, "current_tenant_id": tenant_id}


@router.post("/switch-tenant")
async def switch_tenant(request: Request, body: SwitchTenantRequest):
    user_data = getattr(request.state, "user", {})
    user_id = user_data.get("user_id")
    user_email = user_data.get("email")
    target_tenant_id = body.tenant_id
    if not user_id:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")

    pool = await get_pool()
    async with pool.acquire() as conn:
        await conn.execute("SET LOCAL app.tenant_id = 'SYSTEM'")
        user_row = await conn.fetchrow(
            'SELECT "tenantId", name, role FROM "User" WHERE id = $1', user_id
        )
        if not user_row:
            raise HTTPException(status_code=404, detail="User not found")
        primary_tenant_id = user_row["tenantId"]
        user_name = user_row["name"] or user_email or ""
        subscription_role = user_row["role"] or "FREE"

        tenant_row = await conn.fetchrow(
            'SELECT id FROM "Tenant" WHERE id = $1 AND suspended_at IS NULL',
            target_tenant_id,
        )
        if not tenant_row:
            raise HTTPException(status_code=404, detail="Tenant not found or suspended")

        # Tebakan KETIGA (dulu): pindah ke tenant utama otomatis jadi "OWNER"
        # tanpa memeriksa baris peran. Dihapus.
        role_code = await try_resolve_business_role(conn, user_id, target_tenant_id)

        if not role_code:
            raise HTTPException(status_code=403, detail="Anda tidak punya akses ke data usaha ini.")

        await conn.execute(
            'UPDATE "User" SET last_active_tenant_id = $1 WHERE id = $2',
            target_tenant_id,
            user_id,
        )

    # F4: dulu token AKSES tanpa klaim perangkat (lolos kill switch) + refresh JWT yang TAK tersimpan (refresh
    # sesudah ganti tenant SELALU gagal). Kini: klaim perangkat dari sesi pemanggil; refresh DIPUTAR — token opak
    # baru tersimpan (tenant tujuan), user_devices menunjuk ke hash-nya, token lama dicabut. FE tak berubah
    # (setTokens(access, refresh) menerima pasangan baru seperti dulu).
    device_id = user_data.get("device_id")
    device_type = user_data.get("device_type")
    if not device_id or not device_type:
        raise HTTPException(status_code=401, detail={"code": "SESSION_INVALID",
                                                     "message": "Sesi tidak dikenal. Silakan masuk lagi."})
    now = datetime.utcnow()
    access_payload = {
        "user_id": user_id,
        "tenant_id": target_tenant_id,
        "role": subscription_role,
        "email": user_email,
        "username": user_name,
        "token_type": "access",
        "device_id": device_id,
        "device_type": device_type,
        "iat": now,
        "exp": now + timedelta(days=7),
        "nbf": now,
    }
    access_token = jwt.encode(access_payload, jwt_secret_wajib(), algorithm="HS256")
    refresh_token = await _putar_refresh_perangkat(user_id, target_tenant_id, device_id)
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "tenant_id": target_tenant_id,
        "role_code": role_code,
    }


async def _putar_refresh_perangkat(user_id: str, tenant_id: str, device_id: str) -> str:
    """Refresh token opak BARU untuk perangkat ini (format sama dengan auth_service: disimpan sebagai sha256).
    Satu transaksi: sisip baru -> cabut yang lama milik perangkat -> user_devices menunjuk yang baru."""
    baru = secrets.token_urlsafe(48)
    h = hashlib.sha256(baru.encode()).hexdigest()
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            dev = await conn.fetchrow(
                "SELECT refresh_token_hash FROM user_devices WHERE id = $1 AND user_id = $2 AND is_active FOR UPDATE",
                device_id, user_id,
            )
            if not dev:
                raise HTTPException(status_code=401, detail={"code": "SESSION_INVALID",
                                                             "message": "Sesi tidak dikenal. Silakan masuk lagi."})
            await conn.execute(
                """INSERT INTO refresh_tokens (user_id, tenant_id, token_hash, expires_at, device_info)
                   VALUES ($1, $2, $3, now() + interval '30 days', 'switch-tenant')""",
                user_id, tenant_id, h,
            )
            if dev["refresh_token_hash"]:
                await conn.execute(
                    "UPDATE refresh_tokens SET revoked_at = now() WHERE token_hash = $1 AND user_id = $2 AND revoked_at IS NULL",
                    dev["refresh_token_hash"], user_id,
                )
            await conn.execute(
                "UPDATE user_devices SET refresh_token_hash = $1, tenant_id = $2 WHERE id = $3 AND user_id = $4",
                h, tenant_id, device_id, user_id,
            )
    return baru


# =====================================================
# WEEK 2 DAY 4: TOKEN REFRESH & SESSION MANAGEMENT
# =====================================================


class RefreshTokenRequest(BaseModel):
    refresh_token: str


class LogoutRequest(BaseModel):
    refresh_token: Optional[str] = None
    logout_all_devices: bool = False


class SessionResponse(BaseModel):
    session_id: str
    device: Optional[str] = "Unknown"
    ip_address: Optional[str] = None
    created_at: Optional[str] = None
    last_active: Optional[str] = None


def _tanda_ulang_dengan_perangkat(akses: str, user_id: str, device_id: str, device_type: str) -> str:
    """F4: token akses dari gRPC RefreshToken tak membawa klaim perangkat. Diverifikasi (tanda tangan + exp), dipastikan
    milik pengguna perangkat itu, lalu ditandatangani ulang dengan device_id/device_type."""
    rahasia = jwt_secret_wajib()
    muatan = jwt.decode(akses, rahasia, algorithms=["HS256"])
    if str(muatan.get("user_id")) != str(user_id):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                            detail={"code": "SESSION_INVALID", "message": "Sesi tidak dikenal. Silakan masuk lagi."})
    muatan["device_id"] = device_id
    muatan["device_type"] = device_type
    return jwt.encode(muatan, rahasia, algorithm="HS256")


@router.post("/refresh", response_model=AuthResponse)
async def refresh_access_token(data: RefreshTokenRequest, http_request: Request):
    """
    Refresh access token using refresh token

    Request:
        - refresh_token: Valid refresh token

    Response:
        - success: Boolean
        - access_token: New JWT access token
        - refresh_token: New refresh token
        - expires_at: Token expiration timestamp

    Security:
        - Checks session authority before allowing refresh
        - Prevents zombie sessions from refreshing tokens
    """
    try:
        logger.info("Token refresh request received")

        # ===== SESSION AUTHORITY CHECK (KRITIS) — F4 =====
        # Refresh token dari login gRPC itu OPAK (bukan JWT): dekode lama selalu gagal ("Could not decode") dan
        # cek sesi DILEWATI; akses baru dari gRPC pun TANPA klaim perangkat (lolos kill switch). Kini perangkat
        # dicari lewat sha256(refresh) di user_devices (tautan yang ditulis login/ganti tenant).
        _h = hashlib.sha256(data.refresh_token.encode()).hexdigest()
        try:
            _pool = await get_pool()
            async with _pool.acquire() as _c:
                dev = await _c.fetchrow(
                    "SELECT id, user_id, device_type FROM user_devices WHERE refresh_token_hash = $1 AND is_active",
                    _h,
                )
                _ada_user = await _c.fetchval('SELECT 1 FROM "User" WHERE id = $1', dev["user_id"]) if dev else None
        except Exception as _dbe:
            logger.warning(f"[refresh] cek perangkat gagal (503): {type(_dbe).__name__}")
            raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                                detail="Layanan autentikasi sementara tidak tersedia")
        if not dev:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail={"code": "SESSION_INVALID", "message": "Sesi tidak dikenal. Silakan masuk lagi."})
        user_id, device_id, device_type = dev["user_id"], dev["id"], dev["device_type"]
        if not session_manager.is_session_valid(user_id, device_type, device_id):
            logger.warning(f"🚫 Refresh blocked: session replaced for user {user_id[:8]}..., type={device_type}")
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED,
                                detail="Session telah digantikan di perangkat lain")
        if _ada_user is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="User tidak ditemukan")

        # Call auth service
        result = await auth_client.refresh_token(data.refresh_token)

        if result.get("success"):
            logger.info("Token refreshed successfully")

            # Log successful token refresh
            await log_auth_event(
                event_type=AuditEventType.TOKEN_REFRESH,
                user_id=result.get("user_id"),
                ip_address=get_client_ip(http_request),
                user_agent=http_request.headers.get("user-agent"),
                success=True,
            )

            return AuthResponse(
                success=True,
                message="Token refreshed successfully",
                data={
                    "access_token": _tanda_ulang_dengan_perangkat(result["access_token"], user_id, device_id, device_type),
                    "refresh_token": result["refresh_token"],
                    "expires_at": result.get("expires_at"),
                },
            )
        else:
            error_msg = result.get("error", "Token refresh failed")
            logger.warning(f"Token refresh failed: {error_msg}")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail=error_msg
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in refresh endpoint: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Token refresh error: {str(e)}",
        )


def _pengguna_jwt(http_request: Request) -> str:
    """user_id dari JWT (AuthMiddleware), BUKAN dari query. 26 Sep 2026: dulu
    /sessions GET/DELETE memakai ?user_id= -> login mana pun bertindak atas sesi
    pengguna LAIN."""
    u = getattr(http_request.state, "user", None) or {}
    if not u.get("user_id"):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication required")
    return str(u["user_id"])


async def _identitas_logout(http_request: Request, refresh_token: Optional[str]) -> Optional[str]:
    """Identitas logout yang TERBUKTI (26 Sep 2026, audit sesi).

    /api/auth/logout ada di public_paths (FE memanggil TANPA Authorization, hanya
    ?user_id + refresh_token) dan dulu mempercayai ?user_id -> siapa pun tanpa token
    memaksa-keluar pengguna mana pun dan (logout_all_devices) mencabut SEMUA
    refresh token-nya. Kini identitas = (a) Bearer JWT sah, atau (b) refresh
    token HIDUP di DB (hash SHA-256 sama dengan auth_service). ?user_id diabaikan.
    """
    auth = http_request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            v = await auth_client.validate_token(auth[7:].strip())
            if v.get("valid") and v.get("user_id"):
                return str(v["user_id"])
        except Exception:
            pass
    if refresh_token:
        import hashlib

        h = hashlib.sha256(refresh_token.encode()).hexdigest()
        try:
            pool = await get_pool()
            uid = await pool.fetchval(
                "SELECT user_id FROM refresh_tokens WHERE token_hash = $1 "
                "AND revoked_at IS NULL AND expires_at > now()",
                h,
            )
            if uid:
                return str(uid)
        except Exception as e:
            logger.error(f"[logout] cek refresh token gagal: {type(e).__name__}")
    return None


async def _perangkat_logout(http_request: Request, refresh_token: Optional[str], user_id: str):
    """(device_id, device_type) sesi yang keluar: klaim Bearer sah, atau baris user_devices milik user ini yang
    menunjuk sha256(refresh) (tautan yang ditulis login/refresh/ganti tenant). Tak terbukti -> None."""
    auth = http_request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        try:
            v = await auth_client.validate_token(auth[7:].strip())
            if v.get("valid") and str(v.get("user_id")) == str(user_id) and v.get("device_id") \
                    and v.get("device_type") in ("web", "mobile"):
                return str(v["device_id"]), v["device_type"]
        except Exception:
            pass
    if refresh_token:
        h = hashlib.sha256(refresh_token.encode()).hexdigest()
        try:
            pool = await get_pool()
            row = await pool.fetchrow(
                "SELECT id, device_type FROM user_devices WHERE refresh_token_hash = $1 AND user_id = $2 "
                "ORDER BY is_active DESC, created_at DESC LIMIT 1", h, str(user_id))
            if row and row["device_type"] in ("web", "mobile"):
                return str(row["id"]), row["device_type"]
        except Exception as e:
            logger.error(f"[logout] cek perangkat gagal: {type(e).__name__}")
    return None


@router.get("/sessions")
async def list_user_sessions(http_request: Request, user_id: Optional[str] = None):
    """
    List all active sessions for authenticated user

    Query Parameters:
        - user_id: User ID (from JWT token in production)

    Response:
        - success: Boolean
        - sessions: List of active sessions
        - total: Total session count
    """
    user_id = _pengguna_jwt(http_request)  # ?user_id diabaikan
    try:
        logger.info(f"Listing sessions for user: {user_id}")

        # Call auth service
        result = await auth_client.list_active_sessions(user_id)

        if result.get("success"):
            logger.info(f"Found {result.get('total', 0)} active sessions")
            return {
                "success": True,
                "data": {"sessions": result["sessions"], "total": result["total"]},
            }
        else:
            error_msg = result.get("error", "Failed to list sessions")
            logger.warning(f"List sessions failed: {error_msg}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in list sessions endpoint: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"List sessions error: {str(e)}",
        )


@router.delete("/sessions/{session_id}")
async def revoke_user_session(session_id: str, http_request: Request, user_id: Optional[str] = None):
    """
    Revoke a specific user session (logout from device)

    Path Parameters:
        - session_id: Session ID to revoke

    Query Parameters:
        - user_id: User ID (from JWT token in production)

    Response:
        - success: Boolean
        - message: Success message
    """
    user_id = _pengguna_jwt(http_request)  # ?user_id diabaikan
    try:
        logger.info(f"Revoking session {session_id} for user {user_id}")

        # Call auth service
        result = await auth_client.revoke_session(session_id, user_id)

        if result.get("success"):
            logger.info(f"Session {session_id} revoked successfully")

            # Log session revocation
            await log_auth_event(
                # SESSION_REVOKED tak ada di enum -> dulu rute ini SELALU 500 sesudah
                # mencabut (ditemukan tes 26 Sep 2026). TOKEN_REVOKE = anggota yang ada.
                event_type=AuditEventType.TOKEN_REVOKE,
                user_id=user_id,
                ip_address=get_client_ip(http_request),
                user_agent=http_request.headers.get("user-agent"),
                success=True,
                metadata={"session_id": session_id},
            )

            return {
                "success": True,
                "message": result.get("message", "Session revoked successfully"),
            }
        else:
            error_msg = result.get("error", "Failed to revoke session")
            logger.warning(f"Revoke session failed: {error_msg}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in revoke session endpoint: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Revoke session error: {str(e)}",
        )


@router.post("/logout", response_model=AuthResponse)
async def logout_user(data: LogoutRequest, http_request: Request, user_id: Optional[str] = None):
    """
    Logout user - revoke refresh token(s) + session

    Query Parameters:
        - user_id: User ID (from JWT token in production)

    Request Body:
        - refresh_token: Specific token to revoke (optional)
        - logout_all_devices: If true, logout from all devices

    Response:
        - success: Boolean
        - message: Success message
        - revoked_tokens: Number of tokens revoked
    """
    # ?user_id TIDAK dipercaya (lihat _identitas_logout). Tanpa bukti -> 401, NOL pencabutan.
    user_id = await _identitas_logout(http_request, data.refresh_token)
    if not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail={"code": "LOGOUT_UNPROVEN", "message": "Sesi tidak dapat diverifikasi"},
        )
    try:
        logger.info(f"Logout request for user: {user_id}")

        # Dua sesi (28 Sep 2026, diukur lewat journey): /logout ada di public_paths & FE memanggilnya TANPA
        # Authorization -> request.state.user kosong -> dulu device_type SELALU "web" -> logout dari HP mencabut sesi
        # DESKTOP (cabang "mobile" = kode mati). Kini perangkat = bukti logout itu sendiri (_perangkat_logout).
        perangkat = await _perangkat_logout(http_request, data.refresh_token, user_id)
        device_type = perangkat[1] if perangkat else None

        # ===== SESSION REVOCATION =====
        if data.logout_all_devices:
            session_manager.revoke_all(user_id)
            logger.info(f"✅ All sessions revoked for user {user_id[:8]}...")
        elif perangkat:
            # HANYA bila perangkat ini masih pemegang kelasnya: logout dari sesi yang sudah digantikan tak boleh
            # mencabut sesi sekelas yang LEBIH BARU, apalagi kelas lain.
            dicabut = session_manager.revoke_device_if_current(user_id, perangkat[1], perangkat[0])
            logger.info(f"✅ logout {perangkat[1]}: sesi Redis dicabut={dicabut} user={user_id[:8]}...")
        else:
            logger.info(f"logout tanpa bukti perangkat: sesi Redis tak disentuh user={user_id[:8]}...")

        # Call auth service to revoke refresh tokens
        result = await auth_client.logout(
            user_id=user_id,
            refresh_token=data.refresh_token,
            logout_all_devices=data.logout_all_devices,
        )

        if result.get("success"):
            logger.info(f"User {user_id} logged out successfully")

            # Log logout event
            await log_auth_event(
                event_type=AuditEventType.LOGOUT,
                user_id=user_id,
                ip_address=get_client_ip(http_request),
                user_agent=http_request.headers.get("user-agent"),
                success=True,
                metadata={
                    "logout_all_devices": data.logout_all_devices,
                    "device_type": device_type,
                    "revoked_tokens": result.get("revoked_tokens", 0),
                },
            )

            return AuthResponse(
                success=True,
                message=result.get("message", "Logged out successfully"),
                data={"revoked_tokens": result.get("revoked_tokens", 0)},
            )
        else:
            error_msg = result.get("error", "Logout failed")
            logger.warning(f"Logout failed: {error_msg}")
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST, detail=error_msg
            )

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error in logout endpoint: {str(e)}")
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Logout error: {str(e)}",
        )

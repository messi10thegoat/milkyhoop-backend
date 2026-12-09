import os
import sys
import asyncio
from typing import AsyncGenerator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response as _PromResponse
from prometheus_client import (
    generate_latest as _prom_generate,
    CONTENT_TYPE_LATEST as _prom_ct,
)

# Import routers
from .routers import health
from .routers import events
from .routers import anomalies
from .routers import chat
from .routers import session
from .routers import auth
from .routers import signup
from .routers import invite_public
from .routers import google_auth
from .routers import customer
from .routers import transactions
from .routers import products
from .routers import suppliers
from .routers import inventory
from .routers import items
from .routers import mutasi_bank  # BF-1a: Bank Feed impor + daftar mutasi
from .routers import aturan_bank  # G14: aturan bank (usulan; flag gelap aturan_bank_v1)
from .routers import matrix_items  # BUG-159 B1: barang matriks / varian
from .routers import item_aliases  # W3/U4 — WAJIB di-include SEBELUM items.router
from .routers import members
from .routers import team_members
from .routers import pay_groups
from .routers import employees
from .routers import invoices
from .routers import bills
from .routers import vendors
from .routers import customers
from .routers import alamat_pelanggan  # V428
from .routers import (
    tax_codes,
    tax_groups,
    tax_reports,
    pkp_settings,
    pkp_status,
    djp_master,
    nsfp,
    product_djp_mapping,
    tax_invoices,
)
from .routers import accounts
from .routers import sales_invoices
from .routers import sales_invoice_link_order  # BUG-006 tautkan faktur ke pesanan
from .routers import credit_notes
from .routers import vendor_credits
from .routers import storage_locations
from .routers import bank_accounts
from .routers import bank_transfers
from .routers import bank_recurring
from .routers import biaya_berulang
from .routers import bank_deposits
from .routers import stock_adjustments
from .routers import stock_opnames
from .routers import customer_deposits
from .routers import receive_payments
from .routers import purchase_orders
from .routers import goods_receipts  # Penerimaan Barang (GRN) 23 Okt 2026
from .routers import price_lists
from .routers import customer_categories
from .routers import bulk_price_lists
from .routers import quotes
from .routers import proformas
from .routers import sales_orders
from .routers import sales_order_lampiran  # L1 lampiran SO
from .routers import lampiran_dokumen  # LAMPIRAN-TANPA-SO: lampiran keluarga dokumen apa pun (15 Okt 2026)
from .routers import lampiran_induk  # LAMPIRAN-NK-QUOTE: lampiran nota kredit + penawaran, satu pabrik rute (15 Okt 2026)
from .routers import metode_serah, delivery_lampiran  # serah-terima Surat Jalan (11 Okt 2026)
from .routers import currencies
from .routers import bank_reconciliation
from backend.api_gateway.app.routers import flow
from backend.api_gateway.app.routers import onboarding
from backend.api_gateway.app.routers import setup_chat
from backend.api_gateway.app.routers import public_chat
from backend.api_gateway.app.routers import tenant_chat
from .routers import reports
from .routers import accounting_settings
from .routers import financial_reports_journal
from .routers import psak_reports
from .routers import dashboard
from .routers import dashboard_v2
from .routers import device
from .routers import mfa
from .routers import opening_balance

# P4 Core Completion - 7 New Modules
from .routers import warehouses
from .routers import stock_transfers
from .routers import sj_so
from .routers import sales_receipts
from .routers import item_batches
from .routers import item_serials
from .routers import documents
from .routers import uploads

# P5 Tier 1 Professional - 6 New Modules
from .routers import fixed_assets
from .routers import budgets
from .routers import cost_centers
from .routers import recurring_bills
from .routers import vendor_deposits

# P6 Tier 2 Enterprise - 4 New Modules
from .routers import audit
from .routers import approvals
from .routers import cheques
from .routers import financial_ratios

# P7 Tier 3 Corporate - 3 New Modules
from .routers import consolidation
from .routers import intercompany
from .routers import branches

# P8 Manufacturing - 3 New Modules
from .routers import bom
from .routers import production
from .routers import production_costing

# P9 F&B - 3 New Modules
from .routers import recipes
from .routers import kds
from .routers import tables

# Expenses module
from .routers import expenses
from .routers import kasbank
from .routers import laporan_kasbank
from .routers import expense_extended
from .routers import payroll_runs as payroll
from .routers import payroll_payments
from .routers import salary_components
from .routers import payroll_config
from .routers import employee_advances

# Accounting Kernel (Layer 0) - 4 Core Modules
from .routers import journals
from .routers import ledger
from .routers import search as search_router
from .routers import fiscal_years
from .routers import periods
from .routers import user
from .routers import tenant_profile
from .routers import bill_payments
from .routers import payment_requests

# DEPRECATED: replaced by unified_chat at /api/v3/chat
# from .routers import action_chat
from .routers import chat_history
from .routers import chat_usage
from .routers import unified_chat
from .routers import userguide_doc
from .routers import document_intake
from .routers import efaktur
from .routers import units
from .routers import deliveries
from .routers import reports_profitability

# Import middleware
from .middleware.auth_middleware import AuthMiddleware
from .middleware.rate_limit_middleware import RateLimitMiddleware
from .middleware.security_headers_middleware import SecurityHeadersMiddleware
from .middleware.cache_control import CacheControlMiddleware
from .middleware.etag import ETagMiddleware
from .middleware.peringatan_saldo_middleware import PeringatanSaldoMiddleware
from .middleware.account_lockout_middleware import AccountLockoutMiddleware
from .middleware.request_id_middleware import RequestIDMiddleware
from .middleware.waf_middleware import WAFMiddleware
from .middleware.tenant_validation_middleware import TenantValidationMiddleware
from .middleware.rls_context import patch_asyncpg_pool
from .middleware.permission_middleware import PermissionMiddleware
from .services.policy_engine_client import init_policy_engine

# Import FLE middleware (optional - for PII encryption)
try:
    from .services.crypto.fle_middleware import FLEMiddleware, PIIMaskingMiddleware

    FLE_AVAILABLE = True
except ImportError:
    FLE_AVAILABLE = False

# Import centralized config
from .config import settings

# Import tenant_orchestrator proto stubs

# Import auth_client singleton from separate module (avoids circular import)
from backend.api_gateway.app.services.auth_instance import auth_client

# Logging setup
structlog.configure(
    processors=[
        structlog.processors.TimeStamper(fmt="iso"),
        structlog.dev.ConsoleRenderer(),
    ],
    logger_factory=structlog.PrintLoggerFactory(file=sys.stdout),
)

logger = structlog.get_logger()

# Prisma binary path
os.environ[
    "PRISMA_QUERY_ENGINE_BINARY"
] = "/app/backend/api_gateway/libs/milkyhoop_prisma/engine/query-engine-debian-openssl-3.5.x"

# Prisma client (Python)
from backend.api_gateway.libs.milkyhoop_prisma import Prisma  # noqa: E402

prisma = Prisma()


# Prisma lifecycle (startup & shutdown)
@asynccontextmanager
async def prisma_lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    # F4: tanpa JWT_SECRET yang sah gateway MENOLAK jalan (dulu jatuh ke nilai tertanam / kunci kosong)
    from .utils.rahasia_jwt import jwt_secret_wajib as _jwt_wajib
    _jwt_wajib()
    retries = 5
    for attempt in range(1, retries + 1):
        try:
            await prisma.connect()
            print("Prisma connected.")
            break
        except Exception as e:
            print(f"Retry {attempt}/{retries} connecting Prisma failed: {e}")
            await asyncio.sleep(3)
    else:
        print("All Prisma connection attempts failed. Continuing without DB.")
    # Init PolicyEngine with db pool for RBAC
    try:
        import asyncpg as _apg
        from .config import settings as _cfg_db

        _pe_pool = await _apg.create_pool(
            **_cfg_db.get_db_config(),  # #41: sandi dari env (DB_PASSWORD), bukan literal
            min_size=2,
            max_size=5,
            command_timeout=30,
        )
        init_policy_engine(_pe_pool)
        print("PolicyEngine initialized")
    except Exception as pe_err:
        print(f"Failed to init PolicyEngine: {pe_err}")

    # Law 14: pembersih baris kedaluwarsa idempotency_keys.
    # Tabel bertambah 1 baris per transaksi uang; `expires_at` hanya dipakai
    # sebagai filter BACA, jadi tanpa pembersih ia tumbuh selamanya.
    # DIPASANG DI SINI, bukan di @app.on_event("startup") — handler itu tak
    # pernah berjalan karena app memakai lifespan= (lihat catatan di sana).
    try:
        from .services.db_pool import get_db_pool as _get_pool_idem
        from .services.idempotency_cleanup import idempotency_cleanup_loop

        _pool_idem = await _get_pool_idem()
        asyncio.create_task(idempotency_cleanup_loop(_pool_idem))
        print("Idempotency cleanup poller started")
    except Exception as _idem_err:
        print(f"Idempotency cleanup poller failed to start (non-fatal): {_idem_err}")

    # V529 (5 Des 2026): MilkyBook v5 t3 penjadwal pengingat — tugas LATAR (tak menahan startup/healthz); kunci tunggal
    # pg_try_advisory_lock lintas worker; hanya tenant ber-flag milkybook_pengingat_v1.
    try:
        from .services.milkybook_pengingat import poller as _poller_pengingat

        asyncio.create_task(_poller_pengingat(_pool_idem))
    except Exception as _ing_err:
        print(f"Penjadwal pengingat gagal dijadwalkan (non-fatal): {_ing_err}")

    # V444 (23 Okt 2026): peringatan peran akun tak terpetakan per tenant -- tugas LATAR (restart tak menunggu), satu kueri baca.
    try:
        from .services.role_resolver import laporkan_peran_tak_terpetakan as _cek_peran

        asyncio.create_task(_cek_peran(_pool_idem))
    except Exception as _peran_err:
        print(f"Cek peran akun startup gagal dijadwalkan (non-fatal): {_peran_err}")

    # Realtime hub — LISTEN pg_notify utk pembaruan-instan (Tahap 1)
    try:
        from .services.realtime import hub as _rt_hub

        await _rt_hub.start()
        print("RealtimeHub started")
    except Exception as _rt_err:
        print(f"RealtimeHub failed to start (non-fatal): {_rt_err}")

    yield
    try:
        try:
            from .services.realtime import hub as _rt_hub

            await _rt_hub.stop()
        except Exception:
            pass
        await prisma.disconnect()
        print("Prisma disconnected.")
    except Exception as e:
        print(f"Error disconnecting Prisma: {e}")


# FastAPI app with environment-aware configuration
# Disable OpenAPI/Swagger in production for security
_is_production = settings.ENVIRONMENT == "production"

# P5: samarkan token tautan publik di log akses (syarat tinjauan keamanan, 1 Okt 2026)
from .utils.log_tautan import pasang as _pasang_saring_log_tautan
_pasang_saring_log_tautan()

from fastapi import Depends as _Depends  # noqa: E402
from starlette.requests import HTTPConnection as _Conn  # noqa: E402
from .services import akses_gudang as _AG  # noqa: E402


async def _ag_ctx(request: _Conn) -> None:
    """PARITAS-4b 4b-3: ctx pengguna aktif untuk penentu akses gudang (contextvar; flag mati = tanpa efek).
    HTTPConnection (bukan Request): dependensi aplikasi juga dipanggil untuk rute WebSocket (device /ws) -- Request = TypeError."""
    await _AG.pasang_ctx(request)
    from .services import akses_rekening as _AR   # B5 (V521): SATU titik penegakan akses rekening (flag gelap akses_rekening_v1)
    await _AR.periksa_permintaan(request)


app = FastAPI(
    dependencies=[_Depends(_ag_ctx)],
    title="MilkyHoop API Gateway",
    description="Enterprise Multi-Tenant Chatbot Platform with Phase 2 Authentication",
    version="3.0.0",
    lifespan=prisma_lifespan,
    # Security: Disable interactive docs in production
    docs_url=None if _is_production else "/docs",
    redoc_url=None if _is_production else "/redoc",
    openapi_url=None if _is_production else "/openapi.json",
)


# Unit 3: default akun tak terpetakan (account_roles) -> 422 bisa-ditindak, BUKAN 500.
# Jalur sisi-jual TAK menangkap AccountRoleUnmappedError -> dulu jatuh ke 500. Handler
# global menjadikannya 422 utk SEMUA jalur yg belum menangkapnya (yg sudah nangkap lokal
# tak terpengaruh: except lokal jalan lebih dulu). Transaksi posting ter-rollback penuh
# oleh `async with conn.transaction()` sebelum exception mencapai handler.
from .services.role_resolver import AccountRoleUnmappedError as _AccountRoleUnmapped  # noqa: E402
from fastapi.responses import JSONResponse as _JSONResp  # noqa: E402


@app.exception_handler(_AccountRoleUnmapped)
async def _account_role_unmapped_handler(request, exc):  # noqa: ANN001
    return _JSONResp(
        status_code=422,
        content={"detail": {
            "error_code": "ACCOUNT_DEFAULT_UNMAPPED",
            "message": "Akun default untuk posting ini belum diatur. "
                       "Atur di Pengaturan \u2192 Akun Default.",
        }},
    )


# VENDOR-DUPLIKAT (1 Nov 2026): galat berkode satu bentuk {detail: kalimat, code, message, field} -- lihat services/galat_berkode.py.
from .services.galat_berkode import GalatBerkode as _GalatBerkode  # noqa: E402


@app.exception_handler(_GalatBerkode)
async def _galat_berkode_handler(request, exc):  # noqa: ANN001
    return _JSONResp(status_code=exc.status_code, content=exc.badan(), headers=exc.headers)


import asyncpg as _asyncpg  # noqa: E402


@app.exception_handler(_asyncpg.PostgresError)
async def _gudang_terkunci_trigger_handler(request, exc):  # noqa: ANN001
    """Stok Opname (V509): trigger trg_gudang_terkunci menolak gerak stok ke gudang yang sedang dihitung (SQLSTATE P0409) -> 409 berkalimat untuk jalur inline
    lama yang tak lewat helper. Galat DB lain TIDAK diubah: dilempar ulang ke penangan 500 bawaan."""
    if getattr(exc, "sqlstate", None) == "P0409":
        pesan = str(exc).split("GUDANG_TERKUNCI:", 1)[-1].strip() or "Gudang sedang dihitung."
        return _JSONResp(status_code=409, content={"detail": pesan, "code": "GUDANG_TERKUNCI", "message": pesan})
    if getattr(exc, "sqlstate", None) == "MH422":  # V512 trigger trg_tolak_induk_varian: induk varian di baris dokumen
        pesan = str(exc).split("VARIAN_INDUK_DI_DOKUMEN:", 1)[-1].strip() or "Pilih variannya; barang induk varian tidak bisa dipakai di dokumen."
        return _JSONResp(status_code=422, content={"detail": pesan, "code": "VARIAN_INDUK_DI_DOKUMEN", "message": pesan})
    raise exc


from .services.galat_berkode import GalatDetailObjek as _GalatDetailObjek  # noqa: E402


@app.exception_handler(_GalatDetailObjek)
async def _galat_detail_objek_handler(request, exc):  # noqa: ANN001
    return _JSONResp(status_code=exc.status_code, content=exc.badan(), headers=exc.headers)   # BUG-248-c: detail objek + code/message aditif


# T-G5 (5 Nov 2026): 422 validasi Pydantic -> Bahasa Indonesia + kode VALIDASI_GAGAL (services/galat_validasi.py).
from fastapi.encoders import jsonable_encoder as _jsonable  # noqa: E402
from fastapi.exceptions import RequestValidationError as _RequestValidationError  # noqa: E402
from .services import galat_validasi as _galat_validasi  # noqa: E402


# BUG-185 (12 Nov 2026): penangan 422 = services/galat_validasi.validasi_handler (input bytes dibuang -> badan biner/multipart ke rute JSON = 422, bukan 500)
_validasi_handler = _galat_validasi.validasi_handler  # nama lama tetap (tes/impor lain)
app.add_exception_handler(_RequestValidationError, _validasi_handler)


# Validate configuration on startup
config_errors = settings.validate()
if config_errors and settings.ENVIRONMENT == "production":
    for error in config_errors:
        print(f"CONFIG ERROR: {error}")
    # In production, fail fast if secrets not configured
    # raise RuntimeError("Missing required configuration. Check environment variables.")

# ===========================================
# MIDDLEWARE CHAIN (order matters - last added runs first)
# ===========================================

# 0. FLE Middleware (Field-Level Encryption for PII) - Optional
if FLE_AVAILABLE and settings.FLE_ENABLED:
    app.add_middleware(FLEMiddleware, enabled=True)
    app.add_middleware(PIIMaskingMiddleware)
    print("FLE Middleware enabled - PII encryption active")

# 1. Security Headers (runs last, adds headers to response)
# Law 24: Patch asyncpg to auto-set app.tenant_id on every connection acquire
patch_asyncpg_pool()

app.add_middleware(PeringatanSaldoMiddleware)  # butir 26 fase 2: INNERMOST di antara yang di bawah (ETag/Cache melihat badan sesudah suntikan)
app.add_middleware(SecurityHeadersMiddleware)
app.add_middleware(CacheControlMiddleware)
# ETag added AFTER CacheControl. Starlette add_middleware prepends to
# user_middleware, so later-added becomes OUTERMOST. Outermost wraps
# innermost, so on the RESPONSE path the innermost handler returns first
# and the outermost middleware processes the response LAST. Therefore
# ETag (added last here) runs AFTER CacheControl on the response and sees
# the Cache-Control header already set, which it preserves on 304.
app.add_middleware(ETagMiddleware)

# 2. Request ID Tracking (for audit trail)
app.add_middleware(RequestIDMiddleware)

# 3. WAF (Web Application Firewall - blocks attacks)
app.add_middleware(WAFMiddleware, enabled=True, strict_mode=False)

# 4. Rate Limiting (outermost protection)
app.add_middleware(RateLimitMiddleware)

# 5. Account Lockout (brute force protection)
app.add_middleware(AccountLockoutMiddleware)

# 6. Tenant Validation (prevents IDOR attacks - runs after Auth sets user)
app.add_middleware(TenantValidationMiddleware)

# 6b. Permission-based RBAC (business role + user overrides)
app.add_middleware(PermissionMiddleware)

# 6c. Invalidasi cache dasbor sesudah TULIS dokumen keuangan sukses (1 Des 2026: middleware ini ada sejak lama tapi TAK PERNAH didaftarkan
#     -> dasbor basi s.d. TTL 60 dtk sesudah void/post). Fire-and-forget; membaca request.state.user (diisi Auth) sesudah call_next.
from .middleware.dashboard_cache_middleware import DashboardCacheInvalidationMiddleware  # noqa: E402
app.add_middleware(DashboardCacheInvalidationMiddleware)

# 7. (dulu RBACMiddleware tier-langganan) DILEPAS 25 Sep 2026 (#50): izin = SATU sumber,
#    PermissionMiddleware. Tier JWT (User.role) bukan izin; signup/undangan selalu ADMIN
#    sehingga ia hanya pernah menolak akun uji FREE. Bukti banding: tests/unit/test_t50_rbac_dilepas.py.

# 8. Authentication (validates tokens)
app.add_middleware(AuthMiddleware)

# 9. CORS - Enabled in API Gateway

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)


# HANDLER INI TIDAK PERNAH BERJALAN (terverifikasi 2026-08-06).
# FastAPI dibuat dengan `lifespan=prisma_lifespan`; ketika `lifespan=` dipakai,
# Starlette MENGABAIKAN SEMUA @app.on_event("startup").
# Bukti: "API Gateway starting up..." NOL kemunculan di log gateway sejak
# 2026-07-24, sementara "Prisma connected." (dari prisma_lifespan) muncul normal.
# Akibatnya poller Tier-3 summary di dalam blok ini JUGA tak pernah start,
# dan auth_client.connect() saat startup tak pernah dipanggil.
# JANGAN menambah kode startup di sini — taruh di prisma_lifespan.
# Lihat DOCS/issues/2026-08-06-startup-event-never-runs.md
@app.on_event("startup")
async def startup_event():
    """Initialize auth service connection on startup"""
    logger.info("API Gateway starting up...")
    try:
        await auth_client.connect()
        logger.info("Connected to Auth Service successfully")
    except Exception as e:
        logger.error(f"Failed to connect to Auth Service: {e}")

    # Bot Memory: start Tier 3 summary background poller
    try:
        from .services.db_pool import get_db_pool
        from .services.unified_agent.summary_generator import summary_poller_loop
        import asyncio as _asyncio_poller

        _pool = await get_db_pool()
        _asyncio_poller.create_task(summary_poller_loop(_pool))
        logger.info("Bot memory summary poller started")
    except Exception as e:
        logger.warning(f"Summary poller failed to start (non-fatal): {e}")



@app.on_event("shutdown")
async def shutdown_event():
    """Cleanup auth service connection on shutdown"""
    logger.info("API Gateway shutting down...")
    try:
        await auth_client.close()
        logger.info("Auth Service connection closed")
    except Exception as e:
        logger.error(f"Error closing Auth Service connection: {e}")


# Prometheus metrics endpoint
# OBSERVABILITY-API-GATEWAY-METRICS-001: wire /metrics to fix Day 2 scrape gap.
# Route handler (not app.mount) to avoid trailing-slash 307 redirect that
# breaks Prometheus scrapes. Auth bypass added in AuthMiddleware.public_paths.
@app.get("/metrics", include_in_schema=False)
def _prometheus_metrics():
    return _PromResponse(content=_prom_generate(), media_type=_prom_ct)


# Include routers - Industry Standard Route Structure
app.include_router(health.router, prefix="/health", tags=["health"])
app.include_router(events.router, prefix="/api/events", tags=["events"])
# Pengingat anomali (tiket G.17): read-only; izin per pemeriksaan di dalam handler.
app.include_router(anomalies.router, prefix="/api/anomalies", tags=["anomalies"])
app.include_router(chat.router, prefix="/chat", tags=["chat"])
app.include_router(auth.router, prefix="/api/auth", tags=["authentication"])
app.include_router(signup.router, prefix="/api/auth/signup", tags=["signup"])
app.include_router(google_auth.router, prefix="/api/auth/google", tags=["google-auth"])
app.include_router(session.router, tags=["authentication"])
app.include_router(customer.router, prefix="", tags=["customer"])
# 14 Sep 2026 (sweep izin tahap 1): router uji ragcrud/ragllm/raginject DICABUT dari produksi (4 rute, 0 pemanggil).
app.include_router(flow.router, prefix="/api/flow", tags=["flow"])
app.include_router(onboarding.router, prefix="/api/onboarding", tags=["onboarding"])

# NEW: Split routers for Setup Mode and Customer Mode
app.include_router(setup_chat.router, prefix="/api/setup", tags=["setup"])
app.include_router(public_chat.router, prefix="", tags=["public"])
app.include_router(tenant_chat.router, prefix="/api/tenant", tags=["tenant"])

# Transaction form-based router
app.include_router(
    transactions.router, prefix="/api/transactions", tags=["transactions"]
)

# Autocomplete routers
app.include_router(products.router, prefix="/api/products", tags=["products"])
app.include_router(suppliers.router, prefix="/api/suppliers", tags=["suppliers"])

# Inventory management router
app.include_router(inventory.router, prefix="/api/inventory", tags=["inventory"])

# Alias item per tenant (W3/U4, Q-009) — SEBELUM items.router: kalau tidak,
# GET/PUT /api/items/aliases ditangkap /items/{item_id}.
app.include_router(item_aliases.router, prefix="/api", tags=["items"])
# Items master data router
# P3 Barang: aksi massal /api/items/bulk/status WAJIB sebelum router items ("/items/{item_id}/status/preview" menelan "bulk" sebagai id)
from .routers import bulk_items as bulk_items_router  # noqa: E402

app.include_router(bulk_items_router.router, prefix="/api/items", tags=["bulk"])
app.include_router(items.router, prefix="/api", tags=["items"])
app.include_router(mutasi_bank.router, prefix="/api/bank-accounts", tags=["Bank Feed"])  # BF-1a (izin: kas_bank R/C generik)
app.include_router(aturan_bank.router, prefix="/api/bank-accounts", tags=["Bank Feed"])  # G14 (izin: kas_bank generik)
app.include_router(matrix_items.router, prefix="/api/matrix-items", tags=["Matrix Items"])  # BUG-159 B1 (izin: modul item)

# Members/Customer management router (for POS)
app.include_router(members.router, prefix="/api/members", tags=["members"])
app.include_router(team_members.router, tags=["team-members"])
app.include_router(team_members.permissions_router, tags=["permissions"])
# invite_public SUDAH ADA sejak lama (validate/accept/decline lengkap dengan
# FOR UPDATE + kedaluwarsa-malas + audit log) tapi TIDAK PERNAH TERPASANG:
# tak diimpor, tak muncul di include_router mana pun. Jadi seluruh jalur
# terima/tolak undangan tak pernah dijalankan sekali pun.
app.include_router(invite_public.router, tags=["invite-public"])
app.include_router(pay_groups.router, tags=["pay-groups"])
app.include_router(employees.router, prefix="/api/employees", tags=["employees"])

# Invoices router (Faktur Pembelian list)
app.include_router(invoices.router, prefix="/api/invoices", tags=["invoices"])

# Bills router (Faktur Pembelian CRUD + Payments)
# B1b-2 (29 Okt): hapus DRAF massal Pembelian -- WAJIB SEBELUM router bills/bill-payments/vendor-*: POST /{id}/delete/preview menelan
# /bulk/delete/preview (dikunci test_urutan_rute_bulk + sabotase).
from .routers import bulk_hapus_beli as bulk_hapus_beli_router  # noqa: E402

for _m, _r in bulk_hapus_beli_router.ROUTERS.items():
    app.include_router(_r, prefix=f"/api/{_m}", tags=["bulk"])
app.include_router(bills.router, prefix="/api/bills", tags=["bills"])
app.include_router(
    bill_payments.router, prefix="/api/bill-payments", tags=["bill-payments"]
)
app.include_router(payment_requests.router)

# Vendors router (Supplier/Vendor Master Data)
app.include_router(vendors.router, prefix="/api/vendors", tags=["vendors"])

# Customers router (Customer Master Data)
app.include_router(customers.router, prefix="/api/customers", tags=["customers"])
app.include_router(alamat_pelanggan.router, prefix="/api/customers", tags=["customers"])  # V428 alamat per baris

# Tax Codes router (Tax Master Data)
app.include_router(tax_codes.router, prefix="/api/tax-codes", tags=["tax-codes"])
app.include_router(tax_groups.router, prefix="/api/tax-groups", tags=["tax-groups"])
app.include_router(tax_reports.router, prefix="/api/tax-reports", tags=["tax-reports"])
app.include_router(
    pkp_settings.router, prefix="/api/settings/pkp", tags=["PKP Settings"]
)
# Status PKP ("Tenant".is_pkp) -- status pajak tenant, DI LUAR penjaga modul e-Faktur (pemilik saja).
app.include_router(pkp_status.router, prefix="/api/settings/pkp-status", tags=["PKP Status"])
app.include_router(djp_master.router, prefix="/api/djp", tags=["DJP Master Data"])
app.include_router(nsfp.router, prefix="/api/nsfp-ranges", tags=["NSFP Management"])
app.include_router(
    product_djp_mapping.router,
    prefix="/api/product-djp-mapping",
    tags=["Product DJP Mapping"],
)
app.include_router(
    tax_invoices.router, prefix="/api/tax-invoices", tags=["Tax Invoices"]
)

# Chart of Accounts router (CoA CRUD)
app.include_router(accounts.router, prefix="/api/accounts", tags=["accounts"])

# U1b aksi massal (5 Okt): router bulk WAJIB didaftarkan SEBELUM router modul mana pun di prefiks yang sama. FastAPI memilih rute PERTAMA
# yang cocok: "/api/sales-orders/{order_id}/confirm" menelan "/api/sales-orders/bulk/confirm" (id = "bulk" -> 404 "tidak ditemukan"),
# begitu pula quotes /{id}/send dan proformas /{id}/cancel. Dikunci tes_urutan_rute_bulk (uji lewat tabel rute app, bukan handler).
# U1b F1 (5 Okt): aksi massal daftar -- POST /api/{modul}/bulk/export (izin R modul; aksi uang tak punya rute massal)
from .routers import bulk as bulk_router  # noqa: E402

for _m, _r in bulk_router.ROUTERS.items():
    app.include_router(_r, prefix=f"/api/{_m}", tags=["bulk"])
from .routers import bulk_so as bulk_so_router  # noqa: E402  (U1b F2: SO Konfirmasi/Hapus draf massal)

app.include_router(bulk_so_router.router, prefix="/api/sales-orders", tags=["bulk"])
from .routers import so_fase_lokasi as so_fase_lokasi_router  # noqa: E402  (7 Okt 2026: fase lokasi pesanan; data operasional, nol jurnal/stok)
app.include_router(so_fase_lokasi_router.router, prefix="/api/sales-orders", tags=["sales-orders"])
from .routers import bulk_quote as bulk_quote_router  # noqa: E402  (U1b F3: Penawaran Hapus draf + Kirim massal)

# LAMPIRAN-NK-QUOTE: rute /{id}/attachments* DIDAFTARKAN SEBELUM router penawaran/NK (jalur literal menang lebih dulu)
app.include_router(lampiran_induk.router_penawaran, prefix="/api/quotes", tags=["quotes"])
app.include_router(lampiran_induk.router_nota_kredit, prefix="/api/credit-notes", tags=["credit-notes"])
# LAMPIRAN-PEMBELIAN F2a: lampiran PO + Nota Debit, juga SEBELUM router modulnya
app.include_router(lampiran_induk.router_pesanan_pembelian, prefix="/api/purchase-orders", tags=["purchase-orders"])
app.include_router(lampiran_induk.router_nota_debit, prefix="/api/vendor-credits", tags=["vendor-credits"])
# LAMPIRAN-PEMBELIAN F2b: lampiran Penerimaan Barang + Uang Muka Pembelian, juga SEBELUM router modulnya
app.include_router(lampiran_induk.router_penerimaan_barang, prefix="/api/goods-receipts", tags=["goods-receipts"])
app.include_router(lampiran_induk.router_uang_muka_pembelian, prefix="/api/vendor-deposits", tags=["vendor-deposits"])
# LAMPIRAN Kas & Bank + Kasbon + Penerimaan/Pembayaran keluar (9 Nov 2026, V493): pabrik yang SAMA
app.include_router(lampiran_induk.router_mutasi_bank, prefix="/api/bank-transactions", tags=["kas-bank"])
app.include_router(lampiran_induk.router_transfer_bank, prefix="/api/bank-transfers", tags=["bank-transfers"])
app.include_router(lampiran_induk.router_kasbon, prefix="/api/employee-advances", tags=["employee-advances"])
app.include_router(lampiran_induk.router_penerimaan, prefix="/api/receive-payments", tags=["receive-payments"])
app.include_router(lampiran_induk.router_bayar_keluar, prefix="/api/bill-payments", tags=["bill-payments"])
app.include_router(bulk_quote_router.router, prefix="/api/quotes", tags=["bulk"])
from .routers import bulk_proforma as bulk_proforma_router  # noqa: E402  (U1b F4: Proforma BATAL draf massal; terbit massal tak ada)

app.include_router(bulk_proforma_router.router, prefix="/api/proformas", tags=["bulk"])
from .routers import bulk_po as bulk_po_router  # noqa: E402  (B1b-1 28 Okt: PO Kirim + Hapus draf + Batal massal; SEBELUM router PO)

app.include_router(bulk_po_router.router, prefix="/api/purchase-orders", tags=["bulk"])
from .routers import bulk_dokumen as bulk_dokumen_router  # noqa: E402  (U1b F5: PDF ZIP + tautan bagikan massal)

for _m, _r in bulk_dokumen_router.ROUTERS.items():
    app.include_router(_r, prefix=f"/api/{_m}", tags=["bulk"])

# Sales Invoices router (Faktur Penjualan)
app.include_router(
    sales_invoices.router, prefix="/api/sales-invoices", tags=["sales-invoices"]
)
app.include_router(
    sales_invoice_link_order.router, prefix="/api/sales-invoices", tags=["sales-invoices"]
)

# Credit Notes router (Nota Kredit / Sales Returns)
app.include_router(
    credit_notes.router, prefix="/api/credit-notes", tags=["credit-notes"]
)

# Vendor Credits router (Kredit Vendor / Purchase Returns)
app.include_router(
    vendor_credits.router, prefix="/api/vendor-credits", tags=["vendor-credits"]
)

# Storage Locations router (Lokasi Penyimpanan)
app.include_router(
    storage_locations.router,
    prefix="/api/storage-locations",
    tags=["storage-locations"],
)

# Price Lists router (Daftar Harga)
app.include_router(price_lists.router, prefix="/api/price-lists", tags=["price-lists"])
app.include_router(customer_categories.router, prefix="/api/customer-categories", tags=["customer-categories"])
app.include_router(bulk_price_lists.router, prefix="/api/price-lists", tags=["price-lists"])

# SAK EMKM Financial Reports router
app.include_router(laporan_kasbank.router, prefix="/api/reports", tags=["reports-kasbank"])  # Laporan Kas & Bank T1 (flag gelap laporan_kasbank_v1)
app.include_router(reports.router, prefix="/api/reports", tags=["reports"])
app.include_router(accounting_settings.router, prefix="/api", tags=["settings"])
app.include_router(
    financial_reports_journal.router, prefix="/api/reports", tags=["reports-journal"]
)
app.include_router(
    psak_reports.router, prefix="/api/reports/psak", tags=["psak-reports"]
)

# Dashboard Summary router (aggregated KPIs)
app.include_router(dashboard.router, prefix="/api/dashboard", tags=["dashboard"])
# Dashboard v2 (D3): /v2/summary + /tasks (+ dismiss) — kontrak paket dashboard-sidebar
app.include_router(dashboard_v2.router, prefix="/api/dashboard", tags=["dashboard-v2"])

app.include_router(device.router, tags=["devices"])

# MFA (Multi-Factor Authentication) - ISO 27001:2022 A.8.5
app.include_router(mfa.router, tags=["mfa"])

# Opening Balance (Saldo Awal)
app.include_router(opening_balance.router, prefix="/api", tags=["opening-balance"])

# Bank Accounts router (Rekening Bank)
app.include_router(
    bank_accounts.router, prefix="/api/bank-accounts", tags=["bank-accounts"]
)

# Bank Transfers router (Transfer Antar Bank)
app.include_router(
    bank_transfers.router, prefix="/api/bank-transfers", tags=["bank-transfers"]
)
app.include_router(
    bank_recurring.router, prefix="/api/bank-recurring", tags=["bank-recurring"]
)  # C5 transaksi berulang (flag gelap kasbank_berulang_v1)
app.include_router(biaya_berulang.router, prefix="/api/expense-recurring", tags=["expense-recurring"])  # B4 Biaya Berulang (flag gelap biaya_berulang_v1, V539)
app.include_router(
    bank_deposits.router, prefix="/api/bank-deposits", tags=["bank-deposits"]
)  # C4 setoran bank / dana belum disetor (flag gelap kasbank_setor_v1)

# Stock Adjustments router (Penyesuaian Stok)
app.include_router(
    stock_adjustments.router,
    prefix="/api/stock-adjustments",
    tags=["stock-adjustments"],
)

# Stok Opname bernomor (V509; flag gelap stok_opname_v1 -- router menolak 404 bila tenant belum menyalakan)
app.include_router(
    stock_opnames.router,
    prefix="/api/stock-opnames",
    tags=["stock-opnames"],
)

# Customer Deposits router (Uang Muka Pelanggan)
app.include_router(
    customer_deposits.router,
    prefix="/api/customer-deposits",
    tags=["customer-deposits"],
)

# Receive Payments router (Penerimaan Pembayaran)
app.include_router(
    receive_payments.router, prefix="/api/receive-payments", tags=["receive-payments"]
)

# Purchase Orders router (Pesanan Pembelian)
app.include_router(
    purchase_orders.router, prefix="/api/purchase-orders", tags=["purchase-orders"]
)
app.include_router(goods_receipts.router, prefix="/api/goods-receipts", tags=["goods-receipts"])

# Quotes router (Penawaran Harga)
app.include_router(quotes.router, prefix="/api/quotes", tags=["quotes"])
# Milkybook (paket aktivasi 24 Okt; flag tenant milkybook_v1 mati = 404). Impor berat malas di app/milkybook/pasang.py.
from .milkybook.pasang import milkybook_router  # noqa: E402
app.include_router(milkybook_router(), prefix="/api/milkybook", tags=["milkybook"])
app.include_router(proformas.router, prefix="/api/proformas", tags=["proformas"])
app.include_router(
    proformas.so_router, prefix="/api/sales-orders", tags=["proformas"]
)

# Sales Orders router (Pesanan Penjualan)
app.include_router(
    sales_orders.router, prefix="/api/sales-orders", tags=["sales-orders"]
)
app.include_router(
    sales_order_lampiran.router, prefix="/api/sales-orders", tags=["sales-orders"]
)
app.include_router(lampiran_dokumen.router, prefix="/api/lampiran", tags=["lampiran"])
# Serah-terima Surat Jalan (kontrak pengiriman serah): cara serah, preferensi, bawaan, lampiran SJ. Flag pengiriman_serah.
app.include_router(metode_serah.router, prefix="/api", tags=["pengiriman-serah"])
app.include_router(delivery_lampiran.router, prefix="/api/deliveries", tags=["deliveries"])

# Currencies router (Multi-currency Management)
app.include_router(currencies.router, prefix="/api/currencies", tags=["currencies"])

# Bank Reconciliation router (Rekonsiliasi Bank)
app.include_router(
    bank_reconciliation.router,
    prefix="/api/bank-reconciliation",
    tags=["bank-reconciliation"],
)

# ===========================================
# P4 CORE COMPLETION - 7 NEW MODULES
# ===========================================

# Warehouses router (Gudang & Lokasi)
app.include_router(warehouses.router, prefix="/api/warehouses", tags=["warehouses"])

# Stock Transfers router (Transfer Stok Antar Gudang)
app.include_router(
    stock_transfers.router, prefix="/api/stock-transfers", tags=["stock-transfers"]
)

# Sales Receipts router (Bukti Penjualan / POS)
app.include_router(
    sales_receipts.router, prefix="/api/sales-receipts", tags=["sales-receipts"]
)


# Item Batches router (Nomor Lot & Kedaluwarsa - FEFO)
app.include_router(
    item_batches.router, prefix="/api/item-batches", tags=["item-batches"]
)

# Item Serials router (Nomor Seri)
app.include_router(
    item_serials.router, prefix="/api/item-serials", tags=["item-serials"]
)

# Documents router (Lampiran / Attachments - S3/MinIO)
# P3 SO-dokumen: render dokumen + bundel pesanan + font publik -- SEBELUM documents.router (rute /api/documents/* lebih spesifik)
from .routers import dokumen as _dokumen_so
# V359 kode order: setelan + ganti manual (rute spesifik; pasang SEBELUM router umum)
from .routers import kode_order as _kode_order
app.include_router(_kode_order.router, prefix="/api", tags=["kode-order"])
from .routers import pengaturan_pembelian as _pengaturan_pembelian  # V477 toleransi lebih-terima
app.include_router(_pengaturan_pembelian.router, prefix="/api", tags=["pengaturan-pembelian"])
app.include_router(_dokumen_so.router, prefix="/api", tags=["dokumen-so"])
app.include_router(documents.router, prefix="/api/documents", tags=["documents"])
app.include_router(uploads.router)

# ===========================================
# P5 TIER 1 PROFESSIONAL - 6 NEW MODULES
# ===========================================

# Fixed Assets router (Aset Tetap - with depreciation)
app.include_router(
    fixed_assets.router, prefix="/api/fixed-assets", tags=["fixed-assets"]
)

# Budgets router (Anggaran - NO journal, planning only)
app.include_router(budgets.router, prefix="/api/budgets", tags=["budgets"])

# Cost Centers router (Pusat Biaya - NO journal, dimension)
app.include_router(
    cost_centers.router, prefix="/api/cost-centers", tags=["cost-centers"]
)

# Recurring Bills router (Tagihan Berulang)
app.include_router(
    recurring_bills.router, prefix="/api/recurring-bills", tags=["recurring-bills"]
)

# Vendor Deposits router (Uang Muka Vendor)
app.include_router(
    vendor_deposits.router, prefix="/api/vendor-deposits", tags=["vendor-deposits"]
)

# ===========================================
# P6 TIER 2 ENTERPRISE - 4 NEW MODULES
# ===========================================

# Audit Trail router (Jejak Audit - NO journal)
app.include_router(audit.router, prefix="/api", tags=["audit"])

# Approval Workflows router (Alur Persetujuan - NO journal)
app.include_router(approvals.router, prefix="/api", tags=["approvals"])

# Cheques/Giro router (Manajemen Giro - HAS journal)
app.include_router(cheques.router, prefix="/api/cheques", tags=["cheques"])

# Financial Ratios router (Rasio Keuangan - NO journal)
app.include_router(
    financial_ratios.router, prefix="/api/financial-ratios", tags=["financial-ratios"]
)

# ===========================================
# P7 TIER 3 CORPORATE - 3 NEW MODULES
# ===========================================

# Consolidation router (Konsolidasi Laporan Multi-Entitas)
app.include_router(
    consolidation.router, prefix="/api/consolidation", tags=["consolidation"]
)

# Intercompany router (Transaksi Antar Perusahaan - HAS journal)
app.include_router(
    intercompany.router, prefix="/api/intercompany", tags=["intercompany"]
)

# Branches router (Multi-Cabang - HAS journal for transfers)
app.include_router(branches.router, prefix="/api/branches", tags=["branches"])

# ===========================================
# P8 MANUFACTURING - 3 NEW MODULES
# ===========================================

# BOM router (Bill of Materials - NO journal, master data)
app.include_router(bom.router, prefix="/api/bom", tags=["bom"])

# Production router (Production Orders - HAS journal for COGS)
app.include_router(production.router, prefix="/api/production", tags=["production"])

# Production Costing router (Kalkulasi Harga Produksi - NO journal)
app.include_router(
    production_costing.router,
    prefix="/api/production-costing",
    tags=["production-costing"],
)

# ===========================================
# P9 F&B - 3 NEW MODULES
# ===========================================

# Recipes router (Manajemen Resep - NO journal, master data)
app.include_router(recipes.router, prefix="/api/recipes", tags=["recipes"])

# KDS router (Kitchen Display System - NO journal, operational)
app.include_router(kds.router, prefix="/api/kds", tags=["kds"])

# Tables router (Manajemen Meja Restoran - NO journal, operational)
app.include_router(tables.router, prefix="/api/tables", tags=["tables"])

# ===========================================
# ACCOUNTING KERNEL (LAYER 0) - 4 CORE MODULES
# ===========================================

# Journals router (Jurnal Umum - Manual Journal Entries)
app.include_router(journals.router, prefix="/api/journals", tags=["journals"])

# Ledger router (Buku Besar - Read-only Ledger Views)
app.include_router(ledger.router, prefix="/api/ledger", tags=["ledger"])
app.include_router(search_router.router, prefix="/api/search", tags=["search"])

# Fiscal Years router (Tahun Fiskal)
app.include_router(
    fiscal_years.router, prefix="/api/fiscal-years", tags=["fiscal-years"]
)

# Periods router (Periode Akuntansi)
app.include_router(periods.router, prefix="/api/periods", tags=["periods"])
app.include_router(user.router, prefix="/api", tags=["user"])
app.include_router(tenant_profile.router, prefix="/api/tenant", tags=["tenant-profile"])

# Expenses router (Biaya & Pengeluaran)
app.include_router(expenses.router, prefix="/api/expenses", tags=["expenses"])
app.include_router(kasbank.router, prefix="/api/kasbank", tags=["kasbank"])

# Void SATU transaksi bank manual (13 Sep 2026). SATU fungsi, BUKAN
# include_router: router kasbank_v2 memuat 11 rute tanpa prefix, dan lima di
# antaranya menabrak rute hidup (bank_accounts, bank_transfers) -- FastAPI
# diam-diam memakai yang terdaftar duluan. Sepuluh rute lainnya TIDAK dipasang.
from .routers import kasbank_v2 as _kasbank_v2  # noqa: E402

# Uang masuk/keluar manual standar SO (Kas&Bank gelombang 1, 9 Nov 2026): daftar, ringkasan, detail, riwayat, dokumen, pratinjau void.
# Rute void tetap fungsi kasbank_v2 di bawah (penentu bersama KT.rencana_void_manual); router ini tak punya rute /void.
from .routers import bank_transactions as _bank_transactions  # noqa: E402

app.include_router(_bank_transactions.router, prefix="/api/bank-transactions", tags=["kas-bank"])
app.add_api_route(
    "/api/bank-transactions/{transaction_id}/void",
    _kasbank_v2.void_transaction,
    methods=["POST"],
    tags=["kas-bank"],
)
app.include_router(expense_extended.router, prefix="/api", tags=["expense-extended"])
# Payroll router (Penggajian)
app.include_router(lampiran_induk.router_gaji_run, prefix="/api/payroll", tags=["payroll"])  # B3 lampiran penggajian (flag gaji_lampiran_v1)
app.include_router(lampiran_induk.router_gaji_bayar, prefix="/api/payroll-payments", tags=["payroll-payments"])  # B3
app.include_router(payroll.router, prefix="/api/payroll", tags=["payroll"])
app.include_router(
    payroll_payments.router, prefix="/api/payroll-payments", tags=["payroll-payments"]
)
app.include_router(
    salary_components.router,
    prefix="/api/salary-components",
    tags=["salary-components"],
)
app.include_router(
    payroll_config.router, prefix="/api/payroll-config", tags=["payroll-config"]
)
app.include_router(
    employee_advances.router, prefix="/api/employee-advances", tags=["employee-advances"]
)


# Agentic Chat Action Mode router (Sprint 1 - Conversational Accounting)
# DEPRECATED: replaced by unified_chat at /api/v3/chat
# app.include_router(action_chat.router, prefix="/api/action-chat", tags=["action-chat"])
app.include_router(chat_history.router, prefix="/api/v3/chat", tags=["chat-history"])
app.include_router(chat_usage.router, prefix="/api/v3/chat", tags=["chat-usage"])
app.include_router(unified_chat.router, prefix="/api/v3/chat", tags=["unified-chat"])
app.include_router(userguide_doc.router, prefix="/api/v3/chat", tags=["userguide-doc"])
app.include_router(
    document_intake.router, prefix="/api/document-intake", tags=["document-intake"]
)
app.include_router(efaktur.router, prefix="/api/efaktur", tags=["E-Faktur Export"])
app.include_router(deliveries.router, prefix="/api/deliveries", tags=["deliveries"])
app.include_router(sj_so.router, prefix="/api", tags=["sj-so"])
app.include_router(units.router, prefix="/api/units", tags=["Units"])
app.include_router(reports_profitability.router)


@app.get("/")
async def root():
    return {
        "message": "MilkyHoop API Gateway v3.0.0",
        "status": "operational",
        "phase": "Phase 2 - Authentication Active",
        "features": {
            "authentication": "Active - JWT + Session Management",
            "session_management": "Active - Redis Storage",
            "middleware": "Active - Path-based Access Control",
            "multi_tenant": "Active",
            "chatbot_services": "Active",
            "field_level_encryption": "Active"
            if (FLE_AVAILABLE and settings.FLE_ENABLED)
            else "Disabled",
        },
        "endpoints": {
            "protected": ["/chat/", "/api/setup/", "/api/test/", "/api/auth/"],
            "public": ["/health", "/healthz", "/docs", "/", "/{tenant_id}/chat"],
            "session": [
                "/api/auth/logout",
                "/api/auth/logout-all",
                "/api/auth/sessions",
            ],
        },
        "routes": {
            "setup_mode": "POST /api/setup/chat (authenticated)",
            "customer_mode": "POST /{tenant_id}/chat (public)",
            "tenant_mode": "POST /api/tenant/{tenant_id}/chat (authenticated)",
        },
    }


@app.get("/healthz")
async def healthz():
    return {"status": "healthy", "phase": "2", "middleware": "active"}


@app.get("/ready")
async def ready():
    """Readiness probe — checks DB + Redis connectivity. 200 if both OK, 503 otherwise."""
    from fastapi.responses import JSONResponse

    checks = {"db": False, "redis": False}
    try:
        from .services.db_pool import get_db_pool

        pool = await get_db_pool()
        async with pool.acquire() as conn:
            r = await conn.fetchval("SELECT 1")
            checks["db"] = r == 1
    except Exception as e:
        checks["db_error"] = str(e)[:200]
    try:
        from .services.redis_client import get_redis

        rc = await get_redis()
        if rc is not None:
            await rc.ping()
            checks["redis"] = True
    except Exception as e:
        checks["redis_error"] = str(e)[:200]
    if not (checks["db"] and checks["redis"]):
        return JSONResponse(
            status_code=503, content={"status": "not_ready", "checks": checks}
        )
    return {"status": "ready", "checks": checks}


@app.get("/version")
async def version():
    """Version info: commit SHA + build time + app version. Read from env (set by deploy script)."""
    import os

    return {
        "commit": (os.environ.get("GIT_SHA") or "unknown")[:12],
        "build_time": os.environ.get("BUILD_TIME") or "unknown",
        "version": os.environ.get("APP_VERSION") or "0.3.0",
    }


# ===========================================
# ALIAS ENDPOINTS FOR AUDIT COMPATIBILITY
# ===========================================

import asyncpg  # noqa: E402
from fastapi import HTTPException, Request, Query  # noqa: E402
from typing import Optional  # noqa: E402
from datetime import date  # noqa: E402


async def _get_pool() -> asyncpg.Pool:
    """Get singleton connection pool (Law 32)."""
    from .services.db_pool import get_db_pool

    return await get_db_pool()


def _get_user_context(request: Request) -> dict:
    """Extract user context from request."""
    if not hasattr(request.state, "user") or not request.state.user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    user = request.state.user
    tenant_id = user.get("tenant_id")
    if not tenant_id:
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
    return {"tenant_id": tenant_id, "user_id": user.get("user_id")}


# Note: /api/journals is now handled by journals.router (Accounting Kernel Layer 0)


@app.get("/api/payments", tags=["payments"])
async def list_payments(
    request: Request,
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    payment_type: Optional[str] = Query(default=None),
    start_date: Optional[date] = Query(default=None),
    end_date: Optional[date] = Query(default=None),
):
    """List all payments (sales invoice payments + bill payments) - alias endpoint."""
    try:
        ctx = _get_user_context(request)
        pool = await _get_pool()

        async with pool.acquire() as conn:
            # Build unified payments query from both tables
            params = [ctx["tenant_id"]]
            param_idx = 2

            date_filter = ""
            if start_date:
                date_filter += f" AND payment_date >= ${param_idx}"
                params.append(start_date)
                param_idx += 1
            if end_date:
                date_filter += f" AND payment_date <= ${param_idx}"
                params.append(end_date)
                param_idx += 1

            type_filter_received = "" if payment_type != "made" else "AND 1=0"
            type_filter_made = "" if payment_type != "received" else "AND 1=0"

            # Unified query combining sales invoice payments and bill payments
            query = f"""
                WITH unified_payments AS (
                    SELECT
                        sip.id,
                        sip.payment_date,
                        sip.amount,
                        sip.payment_method,
                        si.invoice_number as reference_number,
                        'received' as payment_type,
                        sip.created_at
                    FROM sales_invoice_payments sip
                    JOIN sales_invoices si ON si.id = sip.invoice_id
                    WHERE si.tenant_id = $1 {date_filter} {type_filter_received}

                    UNION ALL

                    SELECT
                        bp.id,
                        bp.payment_date,
                        bp.total_amount as amount,
                        bp.payment_method,
                        b.invoice_number as reference_number,
                        'made' as payment_type,
                        bp.created_at
                    FROM bill_payments_v2 bp
                    JOIN bill_payment_allocations bpa ON bpa.payment_id = bp.id
                    JOIN bills b ON b.id = bpa.bill_id
                    WHERE bp.tenant_id = $1 AND bp.status = 'posted' {date_filter} {type_filter_made}
                )
                SELECT * FROM unified_payments
                ORDER BY created_at DESC
                LIMIT ${param_idx} OFFSET ${param_idx + 1}
            """
            params.extend([per_page, (page - 1) * per_page])

            rows = await conn.fetch(query, *params)

            # Count total
            count_query = f"""
                SELECT (
                    SELECT COUNT(*) FROM sales_invoice_payments sip
                    JOIN sales_invoices si ON si.id = sip.invoice_id
                    WHERE si.tenant_id = $1 {date_filter} {type_filter_received}
                ) + (
                    SELECT COUNT(*) FROM bill_payments_v2 bp
                    JOIN bill_payment_allocations bpa ON bpa.payment_id = bp.id
                    JOIN bills b ON b.id = bpa.bill_id
                    WHERE bp.tenant_id = $1 AND bp.status = 'posted' {date_filter} {type_filter_made}
                )
            """
            total = await conn.fetchval(
                count_query, *params[:-2]
            )  # Exclude pagination params

            return {
                "success": True,
                "data": [
                    {
                        "id": str(row["id"]),
                        "payment_date": row["payment_date"].isoformat()
                        if row["payment_date"]
                        else None,
                        "amount": row["amount"],
                        "payment_method": row["payment_method"],
                        "reference_number": row["reference_number"],
                        "payment_type": row["payment_type"],
                        "created_at": row["created_at"].isoformat()
                        if row["created_at"]
                        else None,
                    }
                    for row in rows
                ],
                "pagination": {
                    "page": page,
                    "per_page": per_page,
                    "total": total,
                    "total_pages": (total + per_page - 1) // per_page if total else 0,
                },
            }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing payments: {e}")
        raise HTTPException(status_code=500, detail="Failed to list payments")


# Note: /api/production/orders is handled by the production.py router
# Added /orders alias endpoint in production.py to avoid route conflict with /{order_id}

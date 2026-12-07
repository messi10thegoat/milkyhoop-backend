"""Pemasangan Milkybook ke app gateway (paket aktivasi). main.py: `app.include_router(milkybook_router(), prefix="/api/milkybook")`.

Semua impor berat (DB, Redis, middleware izin, SDK) MALAS: modul ini aman diimpor suite unit.
Urutan aktivasi + mundur: FE docs/asisten-rancangan §11.12 (runbook).
"""
from __future__ import annotations

from typing import Optional

import logging
from contextlib import asynccontextmanager
from datetime import date
from functools import lru_cache

logger = logging.getLogger(__name__)


class _AuditMalas:
    """AuditPostgres dengan pool diambil saat tulis pertama. Galat audit dicatat, TIDAK memutus percakapan
    (tulis buku tetap dijaga kartu + idempotency BE; audit = jejak, bukan pagar)."""

    def __init__(self):
        self._inti = None

    async def tulis(self, baris) -> None:
        try:
            if self._inti is None:
                from ..services.db_pool import get_db_pool
                from .inti.audit import AuditPostgres
                self._inti = AuditPostgres(await get_db_pool())
            await self._inti.tulis(baris)
        except Exception as e:  # pragma: no cover - jalur produksi
            logger.error("[MILKYBOOK] audit gagal (%s): %s", baris.peristiwa, type(e).__name__)

    async def tulis_wajib(self, baris) -> None:
        """BUG-490: jalur uang — galat audit NAIK (setujui menolak tulis), dicatat di log."""
        try:
            if self._inti is None:
                from ..services.db_pool import get_db_pool
                from .inti.audit import AuditPostgres
                self._inti = AuditPostgres(await get_db_pool())
            await self._inti.tulis(baris)
        except Exception as e:  # pragma: no cover - jalur produksi
            logger.error("[MILKYBOOK] audit WAJIB gagal (%s) sesi=%s: %s", baris.peristiwa, baris.sesi_id, type(e).__name__)
            raise

    async def biaya_bulan_ini(self, tenant_id: str):
        """#11: galat baca -> None = pagar TIDAK memblok (fail-open, dicatat); batas keras tetap batas belanja Console."""
        try:
            if self._inti is None:
                from ..services.db_pool import get_db_pool
                from .inti.audit import AuditPostgres
                self._inti = AuditPostgres(await get_db_pool())
            return await self._inti.biaya_bulan_ini(tenant_id)
        except Exception as e:  # pragma: no cover - jalur produksi
            logger.error("[MILKYBOOK] baca biaya gagal: %s", type(e).__name__)
            return None


@lru_cache(maxsize=1)
def _antrean():
    """Antrean pekerja Mac (mode langganan) di Redis yang sama dengan penyimpanan sesi; dibuat malas."""
    import redis.asyncio as redis

    from ..config import settings
    from .inti.langganan import AntreanRedis
    return AntreanRedis(redis.from_url(settings.REDIS_URL, decode_responses=True))


def _token_pekerja() -> str:
    import os
    return os.environ.get("MILKYBOOK_PEKERJA_TOKEN", "")


@lru_cache(maxsize=1)
def _putaran():
    from .inti.konfigurasi import buat_putaran_dari_env
    from .inti.registri import Registri
    from .paket import semua
    p = buat_putaran_dari_env(Registri(semua()), _AuditMalas(), antrean_fn=_antrean)
    # BUG-498: gudang WAJIB terpasang sejak putaran dibangun. Dulu hanya rute pesan-dokumen yang mengisinya ->
    # gateway --workers 2: Setuju di worker lain = gudang None = lampiran gagal diam-diam.
    p.gudang = _gudang()
    p.kunci_tulis = _kunci_pg  # BUG-492/493: kunci tulis lintas worker
    p.tawaran_pengingat = _tawaran_pengingat  # v5 t3 (§9): flag milkybook_pengingat_v1; mati = None
    return p


async def _tawaran_pengingat(tenant_id: str, bill_id, fitur) -> Optional[dict]:
    from ..services import milkybook_pengingat as MP
    from ..services.db_pool import get_db_pool
    if MP.FLAG not in (fitur or []):
        return None
    async with (await get_db_pool()).acquire() as conn:
        return await MP.tawaran(conn, tenant_id, bill_id, fitur)


@lru_cache(maxsize=1)
def _penyimpanan():
    import redis.asyncio as redis

    from ..config import settings
    from ..services.db_pool import get_db_pool
    from .inti.penyimpanan import PenyimpananSesiPermanen
    # V530: riwayat permanen (Redis = sesi aktif; Postgres = salinan tulis-tembus + daftar Riwayat)
    return PenyimpananSesiPermanen(redis.from_url(settings.REDIS_URL, decode_responses=True), get_db_pool)


def _app():
    from ..main import app
    return app


def _izin_untuk(user):
    from ..middleware.permission_middleware import izin_rute_pengguna

    async def izin(jalur, metode):
        return await izin_rute_pengguna(user, jalur, metode)
    return izin


async def _flag(tenant_id: str) -> bool:
    from ..services.db_pool import get_db_pool
    from ..services.tenant_features import fitur_aktif
    from .inti.router import FLAG
    async with (await get_db_pool()).acquire() as conn:
        return FLAG in await fitur_aktif(conn, tenant_id)


async def _fitur(tenant_id: str) -> list:
    """Flag tenant (paket berfitur, mis. milkybook_pembelian_v1). Absen = mati."""
    from ..services.db_pool import get_db_pool
    from ..services.tenant_features import fitur_aktif
    async with (await get_db_pool()).acquire() as conn:
        return await fitur_aktif(conn, tenant_id)


def _kunci_pg(tenant_id: str, kunci: str):
    """BUG-492/493: kunci tulis LINTAS worker = advisory lock sesi Postgres (hashtextextended), dilepas sebelum koneksi kembali ke pool.
    Tak didapat <= 15 dtk -> KunciSibuk (NOL tulis)."""
    import asyncio
    from contextlib import asynccontextmanager

    from ..services.db_pool import get_db_pool
    from .inti.putaran import KunciSibuk

    @asynccontextmanager
    async def _k():
        nama = f"milkybook-tulis:{tenant_id}:{kunci}"
        async with (await get_db_pool()).acquire() as conn:
            for _ in range(150):
                if await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", nama):
                    break
                await asyncio.sleep(0.1)
            else:
                raise KunciSibuk(nama)
            try:
                yield
            finally:
                await conn.fetchval("SELECT pg_advisory_unlock(hashtextextended($1, 0))", nama)
    return _k()


@lru_cache(maxsize=1)
def _gudang():
    from .inti.lampiran import GudangMinio
    return GudangMinio()


async def _hari_ini(tenant_id: str) -> date:
    from ..services.db_pool import get_db_pool
    from ..utils.tanggal_tenant import tanggal_dokumen
    async with (await get_db_pool()).acquire() as conn:
        return await tanggal_dokumen(conn, tenant_id)


class _PenyimpananMalas:
    def __getattr__(self, nama):
        return getattr(_penyimpanan(), nama)


async def _flag_v2(tenant_id: str) -> bool:
    from ..services.db_pool import get_db_pool
    from ..services.tenant_features import fitur_aktif
    from .v2.router import FLAG
    async with (await get_db_pool()).acquire() as conn:
        return FLAG in await fitur_aktif(conn, tenant_id)


async def _izin_v2(user, jalur, metode):
    from ..middleware.permission_middleware import izin_rute_pengguna
    return await izin_rute_pengguna(user, jalur, metode)


@asynccontextmanager
async def _koneksi():
    from ..services.db_pool import get_db_pool
    async with (await get_db_pool()).acquire() as conn:
        yield conn


@lru_cache(maxsize=1)
def _pemanggil_v2():
    """Lapisan LLM v2 (P5): HANYA MILKYBOOK_ANTHROPIC_API_KEY (kunci terpisah ber-batas belanja). Tanpa kunci = None
    (tafsir menjawab tanya balik), TIDAK pernah jatuh ke ANTHROPIC_API_KEY lingkungan (aturan pemilik)."""
    import os

    from .inti.model import MODEL_BAWAAN, PemanggilAnthropic
    kunci = os.environ.get("MILKYBOOK_ANTHROPIC_API_KEY") or None
    if not kunci:
        return None
    return PemanggilAnthropic(model=os.environ.get("MILKYBOOK_MODEL", MODEL_BAWAAN), api_key=kunci, max_tokens=4000,
                              ttl_prefiks=None)


def _tafsir_v2():
    """Dibaca SETIAP panggilan (batas dan effort dari .env tanpa rilis kode)."""
    import os

    from .inti.konfigurasi import batas_bulan_dari_env
    from .v2.tafsir import EFFORT_BAWAAN
    return {"pemanggil": _pemanggil_v2(), "audit": _AuditMalas(), "batas_fn": batas_bulan_dari_env(),
            "effort": os.environ.get("MILKYBOOK_V2_EFFORT", EFFORT_BAWAAN)}


def milkybook_router():
    from .inti.router import buat_router
    from .v2.router import buat_router_v2
    r = buat_router(_putaran, _PenyimpananMalas(), app_fn=_app, izin_fn_untuk=_izin_untuk,
                    flag_fn=_flag, hari_ini_fn=_hari_ini, fitur_fn=_fitur, gudang_fn=_gudang,
                    antrean_fn=_antrean, token_pekerja_fn=_token_pekerja, koneksi_fn=_koneksi)
    r.include_router(buat_router_v2(flag_fn=_flag_v2, conn_fn=_koneksi, izin_fn=_izin_v2, tafsir_fn=_tafsir_v2), prefix="/v2")  # flag milkybook_v2 (31 Okt)
    return r

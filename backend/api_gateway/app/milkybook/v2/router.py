"""Rute Milkybook v2 di bawah /api/milkybook/v2. Pengguna + tenant dari token; flag `milkybook_v2` mati = 404.
Izin per rute di ROUTE_PERMISSIONS (READ-authz: GET tak terpetakan = tertutup)."""
from __future__ import annotations

from datetime import date
from uuid import UUID
from typing import Callable, Optional

from fastapi import APIRouter, HTTPException, Query, Request, Response

from . import biaya, buat_penawaran, cari_barang, cari_pelanggan, draf, tafsir

FLAG = "milkybook_v2"


def buat_router_v2(*, flag_fn: Callable, conn_fn: Callable, izin_fn: Callable,
                   tafsir_fn: Optional[Callable] = None) -> APIRouter:
    """flag_fn(tenant_id) -> awaitable bool; conn_fn() -> async context manager koneksi DB;
    izin_fn(user, jalur[], metode) -> awaitable {jalur: bool} (peta rute yang sama dengan middleware);
    tafsir_fn() -> {pemanggil, audit, batas_fn, effort} untuk lapisan LLM (None = tanpa model: tanya balik)."""
    r = APIRouter()

    async def _pengguna(request: Request) -> dict:
        user = getattr(request.state, "user", None)
        if not user or not user.get("tenant_id") or not user.get("user_id"):
            raise HTTPException(401, "Tidak terautentikasi")
        if not await flag_fn(user["tenant_id"]):
            raise HTTPException(404, "Tidak ditemukan")
        return user

    @r.get("/pelanggan")
    async def cari_pelanggan_v2(request: Request, q: str = Query("", max_length=80),
                                batas: int = Query(6, ge=1, le=10)):
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return {"items": await cari_pelanggan.cari(conn, user["tenant_id"], q, batas)}

    @r.get("/barang")
    async def cari_barang_v2(request: Request, q: str = Query("", max_length=80),
                             batas: int = Query(6, ge=1, le=10)):
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return {"items": await cari_barang.cari(conn, user["tenant_id"], q, batas)}

    @r.post("/penawaran")
    async def buat_penawaran_v2(request: Request, body: buat_penawaran.BuatPenawaranV2, response: Response):
        """Simpan draf: pelanggan baru + barang baru + penawaran SATU transaksi (03 §3); X-Idempotency-Key wajib per draf."""
        from ...services import idem_buat
        user = await _pengguna(request)
        kunci = idem_buat.kunci_dari(request)
        async with conn_fn() as conn:
            return await buat_penawaran.buat(conn, user, body, kunci, izin_fn=izin_fn, response=response)

    @r.get("/percakapan")
    async def daftar_percakapan_v2(request: Request):
        """Riwayat/Lanjutkan: percakapan milik pengguna ini, 7 hari, terbaru dulu (ringkasan draf tanpa harga)."""
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return {"items": await draf.daftar(conn, user)}

    @r.post("/percakapan")
    async def buat_percakapan_v2(request: Request, body: draf.BuatPercakapan):
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return await draf.buat(conn, user, body)

    @r.get("/percakapan/{percakapan_id}")
    async def ambil_percakapan_v2(request: Request, percakapan_id: str):
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return await draf.ambil(conn, user, percakapan_id)

    @r.put("/percakapan/{percakapan_id}")
    async def simpan_draf_v2(request: Request, percakapan_id: str, body: draf.SimpanDraf):
        """Simpan draf aktif + parkir; versi basi = 409 VERSI_BASI (konkurensi optimistis)."""
        user = await _pengguna(request)
        async with conn_fn() as conn:
            return await draf.simpan(conn, user, percakapan_id, body)

    @r.post("/tafsir")
    async def tafsir_v2(request: Request, body: tafsir.MintaTafsir):
        """Cadangan LLM (03 §4): FE memanggil HANYA saat aturan unknown/clarify. Baca saja; keluaran tertutup."""
        user = await _pengguna(request)
        dep = tafsir_fn() if tafsir_fn else {"pemanggil": None, "audit": None, "batas_fn": lambda t: None}
        async with conn_fn() as conn:
            return await tafsir.tafsir(conn, user, body, **dep)

    @r.get("/biaya/pratinjau")
    async def pratinjau_biaya_v2(request: Request, untuk: str = Query("", max_length=100),
                                 jumlah: Optional[int] = Query(None, gt=0, le=biaya.MAKS_JUMLAH),
                                 dari_id: Optional[UUID] = Query(None), akun_id: Optional[UUID] = Query(None),
                                 tanggal: Optional[date] = Query(None)):
        """Kartu tinjau catat biaya (02-ALUR §F): Dari/Akun belajar dari riwayat; baca saja."""
        from ...utils.tanggal_tenant import tanggal_dokumen
        user = await _pengguna(request)
        async with conn_fn() as conn:
            hari_ini = await tanggal_dokumen(conn, user["tenant_id"])
            return await biaya.pratinjau(conn, user["tenant_id"], untuk, jumlah, tanggal or hari_ini, dari_id, akun_id)

    @r.post("/biaya")
    async def catat_biaya_v2(request: Request, body: biaya.CatatBiaya, response: Response):
        """Simpan kartu biaya = jalur POST /expenses yang sama (posted), X-Idempotency-Key wajib per kartu."""
        from ...services import idem_buat
        from ...utils.tanggal_tenant import tanggal_dokumen
        user = await _pengguna(request)
        kunci = idem_buat.kunci_dari(request)
        async with conn_fn() as conn:
            hari_ini = await tanggal_dokumen(conn, user["tenant_id"])
            return await biaya.catat(conn, user, body, kunci, hari_ini, izin_fn=izin_fn, response=response)

    # ── v5 tahap 3: pengingat jatuh tempo (KONTRAK-MILKYBOOK-DRAF-v5 §9; flag gelap milkybook_pengingat_v1; mati = 404) ──
    async def _pengguna_pengingat(request: Request, conn) -> dict:
        from ...services import milkybook_pengingat as MP
        from ...services.tenant_features import fitur_aktif
        user = await _pengguna(request)
        if MP.FLAG not in await fitur_aktif(conn, user["tenant_id"]):
            raise HTTPException(404, "Tidak ditemukan")
        return user

    @r.post("/pengingat")
    async def pasang_pengingat_v2(request: Request, response: Response):
        from ...services import milkybook_pengingat as MP
        body = await request.json()
        async with conn_fn() as conn:
            user = await _pengguna_pengingat(request, conn)
            st, isi = await MP.pasang(conn, user["tenant_id"], user["user_id"], body.get("bill_id"), str(body.get("pilihan_id") or ""))
        if st >= 400:
            raise HTTPException(st, isi["detail"])
        response.status_code = st
        return isi

    @r.get("/pengingat")
    async def daftar_pengingat_v2(request: Request, status: str = Query("tampil", pattern="^tampil$")):
        from ...services import milkybook_pengingat as MP
        async with conn_fn() as conn:
            user = await _pengguna_pengingat(request, conn)
            return {"items": await MP.daftar_tampil(conn, user["tenant_id"])}

    @r.post("/pengingat/{pid}/baca")
    async def baca_pengingat_v2(request: Request, pid: str):
        from ...services import milkybook_pengingat as MP
        async with conn_fn() as conn:
            user = await _pengguna_pengingat(request, conn)
            if not await MP.baca(conn, user["tenant_id"], pid):
                raise HTTPException(404, "Tidak ditemukan")
        return {"ok": True}

    return r

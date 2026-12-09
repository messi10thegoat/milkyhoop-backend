"""B4 Biaya Berulang (flag gelap biaya_berulang_v1; V539). Logika + penjelasan: services/biaya_berulang.py. Izin = modul expense (salinan izin biaya)."""
from datetime import date
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from starlette.requests import Request as StarletteRequest

from ..services import biaya_berulang as BB

router = APIRouter()


async def get_pool():
    from ..services.db_pool import get_db_pool
    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user or not user.get("tenant_id"):
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    from uuid import UUID as _U
    uid = user.get("user_id")
    return {"tenant_id": user["tenant_id"], "user_id": _U(uid) if uid else None}


class JadwalBaru(BaseModel):
    nama: str = Field(..., min_length=1, max_length=100)
    source_expense_id: UUID
    frequency: str
    interval_count: int = Field(1, ge=1)
    start_date: date
    end_date: Optional[date] = None


class JadwalUbah(BaseModel):
    nama: Optional[str] = Field(None, min_length=1, max_length=100)
    end_date: Optional[date] = None
    frequency: Optional[str] = None
    interval_count: Optional[int] = Field(None, ge=1)
    next_date: Optional[date] = None


class Jalankan(BaseModel):
    tanggal_jadwal: date = Field(..., description="next_date yang dilihat pemanggil (anti klik ganda)")


async def _baca(conn, tid, templat_id):
    r = await conn.fetchrow(f"SELECT {BB.KOLOM} FROM {BB.TABEL} WHERE id = $1 AND tenant_id = $2", templat_id, tid)
    if not r:
        raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
    return r


@router.get("")
async def daftar(request: Request):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await BB.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(f"SELECT {BB.KOLOM} FROM {BB.TABEL} WHERE tenant_id = $1 ORDER BY next_date NULLS LAST, nama", ctx["tenant_id"])
        return {"success": True, "data": await BB.perkaya(conn, ctx["tenant_id"], rows)}


@router.get("/due")
async def jatuh_tempo(request: Request):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await BB.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(f"SELECT {BB.KOLOM} FROM {BB.TABEL} WHERE tenant_id = $1 AND status = 'active' AND next_date <= $2 ORDER BY next_date, nama",
                                ctx["tenant_id"], date.today())
        data = await BB.perkaya(conn, ctx["tenant_id"], rows)
        return {"success": True, "data": data, "count": len(data)}


@router.get("/{templat_id}")
async def rincian(request: Request, templat_id: UUID):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await BB.siap(conn, ctx["tenant_id"])
        return {"success": True, "data": (await BB.perkaya(conn, ctx["tenant_id"], [await _baca(conn, ctx["tenant_id"], templat_id)]))[0]}


@router.post("", status_code=201)
async def buat(request: Request, body: JadwalBaru):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await BB.siap(conn, tid)
            BB.periksa_jadwal(body.frequency, body.interval_count, body.start_date, body.end_date)
            s = await conn.fetchrow("SELECT id FROM expenses WHERE id = $1 AND tenant_id = $2", body.source_expense_id, tid)
            if not s:
                raise BB.galat("BIAYA_BERULANG_SUMBER_TIDAK_ADA", 404)
            r = await conn.fetchrow(
                f"INSERT INTO {BB.TABEL} (tenant_id, nama, source_expense_id, frequency, interval_count, start_date, end_date, next_date, created_by) "
                f"VALUES ($1,$2,$3,$4,$5,$6,$7,$6,$8) RETURNING {BB.KOLOM}",
                tid, body.nama, body.source_expense_id, body.frequency, body.interval_count, body.start_date, body.end_date, ctx["user_id"])
            return {"success": True, "data": (await BB.perkaya(conn, tid, [r]))[0]}


@router.patch("/{templat_id}")
async def ubah(request: Request, templat_id: UUID, body: JadwalUbah):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await BB.siap(conn, tid)
            await conn.execute(BB.SQL_KUNCI, f"EXPENSE_RECURRING:{templat_id}")
            t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
            frekuensi, interval = body.frequency or t["frequency"], body.interval_count or t["interval_count"]
            berikut = body.next_date or t["next_date"]
            jadwal_baru = (frekuensi, interval, berikut) != (t["frequency"], t["interval_count"], t["next_date"])
            mulai = berikut if jadwal_baru else t["start_date"]
            akhir = body.end_date if body.end_date is not None else t["end_date"]
            BB.periksa_jadwal(frekuensi, interval, mulai, akhir)
            status = t["status"]
            if status == "ended" and body.end_date is not None and berikut <= body.end_date:
                status = "active"
            r = await conn.fetchrow(
                f"UPDATE {BB.TABEL} SET nama = COALESCE($3, nama), end_date = $4, status = $5, frequency = $6, interval_count = $7, next_date = $8, start_date = $9, "
                f"updated_at = NOW() WHERE id = $1 AND tenant_id = $2 RETURNING {BB.KOLOM}", templat_id, tid, body.nama, akhir, status, frekuensi, interval, berikut, mulai)
            return {"success": True, "data": (await BB.perkaya(conn, tid, [r]))[0]}


@router.delete("/{templat_id}")
async def hapus(request: Request, templat_id: UUID):
    """Hapus jadwal (draf Biaya yang sudah lahir tetap ada)."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await BB.siap(conn, ctx["tenant_id"])
        n = await conn.execute(f"DELETE FROM {BB.TABEL} WHERE id = $1 AND tenant_id = $2", templat_id, ctx["tenant_id"])
        if n.endswith(" 0"):
            raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
        return {"success": True}


async def _status(request: Request, templat_id: UUID, dari: tuple, ke: str):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await BB.siap(conn, tid)
            await conn.execute(BB.SQL_KUNCI, f"EXPENSE_RECURRING:{templat_id}")
            t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
            if t["status"] not in dari:
                raise BB.galat("BIAYA_BERULANG_TIDAK_AKTIF", 409)
            r = await conn.fetchrow(f"UPDATE {BB.TABEL} SET status = $3, updated_at = NOW() WHERE id = $1 AND tenant_id = $2 RETURNING {BB.KOLOM}", templat_id, tid, ke)
            return {"success": True, "data": (await BB.perkaya(conn, tid, [r]))[0]}


@router.post("/{templat_id}/pause")
async def jeda(request: Request, templat_id: UUID):
    return await _status(request, templat_id, ("active",), "paused")


@router.post("/{templat_id}/resume")
async def lanjut(request: Request, templat_id: UUID):
    return await _status(request, templat_id, ("paused",), "active")


@router.post("/{templat_id}/stop")
async def hentikan(request: Request, templat_id: UUID):
    return await _status(request, templat_id, ("active", "paused"), "ended")


@router.post("/{templat_id}/skip")
async def lewati(request: Request, templat_id: UUID, body: Jalankan):
    """Lewati SATU jadwal: next_date maju satu langkah TANPA draf; jumlah_dibuat/last_date tak berubah."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await BB.siap(conn, tid)
            await conn.execute(BB.SQL_KUNCI, f"EXPENSE_RECURRING:{templat_id}")
            t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
            if t["status"] != "active":
                raise BB.galat("BIAYA_BERULANG_TIDAK_AKTIF", 409)
            if t["next_date"] != body.tanggal_jadwal:
                raise BB.galat("BIAYA_BERULANG_SUDAH_DIBUAT", 409)
            berikut = BB.berikut_sesudah(t, t["next_date"])
            r = await conn.fetchrow(f"UPDATE {BB.TABEL} SET next_date = $3, status = $4, updated_at = NOW() WHERE id = $1 AND tenant_id = $2 RETURNING {BB.KOLOM}",
                                    templat_id, tid, berikut, BB.status_sesudah(t, berikut))
            return {"success": True, "data": (await BB.perkaya(conn, tid, [r]))[0]}


def _dengan_kunci(request: Request, kunci: str) -> Request:
    """Salinan Request dengan X-Idempotency-Key = kunci jadwal (state/user dibagi) -> create_expense memutar ulang draf yang sama."""
    scope = dict(request.scope)
    scope["headers"] = [(k, v) for k, v in request.scope.get("headers", []) if k.lower() not in (b"x-idempotency-key", b"idempotency-key")] + [(b"x-idempotency-key", kunci.encode())]
    return StarletteRequest(scope, request.receive)


@router.post("/{templat_id}/generate")
async def jalankan(request: Request, templat_id: UUID, body: Jalankan, response: Response = None):
    """Proses SATU jadwal: DRAF Biaya baru dari Biaya sumber (penulis Salin + Buat yang sama), lalu maju ke tanggal berikut. Draf = tanpa jurnal."""
    from . import expenses as EX
    from ..schemas.expenses import CreateExpenseRequest
    from ..services import biaya_salin as BS
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await BB.siap(conn, tid)
            await conn.execute(BB.SQL_KUNCI, f"EXPENSE_RECURRING:{templat_id}")
            t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise BB.galat("BIAYA_BERULANG_TIDAK_DITEMUKAN", 404)
            if t["status"] != "active":
                raise BB.galat("BIAYA_BERULANG_TIDAK_AKTIF", 409)
            if t["next_date"] != body.tanggal_jadwal:
                raise BB.galat("BIAYA_BERULANG_SUDAH_DIBUAT", 409)
            asal = await conn.fetchrow(BS.SQL_BIAYA, str(t["source_expense_id"]), tid)
            if not asal:
                raise BB.galat("BIAYA_BERULANG_SUMBER_TIDAK_ADA", 404)
            items = await conn.fetch(BS.SQL_BARIS, str(t["source_expense_id"]), tid)
            tanggal = t["next_date"]
    try:
        baru = BS.permintaan(dict(asal), [dict(b) for b in items], tanggal, CreateExpenseRequest)
    except ValueError:
        raise BB.galat("BIAYA_BERULANG_SUMBER_TIDAK_SAH", 422)
    hasil = await EX.create_expense(_dengan_kunci(request, f"RECUR-EXP:{templat_id}:{tanggal.isoformat()}"), baru, response)
    data = hasil["data"] if isinstance(hasil, dict) else getattr(hasil, "data", None)
    expense_id = (data or {}).get("id")
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(BB.SQL_KUNCI, f"EXPENSE_RECURRING:{templat_id}")
            t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            if t and t["next_date"] == tanggal and t["status"] == "active":      # sudah maju (putar ulang/klik ganda) -> tak maju dua kali
                berikut = BB.berikut_sesudah(t, tanggal)
                await conn.execute(BB.SQL_MAJU, templat_id, tid, tanggal, expense_id, berikut, BB.status_sesudah(t, berikut))
                t = await conn.fetchrow(BB.SQL_BACA_KUNCI, templat_id, tid)
            return {"success": True, "data": {"expense_id": expense_id, "expense_number": (data or {}).get("expense_number"), "tanggal": tanggal.isoformat(),
                                              "next_date": t["next_date"].isoformat() if t and t["next_date"] else None, "status": t["status"] if t else None,
                                              "jumlah_dibuat": t["jumlah_dibuat"] if t else None}}

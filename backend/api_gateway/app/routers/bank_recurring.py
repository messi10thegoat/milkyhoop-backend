"""C5 transaksi berulang Kas & Bank (flag gelap kasbank_berulang_v1). Logika + penjelasan di services/kasbank_berulang.py."""
import json
from datetime import date
from typing import Any, Dict, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field

from ..schemas.bank_accounts import CreateManualTransactionRequest
from ..services import kasbank_berulang as KB
from ..services import kasbank_tulis as KT

router = APIRouter()

KOLOM = ("id, nama, bank_account_id, payload, frequency, interval_count, start_date, end_date, next_date, last_date, "
         "last_bank_transaction_id, status, jumlah_dibuat, created_at")


async def get_pool():
    from ..services.db_pool import get_db_pool
    return await get_db_pool()


def get_user_context(request: Request) -> dict:
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    if not user.get("tenant_id"):
        raise HTTPException(status_code=401, detail="Sesi tidak valid, silakan masuk lagi.")
    uid = user.get("user_id")
    return {"tenant_id": user["tenant_id"], "user_id": UUID(uid) if uid else None}


class TemplatBaru(BaseModel):
    nama: str = Field(..., min_length=1, max_length=100)
    bank_account_id: UUID
    payload: Dict[str, Any] = Field(..., description="Isi permintaan Uang Masuk/Keluar (tanpa transaction_date)")
    frequency: str
    interval_count: int = Field(1, ge=1)
    start_date: date
    end_date: Optional[date] = None


class TemplatUbah(BaseModel):
    nama: Optional[str] = Field(None, min_length=1, max_length=100)
    payload: Optional[Dict[str, Any]] = None
    end_date: Optional[date] = None
    frequency: Optional[str] = None
    interval_count: Optional[int] = Field(None, ge=1)
    next_date: Optional[date] = None


class Jalankan(BaseModel):
    tanggal_jadwal: date = Field(..., description="next_date yang terlihat pemanggil; tak sama dengan sekarang = sudah diproses (klik ganda)")


class AksiBerulang(BaseModel):
    tersedia: bool
    alasan: Optional[str] = None


class AksiTersediaBerulang(BaseModel):
    pause: AksiBerulang
    resume: AksiBerulang
    stop: AksiBerulang
    skip: AksiBerulang
    generate: AksiBerulang
    hapus: AksiBerulang


class BarisBerulang(BaseModel):
    """Baris daftar; extra=allow supaya medan lama (payload, tanggal, dst.) tak terbuang. Medan B0 dideklarasikan eksplisit."""
    model_config = {"extra": "allow"}
    id: str
    nama: str
    status: str
    status_text: str
    aksi_tersedia: AksiTersediaBerulang


class DaftarBerulang(BaseModel):
    success: bool = True
    data: list[BarisBerulang]


def _baris(r) -> dict:
    p = r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
    return {"id": str(r["id"]), "nama": r["nama"], "bank_account_id": str(r["bank_account_id"]), "payload": p, "frequency": r["frequency"],
            "interval_count": r["interval_count"], "start_date": r["start_date"].isoformat(), "end_date": r["end_date"].isoformat() if r["end_date"] else None,
            "next_date": r["next_date"].isoformat() if r["next_date"] else None, "last_date": r["last_date"].isoformat() if r["last_date"] else None,
            "last_bank_transaction_id": str(r["last_bank_transaction_id"]) if r["last_bank_transaction_id"] else None, "status": r["status"],
            "jumlah_dibuat": r["jumlah_dibuat"]}


def _bersih(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k != "transaction_date"}


@router.get("", response_model=DaftarBerulang)
async def daftar(request: Request):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KB.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(f"SELECT {KOLOM} FROM {KB.TABEL} WHERE tenant_id = $1 ORDER BY next_date NULLS LAST, nama", ctx["tenant_id"])
        return {"success": True, "data": await KB.perkaya(conn, ctx["tenant_id"], [_baris(r) for r in rows])}


@router.get("/due")
async def jatuh_tempo(request: Request):
    """Pengingat: templat aktif dengan next_date <= hari ini."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KB.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(f"SELECT {KOLOM} FROM {KB.TABEL} WHERE tenant_id = $1 AND status = 'active' AND next_date <= $2 ORDER BY next_date, nama",
                                ctx["tenant_id"], date.today())
        data = await KB.perkaya(conn, ctx["tenant_id"], [_baris(r) for r in rows])
        return {"success": True, "data": data, **KB.ringkas_jatuh_tempo(data)}


@router.get("/export")
async def ekspor(request: Request, format: str = "xlsx", jatuh_tempo: bool = False):
    """E3: ekspor daftar templat berulang (xlsx|csv); jatuh_tempo=true = hanya yang jatuh tempo (sama dengan /due). Data = perkaya yang SAMA."""
    from ..services import ekspor_kasbank as EK
    from ..services import kasbank_ekspor_daftar as KED
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KB.siap(conn, ctx["tenant_id"])
        if jatuh_tempo:
            rows = await conn.fetch(f"SELECT {KOLOM} FROM {KB.TABEL} WHERE tenant_id = $1 AND status = 'active' AND next_date <= $2 ORDER BY next_date, nama LIMIT $3",
                                    ctx["tenant_id"], date.today(), EK.MAKS_BARIS + 1)
        else:
            rows = await conn.fetch(f"SELECT {KOLOM} FROM {KB.TABEL} WHERE tenant_id = $1 ORDER BY next_date NULLS LAST, nama LIMIT $2", ctx["tenant_id"], EK.MAKS_BARIS + 1)
        data = await KB.perkaya(conn, ctx["tenant_id"], [_baris(r) for r in rows])
        presisi = await presisi_tenant(conn, ctx["tenant_id"])
    kolom, baris, bawah = KED.tabel_berulang(data, presisi, jatuh_tempo)
    return EK.respons_ekspor(format, "berulang", "transaksi-berulang" + ("-jatuh-tempo" if jatuh_tempo else ""), kolom, baris, bawah)


@router.get("/{templat_id}")
async def rincian(request: Request, templat_id: UUID):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KB.siap(conn, ctx["tenant_id"])
        r = await conn.fetchrow(f"SELECT {KOLOM} FROM {KB.TABEL} WHERE id = $1 AND tenant_id = $2", templat_id, ctx["tenant_id"])
        if not r:
            raise KB.galat("BERULANG_TIDAK_DITEMUKAN", 404)
        d = (await KB.perkaya(conn, ctx["tenant_id"], [_baris(r)]))[0]
        return {"success": True, "data": {**d, "riwayat": await KB.riwayat(conn, ctx["tenant_id"], d)}}  # FE2 #17 (2b)


@router.post("/preview")
async def pratinjau(request: Request, body: TemplatBaru):
    """B0d pratinjau BUAT templat berulang: badan SAMA dengan POST buat, READ ONLY (transaksi readonly, nol tulisan), penentu SAMA (KB.pratinjau).
    Blok jadwal/frekuensi/templat sebelum simpan + jurnal/saldo kemunculan pertama + teks jadwal dari server. Izin = izin POST buat (kas_bank C)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction(readonly=True):
            await KB.siap(conn, tid)
            return {"success": True, "data": await KB.pratinjau(conn, tid, body, _bersih(body.payload), CreateManualTransactionRequest, KT)}


@router.post("", status_code=201)
async def buat(request: Request, body: TemplatBaru):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KB.siap(conn, tid)
            KB.periksa_jadwal(body.frequency, body.interval_count, body.start_date, body.end_date)
            payload = _bersih(body.payload)
            await KB.periksa_templat(conn, tid, body.bank_account_id, payload, body.start_date, CreateManualTransactionRequest, KT)
            r = await conn.fetchrow(
                f"INSERT INTO {KB.TABEL} (tenant_id, nama, bank_account_id, payload, frequency, interval_count, start_date, end_date, next_date, created_by) "
                f"VALUES ($1,$2,$3,$4::jsonb,$5,$6,$7,$8,$7,$9) RETURNING {KOLOM}",
                tid, body.nama, body.bank_account_id, json.dumps(payload), body.frequency, body.interval_count, body.start_date, body.end_date, ctx["user_id"])
            return {"success": True, "data": (await KB.perkaya(conn, tid, [_baris(r)]))[0]}


@router.patch("/{templat_id}")
async def ubah(request: Request, templat_id: UUID, body: TemplatUbah):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KB.siap(conn, tid)
            await conn.execute(KB.SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
            t = await conn.fetchrow(KB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise KB.galat("BERULANG_TIDAK_DITEMUKAN", 404)
            frekuensi, interval = body.frequency or t["frequency"], body.interval_count or t["interval_count"]
            berikut = body.next_date or t["next_date"]
            jadwal_baru = (frekuensi, interval, berikut) != (t["frequency"], t["interval_count"], t["next_date"])
            mulai = berikut if jadwal_baru else t["start_date"]  # jadwal berubah -> jangkar pindah ke jadwal berikut
            payload = _bersih(body.payload) if body.payload is not None else None
            if payload is not None:
                await KB.periksa_templat(conn, tid, t["bank_account_id"], payload, berikut, CreateManualTransactionRequest, KT)
            akhir = body.end_date if body.end_date is not None else t["end_date"]
            KB.periksa_jadwal(frekuensi, interval, mulai, akhir)
            status = t["status"]
            if body.end_date is not None and berikut is not None and berikut > body.end_date and status in ("active", "paused"):
                status = "ended"  # B0e: tanggal akhir di depan jadwal berikut = Berakhir (pola QBO/Accurate), bukan ditolak; tak ada transaksi baru
            elif status == "ended" and body.end_date is not None and berikut <= body.end_date:
                status = "active"  # tanggal akhir diperpanjang (ubah nama saja TIDAK menghidupkan templat yang dihentikan)
            r = await conn.fetchrow(
                f"UPDATE {KB.TABEL} SET nama = COALESCE($3, nama), payload = COALESCE($4::jsonb, payload), end_date = $5, status = $6, "
                f"frequency = $7, interval_count = $8, next_date = $9, start_date = $10, updated_at = NOW() "
                f"WHERE id = $1 AND tenant_id = $2 RETURNING {KOLOM}",
                templat_id, tid, body.nama, json.dumps(payload) if payload is not None else None, akhir, status, frekuensi, interval, berikut, mulai)
            return {"success": True, "data": (await KB.perkaya(conn, tid, [_baris(r)]))[0]}


@router.delete("/{templat_id}")
async def hapus(request: Request, templat_id: UUID):
    """Hapus templat (transaksi yang sudah dibuat tetap ada: jurnalnya sumber kebenaran, bukan templat)."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KB.siap(conn, ctx["tenant_id"])
        n = await conn.execute(f"DELETE FROM {KB.TABEL} WHERE id = $1 AND tenant_id = $2", templat_id, ctx["tenant_id"])
        if n.endswith(" 0"):
            raise KB.galat("BERULANG_TIDAK_DITEMUKAN", 404)
        return {"success": True}


async def _status(request: Request, templat_id: UUID, dari: tuple, ke: str):
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KB.siap(conn, tid)
            await conn.execute(KB.SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
            t = await conn.fetchrow(KB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise KB.galat("BERULANG_TIDAK_DITEMUKAN", 404)
            if t["status"] not in dari:
                raise KB.galat("BERULANG_TIDAK_AKTIF", 409)
            r = await conn.fetchrow(f"UPDATE {KB.TABEL} SET status = $3, updated_at = NOW() WHERE id = $1 AND tenant_id = $2 RETURNING {KOLOM}", templat_id, tid, ke)
            return {"success": True, "data": (await KB.perkaya(conn, tid, [_baris(r)]))[0]}


@router.post("/{templat_id}/pause")
async def jeda(request: Request, templat_id: UUID):
    return await _status(request, templat_id, ("active",), "paused")


@router.post("/{templat_id}/resume")
async def lanjut(request: Request, templat_id: UUID):
    return await _status(request, templat_id, ("paused",), "active")


@router.post("/{templat_id}/skip")
async def lewati(request: Request, templat_id: UUID, body: Jalankan):
    """Lewati SATU jadwal: next_date maju satu langkah TANPA transaksi; jumlah_dibuat/last_date tak berubah."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KB.siap(conn, tid)
            await conn.execute(KB.SQL_KUNCI_TEMPLAT, f"BANK_RECURRING:{templat_id}")
            t = await conn.fetchrow(KB.SQL_BACA_KUNCI, templat_id, tid)
            if not t:
                raise KB.galat("BERULANG_TIDAK_DITEMUKAN", 404)
            if t["status"] != "active" or KB.lewat_akhir(t):
                raise KB.galat("BERULANG_TIDAK_AKTIF", 409)
            if t["next_date"] != body.tanggal_jadwal:
                raise KB.galat("BERULANG_SUDAH_DIBUAT", 409)
            berikut = KB.berikut_sesudah(t, t["next_date"])
            r = await conn.fetchrow(f"UPDATE {KB.TABEL} SET next_date = $3, status = $4, updated_at = NOW() WHERE id = $1 AND tenant_id = $2 RETURNING {KOLOM}",
                                    templat_id, tid, berikut, KB.status_sesudah(t, berikut))
            return {"success": True, "data": (await KB.perkaya(conn, tid, [_baris(r)]))[0]}


@router.post("/{templat_id}/stop")
async def hentikan(request: Request, templat_id: UUID):
    """Hentikan (aktif/dijeda -> ended); templat dan riwayat tetap ada. Hapus keras = DELETE."""
    return await _status(request, templat_id, ("active", "paused"), "ended")


@router.post("/{templat_id}/generate/preview")
async def pratinjau_jalankan(request: Request, templat_id: UUID, body: Jalankan):
    """FE2 #17: pratinjau 'Buat sekarang' — READ ONLY, penentu SAMA dengan generate (KB.pratinjau_jalan). Izin = izin generate (kas_bank C)."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction(readonly=True):
            await KB.siap(conn, ctx["tenant_id"])
            return {"success": True, "data": await KB.pratinjau_jalan(conn, ctx["tenant_id"], templat_id, body.tanggal_jadwal, CreateManualTransactionRequest, KT)}


@router.post("/{templat_id}/generate")
async def jalankan(request: Request, templat_id: UUID, body: Jalankan):
    """Proses SATU jadwal: Uang Masuk/Keluar lewat penulis yang sama (semua pagar dievaluasi sekarang), lalu maju ke tanggal berikut."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KB.siap(conn, ctx["tenant_id"])
            h = await KB.eksekusi(conn, ctx, templat_id, body.tanggal_jadwal, CreateManualTransactionRequest, KT)
            return {"success": True, "data": h}

"""G14 aturan bank (flag gelap aturan_bank_v1): CRUD + uji per rekening. Izin = pola generik /api/bank-accounts (GET R, POST C, PATCH U, DELETE D, modul kas_bank).
Aturan hanya MENGUSULKAN jenis catat + akun lawan; tak ada jurnal/posting di sini."""
import logging
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request

from ..schemas.aturan_bank import AturanBuat, AturanResponse, AturanUbah, DaftarAturanResponse, UjiAturan, UjiAturanResponse
from ..services import aturan_bank as AB

logger = logging.getLogger(__name__)
router = APIRouter()


async def get_pool():
    from ..services.db_pool import get_db_pool

    return await get_db_pool()


def _ctx(request: Request) -> dict:
    u = getattr(request.state, "user", None)
    if not u or not u.get("tenant_id") or not u.get("user_id"):
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    return {"tenant_id": u["tenant_id"], "user_id": u["user_id"]}


async def _siap(conn, tid: str, rekening_id) -> None:
    if not await AB.aktif(conn, tid):
        raise HTTPException(status_code=404, detail="Fitur aturan bank belum diaktifkan.")
    if not await conn.fetchval("SELECT 1 FROM bank_accounts WHERE id = $1 AND tenant_id = $2", rekening_id, tid):
        raise HTTPException(status_code=404, detail="Rekening tidak ditemukan.")


def _item(a: dict) -> dict:
    return {**a, "ringkas_text": AB.ringkas_text(a)}


@router.get("/{bank_account_id}/aturan-bank", response_model=DaftarAturanResponse)
async def daftar_aturan(request: Request, bank_account_id: UUID):
    """Aturan yang berlaku untuk rekening ini (milik rekening + semua rekening), urut prioritas."""
    c = _ctx(request)
    async with (await get_pool()).acquire() as conn:
        await _siap(conn, c["tenant_id"], bank_account_id)
        items = [_item(a) for a in await AB.daftar(conn, c["tenant_id"], bank_account_id)]
    return {"success": True, "items": items, "total": len(items)}


@router.post("/{bank_account_id}/aturan-bank", response_model=AturanResponse, status_code=201)
async def buat_aturan(request: Request, bank_account_id: UUID, body: AturanBuat):
    c = _ctx(request)
    async with (await get_pool()).acquire() as conn:
        await _siap(conn, c["tenant_id"], bank_account_id)
        try:
            a = await AB.buat(conn, c["tenant_id"], c["user_id"], None if body.semua_rekening else bank_account_id, body.nama, body.arah,
                              [s.model_dump() for s in body.syarat], body.logika, body.tindakan.model_dump(mode="json"), body.prioritas)
        except AB.AturanTakSah as e:
            raise HTTPException(status_code=422, detail=str(e))
    return {"success": True, "data": _item(a)}


@router.patch("/{bank_account_id}/aturan-bank/{aturan_id}", response_model=AturanResponse)
async def ubah_aturan(request: Request, bank_account_id: UUID, aturan_id: UUID, body: AturanUbah):
    c = _ctx(request)
    async with (await get_pool()).acquire() as conn:
        await _siap(conn, c["tenant_id"], bank_account_id)
        try:
            a = await AB.ubah(conn, c["tenant_id"], aturan_id, bank_account_id, body.nama, body.arah if body.ubah_arah else "-",
                              [s.model_dump() for s in body.syarat] if body.syarat is not None else None, body.logika,
                              body.tindakan.model_dump(mode="json") if body.tindakan else None, body.prioritas, body.aktif)
        except AB.AturanTakSah as e:
            raise HTTPException(status_code=422, detail=str(e))
    if a is None:
        raise HTTPException(status_code=404, detail="Aturan tidak ditemukan.")
    return {"success": True, "data": _item(a)}


@router.delete("/{bank_account_id}/aturan-bank/{aturan_id}")
async def hapus_aturan(request: Request, bank_account_id: UUID, aturan_id: UUID):
    c = _ctx(request)
    async with (await get_pool()).acquire() as conn:
        await _siap(conn, c["tenant_id"], bank_account_id)
        if not await AB.hapus(conn, c["tenant_id"], aturan_id, bank_account_id):
            raise HTTPException(status_code=404, detail="Aturan tidak ditemukan.")
    return {"success": True}


@router.post("/{bank_account_id}/aturan-bank/uji", response_model=UjiAturanResponse)
async def uji_aturan(request: Request, bank_account_id: UUID, body: UjiAturan):
    """READ ONLY: aturan mana yang akan menang untuk satu mutasi bank, dan usulan catat-nya (tanpa menulis apa pun)."""
    c = _ctx(request)
    async with (await get_pool()).acquire() as conn:
        await _siap(conn, c["tenant_id"], bank_account_id)
        m = await conn.fetchrow("SELECT keterangan, nominal, arah FROM mutasi_bank WHERE id = $1 AND tenant_id = $2 AND bank_account_id = $3", body.mutasi_id, c["tenant_id"], bank_account_id)
        if not m:
            raise HTTPException(status_code=404, detail="Mutasi bank tidak ditemukan.")
        menang = AB.pilih_aturan(await AB.daftar(conn, c["tenant_id"], bank_account_id), m["keterangan"], m["nominal"], m["arah"])
    if not menang:
        return {"success": True, "cocok": None, "usulan": None}
    return {"success": True, "cocok": _item(menang), "usulan": {"aturan_id": menang["id"], **menang["tindakan"]}}

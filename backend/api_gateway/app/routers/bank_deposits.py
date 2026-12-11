"""C4 Dana Belum Disetor + Setoran Bank (flag gelap kasbank_setor_v1). Logika + penjelasan di services/kasbank_setor.py."""
from datetime import date
from typing import List, Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel, Field

from ..schemas.bank_accounts import BarisTransaksiManual, CreateManualTransactionRequest
from ..services import kasbank_setor as KS
from ..services.bayar_keluar_rencana import Blok
from ..services import kasbank_tulis as KT

router = APIRouter()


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


class SetorBaru(BaseModel):
    bank_account_id: UUID
    clearing_account_id: UUID = Field(..., description="Akun penampung (aset non-bank) tempat penerimaan ditahan")
    deposit_date: date
    item_ids: List[UUID] = Field(..., description="journal_line_id penerimaan menunggu (dari GET /pending)")
    memo: Optional[str] = Field(None, max_length=500)


class BatalSetor(BaseModel):
    reason: str = Field(..., min_length=1, max_length=500)


def _ringkas(r) -> dict:
    from ..services.teks_giro_anggaran import uang_text
    o = {"id": str(r["id"]), "nomor": r["nomor"], "bank_account_id": str(r["bank_account_id"]), "clearing_account_id": str(r["clearing_account_id"]),
         "deposit_date": r["deposit_date"].isoformat(), "total": int(r["total"]), "total_text": uang_text(int(r["total"])), "memo": r["memo"],
         "status": "void" if r["status"] == "void" or r["bt_status"] == "VOIDED" else "posted", "bank_transaction_id": str(r["bank_transaction_id"])}
    if "jumlah_item" in r.keys():
        o.update(jumlah_item=int(r["jumlah_item"]), bank_nama=r["bank_nama"], penampung_nama=r["penampung_nama"])
    return o


@router.get("/pending")
async def menunggu(request: Request, clearing_account_id: UUID = Query(...)):
    """Penerimaan yang ditahan di akun penampung dan belum disetor."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KS.siap(conn, ctx["tenant_id"])
            rows = await KS.menunggu(conn, ctx["tenant_id"], clearing_account_id)
            data = [{"id": str(r["line_id"]), "tanggal": r["journal_date"].isoformat(), "nomor": r["journal_number"], "sumber": r["source_type"],
                     "keterangan": r["description"], "jumlah": int(r["jumlah"])} for r in rows]
            return {"success": True, "data": data, "total": sum(x["jumlah"] for x in data)}


@router.get("/clearing-accounts")
async def akun_penampung(request: Request):
    """Akun yang SAH jadi penampung (aset non-bank; aturan SAMA dengan validasi setoran) + total tertahan per akun dari jurnal."""
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KS.siap(conn, ctx["tenant_id"])
            return {"success": True, "data": await KS.penampung_sah(conn, ctx["tenant_id"])}


@router.get("")
async def daftar(request: Request, limit: int = Query(50, ge=1, le=200), offset: int = Query(0, ge=0)):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KS.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(KS.SQL_DAFTAR, ctx["tenant_id"], limit, offset)
        total = await conn.fetchval(KS.SQL_DAFTAR_TOTAL, ctx["tenant_id"])
        rg = await conn.fetchrow(KS.SQL_RINGKASAN, ctx["tenant_id"])
        from ..services.teks_giro_anggaran import uang_text
        summary = {"total_disetor": int(rg["total"]), "total_disetor_text": uang_text(int(rg["total"])), "jumlah_setoran_aktif": int(rg["jumlah"])}
        return {"success": True, "data": [_ringkas(r) for r in rows], "total": int(total), "limit": limit, "offset": offset, "summary": summary}


@router.get("/export")
async def ekspor(request: Request, format: str = Query("xlsx")):
    """E2: ekspor daftar setoran (xlsx|csv); baris & total = GET "" yang SAMA. 422 TERLALU_BANYAK >20000."""
    from ..services import ekspor_kasbank as EK
    from ..services import kasbank_ekspor_daftar as KED
    from ..services.uang_presisi import presisi_tenant
    if format not in ("xlsx", "csv"):
        raise HTTPException(status_code=422, detail={"code": "DATA_TIDAK_SAH", "message": "format: xlsx atau csv.", "field": "format"})
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KS.siap(conn, ctx["tenant_id"])
        rows = await conn.fetch(KS.SQL_DAFTAR, ctx["tenant_id"], EK.MAKS_BARIS + 1, 0)
        presisi = await presisi_tenant(conn, ctx["tenant_id"])
    kolom, baris, bawah = KED.tabel_setoran([_ringkas(r) for r in rows], presisi)
    return EK.respons_ekspor(format, "setoran", "setoran-dana-belum-disetor", kolom, baris, bawah)


@router.get("/{setoran_id}")
async def rincian(request: Request, setoran_id: UUID):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        await KS.siap(conn, ctx["tenant_id"])
        tid = ctx["tenant_id"]
        b = await conn.fetchrow(KS.SQL_DETAIL, setoran_id, tid)
        if not b:
            raise KS.galat("SETORAN_TIDAK_DITEMUKAN", 404)
        its = await conn.fetch(KS.SQL_DETAIL_ITEM, setoran_id, tid)
        async with conn.transaction(readonly=True):   # #13: aksi_tersedia dari penentu batal yang SAMA dgn /void (READ ONLY)
            r = await KS.rencana_batal(conn, tid, setoran_id, "pratinjau", Blok(True), KT)
        return {"success": True, "data": {**_ringkas(b), **KS.teks_detail(b), "aksi_tersedia": KS.aksi_tersedia(r), "items": [KS.item_detail(i) for i in its]}}


def _rencana(tid: str, body: SetorBaru, pratinjau: bool):
    return lambda c: KS.rencana(c, tid, body.bank_account_id, body.clearing_account_id, body.deposit_date, list(body.item_ids), body.memo, pratinjau,
                                CreateManualTransactionRequest, BarisTransaksiManual, KT)


@router.post("/preview")
async def pratinjau(request: Request, body: SetorBaru):
    """Pratinjau READ ONLY: penentu SAMA dengan POST (blok, jurnal, saldo)."""
    ctx = get_user_context(request)
    pool = await get_pool()
    async with pool.acquire() as conn:
        await KS.siap(conn, ctx["tenant_id"])
    return await KT.pratinjau(pool, ctx["tenant_id"], _rencana(ctx["tenant_id"], body, True), body.model_dump(mode="json"))


@router.post("", status_code=201)
async def buat(request: Request, body: SetorBaru):
    ctx = get_user_context(request)
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KS.siap(conn, ctx["tenant_id"])
            r = await _rencana(ctx["tenant_id"], body, False)(conn)
            h = await KS.tulis(conn, ctx, body.bank_account_id, body.clearing_account_id, body.deposit_date, body.memo, r, KT)
            return {"success": True, "data": h}


@router.post("/{setoran_id}/void/preview")
async def pratinjau_batal(request: Request, setoran_id: UUID, body: BatalSetor):
    """#13: pratinjau batal READ ONLY -- penentu SAMA dgn POST /{id}/void (KS.rencana_batal); bentuk = KT.keluaran (pola /bank-transactions/{id}/void/preview)."""
    ctx = get_user_context(request)
    tid = ctx["tenant_id"]
    pool = await get_pool()
    async with pool.acquire() as conn:
        await KS.siap(conn, tid)
    return await KT.pratinjau(pool, tid, lambda c: KS.rencana_batal(c, tid, setoran_id, body.reason, Blok(True), KT), body.model_dump(mode="json"))


@router.post("/{setoran_id}/void")
async def batal(request: Request, setoran_id: UUID, body: BatalSetor):
    ctx = get_user_context(request)
    if not ctx["user_id"]:
        raise HTTPException(status_code=401, detail="ID pengguna wajib ada.")
    async with (await get_pool()).acquire() as conn:
        async with conn.transaction():
            await KS.siap(conn, ctx["tenant_id"])
            return {"success": True, "data": await KS.batal(conn, ctx, setoran_id, body.reason, KT)}

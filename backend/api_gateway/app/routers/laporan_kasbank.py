"""Laporan Kas & Bank Tahap 1 (flag gelap laporan_kasbank_v1). GET saja, izin = /api/reports (reports·R, ekspor nanti = /export). Logika: services/laporan_kasbank.py."""
from datetime import date
from typing import Optional
from uuid import UUID

from fastapi import APIRouter, HTTPException, Query, Request
from pydantic import BaseModel

from ..services import laporan_kasbank as LK
from ..services import laporan_kasbank_rekon as LR
from ..services.galat_berkode import GalatBerkode

router = APIRouter()


class AkunTanpaRekening(BaseModel):
    kode: str
    nama: str
    saldo_text: str


class KontrolDaftarKas(BaseModel):
    model_config = {"extra": "allow"}
    penjelas_text: str
    akun_tanpa_rekening: list[AkunTanpaRekening]


class DaftarKasOut(BaseModel):
    """B0b: medan baru kontrol.penjelas_text + kontrol.akun_tanpa_rekening; sisanya lewat (extra=allow) agar bentuk lama tak berubah."""
    model_config = {"extra": "allow"}
    kontrol: KontrolDaftarKas


async def get_pool():
    from ..services.db_pool import get_db_pool
    return await get_db_pool()


def _tenant(request: Request) -> str:
    user = getattr(request.state, "user", None)
    if not user or not user.get("tenant_id"):
        raise HTTPException(status_code=401, detail="Silakan masuk terlebih dahulu.")
    return user["tenant_id"]


async def _rekening(conn, tid, bank_account_id=None, jenis=None, nonaktif=False) -> list:
    if jenis and jenis not in LK.JENIS:
        raise GalatBerkode(422, "JENIS_TAK_DIKENAL", "Jenis rekening tidak dikenal.", field="jenis")
    rows = await conn.fetch(LK.SQL_REKENING, tid, bank_account_id, jenis, nonaktif)
    if bank_account_id and not rows:
        raise GalatBerkode(404, "REKENING_TAK_ADA", "Rekening tidak ditemukan.")
    return rows


async def _saldo(conn, tid, rekening, tanggal, sebelum=False) -> dict:
    rows = await conn.fetch(LK.SQL_SALDO_SEBELUM if sebelum else LK.SQL_SALDO, tid, [r["coa_id"] for r in rekening], tanggal)
    return {r["account_id"]: r["saldo"] for r in rows}


async def _mutasi(conn, tid, rekening, dari, sampai):
    """-> (baris, lawan, terpotong). LIMIT = MAKS+1 untuk mendeteksi pemotongan."""
    coa = [r["coa_id"] for r in rekening]
    baris = await conn.fetch(LK.SQL_BARIS, tid, coa, dari, sampai, LK.MAKS_BARIS + 1)
    terpotong = len(baris) > LK.MAKS_BARIS
    baris = baris[:LK.MAKS_BARIS]
    lawan = await conn.fetch(LK.SQL_LAWAN, tid, list({b["journal_id"] for b in baris})) if baris else []
    return baris, lawan, terpotong


async def _siap(request: Request, dari, sampai):
    tid = _tenant(request)
    pool = await get_pool()
    return tid, pool


@router.get("/kasbank/daftar-kas", response_model=DaftarKasOut)
async def daftar_kas(request: Request, per_tanggal: Optional[date] = Query(None), jenis: Optional[str] = Query(None), termasuk_nonaktif: bool = Query(False)):
    tid, pool = await _siap(request, None, None)
    async with pool.acquire() as conn:
        await LK.wajib_aktif(conn, tid)
        hari = await conn.fetchval(LK.SQL_HARI_INI, tid)
        tgl = per_tanggal or hari
        rek = await _rekening(conn, tid, None, jenis, True)
        return LK.daftar_kas(rek, await _saldo(conn, tid, rek, tgl), tgl, await conn.fetchval(LK.SQL_SALDO_COA_KAS, tid, tgl),
                             await conn.fetch(LK.SQL_AKUN_TANPA_REKENING, tid, tgl))


@router.get("/kasbank/histori-bank")
async def histori_bank(request: Request, bank_account_id: UUID = Query(...), dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None)):
    tid, pool = await _siap(request, dari, sampai)
    async with pool.acquire() as conn:
        await LK.wajib_aktif(conn, tid)
        d, s = LK.periode(dari, sampai, await conn.fetchval(LK.SQL_HARI_INI, tid))
        rek = await _rekening(conn, tid, bank_account_id, None, True)
        awal = (await _saldo(conn, tid, rek, d, sebelum=True)).get(rek[0]["coa_id"], 0)
        akhir = (await _saldo(conn, tid, rek, s)).get(rek[0]["coa_id"], 0)
        baris, _, potong = await _mutasi(conn, tid, rek, d, s)
        return LK.histori(LK.rek_dict(rek[0]), awal, baris, akhir, d, s, potong)


async def _pecahan(request, dari, sampai, bank_account_id, jenis):
    tid, pool = await _siap(request, dari, sampai)
    async with pool.acquire() as conn:
        await LK.wajib_aktif(conn, tid)
        d, s = LK.periode(dari, sampai, await conn.fetchval(LK.SQL_HARI_INI, tid))
        rek = await _rekening(conn, tid, bank_account_id, jenis, True)
        baris, lawan, potong = await _mutasi(conn, tid, rek, d, s)
        awal = await _saldo(conn, tid, rek, d, sebelum=True)
        akhir = await _saldo(conn, tid, rek, s)
        return rek, LK.pecah_lawan(baris, lawan), d, s, potong, awal, akhir


@router.get("/kasbank/ringkasan-penerimaan")
async def ringkasan_penerimaan(request: Request, dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None), kelompok: str = Query("akun", pattern="^(akun|bulan)$"),
                               bank_account_id: Optional[UUID] = Query(None), jenis: Optional[str] = Query(None)):
    rek, pec, d, s, potong, _, _ = await _pecahan(request, dari, sampai, bank_account_id, jenis)
    return LK.ringkasan("masuk", kelompok, rek, pec, d, s, potong)


@router.get("/kasbank/ringkasan-pembayaran")
async def ringkasan_pembayaran(request: Request, dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None), kelompok: str = Query("akun", pattern="^(akun|bulan)$"),
                               bank_account_id: Optional[UUID] = Query(None), jenis: Optional[str] = Query(None)):
    rek, pec, d, s, potong, _, _ = await _pecahan(request, dari, sampai, bank_account_id, jenis)
    return LK.ringkasan("keluar", kelompok, rek, pec, d, s, potong)


@router.get("/kasbank/rincian-penerimaan")
async def rincian_penerimaan(request: Request, dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None), bank_account_id: Optional[UUID] = Query(None), jenis: Optional[str] = Query(None)):
    rek, pec, d, s, potong, _, _ = await _pecahan(request, dari, sampai, bank_account_id, jenis)
    return LK.rincian("masuk", rek, pec, d, s, potong)


@router.get("/kasbank/rincian-pembayaran")
async def rincian_pembayaran(request: Request, dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None), bank_account_id: Optional[UUID] = Query(None), jenis: Optional[str] = Query(None)):
    rek, pec, d, s, potong, _, _ = await _pecahan(request, dari, sampai, bank_account_id, jenis)
    return LK.rincian("keluar", rek, pec, d, s, potong)


@router.get("/kasbank/arus-kas-akun")
async def arus_kas_akun(request: Request, dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None), bank_account_id: Optional[UUID] = Query(None), jenis: Optional[str] = Query(None)):
    rek, pec, d, s, potong, awal, akhir = await _pecahan(request, dari, sampai, bank_account_id, jenis)
    return LK.arus_kas_akun(pec, sum(awal.values(), 0), sum(akhir.values(), 0), d, s, potong)


async def _rekon(request: Request, status: str, bank_account_id, dari, sampai):
    tid, pool = await _siap(request, dari, sampai)
    async with pool.acquire() as conn:
        await LK.wajib_aktif(conn, tid)
        d, s = LK.periode(dari, sampai, await conn.fetchval(LK.SQL_HARI_INI, tid))
        rek = await _rekening(conn, tid, bank_account_id, None, True)
        rows = await conn.fetch(LR.SQL_REKON, tid, rek[0]["coa_id"], d, s, LK.MAKS_BARIS + 1, bank_account_id)
        potong = len(rows) > LK.MAKS_BARIS
        gl = await conn.fetchrow(LR.SQL_TOTAL_GL, tid, rek[0]["coa_id"], d, s)
        return LR.laporan(status, rek[0], rows[:LK.MAKS_BARIS], d, s, potong, gl)


@router.get("/kasbank/transaksi-terekonsiliasi")
async def transaksi_terekonsiliasi(request: Request, bank_account_id: UUID = Query(...), dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None)):
    return await _rekon(request, "terekonsiliasi", bank_account_id, dari, sampai)


@router.get("/kasbank/transaksi-belum-terekonsiliasi")
async def transaksi_belum_terekonsiliasi(request: Request, bank_account_id: UUID = Query(...), dari: Optional[date] = Query(None), sampai: Optional[date] = Query(None)):
    return await _rekon(request, "belum", bank_account_id, dari, sampai)

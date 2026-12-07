"""MB-U7 — pelari antrean dokumen (latar). Satu pekerjaan = satu sesi anak; giliran = putaran.giliran APA ADANYA
(model tetap lewat pemanggil yang ada: mode langganan = jalur mbpekerja; gateway hanya mengambil job & mendelegasikan).

Auth (putusan MASTER 7 Des A+C): `alat` (pelaksana + izin) dibuat dari token permintaan pengguna dan hanya hidup di memori.
Tanpa alat sah (restart) -> job tetap 'menunggu' sampai pengguna yang sama aktif lagi (poll GET /antrean memicu `lanjutkan`).
"""
import asyncio
import logging
from typing import Awaitable, Callable, Optional

from ...services import milkybook_antrean as MA
from . import lampiran as LAMP

logger = logging.getLogger(__name__)

TEKS_BAWAAN = "Tolong catat dokumen ini."
PESAN_GAGAL = "Dokumen tidak bisa dibaca sebagai faktur/biaya. Buka percakapannya untuk melihat alasannya."


def kartu_menunggu_terakhir(peristiwa: list) -> Optional[str]:
    """kartu_id kartu Tinjau terakhir yang MENUNGGU keputusan (hasil giliran)."""
    kid = None
    for e in peristiwa:
        if e.get("jenis") == "kartu" and e.get("status") == "menunggu":
            kid = e.get("kartu_id")
        elif e.get("jenis") == "kartu_status" and e.get("kartu_id") == kid and e.get("status") != "menunggu":
            kid = None
    return kid


def pesan_galat(peristiwa: list) -> Optional[str]:
    for e in peristiwa:
        if e.get("jenis") == "galat":
            return str(e.get("pesan") or "")[:500] or PESAN_GAGAL
    return None


def ada_balasan_teks(peristiwa: list) -> bool:
    return any(e.get("jenis") == "teks" and str(e.get("teks") or "").strip() for e in peristiwa)


async def jalankan_satu(job: dict, *, koneksi_fn: Callable, penyimpanan, gudang, putaran, alat, batas_detik: float,
                        teks: str = TEKS_BAWAAN) -> str:
    """Satu job yang SUDAH diklaim ('proses', bersewa). -> status akhir: 'siap' | 'gagal' | 'menunggu'."""
    tenant_id, user_id, sesi_id = job["tenant_id"], job["user_id"], job["sesi_id"]
    meta = dict(job["berkas"])
    buat_pelaksana, izin = alat

    async def _sewa():
        while True:
            await asyncio.sleep(MA.SEWA_DETIK / 3)
            async with koneksi_fn() as c:
                await MA.perpanjang(c, tenant_id, job["id"])

    sewa = asyncio.create_task(_sewa())
    try:
        async with penyimpanan.kunci(tenant_id, user_id, sesi_id):
            s = await penyimpanan.ambil(tenant_id, user_id, sesi_id)
            if s is None:
                async with koneksi_fn() as c:
                    await MA.selesai(c, tenant_id, job["id"], galat="Percakapan dokumen ini sudah tidak ada. Unggah ulang.")
                return "gagal"
            isi = await gudang.ambil(meta["path"])
            b = {"nama": meta["nama"], "jenis": meta["jenis"], "ukuran": meta["ukuran"], "isi": isi}
            blok = [LAMP.label_id(meta), LAMP.blok_model(b)]
            pen = LAMP.penanda([meta])
            try:
                peristiwa = await asyncio.wait_for(putaran.giliran(s, teks, buat_pelaksana(), izin, blok_berkas=blok, penanda_berkas=pen),
                                                   batas_detik)
            finally:
                b["isi"] = b""
            s.tampilan.extend([{"jenis": "pengguna", "teks": teks, "berkas": [meta["nama"]],
                                "lampiran": [{"id": meta["id"], "nama": meta["nama"], "jenis": meta["jenis"]}]}, *peristiwa])
            await penyimpanan.simpan(s)
        kid = kartu_menunggu_terakhir(peristiwa)
        async with koneksi_fn() as c:
            if kid:
                await MA.selesai(c, tenant_id, job["id"], kartu_id=kid)
                return "siap"
            g = pesan_galat(peristiwa)
            if g is None and ada_balasan_teks(peristiwa):
                # agen membaca lalu BERTANYA (jatuh tempo, vendor baru, ...) = bukan gagal: perlu jawaban pengguna
                await MA.selesai(c, tenant_id, job["id"], perlu_jawaban=True)
                return "siap"
            await MA.selesai(c, tenant_id, job["id"], galat=g or PESAN_GAGAL)
            return "gagal"
    except asyncio.TimeoutError:
        async with koneksi_fn() as c:
            await MA.selesai(c, tenant_id, job["id"], galat="Membaca dokumen melewati batas waktu dan dihentikan; tidak ada yang tersimpan.")
        return "gagal"
    except Exception:  # noqa: BLE001 — sesi sibuk / gudang / token: bukan salah dokumen -> tunggu, dicoba lagi saat pengguna aktif
        logger.exception("milkybook antrean: job %s tertunda", job["id"])
        async with koneksi_fn() as c:
            await MA.tertunda(c, tenant_id, job["id"])
        return "menunggu"
    finally:
        sewa.cancel()


async def lanjutkan(tenant_id: str, user_id: str, *, koneksi_fn: Callable, jalankan: Callable[[dict], Awaitable[str]],
                    maks: int = 5) -> int:
    """Pulihkan yatim lalu proses job milik pengguna ini satu per satu (paralel/tenant = 1 dijaga klaim). -> jumlah diproses."""
    async with koneksi_fn() as c:
        await MA.pulihkan_yatim(c, tenant_id)
    n = 0
    while n < maks:
        async with koneksi_fn() as c:
            job = await MA.klaim(c, tenant_id, user_id)
        if job is None:
            return n
        job.update(tenant_id=tenant_id, user_id=user_id)
        await jalankan(job)
        n += 1
    return n

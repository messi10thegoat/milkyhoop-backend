"""aksi_tersedia.batalkan per pembayaran gaji pada GET /api/payroll/{id}: status + izin dari tabel rute middleware
(POST /api/payroll-payments/{id}/void), supaya FE tak menebak dari status."""
import logging

logger = logging.getLogger(__name__)

ALASAN_DRAF = "Pembayaran ini belum diposting, jadi belum ada yang dibatalkan."
ALASAN_BATAL = "Pembayaran ini sudah dibatalkan."
ALASAN_IZIN = "Anda belum diberi izin membatalkan pembayaran gaji. Hubungi pemilik usaha."
ALASAN_GAGAL = "Izin belum bisa diperiksa, coba lagi sebentar lagi."


def entri(status, izin) -> dict:
    """MURNI. izin = True/False, atau None bila pemeriksaan gagal (tertutup)."""
    if status == "draft":
        alasan = ALASAN_DRAF
    elif status != "posted":
        alasan = ALASAN_BATAL
    elif izin is None:
        alasan = ALASAN_GAGAL
    elif izin is not True:
        alasan = ALASAN_IZIN
    else:
        alasan = None
    return {"batalkan": {"boleh": alasan is None, "tersedia": alasan is None, "alasan": alasan}}


async def lengkapi(user: dict, payments) -> list:
    from ..middleware.permission_middleware import izin_rute_pengguna
    baris = [dict(p) for p in payments]
    if not baris:
        return baris
    jalur = f"/api/payroll-payments/{baris[0]['id']}/void"
    try:
        izin = (await izin_rute_pengguna(user, [jalur], "POST"))[jalur]
    except Exception as e:  # detail run tak boleh jatuh karena pemeriksaan tombol
        logger.error("aksi batal bayar gaji: izin gagal diperiksa (%s)", type(e).__name__)
        izin = None
    return [{**p, "aksi_tersedia": entri(p["status"], izin)} for p in baris]

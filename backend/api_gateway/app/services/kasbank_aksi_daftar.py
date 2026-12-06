"""data.aksi_tersedia pada ringkasan daftar Kas & Bank: boleh/tidak dari IZIN PERAN (tabel rute yang SAMA dengan middleware,
jadi tombol = jawaban tulisnya), mode dari flag aksipage_kasbank_v1 (mati = aksi tetap boleh, FE menawarkan contoh chatbox)."""
import logging

logger = logging.getLogger(__name__)

FLAG = "aksipage_kasbank_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
_ID = "00000000-0000-0000-0000-000000000000"
# kunci -> (label, rute tulis yang diwakili); urutan = urutan tampil
AKSI = (("uang_masuk", "Uang masuk", f"/api/bank-accounts/{_ID}/transactions"),
        ("uang_keluar", "Uang keluar", f"/api/bank-accounts/{_ID}/transactions"),
        ("transfer", "Transfer", "/api/bank-transfers"),
        ("hitung_fisik", "Hitung fisik kas", f"/api/bank-accounts/{_ID}/adjust"),
        ("impor", "Impor mutasi", f"/api/bank-accounts/{_ID}/mutasi-bank/impor"),
        ("tambah", "Tambah akun", "/api/bank-accounts"))  # 6 Des (keluhan pemilik): yang ditambah bisa kas, e-wallet, kartu kredit; seragam dgn kepala "N akun"
ALASAN = "Anda belum diberi izin untuk aksi ini. Hubungi pemilik usaha."
ALASAN_GAGAL = "Izin belum bisa diperiksa, coba lagi sebentar lagi."


def susun(izin, halaman: bool) -> dict:
    """MURNI. izin = {jalur: boleh} atau None (pemeriksaan gagal -> tertutup)."""
    mode = "halaman" if halaman else "contoh_chatbox"
    out = {}
    for kunci, label, jalur in AKSI:
        ok = bool(izin and izin.get(jalur) is True)
        alasan = None if ok else (ALASAN_GAGAL if izin is None else ALASAN)
        out[kunci] = {"boleh": ok, "tersedia": ok, "alasan": alasan, "label": label, "mode": mode}
    return out


async def halaman_nyala(conn, tid: str) -> bool:
    return (await conn.fetchval(SQL_FLAG, tid, FLAG)) is True


async def aksi_daftar(user: dict, halaman: bool) -> dict:
    """Dipanggil SESUDAH koneksi pemanggil dilepas (Law 32): mesin izin mengambil koneksi pool sendiri."""
    from ..middleware.permission_middleware import izin_rute_pengguna
    try:
        izin = await izin_rute_pengguna(user, sorted({j for _, _, j in AKSI}), "POST")
    except Exception as e:  # ringkasan saldo tak boleh jatuh karena pemeriksaan tombol
        logger.error("aksi daftar kas&bank: izin gagal diperiksa (%s)", type(e).__name__)
        izin = None
    return susun(izin, halaman)

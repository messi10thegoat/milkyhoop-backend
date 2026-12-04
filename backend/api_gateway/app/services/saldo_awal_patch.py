"""T13 (4 Des 2026, GO MASTER; pola Accurate): saldo awal piutang/hutang HANYA lewat alur saldo awal berjurnal
(POST /customers|vendors/{id}/opening-balance). PATCH /{id} dulu menulis kolom pembungkus saldo awal langsung tanpa
jurnal -> angka di detail bisa bertentangan dengan buku. Satu penyaring untuk pelanggan dan vendor (PATCH + pratinjau ubah):
  - nilai SAMA dengan kolom sekarang  -> dibuang diam (form yang mengirim ulang seluruh baris tetap bisa simpan);
  - nilai BERBEDA                     -> 409 {code, message, field}."""
from datetime import date
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException

KODE_SALDO_AWAL_LEWAT_ALUR = "SALDO_AWAL_LEWAT_ALUR"
PESAN_SALDO_AWAL_LEWAT_ALUR = ("Saldo awal tidak bisa diubah dari form ubah. "
                               "Pakai Saldo awal di halaman kontak supaya tercatat di jurnal.")


def _angka(v):
    try:
        return Decimal(str(v if v not in (None, "") else 0))
    except (InvalidOperation, ValueError):
        return v  # bukan angka -> pasti berbeda dari kolom (ditolak)


def _tanggal(v):
    if v in (None, ""):
        return None
    return v.isoformat() if isinstance(v, date) else str(v)[:10]


def saring_saldo_awal(update_data: dict, current, medan_angka: dict, medan_tanggal: dict) -> None:
    """medan_* = {nama medan badan: nama kolom}. Mengubah update_data di tempat; HTTPException 409 bila nilai berbeda."""
    for medan, kolom, norm in [*((m, k, _angka) for m, k in medan_angka.items()),
                               *((m, k, _tanggal) for m, k in medan_tanggal.items())]:
        if medan not in update_data:
            continue
        if norm(update_data[medan]) != norm(current[kolom] if current else None):
            raise HTTPException(status_code=409, detail={"code": KODE_SALDO_AWAL_LEWAT_ALUR,
                                                         "message": PESAN_SALDO_AWAL_LEWAT_ALUR, "field": medan})
        update_data.pop(medan)

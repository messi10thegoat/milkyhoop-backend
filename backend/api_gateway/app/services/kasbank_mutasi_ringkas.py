"""A2 Detail Rekening (MILKYBOOK): bantu GET /api/bank-accounts/{id}/transactions -- saringan arah+periode, saldo pembuka, ringkasan periode, teks tampil.
Semua angka journal-derived efektif (sumber SAMA dengan /balance). MURNI di sini (tanpa DB) agar bisa diuji; kueri tetap di router."""
from datetime import date, timedelta
from decimal import Decimal
from typing import Optional

from .teks_giro_anggaran import uang_text

PERIODE = {"7d": 7, "30d": 30, "3m": 91}      # 3m = 91 hari (kontrak FE parameterMutasi.ts)
ARAH = ("in", "out")


def periode_dari(period: Optional[str], hari_ini: date) -> Optional[date]:
    """'7d'|'30d'|'3m' -> tanggal awal (hari ini - N hari); None/'all'/'' -> None; selain itu ValueError."""
    if not period or period == "all":
        return None
    if period not in PERIODE:
        raise ValueError("period harus 7d, 30d, 3m, atau all.")
    return hari_ini - timedelta(days=PERIODE[period])


def cek_arah(direction: Optional[str]) -> Optional[str]:
    if not direction or direction == "all":
        return None
    if direction not in ARAH:
        raise ValueError("direction harus in atau out.")
    return direction


def sql_arah(arah: Optional[str], kolom: str = "amount") -> str:
    """Kondisi SQL pada angka efektif baris: masuk = > 0, keluar = < 0 ('' bila tanpa saringan)."""
    return {"in": f"{kolom} > 0", "out": f"{kolom} < 0"}.get(arah, "")


def ringkasan(saldo_awal, total_masuk, total_keluar) -> dict:
    """Ringkasan periode. total_keluar = besaran POSITIF. saldo_akhir = saldo_awal + masuk - keluar."""
    sa, tm, tk = Decimal(str(saldo_awal or 0)), Decimal(str(total_masuk or 0)), Decimal(str(abs(total_keluar or 0)))
    akhir = sa + tm - tk
    return {"saldo_awal": sa, "total_masuk": tm, "total_keluar": tk, "saldo_akhir": akhir,
            "saldo_awal_text": uang_text(sa), "total_masuk_text": uang_text(tm), "total_keluar_text": uang_text(tk), "saldo_akhir_text": uang_text(akhir)}

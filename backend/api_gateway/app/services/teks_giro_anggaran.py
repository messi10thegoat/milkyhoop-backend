"""Teks tampil SERVER ADITIF untuk daftar Giro (amount_text) dan Anggaran vs Realisasi (*_text). Angka mentah TIDAK berubah; FE menampilkan teks apa adanya.
Uang = angka_laporan (tanpa "Rp", ribuan titik, negatif dalam kurung, sen hanya bila ada); persen = koma + "%". Hanya penyajian; Decimal."""
from decimal import Decimal
from typing import Optional

from . import teks_galat as tg
from .teks_laporan_persediaan import persen


def uang_text(x) -> Optional[str]:
    return None if x is None else tg.angka_laporan(Decimal(str(x)), 2)


def persen_text(x) -> Optional[str]:
    return persen(x)

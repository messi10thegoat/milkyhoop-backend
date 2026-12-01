"""Format TEKS tampilan dari SERVER (R1 dokumen-kartu/1, gold reference 1 Des 2026): FE tak memformat/menjumlah uang.
Rupiah bulat setengah-ke-atas (ikut Accurate/pembulatan rupiah), qty id-ID tanpa nol ekor (maks 4 desimal), tanggal pendek "28 Nov 2026"."""
from __future__ import annotations

from datetime import date
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any, Optional

_BULAN = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]


def angka(v: Any) -> Optional[Decimal]:
    if isinstance(v, bool) or v is None:
        return None
    try:
        d = Decimal(str(v))
    except (InvalidOperation, ValueError):
        return None
    return d if d.is_finite() else None


def _ribuan(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def rupiah(v: Any) -> Optional[str]:
    d = angka(v)
    if d is None:
        return None
    n = int(d.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    return f"-Rp {_ribuan(-n)}" if n < 0 else f"Rp {_ribuan(n)}"


def qty(v: Any) -> Optional[str]:
    d = angka(v)
    if d is None:
        return None
    d = d.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP).normalize()
    tanda, utuh, _, pecahan = ("-" if d < 0 else ""), *f"{abs(d):f}".partition(".")
    return f"{tanda}{_ribuan(int(utuh))}" + (f",{pecahan}" if pecahan else "")


def tanggal(v: Any) -> Optional[str]:
    try:
        t = date.fromisoformat(str(v)[:10])
    except (TypeError, ValueError):
        return None
    return f"{t.day} {_BULAN[t.month - 1]} {t.year}"


def nilai_teks(v: Any, jenis: str) -> dict:
    """{nilai, teks} satu sel: nilai = angka server apa adanya (float/str), teks = format server; tak terbaca -> teks '—'."""
    f = {"uang": rupiah, "qty": qty}.get(jenis)
    return {"nilai": v, "teks": (f(v) if f else (str(v) if v not in (None, "") else None)) or "—"}

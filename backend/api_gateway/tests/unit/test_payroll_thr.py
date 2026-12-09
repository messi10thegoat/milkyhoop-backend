"""THR (Permenaker 6/2016) + PPh 21 TER gabungan bulan."""
import asyncio
from datetime import date
from decimal import Decimal as D

from app.services import payroll_thr as T

PADA = date(2027, 3, 31)


def test_hak_thr():
    assert T.thr_hak(5000000, date(2020, 1, 1), PADA) == D(5000000)
    assert T.thr_hak(5000000, date(2026, 9, 30), PADA) == D(2500000)       # 6 bulan
    assert T.thr_hak(5000000, date(2027, 3, 15), PADA) == D(0)             # < 1 bulan
    assert T.thr_hak(5000000, date(2027, 5, 1), PADA) == D(0)
    assert T.thr_hak(3600000, None, PADA) == D(3600000)


class _C:
    """TER A contoh: <= 5,4 jt = 0; <= 10,05 jt = 2%."""

    async def fetchrow(self, sql, kategori, tahun, bruto):
        return {"rate": D("0") if bruto <= D("5400000") else D("0.02")}


def test_pph_dua_arah_sama_totalnya():
    gaji, thr = D(5000000), D(5000000)
    p1 = asyncio.run(T.pph_bulan(_C(), "TK0", gaji, (D(0), D(0)), 2024))
    p2 = asyncio.run(T.pph_bulan(_C(), "TK0", thr, (gaji, p1), 2024))
    assert (p1, p2) == (D(0), D(200000))                                    # 2% x 10 jt
    q1 = asyncio.run(T.pph_bulan(_C(), "TK0", thr, (D(0), D(0)), 2024))
    q2 = asyncio.run(T.pph_bulan(_C(), "TK0", gaji, (thr, q1), 2024))
    assert q1 + q2 == p1 + p2

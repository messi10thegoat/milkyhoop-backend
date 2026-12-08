"""Riwayat "Akun Kas … dibuat" + hitung_fisik_terakhir pada detail rekening (akun kas)."""
import asyncio
from datetime import date
from decimal import Decimal

import pytest

from app.schemas.bank_accounts import BankAccountDetail
from app.services import kasbank_daftar as KD


class Kon:
    def __init__(self, r):
        self.r, self.n = r, 0

    async def fetchrow(self, sql, *a):
        self.n += 1
        assert "bt.tenant_id = $1" in sql and "IS DISTINCT FROM 'VOIDED'" in sql and len(a) == 2
        return self.r


def _jalan(tipe, r):
    c = Kon(r)
    return c, asyncio.run(KD.hitung_fisik_terakhir(c, "t", {"id": "x", "account_type": tipe}))


@pytest.mark.parametrize("n,teks", [("1000", "+Rp 1.000"), ("-2500", "-Rp 2.500")])
def test_akun_kas(n, teks):
    _, h = _jalan("petty_cash", {"transaction_date": date(2026, 12, 8), "amount": Decimal(n)})
    assert h == {"tanggal_text": "8 Des 2026", "selisih_text": teks}


def test_bank_dan_tanpa_data_null():
    c, h = _jalan("bank", None)
    assert h is None and c.n == 0
    assert _jalan("cash", None)[1] is None


def test_skema_detail_tak_membuang_medan():
    assert "hitung_fisik_terakhir" in BankAccountDetail.model_fields

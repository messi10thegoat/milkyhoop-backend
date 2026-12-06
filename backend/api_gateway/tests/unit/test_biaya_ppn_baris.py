"""V534 kalkulator PPN Biaya per baris (murni): inklusif/eksklusif, dpp_factor, pembulatan, Sigma = total (Iron Law 4)."""
import asyncio
from decimal import Decimal
from types import SimpleNamespace as NS

from app.services import biaya_ppn_baris as BP
from app.schemas.expenses import CreateExpenseRequest, ExpenseItemRequest
import uuid


def test_eksklusif_pajak_per_baris():
    assert BP.hitung_baris([100000, 50000], [11, 0], [(1, 1), (1, 1)], False) == [(100000, 11000), (50000, 0)]


def test_inklusif_sigma_sama_total_persis():
    for jml in ([333, 333, 334], [111000, 100, 7], [999999, 1]):
        h = BP.hitung_baris(jml, [11] * len(jml), [(1, 1)] * len(jml), True)
        n, p = BP.jumlah(h)
        assert n + p == sum(jml), (jml, h)
        assert all(pj >= 0 for _, pj in h)


def test_inklusif_selisih_pembulatan_di_baris_itu():
    assert BP.hitung_baris([111000, 100], [11, 11], [(1, 1)] * 2, True) == [(100000, 11000), (90, 10)]


def test_dpp_factor_11_12_tarif_12():
    assert BP.hitung_baris([100000], [12], [(11, 12)], False) == [(100000, 11000)]
    assert BP.hitung_baris([111000], [12], [(11, 12)], True) == [(100000, 11000)]


def test_tarif_nol_tak_berubah():
    assert BP.hitung_baris([12345], [0], [(1, 1)], True) == [(12345, 0)]
    assert BP.hitung_baris([12345], [0], [(1, 1)], False) == [(12345, 0)]


def _body(**kw):
    return CreateExpenseRequest(expense_date="2026-12-07", paid_through_id=uuid.uuid4(), **kw)


def test_dipakai_hanya_bila_diminta():
    a = uuid.uuid4()
    assert not BP.dipakai(_body(amount=1000))
    assert not BP.dipakai(_body(amount=1000, tax_rate=11))        # pajak header lama = jalur lama
    assert BP.dipakai(_body(amount=1000, harga_termasuk_pajak=True))
    it = [ExpenseItemRequest(account_id=a, amount=500, tax_rate=11)]
    assert BP.dipakai(_body(is_itemized=True, line_items=it))
    assert not BP.dipakai(_body(is_itemized=True, line_items=[ExpenseItemRequest(account_id=a, amount=500)]))


def test_rencana_baris_menang_atas_header_dan_neto_dipakai():
    a = uuid.uuid4()
    it = [ExpenseItemRequest(account_id=a, amount=111000, tax_rate=11), ExpenseItemRequest(account_id=a, amount=50000)]
    class C:
        async def fetchrow(self, *x, **k): return None
        async def fetchval(self, *x, **k): return None
        async def fetch(self, *x, **k): return []
    r = asyncio.run(BP.rencana(C(), "t", _body(is_itemized=True, line_items=it, harga_termasuk_pajak=True)))
    assert [i.amount for i in r["body"].line_items] == [100000, 50000] and r["pajak_baris"] == [11000, 0]
    assert r["subtotal"] + r["pajak"] == 161000

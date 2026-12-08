"""V534 kalkulator PPN Biaya per baris (murni): inklusif/eksklusif, dpp_factor, pembulatan, Sigma = total (Iron Law 4)."""
import asyncio
import pytest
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


class _C:
    def __init__(self, baris=False, flag=True):
        self.baris, self.flag = baris, flag

    async def fetchval(self, sql, *a):
        return self.flag if "tenant_features" in sql else self.baris

    async def fetchrow(self, *a):
        return None

    async def fetch(self, *a):
        return []


def _ubah(conn, lama, **data):
    from app.schemas.expenses import UpdateExpenseRequest
    b = UpdateExpenseRequest(**data)
    return asyncio.run(BP.rencana_ubah(conn, "t", "e", lama, b, b.model_dump(exclude_unset=True)))


_LAMA = {"harga_termasuk_pajak": True, "tax_amount": 11000, "tax_rate": Decimal("11"), "tax_id": None, "is_itemized": False}


def test_ubah_draf_biasa_jalur_lama():
    assert _ubah(_C(), {"harga_termasuk_pajak": False}, notes="x") is None


def test_ubah_non_uang_mempertahankan_pajak_tersimpan():
    assert _ubah(_C(), _LAMA, notes="x") == {"pertahankan": True, "pajak": 11000}
    assert _ubah(_C(baris=True), {"harga_termasuk_pajak": False, "tax_amount": 5}, pph_rate=2)["pajak"] == 5


def test_ubah_pajak_tanpa_kirim_jumlah_ditolak():
    from fastapi import HTTPException
    try:
        _ubah(_C(), _LAMA, tax_rate=12)
    except HTTPException as e:
        assert e.detail["code"] == "PPN_BARIS_KIRIM_ULANG"
    else:
        raise AssertionError("harus ditolak: neto tersimpan tak boleh dihitung ulang sebagai bruto")


def test_ubah_jumlah_dikirim_ulang_dihitung_sebagai_bruto():
    r = _ubah(_C(), _LAMA, amount=111000)
    assert (r["subtotal"], r["pajak"], r["inklusif"], r["body"].amount) == (100000, 11000, True, 100000)


def test_ubah_flag_mati_ditolak():
    from fastapi import HTTPException
    try:
        _ubah(_C(flag=False), _LAMA, amount=1000)
    except HTTPException as e:
        assert e.detail["code"] == "PPN_BARIS_BELUM_AKTIF"
    else:
        raise AssertionError("flag mati")


# --- tingkat router: ubah draf ber-PPN tanpa menyentuh uang -> pajak tersimpan dipertahankan -----------------
@pytest.mark.asyncio
async def test_router_ubah_catatan_mempertahankan_pajak_tersimpan(monkeypatch):
    from app.schemas.expenses import UpdateExpenseRequest
    from tests.unit import test_expense_edit as TE

    class Conn(TE._Conn):
        async def fetchrow(self, sql, *args):
            r = await super().fetchrow(sql, *args)
            if "FOR UPDATE" in str(sql) and "FROM expenses" in " ".join(str(sql).split()):
                return {**r, "harga_termasuk_pajak": True, "subtotal": 100000, "tax_amount": 11000, "total_amount": 111000}
            return r

    c = Conn()
    TE._patch(monkeypatch, c)
    await TE.update_expense(TE._req(), TE.EXP, UpdateExpenseRequest(notes="ganti catatan"))
    assert int(c.updated[11]) == 11000 and int(c.updated[15]) == 100000 and int(c.updated[16]) == 111000

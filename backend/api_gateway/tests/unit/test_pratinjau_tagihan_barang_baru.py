"""4 Des 2026 (tiket MASTER, MilkyBook v5): pratinjau jurnal tagihan untuk barang BARU (belum ada product_id) menerima petunjuk item_type/track_inventory/
purchase_account_id supaya akunnya == akun posting sesudah barang dibuat (TA.hitung_debit). Posting tak berubah; tanpa petunjuk = perilaku lama (HPP)."""
import asyncio
import os
import uuid

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from fastapi import HTTPException
from app.routers import bills as B
from app.services.role_resolver import AccountRole as R

T = "t-uji"
AKUN = str(uuid.uuid4())
PERAN = {R.INVENTORY_MERCHANDISE: ("Persediaan", "1-104"), R.COGS_SALES: ("HPP", "5-101"), R.COGS_SERVICE: ("Beban Jasa", "5-102")}


class K:
    def __init__(self, akun=None):
        self.akun, self.dicari = akun, []

    async def fetchrow(self, sql, *a):
        self.dicari.append((sql, a))
        return self.akun


async def acct(role, nama, **k):
    n, c = PERAN[role]
    return n, c, True


def akun(**k):
    return {"name": "Beban ATK", "account_code": "6-201", "account_type": "EXPENSE", "is_active": True, "is_header": False, **k}


def jalan(item, k=None):
    k = k or K()
    h = asyncio.run(B._bill_preview_debit_lines(k, T, [{"qty": 1, "price": 1000, **item}], 1000, acct, lambda v, d: float(v if v is not None else d)))
    return [(x["account_code"], int(x["debit"])) for x in h], k


def test_tanpa_petunjuk_tetap_hpp():
    assert jalan({})[0] == [("5-101", 1000)]


def test_akun_pilihan_dipakai_dan_dicari_bersaring_tenant():
    h, k = jalan({"item_type": "non_inventory", "track_inventory": False, "purchase_account_id": AKUN}, K(akun()))
    assert h == [("6-201", 1000)]
    assert "tenant_id=$2" in k.dicari[0][0] and k.dicari[0][1] == (AKUN, T)


def test_barang_stok_baru_ke_persediaan_walau_ada_akun_pilihan():
    assert jalan({"item_type": "goods", "track_inventory": True, "purchase_account_id": AKUN}, K(akun()))[0] == [("1-104", 1000)]


def test_jasa_baru_ke_beban_jasa():
    assert jalan({"item_type": "service"})[0] == [("5-102", 1000)]


@pytest.mark.parametrize("a,nilai", [(None, AKUN), (akun(is_header=True), AKUN), (akun(is_active=False), AKUN), (akun(account_type="LIABILITY"), AKUN), (akun(), "bukan-uuid")])
def test_akun_tak_sah_422(a, nilai):
    with pytest.raises(HTTPException) as e:
        jalan({"purchase_account_id": nilai}, K(a))
    assert e.value.status_code == 422 and e.value.detail["code"] == "AKUN_PEMBELIAN_TIDAK_SAH"

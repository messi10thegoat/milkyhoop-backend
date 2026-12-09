"""PONTE-011: PUT /api/items menerima kode akun ('4-10100') -> UUID; tak ditemukan 422 (bukan 500)."""
import asyncio
import inspect
from uuid import uuid4

import pytest

from app.routers import items as IT
from app.services import akun_kode_id as AK
from app.services.galat_berkode import GalatBerkode

ID = uuid4()


class _C:
    def __init__(self, n):
        self.n, self.args = n, []

    async def fetch(self, sql, *a):
        assert sql == AK.SQL_KODE
        self.args.append(a)
        return [{"id": ID}] * self.n


def run(c):
    return asyncio.run(c)


def test_kode_diganti_uuid_uuid_dan_kosong_dibiarkan():
    c = _C(1)
    uid = str(uuid4())
    d = run(AK.selesaikan(c, "t1", {"sales_account_id": "4-10100", "purchase_account_id": uid, "cogs_account_id": None, "name": "x"}))
    assert d["sales_account_id"] == str(ID) and d["purchase_account_id"] == uid and d["cogs_account_id"] is None and d["name"] == "x"
    assert c.args == [("t1", "4-10100")]                  # hanya kode yang dicari; tenant eksplisit


@pytest.mark.parametrize("n", [0, 2])
def test_kode_tak_ada_atau_ambigu_422_berkode(n):
    with pytest.raises(GalatBerkode) as e:
        run(AK.selesaikan(_C(n), "t1", {"sales_account_id": "9-99999"}))
    assert (e.value.status_code, e.value.code, e.value.field) == (422, "AKUN_TAK_DITEMUKAN", "sales_account_id")


def test_kabel_di_update_item_sebelum_susun_pembaruan():
    src = inspect.getsource(IT.update_item)
    assert src.index("_AKI.selesaikan(") < src.index("field_mappings = {") and "tenant_id" in src.split("_AKI.selesaikan(")[1].split("\n")[0]
    assert "tenant_id = $1" in AK.SQL_KODE and "account_code = $2" in AK.SQL_KODE

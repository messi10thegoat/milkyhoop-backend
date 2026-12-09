"""Pagar akun sumber kasbon: flag mati = tak ada pemeriksaan akun; flag nyala = hanya kas/bank."""
import asyncio
import inspect

import pytest

from app.routers import employee_advances as R
from app.services import kasbon_sumber as K


class _C:
    def __init__(self, flag, kas):
        self.flag, self.kas, self.sql = flag, kas, []

    async def fetchval(self, sql, *a):
        self.sql.append(sql)
        return self.flag if sql == K.SQL_FLAG else self.kas


@pytest.mark.parametrize("flag,kas,tolak", [(False, False, False), (True, True, False), (True, False, True)])
def test_ditolak(flag, kas, tolak):
    c = _C(flag, kas)
    assert asyncio.run(K.ditolak(c, "t", "a")) is tolak
    assert (K.SQL_KAS_BANK in c.sql) is flag


def test_kabel_di_rencana_bersama_dan_tenant():
    assert "KSB.ditolak(conn, tid, src[\"id\"])" in inspect.getsource(R._rencana_kasbon)
    assert "c.tenant_id = $2" in K.SQL_KAS_BANK and "b.tenant_id = c.tenant_id" in K.SQL_KAS_BANK

"""POST /api/journals/{id}/post jurnal timpang = 422 berkalimat (dulu ditolak DB lalu router balas 500 generik)."""
import asyncio
import inspect
import os
import uuid
from decimal import Decimal as D

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.routers import journals as R
from app.services import jurnal_daftar as JD
from app.services.galat_berkode import GalatBerkode

J = uuid.uuid4()


class K:
    def __init__(self, th, tc, bd, bk):
        self.r = {"total_debit": D(th), "total_credit": D(tc), "baris_debit": D(bd), "baris_kredit": D(bk)}

    async def fetchrow(self, sql, *a):
        assert sql == JD.SQL_KESEIMBANGAN and a == (J, "t")
        return self.r


@pytest.mark.parametrize("angka,teks", [(("1000", "1000", "1000", "750"), "Rp 250"), (("900", "900", "1000", "1000"), "Rp 100"),
                                        (("10", "10.50", "10", "10.50"), "Rp 0,50")])
def test_timpang_422_berkalimat(angka, teks):
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(JD.tolak_timpang(K(*angka), "t", J))
    assert (e.value.status_code, e.value.code) == (422, "JURNAL_TIDAK_SEIMBANG")
    assert e.value.detail == f"Jurnal tidak seimbang (selisih {teks}); perbaiki barisnya dulu."


def test_seimbang_lolos():
    asyncio.run(JD.tolak_timpang(K("700", "700", "700", "700"), "t", J))


def test_rute_posting_memeriksa_sesudah_kunci_sebelum_update():
    src = inspect.getsource(R.post_journal)
    i = src.index('await JD.tolak_timpang(conn, ctx["tenant_id"], journal_id)')
    assert src.index("FOR UPDATE") < i < src.index("SET status = 'POSTED'")
    assert "except HTTPException:\n        raise" in src


def test_sql_tersaring_tenant():
    assert "je.tenant_id = $2" in JD.SQL_KESEIMBANGAN

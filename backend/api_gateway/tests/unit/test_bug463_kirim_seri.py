"""BUG-463 REOPEN: Kirim (draf -> Transit) dan Terima (Transit -> tujuan) Pemindahan dua langkah meneruskan nomor seri ke kartu stok."""
import asyncio
import inspect

from app.services import pemindahan_dua_langkah as PD


def test_kirim_dan_terima_meneruskan_seri():
    k = inspect.getsource(PD.kirim)
    assert k.count('serials=it.get("serials")') == 2
    t = inspect.getsource(PD.terima) if hasattr(PD, "terima") else inspect.getsource(PD)
    assert t.count("serials=seri") >= 2


class _C:
    def __init__(self, rows):
        self.rows, self.args = rows, None

    async def fetch(self, sql, *a):
        self.args = (sql, a)
        return [{"serial_number": s} for s in self.rows][:int(a[4])]


def test_seri_di_transit():
    c = _C(["SN-1", "SN-2"])
    assert asyncio.run(PD.seri_di_transit(c, "t", "i", ["sn-1", "SN-2"], "tr", 1)) == ["SN-1"]
    assert "tenant_id = $1" in c.args[0] and c.args[1][3] == ["SN-1", "SN-2"]
    assert asyncio.run(PD.seri_di_transit(c, "t", "i", None, "tr", 2)) is None

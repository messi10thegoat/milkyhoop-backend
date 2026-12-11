"""KB-2 (BE5): Giro Mundur — hanya giro menunggu jatuh tempo SESUDAH tanggal, subtotal per jenis, kontrol independen, kabel rute."""
import asyncio
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.routers import laporan_kasbank as R
from app.services import laporan_kasbank as LK
from app.services import laporan_kasbank_giro as LG

TGL = date(2026, 12, 11)


def g(no, tgl, jml, jenis="received"):
    return {"id": uuid4(), "cheque_number": no, "cheque_date": tgl, "bank_name": "BCA", "cheque_type": jenis, "amount": D(jml), "party_name": "PT Uji", "reference_number": None}


ROWS = [g("G1", date(2026, 12, 12), 1000000), g("G2", date(2026, 12, 20), 500000, "issued"), g("G3", date(2027, 1, 5), 250000)]
K = {"n_mundur": 3, "t_mundur": D(1750000), "n_jt": 1, "t_jt": D(400000), "n_semua": 4, "t_semua": D(2150000)}


def test_total_subtotal_dan_teks_jatuh_tempo():
    r = LG.laporan(ROWS, TGL, None, False, K)
    assert r["total"]["nilai"] == 1750000 and r["jumlah_baris"] == 3
    sub = {s["jenis"]: (s["jumlah_baris"], s["total"]["nilai"]) for s in r["subtotal"]}
    assert sub == {"received": (2, 1250000), "issued": (1, 500000)}
    assert r["baris"][0]["sisa_hari"] == 1 and r["baris"][0]["jatuh_tempo_text"] == "1 hari lagi" and r["baris"][1]["jenis_text"] == "Giro keluar"
    assert r["kontrol"]["selisih"]["nilai"] == 0 and r["kontrol"]["dihitung"] is True and r["kontrol"]["sudah_jatuh_tempo_total"]["nilai"] == 400000


def test_kontrol_menangkap_baris_hilang():
    r = LG.laporan(ROWS[:2], TGL, None, False, K)
    assert r["kontrol"]["selisih"]["nilai"] != 0


def test_filter_jenis_hanya_satu_subtotal():
    r = LG.laporan([x for x in ROWS if x["cheque_type"] == "issued"], TGL, "issued", False,
                   {"n_mundur": 1, "t_mundur": D(500000), "n_jt": 0, "t_jt": D(0), "n_semua": 1, "t_semua": D(500000)})
    assert [s["jenis"] for s in r["subtotal"]] == ["issued"] and r["kontrol"]["selisih"]["nilai"] == 0


def test_sql_hanya_menunggu_dan_sesudah_tanggal():
    assert "status = 'pending'" in LG.SQL_MUNDUR and "cheque_date > $2" in LG.SQL_MUNDUR and "tenant_id = $1" in LG.SQL_MUNDUR
    assert "tenant_id = $1" in LG.SQL_KONTROL and "status = 'pending'" in LG.SQL_KONTROL


class Conn:
    def __init__(self):
        self.calls = []

    async def fetchval(self, sql, *a):
        return TGL

    async def fetch(self, sql, *a):
        self.calls.append((sql, a))
        return ROWS

    async def fetchrow(self, sql, *a):
        self.calls.append((sql, a))
        return K


class Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class Ctx:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return Ctx()


def test_rute_kabel_flag_dan_param(monkeypatch):
    c = Conn()

    async def pool():
        return Pool(c)

    async def aktif(conn, tid):
        return None
    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(LK, "wajib_aktif", aktif)
    req = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1"}))
    r = asyncio.run(R.giro_mundur(req, None, None))
    assert r["total"]["nilai"] == 1750000
    assert c.calls[0][0] == LG.SQL_MUNDUR and c.calls[0][1] == ("t1", TGL, None, LK.MAKS_BARIS + 1)
    assert c.calls[1][0] == LG.SQL_KONTROL and c.calls[1][1] == ("t1", TGL, None)


def test_rute_tolak_jenis_asing():
    req = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1"}))
    with pytest.raises(Exception) as e:
        asyncio.run(R.giro_mundur(req, None, "lain"))
    assert getattr(e.value, "status_code", None) == 422


def test_flag_mati_404(monkeypatch):
    c = Conn()

    async def pool():
        return Pool(c)

    async def mati(conn, tid):
        return False
    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(LK, "aktif", mati)
    req = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1"}))
    with pytest.raises(Exception) as e:
        asyncio.run(R.giro_mundur(req, None, None))
    assert getattr(e.value, "status_code", None) == 404 and c.calls == []


def test_kontrol_menangkap_jumlah_uang_beda_walau_baris_sama():
    beda = [dict(ROWS[0], amount=D(999999))] + ROWS[1:]
    assert LG.laporan(beda, TGL, None, False, K)["kontrol"]["selisih"]["nilai"] != 0


def test_jatuh_tempo_hari_ini_bukan_giro_mundur_dan_status_lain_tidak_ikut():
    import re
    where = LG.SQL_MUNDUR.split("WHERE", 1)[1]
    assert re.search(r"cheque_date > \$2", where) and ">=" not in where and "IN (" not in where

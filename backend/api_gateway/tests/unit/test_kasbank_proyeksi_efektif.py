"""G9: saldo awal proyeksi arus kas = jurnal EFEKTIF di balik flag gelap kasbank_proyeksi_efektif_v1 (sama dgn /balance Kas&Bank)."""
import asyncio
import pathlib

from app.services import kasbank_proyeksi as KP

ROUTERS = pathlib.Path(__file__).resolve().parents[2] / "app/routers"
DASH = (ROUTERS / "dashboard.py").read_text()


class _Conn:
    def __init__(self, nilai):
        self.nilai, self.args = nilai, None

    async def fetchval(self, sql, *a):
        self.args = a
        return self.nilai


def test_flag_nyala_mati():
    assert KP.FLAG == "kasbank_proyeksi_efektif_v1"
    assert asyncio.run(KP.proyeksi_efektif_aktif(_Conn(True), "t")) is True
    assert asyncio.run(KP.proyeksi_efektif_aktif(_Conn(None), "t")) is False
    c = _Conn(False)
    assert asyncio.run(KP.proyeksi_efektif_aktif(c, "t")) is False and c.args == ("t", KP.FLAG)


def test_proyeksi_memakai_is_effective_journal_di_balik_flag():
    i = DASH.index("kas_bank_query = ")
    blok = DASH[i:i + 2600]
    assert "{efektif}" in blok and "AND is_effective_journal(je.id)" in blok
    assert "proyeksi_efektif_aktif(conn, tenant_id)" in blok
    assert 'else ""' in blok          # flag mati = kueri lama persis

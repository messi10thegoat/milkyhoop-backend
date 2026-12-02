"""C0: akun CoA Kas/Bank tanpa rekening tampil (baca saja, flag gelap kasbank_akun_yatim_v1; saldo = jurnal efektif)."""
import asyncio
from decimal import Decimal

from app.services import kasbank_yatim as KY


class _Conn:
    def __init__(self, flag, rows):
        self.flag, self.rows, self.sql = flag, rows, []

    async def fetchval(self, sql, *a):
        return self.flag

    async def fetch(self, sql, *a):
        self.sql.append(sql)
        return self.rows


def test_flag_mati_kosong_tanpa_kueri():
    c = _Conn(False, [{"id": "1", "account_code": "1-10100", "name": "Kas", "saldo": Decimal("-9850000")}])
    h = asyncio.run(KY.daftar(c, "t"))
    assert h["aktif"] is False and h["items"] == [] and h["total"] == 0 and not c.sql


def test_flag_nyala_baris_dan_jumlah():
    c = _Conn(True, [{"id": "a", "account_code": "1-10100", "name": "Kas", "saldo": Decimal("-9850000.00")},
                     {"id": "b", "account_code": "1-10300", "name": "Kas Kecil", "saldo": Decimal("500.50")}])
    h = asyncio.run(KY.daftar(c, "t"))
    assert h["aktif"] and h["total"] == 2 and h["items"][0]["tanpa_rekening"] is True
    assert h["items"][0]["saldo_text"] == "(9.850.000)" and h["items"][1]["saldo_text"] == "500,50"
    assert h["jumlah_saldo"] == -9849499.5 and h["jumlah_saldo_text"] == "(9.849.499,50)"


def test_sql_efektif_tenant_dan_bukan_induk():
    s = KY.SQL_YATIM
    assert "is_effective_journal(je.id)" in s and "c.tenant_id = $1" in s and "je.tenant_id = $1" in s
    assert "NOT EXISTS (SELECT 1 FROM bank_accounts" in s and "k.parent_code = c.account_code" in s

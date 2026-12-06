"""V532 (pilihan D): akun bawaan Kas/Bank/Kas Kecil = akun kas; tak menyentuh jurnal; hanya bila kode DAN nama cocok (seed lama: 1-10300 = Piutang)."""
import asyncio
import pathlib
import re

from app.services import rekening_awal as RA

MIG = pathlib.Path(__file__).resolve().parents[3] / "migrations"
SQL = (MIG / "V532__akun_kas_induk_is_cash.sql").read_text()


def test_syarat_kode_dan_nama_serta_tanpa_jurnal():
    for p in ("('1-10100', 'kas')", "('1-10200', 'bank')", "('1-10300', 'kas kecil')", "account_type = 'ASSET'", "coa_bak_v532", "c.tenant_id = b.tenant_id"):
        assert p in SQL
    assert "journal" not in SQL.lower().replace("tanpa menyentuh jurnal", "") and not re.search(r"^\s*(BEGIN|COMMIT)\s*;", SQL, re.M)
    r = (MIG / "V532__akun_kas_induk_is_cash_ROLLBACK.sql").read_text()
    assert "SET is_cash = b.is_cash FROM coa_bak_v532" in r


def test_tenant_baru_kas_kecil_ditandai():
    class C:
        def __init__(self):
            self.q = []

        async def execute(self, sql, *a):
            self.q.append((sql, a))
            return "INSERT 0 1"

        async def fetchval(self, sql, *a):
            return "id"
    c = C()
    asyncio.run(RA.seed_rekening_awal(c, "t", "u"))
    assert c.q[0] == (RA.SQL_KAS_KECIL, ("t",)) and "'kas kecil'" in RA.SQL_KAS_KECIL and "tenant_id = $1" in RA.SQL_KAS_KECIL

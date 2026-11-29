"""BUG-469: Tinjau opname dgn penanggung jawab -> 500 'relation users does not exist'. Tabel pengguna = "User" (id TEXT).
Kueri baru terukur di DB kaos 29 Nov (SELECT baca saja): PJ -> nama 'Kaos Biru Konveksi'."""
import asyncio
import pathlib
import re

from app.routers import stock_opnames as SO

SRC = (pathlib.Path(__file__).parents[2] / "app" / "routers" / "stock_opnames.py").read_text()


def test_tanpa_tabel_users():
    assert not re.search(r"(FROM|JOIN)\s+users\b", SRC)
    assert 'JOIN \\"User\\" u ON u.id = utr.user_id::text' in SRC


class _C:
    def __init__(self):
        self.sql = []

    async def fetchrow(self, sql, *a):
        self.sql.append(sql)
        return {"id": a[1], "name": "Akun Uji Non-Owner"}

    async def fetchval(self, sql, *a):
        self.sql.append(sql)
        return "Akun Uji Non-Owner"


class _Bl:
    def galat(self, *a, **k):
        raise AssertionError(a)


def test_pj_alur_tinjau():
    c = _C()
    r = asyncio.run(SO._penanggung_jawab(c, "kaos", "0bccdb25-fdf0-4e99-9024-b9a20846f76c", _Bl()))
    assert r == {"id": "0bccdb25-fdf0-4e99-9024-b9a20846f76c", "nama": "Akun Uji Non-Owner"}
    assert '"User"' in c.sql[0] and "users" not in c.sql[0]
    assert asyncio.run(SO._nama_pj(c, {"penanggung_jawab_id": "0bccdb25-fdf0-4e99-9024-b9a20846f76c"})) == "Akun Uji Non-Owner"
    assert '"User"' in c.sql[1]

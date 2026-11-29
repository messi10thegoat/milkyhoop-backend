"""PARITAS-4b 4b-4: gudang bawaan/form-bawaan disaring akses pengguna aktif; flag mati/tanpa ctx = perilaku lama."""
import asyncio
from app.services import akses_gudang as AG, gudang_bawaan as GBW

G1, G2 = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
ROWS = [{"id": G1, "name": "A Utama", "is_active": True, "is_default": True}, {"id": G2, "name": "B Toko", "is_active": True, "is_default": False}]


class Conn:
    def __init__(self, akses=(), flag=True):
        self.akses, self.flag = akses, flag
    async def fetch(self, sql, *a):
        if "user_warehouse_access" in sql:
            return [{"warehouse_id": w} for w in self.akses]
        if "tenant_features" in sql or "feature" in sql:
            return [{"feature_key": AG.FLAG, "fitur": AG.FLAG}] if self.flag else []
        return ROWS
    async def fetchval(self, sql, *a):
        return self.flag


def _jalan(conn, ctx):
    tok = AG.pakai_ctx(ctx)
    try:
        return asyncio.run(GBW.bawaan(conn, "t"))
    finally:
        AG._CTX.reset(tok)


def test_saring_baris_murni():
    assert AG.saring_baris(ROWS, None) == ROWS
    assert AG.saring_baris(ROWS, {G2}) == [ROWS[1]]


def test_tanpa_ctx_perilaku_lama():
    assert asyncio.run(GBW.bawaan(Conn(akses=[G2]), "t"))["id"] == G1


def test_bawaan_terlarang_pakai_satu_satunya_izin(monkeypatch):
    async def nyala(conn, tid):
        return True
    monkeypatch.setattr(AG, "flag_nyala", nyala)
    assert _jalan(Conn(akses=[G2]), {"tenant_id": "t", "user_id": "u", "business_role_code": "STAFF"})["id"] == G2


def test_owner_semua(monkeypatch):
    async def nyala(conn, tid):
        return True
    monkeypatch.setattr(AG, "flag_nyala", nyala)
    assert _jalan(Conn(akses=[G2]), {"tenant_id": "t", "user_id": "u", "business_role_code": "OWNER"})["id"] == G1


def test_flag_mati_semua(monkeypatch):
    async def mati(conn, tid):
        return False
    monkeypatch.setattr(AG, "flag_nyala", mati)
    assert _jalan(Conn(akses=[G2]), {"tenant_id": "t", "user_id": "u", "business_role_code": "STAFF"})["id"] == G1

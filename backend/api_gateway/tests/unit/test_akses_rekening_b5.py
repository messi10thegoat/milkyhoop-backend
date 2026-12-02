"""B5 Kas & Bank (V521): akses rekening per pengguna -- penentu tunggal (pola akses gudang), API Pengguna -> Akses Rekening, peta izin = warehouse-access."""
import asyncio
from pathlib import Path

import pytest

from app.services import akses_gudang as AG
from app.services import akses_rekening as AR
from app.services.galat_berkode import GalatBerkode

MIG = Path(__file__).resolve().parents[3] / "migrations"
APP = Path(__file__).resolve().parents[2] / "app"


class Kon:
    def __init__(self, flag=True, akses=()):
        self.flag, self.akses = flag, list(akses)

    async def fetchval(self, sql, *a):
        if "tenant_features" in sql:
            return self.flag
        if "FROM bank_accounts" in sql:
            return "BCA Operasional"

    async def fetch(self, sql, *a):
        return [{"bank_account_id": b} for b in self.akses]


CTX = {"tenant_id": "t", "user_id": "u", "business_role_code": "STAFF"}


def jalan(c):
    return asyncio.run(c)


def test_bawaan_aman_semua_rekening():
    assert jalan(AR.boleh(Kon(flag=False, akses=["b1"]), CTX)) is None   # flag mati = perilaku lama
    assert jalan(AR.boleh(Kon(akses=[]), CTX)) is None                   # tanpa baris = semua
    for peran in ("OWNER", "ADMIN", "admin"):
        assert jalan(AR.boleh(Kon(akses=["b1"]), {**CTX, "business_role_code": peran})) is None
    assert jalan(AR.boleh(Kon(akses=["b1"]), None)) is None              # tanpa ctx (latar/tes)
    assert jalan(AR.boleh(Kon(akses=["b1"]), CTX)) == {"b1"}


def test_wajib_tolak_rekening_luar_akses_dan_transfer_dua_sisi():
    tok = AG._CTX.set(CTX)
    try:
        jalan(AR.wajib(Kon(akses=["b1"]), "t", ["b1", None]))
        with pytest.raises(GalatBerkode) as e:
            jalan(AR.wajib(Kon(akses=["b1"]), "t", ["b1", "b2"], "to_account_id"))   # transfer: wajib KEDUA rekening
        assert (e.value.status_code, e.value.code) == (403, "REKENING_TANPA_AKSES") and "BCA Operasional" in e.value.detail
        assert jalan(AR.tolak(Kon(akses=["b1"]), "lain", ["b2"])) is None           # tenant lain di ctx = tak berlaku
    finally:
        AG._CTX.reset(tok)


def test_saring_murni():
    assert AR.saring(None, "ba.id", 2) == "" and AR.saring({"a"}, "ba.id", 2) == " AND ba.id::text = ANY($2::text[])"
    rows = [{"id": "b1"}, {"id": "b2"}]
    assert AR.saring_baris(rows, None) == rows and AR.saring_baris(rows, {"b2"}) == [{"id": "b2"}]


def test_migrasi_v521_aditif_berpembalik():
    up = (MIG / "V521__akses_rekening_pengguna.sql").read_text()
    kode = "\n".join(l for l in up.splitlines() if not l.strip().startswith("--"))
    assert "CREATE TABLE user_bank_account_access" in kode and "ROW LEVEL SECURITY" in kode and "BEGIN" not in kode.upper()
    assert "REFERENCES bank_accounts(id) ON DELETE CASCADE" in kode and "UPDATE " not in kode.upper() and "INSERT " not in kode.upper()
    assert "DROP TABLE IF EXISTS user_bank_account_access" in (MIG / "V521__akses_rekening_pengguna_ROLLBACK.sql").read_text()


def test_peta_izin_salinan_persis_warehouse_access():
    from app.middleware.permission_middleware import izin_untuk_jalur
    for m, akhir in (("GET", ""), ("PUT", ""), ("POST", "/preview")):
        assert izin_untuk_jalur(f"/api/team-members/x/bank-account-access{akhir}", m) == izin_untuk_jalur(f"/api/team-members/x/warehouse-access{akhir}", m)
        assert izin_untuk_jalur(f"/api/team-members/x/bank-account-access{akhir}", m) is not None


def test_rute_kelola_owner_saja_dan_flag():
    src = (APP / "routers" / "team_members.py").read_text()
    i = src.index("async def _akses_rekening_siap")
    blok = src[i:src.index("@router.get", i)]
    assert "AR.flag_nyala" in blok and "FITUR_BELUM_AKTIF" in blok and '!= "OWNER"' in blok and "HANYA_OWNER" in blok
    assert "PERAN_SEMUA_REKENING" in src and "BANK_ACCOUNT_ACCESS_CHANGED" in src

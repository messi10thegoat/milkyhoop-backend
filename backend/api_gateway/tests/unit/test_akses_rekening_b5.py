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
        jalan(AR.wajib(KonPeta(akses=["b1"]), "t", ["b1", None]))
        with pytest.raises(GalatBerkode) as e:
            jalan(AR.wajib(KonPeta(akses=["b1"]), "t", ["b1", "b2"], "to_account_id"))   # transfer: wajib KEDUA rekening
        assert (e.value.status_code, e.value.code) == (403, "REKENING_TANPA_AKSES") and "BCA Operasional" in e.value.detail
        assert jalan(AR.tolak(KonPeta(akses=["b1"]), "lain", ["b2"])) is None           # tenant lain di ctx = tak berlaku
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


class KonPeta(Kon):
    async def fetch(self, sql, *a):
        if "FROM bank_accounts" in sql:
            return [{"id": "b1", "coa": "c1", "account_name": "Kas Toko"}, {"id": "b2", "coa": "c2", "account_name": "BCA Operasional"}]
        return [{"bank_account_id": b} for b in self.akses]


def test_coa_id_dipetakan_ke_rekening_dan_akun_lain_dilewati():
    tok = AG._CTX.set(CTX)
    try:
        assert jalan(AR.tolak(KonPeta(akses=["b1"]), "t", ["c1"])) is None            # coa rekening yang boleh
        b = jalan(AR.tolak(KonPeta(akses=["b1"]), "t", ["c2"]))                        # coa rekening di luar akses
        assert b["code"] == "REKENING_TANPA_AKSES" and "BCA Operasional" in b["message"]
        assert jalan(AR.tolak(KonPeta(akses=["b1"]), "t", ["akun-lain"])) is None      # bukan rekening kas/bank
    finally:
        AG._CTX.reset(tok)


def test_kumpulkan_id_jalur_badan_dan_baris():
    ids = AR.kumpulkan_id({"bank_account_id": "p"}, {"from_bank_id": "f", "to_bank_id": "t", "amount": 5,
                                                      "lines": [{"bank_account_id": "l1"}, {"x": 1}], "bank_fee_account_id": "abaikan"})
    assert ids == ["p", "f", "t", "l1"]
    assert AR.kumpulkan_id({}, None) == [] and AR.kumpulkan_id({}, [1, 2]) == []


def test_periksa_permintaan_lewat_cepat_tanpa_db():
    from starlette.requests import Request
    def req(path, method="GET"):
        return Request({"type": "http", "method": method, "path": path, "headers": [], "query_string": b"", "path_params": {"bank_account_id": "b9"}})
    for ctx in (None, {**CTX, "business_role_code": "OWNER"}, {**CTX, "user_id": None}):
        tok = AG._CTX.set(ctx)
        try:
            jalan(AR.periksa_permintaan(req("/api/bank-accounts/b9")))     # tak menyentuh DB (pool tak tersedia di tes) -> lolos
        finally:
            AG._CTX.reset(tok)
    tok = AG._CTX.set(CTX)
    try:
        jalan(AR.periksa_permintaan(req("/api/team-members/m/bank-account-access", "PUT")))   # kelola akses tidak diperiksa
    finally:
        AG._CTX.reset(tok)


def test_dipasang_di_dependensi_aplikasi():
    m = (APP / "main.py").read_text()
    i = m.index("async def _ag_ctx")
    assert "await _AR.periksa_permintaan(request)" in m[i:i + 900]


def test_daftar_ringkasan_mutasi_dasbor_disaring_penentu_sama():
    ba = (APP / "routers" / "bank_accounts.py").read_text()
    assert ba.count("AR.izin_aktif(conn, ctx[\"tenant_id\"])") >= 4      # daftar, dropdown, summary, mutasi terakhir
    assert 'AR.saring_baris(baris, izin_rek, "bank_account_id")[:limit]' in ba
    db = (APP / "services" / "dashboard_v2.py").read_text()
    i = db.index("async def kas_bank")
    assert "_AR.izin_aktif(conn, tenant_id)" in db[i:i + 2500]


def test_dasbor_uang_tersedia_hanya_rekening_boleh():
    from decimal import Decimal
    from app.services import dashboard_v2 as D

    class K:
        async def fetch(self, sql, *a):
            if "DISTINCT ON" in sql:
                return [{"id": "c1", "account_code": "1-10100", "category": "cash", "jenis_rek": "cash"},
                        {"id": "c2", "account_code": "1-10200", "category": "bank", "jenis_rek": "bank"}]
            if "FROM bank_accounts ba JOIN chart_of_accounts" in sql:
                return [{"account_code": "1-10200"}]
            if "user_bank_account_access" in sql:
                return [{"bank_account_id": "b2"}]
            return []

        async def fetchval(self, sql, *a):
            return True

    async def kas(conn, tid, hari):
        return Decimal("8395000"), [{"account_code": "1-10100", "account_name": "Kas", "balance": Decimal("395000")},
                                    {"account_code": "1-10200", "account_name": "Bank", "balance": Decimal("8000000")}]
    asli = D.DA.kas_per_akun
    D.DA.kas_per_akun = kas
    tok = AG._CTX.set({"tenant_id": "t", "user_id": "u", "business_role_code": "STAFF"})
    try:
        r = jalan(D.kas_bank(K(), "t", None))
        assert (r["total"], r["bank_total"], r["cash_total"]) == (D.uang(Decimal("8000000")), D.uang(Decimal("8000000")), D.uang(Decimal("0")))
        assert [a["name"] for a in r["accounts"]] == ["Bank"]
    finally:
        AG._CTX.reset(tok)
        D.DA.kas_per_akun = asli

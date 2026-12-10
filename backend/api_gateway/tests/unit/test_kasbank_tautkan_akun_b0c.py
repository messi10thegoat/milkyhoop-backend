"""B0c Kas & Bank: rekening menautkan akun kas/bank yang SUDAH ADA, di balik flag gelap kasbank_tautkan_akun_v1 (penentu BERSAMA /preview dan POST:
services/kasbank_tautkan_akun lewat kasbank_rekening._rencana_coa). Flag mati = perilaku lama persis; tanpa jurnal baru; kunci per akun; jejak audit."""
import asyncio
import inspect
import json
import uuid
from decimal import Decimal as D

import pytest

from app.routers import bank_accounts as R
from app.schemas.bank_accounts import CreateBankAccountRequest
from app.services import kasbank_rekening as KR2
from app.services import kasbank_tautkan_akun as TK
from app.services.galat_berkode import GalatBerkode

T = "kaos-biru-konveksi"
COA, EQ, BA, USER = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
KAS = {"id": COA, "account_code": "1-10101", "name": "Kas Toko", "account_type": "ASSET"}


def jalan(c):
    return asyncio.run(c)


class Kon:
    """Jawaban per potongan SQL. flag = tenant_features; akun = baris chart_of_accounts (is_header/is_active/is_cash); pemegang = rekening yang memegang akun."""

    def __init__(self, flag=True, coa=KAS, akun=None, tertaut=False, pemegang=None):
        self.flag, self.coa, self.tertaut, self.pemegang = flag, coa, tertaut, pemegang
        self.akun = {"is_header": False, "is_active": True, "is_cash": True, "account_code": (coa or {}).get("account_code")} if akun is None else akun
        self.menulis = []

    async def fetchval(self, sql, *a):
        if "tenant_features" in sql:
            return self.flag
        if "FROM bank_accounts WHERE tenant_id = $1 AND coa_id = $2" in sql:
            return uuid.uuid4() if self.tertaut else None
        return None

    async def fetchrow(self, sql, *a):
        if sql == TK.SQL_COA:
            return self.akun
        if sql == TK.SQL_PEMEGANG:
            return self.pemegang
        if "FROM chart_of_accounts WHERE id = $1 AND tenant_id = $2" in sql and "account_code, name, account_type" in sql:
            return self.coa
        if "fiscal_periods" in sql:
            return None
        return None

    async def execute(self, sql, *a):
        self.menulis.append((sql, a))


@pytest.fixture(autouse=True)
def palsu(monkeypatch):
    async def ekuitas(conn, tid, kode):
        return EQ

    async def tanggal(conn, tid):
        import datetime as dt
        return dt.date(2026, 12, 11)

    async def uang_muka(conn, tid, cid):
        return None
    monkeypatch.setattr(KR2, "resolve_account_id", ekuitas)
    monkeypatch.setattr(KR2, "tanggal_dokumen", tanggal)
    monkeypatch.setattr(KR2, "tolak_rekening_bank", uang_muka)


def buat(**kw):
    return CreateBankAccountRequest(**{"account_name": "BCA Toko", "account_type": "cash", "opening_balance": 0, "coa_id": str(COA), **kw})


def kode_blok(kon, body, pratinjau=True):
    return [b["code"] for b in jalan(KR2.rencana_buat_rekening(kon, T, body, pratinjau))["blocks"]]


# ---------------------------------------------------------------- flag mati = perilaku lama
def test_flag_mati_perilaku_lama_persis():
    nonkas = {"id": COA, "account_code": "1-10600", "name": "Persediaan", "account_type": "ASSET"}
    k = Kon(flag=False, coa=nonkas, akun={"is_header": True, "is_active": False, "is_cash": False, "account_code": "1-10600"})
    assert kode_blok(k, buat(opening_balance=1500000)) == []          # lama: akun apa pun bertipe ASSET + saldo awal = lolos (jurnal saldo awal)
    r = jalan(KR2.rencana_buat_rekening(k, T, buat(opening_balance=1500000), True))
    assert len(r["baris"]) == 2 and r["coa"]["baru"] is False
    t = Kon(flag=False, tertaut=True)
    assert kode_blok(t, buat()) == ["COA_SUDAH_TERTAUT"]
    assert jalan(KR2.rencana_buat_rekening(t, T, buat(), True))["blocks"][0]["message"] == TK.PESAN_LAMA


# ---------------------------------------------------------------- flag nyala: pagar
def test_akun_kas_aktif_tanpa_saldo_awal_lolos_dan_tanpa_jurnal():
    r = jalan(KR2.rencana_buat_rekening(Kon(), T, buat(), True))
    assert r["blocks"] == [] and r["baris"] == [] and r["coa"]["baru"] is False and r["coa"]["id"] == COA   # tanpa jurnal / saldo awal baru
    assert "ditautkan ke akun perkiraan 1-10101 Kas Toko" in r["catatan"]


def test_lolos_lewat_kode_kas_bank_walau_is_cash_belum_diisi():
    akun = {"is_header": False, "is_active": True, "is_cash": None, "account_code": "1-10203"}
    assert kode_blok(Kon(coa={**KAS, "account_code": "1-10203"}, akun=akun), buat(account_type="bank")) == []


@pytest.mark.parametrize("akun,kode", [
    ({"is_header": True, "is_active": True, "is_cash": True, "account_code": "1-10100"}, "COA_AKUN_INDUK"),
    ({"is_header": False, "is_active": False, "is_cash": True, "account_code": "1-10101"}, "COA_TIDAK_AKTIF"),
    ({"is_header": False, "is_active": True, "is_cash": False, "account_code": "1-10600"}, "COA_BUKAN_KAS_BANK"),
    ({"is_header": False, "is_active": True, "is_cash": None, "account_code": "1-10400"}, "COA_BUKAN_KAS_BANK"),
])
def test_pagar_akun_induk_nonaktif_bukan_kas_bank(akun, kode):
    assert kode in kode_blok(Kon(akun=akun), buat())
    with pytest.raises(GalatBerkode) as e:                     # tulis: blok pertama dilempar, kode sama dengan pratinjau
        jalan(KR2.rencana_buat_rekening(Kon(akun=akun), T, buat(), False))
    assert e.value.status_code == 400 and e.value.code == kode


def test_saldo_awal_pada_akun_tertaut_ditolak_bukan_dibuang_diam_diam():
    k = Kon()
    assert kode_blok(k, buat(opening_balance=500000)) == ["TAUTAN_TANPA_SALDO_AWAL"]
    with pytest.raises(GalatBerkode) as e:
        jalan(KR2.rencana_buat_rekening(Kon(), T, buat(opening_balance=500000), False))
    assert e.value.code == "TAUTAN_TANPA_SALDO_AWAL" and "mengikuti jurnal akun itu" in e.value.detail


def test_kartu_kredit_tak_kena_cek_kas_bank_tapi_kena_induk_nonaktif_saldo():
    kartu = {"id": COA, "account_code": "2-10601", "name": "Kartu BCA", "account_type": "LIABILITY"}
    akun = {"is_header": False, "is_active": True, "is_cash": False, "account_code": "2-10601"}
    assert kode_blok(Kon(coa=kartu, akun=akun), buat(account_type="credit_card")) == []
    assert kode_blok(Kon(coa=kartu, akun={**akun, "is_active": False}), buat(account_type="credit_card")) == ["COA_TIDAK_AKTIF"]


def test_pratinjau_mengumpulkan_semua_blok_sekaligus():
    akun = {"is_header": False, "is_active": False, "is_cash": False, "account_code": "1-10600"}
    assert kode_blok(Kon(akun=akun), buat(opening_balance=1)) == ["COA_TIDAK_AKTIF", "COA_BUKAN_KAS_BANK", "TAUTAN_TANPA_SALDO_AWAL"]


def test_akun_baru_tanpa_coa_id_tak_tersentuh_flag(monkeypatch):
    async def tak_boleh(*a, **k):
        raise AssertionError("pagar tautan dipanggil untuk akun BARU")
    monkeypatch.setattr(TK, "periksa", tak_boleh)
    r = jalan(KR2.rencana_buat_rekening(Kon(), T, buat(coa_id=None), True))   # induk tak ada di Kon -> blok induk; yang penting pagar tautan tak jalan
    assert "COA_AKUN_INDUK" not in [b["code"] for b in r["blocks"]]


# ---------------------------------------------------------------- kalimat tertaut
def test_kalimat_tertaut_menyebut_pemegang_hanya_bila_flag_nyala():
    k = Kon(tertaut=True, pemegang={"account_name": "Kas Lama", "is_active": True})
    assert jalan(KR2.rencana_buat_rekening(k, T, buat(), True))["blocks"][0]["message"] == "Akun ini sudah tertaut ke rekening 'Kas Lama'."
    k2 = Kon(tertaut=True, pemegang={"account_name": "Kas Lama", "is_active": False})
    assert jalan(KR2.rencana_buat_rekening(k2, T, buat(), True))["blocks"][0]["message"].endswith("'Kas Lama' (nonaktif).")
    assert kode_blok(Kon(tertaut=True, pemegang={"account_name": "x", "is_active": True}), buat()) == ["COA_SUDAH_TERTAUT"]


# ---------------------------------------------------------------- audit + kunci + penyambungan router
def test_catat_tautan_satu_baris_audit_tanpa_angka():
    k = Kon()
    jalan(TK.catat_tautan(k, T, USER, BA, KAS, "BCA Toko"))
    assert len(k.menulis) == 1
    sql, a = k.menulis[0]
    assert "INSERT INTO audit_logs" in sql and "BANK_ACCOUNT_COA_LINKED" in sql and a[0] == str(BA) and a[1] == T
    meta = json.loads(a[2])
    assert meta == {"coa_id": str(COA), "account_code": "1-10101", "coa_name": "Kas Toko", "account_name": "BCA Toko"} and a[3] == str(USER)


def test_kunci_per_tenant_dan_akun_huruf_kecil():
    assert TK.kunci_kunci(T, str(COA).upper()) == f"BANK_TAUTKAN:{T}:{str(COA).lower()}"


def test_router_kunci_sebelum_rencana_audit_sesudah_insert_dan_flag_dicek():
    src = inspect.getsource(R.create_bank_account)
    assert src.index("TK.kunci_kunci(") < src.index("KR2.rencana_buat_rekening(") < src.index("INSERT INTO bank_accounts") < src.index("TK.catat_tautan(")
    assert "bool(body.coa_id) and await TK.aktif(" in src and "if _tautan and not coa.get(\"baru\")" in src
    assert "async with conn.transaction()" in src and src.index("async with conn.transaction()") < src.index("TK.kunci_kunci(")
    assert TK.FLAG == "kasbank_tautkan_akun_v1" and "grapgrap" not in inspect.getsource(TK)

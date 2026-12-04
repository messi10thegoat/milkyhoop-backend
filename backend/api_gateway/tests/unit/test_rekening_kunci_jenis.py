"""4 Des 2026 (putusan MASTER, ikut Accurate): jenis rekening terkunci bila sudah ada mutasi/jurnal (409); saldo awal/saldo lewat PATCH = 422 bila angkanya
BERBEDA (0/sama diabaikan karena form ubah FE mengirim ulang opening_balance tiap simpan)."""
import asyncio
import os
import uuid
from decimal import Decimal as D

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.schemas.bank_accounts import UpdateBankAccountRequest as UB
from app.services import kasbank_rekening as KR2

T = "t-uji"


class K:
    def __init__(self, jenis="bank", mutasi=0, jurnal=False, ob=0, saldo=0):
        self.ba = {"id": uuid.uuid4(), "coa_id": uuid.uuid4(), "account_type": jenis, "account_name": "A", "is_active": True, "is_default": False,
                   "opening_balance": D(ob), "current_balance": D(0), "saldo": D(saldo), "account_number": None, "bank_name": None, "bank_branch": None,
                   "bank_address": None, "swift_code": None, "account_holder_name": None, "notes": None}
        self.mutasi, self.jurnal = mutasi, jurnal

    async def fetchrow(self, sql, *a):
        return self.ba

    async def fetchval(self, sql, *a):
        if "FROM bank_transactions" in sql:
            return self.mutasi
        if "FROM journal_lines" in sql:
            return self.jurnal
        if "chart_of_accounts" in sql:
            return "ASSET"
        return None


def blok(k, **b):
    h = asyncio.run(KR2.rencana_ubah_rekening(k, T, k.ba["id"], UB(**b), True))
    return [x["code"] for x in h["blocks"]]


def test_jenis_terkunci_bila_ada_mutasi_atau_jurnal():
    assert blok(K(mutasi=3), account_type="cash") == ["JENIS_TERKUNCI_ADA_TRANSAKSI"]
    assert blok(K(jurnal=True), account_type="e_wallet") == ["JENIS_TERKUNCI_ADA_TRANSAKSI"]


def test_jenis_bebas_tanpa_transaksi_dan_jenis_sama_tak_diperiksa():
    assert blok(K(), account_type="cash") == []
    assert blok(K(mutasi=9, jurnal=True), account_type="bank", notes="x") == []


def test_kartu_kredit_aturan_lama():
    assert blok(K(mutasi=3), account_type="credit_card") == ["TIPE_KARTU_KREDIT"]


@pytest.mark.parametrize("medan", ["opening_balance", "current_balance"])
def test_saldo_berbeda_422_nol_atau_sama_diabaikan(medan):
    assert blok(K(ob=500, saldo=700), **{medan: 999}) == ["SALDO_AWAL_LEWAT_ALUR"]
    assert blok(K(ob=500, saldo=700), **{medan: 0}) == []
    assert blok(K(ob=500, saldo=700), **{medan: None}) == []
    assert blok(K(ob=500, saldo=700), **{medan: 500 if medan == "opening_balance" else 700}) == []


def test_saldo_awal_tak_pernah_jadi_perubahan():
    k = K(ob=500)
    h = asyncio.run(KR2.rencana_ubah_rekening(k, T, k.ba["id"], UB(opening_balance=500, notes="y"), True))
    assert [p["medan"] for p in h["perubahan"]] == ["notes"]


def test_penulis_patch_tak_menulis_kolom_saldo():
    import pathlib
    s = (pathlib.Path(__file__).resolve().parents[2] / "app" / "routers" / "bank_accounts.py").read_text()
    i = s.index("async def update_bank_account"); j = s.index("logger.info(f\"Bank account updated", i)
    assert "opening_balance" not in s[i:j] and "current_balance" not in s[i:j]

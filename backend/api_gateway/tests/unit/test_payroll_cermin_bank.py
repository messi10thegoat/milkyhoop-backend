"""Pembayaran gaji bercermin mutasi bank (flag gelap gaji_mutasi_bank_v1) agar bisa direkonsiliasi."""
import asyncio
import inspect
import os
import uuid
from datetime import date
from decimal import Decimal as D

import pytest

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")
from app.routers import payroll_payments as R
from app.services import payroll_cermin_bank as CB

T, P, J, V, U = "t-uji", uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
BANK, KAS, UTANG = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()


class K:
    def __init__(self, flag=True, cermin=()):
        self.flag, self.cermin, self.rek = flag, list(cermin), {BANK: uuid.uuid4(), KAS: uuid.uuid4()}

    async def fetchval(self, sql, *a):
        assert a[0] == T
        if sql == CB.SQL_FLAG:
            return self.flag
        assert sql == CB.SQL_REKENING
        return self.rek.get(a[1])

    async def fetch(self, sql, *a):
        assert sql == CB.SQL_CERMIN and a == (T, J)
        return self.cermin


@pytest.fixture
def jejak(monkeypatch):
    j = {"buat": [], "balik": []}
    async def buat(conn, **k): j["buat"].append(k)
    async def balik(conn, **k): j["balik"].append(k)
    monkeypatch.setattr(CB, "create_bank_transaction_for_journal", buat)
    monkeypatch.setattr(CB, "create_reversal_bank_transaction", balik)
    return j


def _buat(k, kaki):
    return asyncio.run(CB.buat(k, T, U, payment_id=P, jenis="salary", journal_id=J, nomor_jurnal="JV-PP-1",
                               tanggal=date(2026, 12, 5), kaki_kredit=kaki))


def test_tiap_kaki_rekening_jadi_mutasi_keluar(jejak):
    assert _buat(K(), [(BANK, 700.5, "Pembayaran gaji (transfer)"), (KAS, 100.0, "Pembayaran gaji (tunai)"), (UTANG, 5.0, "x")]) == 2
    a, b = jejak["buat"]
    assert (a["amount"], b["amount"]) == (D("-700.5"), D("-100.0"))
    assert (a["transaction_type"], a["journal_id"], a["reference_type"], a["reference_id"], a["tenant_id"]) == ("payment_made", J, "payroll_payment", P, T)


def test_dua_kaki_akun_sama_tanpa_cermin_agar_tak_ganda(jejak):
    assert _buat(K(), [(BANK, 700, "a"), (BANK, 100, "b")]) == 0 and not jejak["buat"]


def test_saldo_rekening_dari_jurnal_bukan_jumlah_mutasi():
    """Syarat MASTER: cermin tak menggandakan saldo (saldo = SUM journal_lines) dan jurnal yang sudah bercermin tak muncul lagi sebagai baris jurnal."""
    from app.routers import bank_accounts as BA
    from app.services import kasbank_ringkas as KMR
    from app.services import bankfeed_tebak as BT
    ringkas = inspect.getsource(KMR)
    assert "SUM(debit) - SUM(credit) journal_lines" in ringkas
    src = inspect.getsource(BA)
    assert '"NOT EXISTS (SELECT 1 FROM bank_transactions bx WHERE bx.journal_id = je.id AND bx.bank_account_id = $1)"' in src
    assert "THEN COALESCE(jl.debit, 0) - COALESCE(jl.credit, 0)" in src
    assert "sum(jl.debit - jl.credit) AS net" in BT._KANDIDAT_DARI and "FROM bank_transactions bt" in BT._KANDIDAT_DARI


def test_flag_mati_nol_tulisan(jejak):
    assert _buat(K(flag=False), [(BANK, 700, "m")]) == 0 and not jejak["buat"]


def test_balik_mengikuti_cermin_yang_ada_walau_flag_mati(jejak):
    i = uuid.uuid4()
    assert asyncio.run(CB.balik(K(flag=False, cermin=[{"id": i}]), T, U, J, V)) == 1
    assert jejak["balik"][0]["original_bank_transaction_id"] == i and jejak["balik"][0]["reversal_journal_id"] == V


def test_tanpa_cermin_tak_ada_pembalik(jejak):
    assert asyncio.run(CB.balik(K(), T, U, J, V)) == 0 and not jejak["balik"]


def test_rute_posting_dan_void_memanggil_di_dalam_transaksi():
    p, v = inspect.getsource(R.post_payment), inspect.getsource(R.void_payment)
    assert p.index("async with conn.transaction():") < p.index("await CB.buat(") < p.index("SET status = 'posted'")
    assert "kaki_kredit=credit_accounts" in p and "\n            await CB.buat(" in p
    assert "\n                    await CB.balik(" in v
    assert v.index("tolak_void_bila_terekonsiliasi(conn, ctx[\"tenant_id\"], payment_id)") < v.index("INSERT INTO journal_entries")
    assert v.index("reversed_by_id = $1") < v.index("await CB.balik(") < v.index("SET status = 'voided'")


def test_sql_tersaring_tenant():
    for q in (CB.SQL_REKENING, CB.SQL_CERMIN):
        assert "tenant_id = $1" in q

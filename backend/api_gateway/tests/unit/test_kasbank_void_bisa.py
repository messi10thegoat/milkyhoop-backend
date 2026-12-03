"""void Mutasi: can_void + void_blocked_code per item (penentu sama dgn void). Prioritas kode & kebenaran tiap kondisi."""
import asyncio

import pytest

from app.services import kasbank_void_bisa as K

SEHAT = {"asal_sah": True, "ada_jurnal": True, "status": "COMPLETED", "transaction_type": "deposit", "rekon": False, "reconciliation_status": None,
         "cocok": False, "bertaut": False, "periode_tutup": False, "dibalik": False}


def _r(**k):
    return {**SEHAT, **k}


def test_sehat_boleh_void():
    assert K.putusan(SEHAT) == {"can_void": True, "void_blocked_code": None, "void_blocked_message": None}


@pytest.mark.parametrize("ubah,kode", [
    ({"asal_sah": False}, "BUKAN_MUTASI_MANUAL"), ({"ada_jurnal": False}, "BUKAN_MUTASI_MANUAL"),
    ({"status": "VOIDED"}, "MUTASI_SUDAH_DIBATALKAN"), ({"transaction_type": "opening"}, "SALDO_AWAL"),
    ({"rekon": True}, "BANK_TX_RECONCILED"), ({"reconciliation_status": "RECONCILED"}, "BANK_TX_RECONCILED"),
    ({"bertaut": True}, "BANK_TX_BERTAUT"), ({"cocok": True}, "BANK_TX_MATCHED"),
    ({"periode_tutup": True}, "PERIODE_TERTUTUP"), ({"dibalik": True}, "JURNAL_SUDAH_DIBALIK"),
])
def test_tiap_kondisi_memblok_dengan_kode_void(ubah, kode):
    p = K.putusan(_r(**ubah))
    assert p["can_void"] is False and p["void_blocked_code"] == kode and p["void_blocked_message"] == K.PESAN[kode]


def test_prioritas_rekon_di_atas_cocok_dan_periode():
    assert K.putusan(_r(rekon=True, cocok=True, bertaut=True, periode_tutup=True))["void_blocked_code"] == "BANK_TX_RECONCILED"
    assert K.putusan(_r(bertaut=True, cocok=True))["void_blocked_code"] == "BANK_TX_BERTAUT"


def test_kode_sama_dengan_penjaga_void():
    import inspect
    from app.services import jaga_rekonsiliasi as J
    src = inspect.getsource(J)
    for kode in ("BANK_TX_RECONCILED", "BANK_TX_BERTAUT", "BANK_TX_MATCHED"):
        assert kode in src and kode in K.PESAN
        assert K.PESAN[kode][:45] in src                                 # kalimat pesan SAMA (satu sumber kebenaran teks)


def test_hitung_baris_tak_ditemukan_bukan_mutasi_manual_dan_ids_kosong():
    class C:
        async def fetch(self, sql, tid, ids):
            return [dict(SEHAT, id="a")]
    h = asyncio.run(K.hitung(C(), "t", ["a", "b"]))
    assert h["a"]["can_void"] is True and h["b"]["void_blocked_code"] == "BUKAN_MUTASI_MANUAL"
    assert asyncio.run(K.hitung(C(), "t", [])) == {}


def test_router_dan_skema_membawa_medan():
    import inspect
    from app.routers import bank_accounts as B
    from app.schemas.bank_accounts import BankTransactionListItem
    assert "KVB.hitung" in inspect.getsource(B.get_bank_transactions)
    assert {"can_void", "void_blocked_code", "void_blocked_message"} <= set(BankTransactionListItem.model_fields)

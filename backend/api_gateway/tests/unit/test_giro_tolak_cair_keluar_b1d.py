"""B1d-b: tolak giro KELUAR sesudah cair (GO B1 pemilik; ikut Accurate): Dr Bank / Cr Giro Diberikan + void pembayaran asal."""
import asyncio
import inspect
from decimal import Decimal

import pytest

from app.routers import bill_payments as BP
from app.routers import cheques as CH
from app.services import bayar_keluar_rencana as BKR
from app.services import giro_aksi as GA

C = {"id": "c1", "cheque_type": "issued", "reference_type": "bill_payment", "reference_id": "bp1", "status": "cleared",
     "bank_account_id": "ba1", "clear_journal_id": "j1", "amount": Decimal("1000.50"), "cheque_number": "GK-9", "party_name": "V"}
BP_ROW = {"id": "bp1", "payment_number": "PAY-1", "status": "posted", "payment_method": "giro", "journal_id": "jb", "vendor_name": "V"}


class _Conn:
    def __init__(self, rekon=None, bank=True):
        self.rekon, self.bank = rekon, bank

    async def fetchrow(self, q, *a):
        if "FROM cheques" in q:
            return C if a[0] == "c1" else None
        if "FROM bill_payments_v2" in q:
            return BP_ROW
        if "FROM bank_accounts" in q:
            return {"id": "ba1", "account_name": "BCA", "coa_id": "coa-bank"} if self.bank else None
        return None

    async def fetchval(self, q, *a):
        if "is_reconciled" in q:
            return self.rekon
        return None


@pytest.fixture(autouse=True)
def _akun(monkeypatch):
    import app.services.giro_akun as GAK

    async def ada(conn, tid, peran):
        return "coa-giro" if peran == "CHEQUE_PAYABLE" else None
    monkeypatch.setattr(GAK, "akun_giro_ada", ada)


def _r(conn, cheque=None, alasan="mental"):
    if cheque is not None:
        C.update(cheque)
    return asyncio.run(GA.rencana_tolak(conn, {"tenant_id": "t"}, "c1", alasan, kunci=False))


@pytest.fixture(autouse=True)
def _pulihkan():
    asli = dict(C)
    yield
    C.clear(); C.update(asli)


def test_baris_dr_bank_cr_giro_diberikan_kebalikan_cair():
    b = GA.baris_balik_cair_keluar(Decimal("1000.50"), "bank", "giro", "GK-9")
    assert [(x["account_id"], x["debit"], x["credit"]) for x in b] == [("bank", Decimal("1000.50"), 0), ("giro", 0, Decimal("1000.50"))]
    cair = GA.baris_cair_keluar(Decimal("1000.50"), "bank", "giro", "GK-9")
    for a, k in zip(sorted(b, key=lambda x: x["account_id"]), sorted(cair, key=lambda x: x["account_id"])):
        assert (a["debit"], a["credit"]) == (k["credit"], k["debit"])


def test_rencana_cair_keluar_ok():
    r = _r(_Conn())
    assert r["keluar"] and not r["blocks"]
    bc = r["balik_cair"]
    assert bc["keluar"] and bc["nominal"] == Decimal("1000.50") and bc["baris"][0]["account_id"] == "coa-bank"
    assert bc["baris"][1]["account_id"] == "coa-giro"


@pytest.mark.parametrize("ubah,conn,kode", [
    ({"status": "pending"}, _Conn(), "GIRO_KELUAR_BELUM_CAIR"),
    ({"status": "bounced"}, _Conn(), "GIRO_STATUS_TIDAK_SAH"),
    ({}, _Conn(rekon=1), "GIRO_CAIR_TEREKONSILIASI"),
    ({"clear_journal_id": None}, _Conn(), "GIRO_CAIR_TIDAK_LENGKAP"),
])
def test_blok(ubah, conn, kode):
    assert kode in [b["code"] for b in _r(conn, ubah)["blocks"]]


def test_alasan_wajib():
    assert "GIRO_ALASAN_WAJIB" in [b["code"] for b in _r(_Conn(), alasan=" ")["blocks"]]


def test_aksi_tersedia_keluar_cair_tolak_tersedia():
    a = GA.aksi_tersedia({"cheque_type": "issued", "reference_type": "bill_payment", "status": "cleared"}, "giro", True)
    assert a["tolak"]["tersedia"] and not a["cairkan"]["tersedia"]


def test_mutasi_bank_masuk_positif():
    tercatat = {}

    async def jurnal(conn, tid, tgl, ket, src, sid, baris, uid):
        tercatat["src"] = src
        return "jbr"

    async def mutasi(conn, **kw):
        tercatat.update(kw)
    bc = {"keluar": True, "bank": {"id": "ba1"}, "nominal": Decimal("1000.50"), "baris": []}
    asyncio.run(GA.tulis_balik_cair(None, {"tenant_id": "t", "user_id": "u"}, C, bc, None, jurnal, mutasi))
    assert tercatat["src"] == "CHEQUE_BOUNCE_REVERSAL" and tercatat["transaction_type"] == "deposit"
    assert tercatat["amount"] == Decimal("1000.50")


def test_batal_bayar_hanya_lewati_blok_cair_lewat_jalur_tolak():
    src = inspect.getsource(BKR.rencana_batal_bayar)
    assert "giro_cair_dibalik: bool = False" in src and "if not giro_cair_dibalik and await conn.fetchval(" in src
    t = inspect.getsource(CH._tolak_keluar)
    assert "giro_cair_dibalik=True" in t
    # urutan: pengembalian bank DULU, lalu void, lalu lembar bounced
    assert t.index("GA.tulis_balik_cair(") < t.index("BP._tulis_batal_bayar(") < t.index("GA.tandai_tolak(")
    assert 'f"BILL_PAYMENT_VOID:{ref}" if keluar' in inspect.getsource(CH.tolak_giro)

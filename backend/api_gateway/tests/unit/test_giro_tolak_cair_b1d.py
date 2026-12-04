"""B1d-a: TOLAK giro masuk SESUDAH cair (GO B1 pemilik "Tolak = balik ke piutang"; ikut Accurate/QBO)."""
import asyncio
import inspect
from decimal import Decimal

from app.routers import cheques as CH
from app.routers import receive_payments as RP
from app.services import giro_aksi as GA

CAIR = {"id": "cek-1", "cheque_number": "GR-9", "party_name": "Toko", "amount": Decimal("8000"), "status": "cleared",
        "cheque_type": "received", "reference_type": "payment_receipt", "reference_id": "rp-1",
        "bank_account_id": "ba-1", "clear_journal_id": "jr-cair"}
RP_ASAL = {"id": "rp-1", "payment_number": "RCV-1", "status": "posted", "payment_method": "giro", "bank_account_id": "giro-coa",
           "journal_id": "jr-rp", "customer_name": "Toko"}


def run(c):
    return asyncio.run(c)


class Conn:
    def __init__(self, rekon=False):
        self.rekon = rekon

    async def fetchrow(self, sql, *a):
        if "FROM bank_accounts" in sql:
            return {"id": "ba-1", "account_name": "BCA", "coa_id": "bca-coa"}
        raise AssertionError(sql)

    async def fetchval(self, sql, *a):
        assert "is_reconciled" in sql and a[1] == "jr-cair"
        return 1 if self.rekon else None


def test_baris_balik_cair_kebalikan_persis_baris_cair():
    b = GA.baris_balik_cair(Decimal("8000"), "bca", "giro", "GR-9")
    c = GA.baris_cair(Decimal("8000"), "bca", "giro", "GR-9")
    assert [(x["account_id"], x["debit"], x["credit"]) for x in b] == [(x["account_id"], x["credit"], x["debit"]) for x in reversed(c)]
    assert sum(x["debit"] for x in b) == sum(x["credit"] for x in b) == Decimal("8000")


def test_rencana_balik_cair_rekening_pencairan_dan_blok_rekon(monkeypatch):
    async def k1(conn, tid, baris, bl, kunci):
        assert baris == [("bca-coa", 0, Decimal("8000"))]
    import app.services.kasbank_tulis as KT
    monkeypatch.setattr(KT, "tolak_kas_minus_baris", k1)
    r = run(GA.rencana_balik_cair(Conn(), "t", CAIR, RP_ASAL, kunci=True))
    assert not r["blocks"] and r["bank"]["id"] == "ba-1" and r["nominal"] == Decimal("8000")
    assert [(x["account_id"], x["debit"], x["credit"]) for x in r["baris"]] == [("giro-coa", Decimal("8000"), 0), ("bca-coa", 0, Decimal("8000"))]
    assert [b["code"] for b in run(GA.rencana_balik_cair(Conn(rekon=True), "t", CAIR, RP_ASAL, kunci=True))["blocks"]] == ["GIRO_CAIR_TEREKONSILIASI"]
    assert [b["code"] for b in run(GA.rencana_balik_cair(Conn(), "t", {**CAIR, "clear_journal_id": None}, RP_ASAL, True))["blocks"]] == ["GIRO_CAIR_TIDAK_LENGKAP"]


def test_tulis_balik_cair_sumber_dan_mutasi_keluar():
    catat = {}

    async def jurnal(conn, tid, tgl, desk, src, sid, baris, uid):
        catat["j"] = (src, sid, baris)
        return "jr-balik"

    async def bank(conn, **kw):
        catat["b"] = kw
    bc = {"bank": {"id": "ba-1"}, "nominal": Decimal("8000"), "baris": GA.baris_balik_cair(Decimal("8000"), "bca", "giro", "GR-9")}
    jid = run(GA.tulis_balik_cair(None, {"tenant_id": "t", "user_id": "u"}, CAIR, bc, "2026-12-04", jurnal, bank))
    assert jid == "jr-balik" and catat["j"][0] == "CHEQUE_BOUNCE_REVERSAL" and catat["j"][1] == "cek-1"
    assert catat["b"]["amount"] == Decimal("-8000") and catat["b"]["transaction_type"] == "payment_made" and catat["b"]["journal_id"] == "jr-balik"


def test_router_urutan_balik_cair_dulu_lalu_void_dan_kunci():
    t = inspect.getsource(CH.tolak_giro)
    assert t.index("RECEIVE_PAYMENT_VOID") < t.index("CHEQUE_TOLAK") < t.index('f"CHEQUE_CAIR:{cheque_id}"') < t.index("_rencana_tolak_lengkap(")
    assert t.index("GA.tulis_balik_cair(") < t.index("RP._tulis_void_pembayaran(") < t.index("GA.tandai_tolak(")
    assert "giro_cair_dibalik=r[\"balik_cair\"] is not None" in inspect.getsource(CH._rencana_tolak_lengkap)
    assert "giro_cair_dibalik: bool = False" in inspect.getsource(RP._rencana_void_pembayaran)  # /void biasa tetap diblok


def test_aksi_cair_masuk_tolak_tersedia_keluar_tidak():
    a = GA.aksi_tersedia(CAIR, "giro", True)
    assert a["tolak"]["tersedia"] and not a["cairkan"]["tersedia"]
    k = GA.aksi_tersedia({**CAIR, "cheque_type": "issued", "reference_type": "bill_payment"}, "giro", True)
    assert k["tolak"]["tersedia"]  # B1d-b: giro keluar cair kini boleh ditolak


def test_riwayat_cleared_ke_bounced_menunjuk_jurnal_pengembalian():
    ex = []

    class C:
        async def execute(self, sql, *a):
            ex.append((sql, a))
    run(GA.tandai_tolak(C(), CAIR, "Dana kurang", "2026-12-04", "jr-void", jurnal_balik_cair="jr-balik", user_id="u"))
    assert "'cleared', 'bounced'" in ex[1][0] and ex[1][1][-1] == "jr-balik"
    ex.clear()
    run(GA.tandai_tolak(C(), CAIR, "x", "2026-12-04", "jr-void"))
    assert len(ex) == 1  # tolak giro pending: tanpa baris riwayat tambahan

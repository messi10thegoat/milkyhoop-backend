"""B1 (A10 BE4): kasbon dikembalikan + hapus buku — aturan (rencana_*) dan penulis (tulis_*), fake DB. Bukti DB nyata = salinan DB via HTTP (be4/uji-salinan-kasbon-kembali).
Sabotase be4/sabotase-kasbon-kembali.sh membuktikan tiap penjaga memerahkan >=1 tes."""
import asyncio
import uuid
from datetime import date
from decimal import Decimal as D

import pytest

from app.services import kasbon_kembali as KK

TID, USER = "t-uji", "u-1"
ADV, EMP, KAS, BEBAN, PIUTANG = (uuid.uuid4() for _ in range(5))
CTX = {"tenant_id": TID, "user_id": USER}


class _Kon:
    def __init__(self, sisa="500000", status="active", flag=True, kas_ok=True, beban_tipe="EXPENSE", rek=None):
        self.sisa, self.status, self.flag, self.kas_ok, self.beban_tipe, self.rek = D(sisa), status, flag, kas_ok, beban_tipe, rek
        self.exec, self.sql = [], []

    async def fetchval(self, q, *a):
        self.sql.append(q)
        if "tenant_features" in q:
            return self.flag
        if "employee_advance_balance" in q:
            return self.sisa
        if "c.is_cash IS TRUE" in q:   # KSB.SQL_KAS_BANK
            return self.kas_ok
        return None

    async def fetchrow(self, q, *a):
        self.sql.append(q)
        if "FROM employee_advances" in q:
            return {"id": ADV, "employee_id": EMP, "principal": D("500000"), "status": self.status, "advance_number": "KSB-2612-0001"}
        if "FROM chart_of_accounts" in q:
            if a[0] == BEBAN:
                return {"id": BEBAN, "name": "Beban Kasbon", "account_code": "6-1", "account_type": self.beban_tipe, "is_header": False, "is_active": True}
            return {"id": a[0], "name": "Kas", "account_code": "1-1"}
        if "FROM bank_accounts" in q:
            return self.rek
        return None

    async def execute(self, q, *a):
        self.exec.append((q, a))


@pytest.fixture(autouse=True)
def _patch(monkeypatch):
    import app.routers.employee_advances as EA
    import app.services.pay_group_access as PG
    import app.services.role_resolver as RR

    async def periode_ok(*a, **k):
        return None

    async def di_scope(*a, **k):
        return True

    async def peran(conn, tid, role):
        return PIUTANG

    monkeypatch.setattr(EA, "check_period_is_open", periode_ok)
    monkeypatch.setattr(PG, "employee_in_scope", di_scope)
    monkeypatch.setattr(RR, "resolve_account_id_by_role", peran)


def _kembali(jumlah="100000"):
    return KK.KembaliRequest(amount=D(jumlah), repay_date=date(2026, 12, 10), destination_account_id=KAS)


def _hb(jumlah="100000"):
    return KK.HapusBukuRequest(amount=D(jumlah), writeoff_date=date(2026, 12, 10), expense_account_id=BEBAN, reason="karyawan keluar")


def _r(coro):
    return asyncio.run(coro)


def _kode(r):
    return [b["code"] for b in r["blocks"]]


def test_flag_mati_ditolak():
    assert KK.KODE_MATI in _kode(_r(KK.rencana_kembali(_Kon(flag=False), CTX, ADV, _kembali())))
    assert KK.KODE_MATI in _kode(_r(KK.rencana_hapus_buku(_Kon(flag=False), CTX, ADV, _hb())))


def test_kembali_sebagian_lolos_dan_sama_dengan_sisa_lolos():
    assert _kode(_r(KK.rencana_kembali(_Kon(), CTX, ADV, _kembali("100000")))) == []
    assert _kode(_r(KK.rencana_kembali(_Kon(), CTX, ADV, _kembali("500000")))) == []


def test_kembali_melebihi_sisa_ditolak_satu_rupiah():
    r = _r(KK.rencana_kembali(_Kon(), CTX, ADV, _kembali("500001")))
    assert KK.KODE_MELEBIHI in _kode(r) and "melebihi sisa kasbon" in r["blocks"][0]["message"]


def test_sisa_dibaca_dari_gerakan_bukan_pokok():
    """pokok 500.000 tapi sisa turunan 200.000 (sudah dipotong gaji): kembali 300.000 ditolak."""
    assert KK.KODE_MELEBIHI in _kode(_r(KK.rencana_kembali(_Kon(sisa="200000"), CTX, ADV, _kembali("300000"))))


def test_kasbon_lunas_atau_batal_ditolak():
    assert KK.KODE_LUNAS in _kode(_r(KK.rencana_kembali(_Kon(sisa="0", status="settled"), CTX, ADV, _kembali("1"))))
    assert KK.KODE_VOID in _kode(_r(KK.rencana_kembali(_Kon(status="void"), CTX, ADV, _kembali("1"))))


def test_akun_penerima_harus_kas_bank():
    assert KK.KODE_AKUN_KEMBALI in _kode(_r(KK.rencana_kembali(_Kon(kas_ok=False), CTX, ADV, _kembali())))


def test_hapus_buku_akun_harus_beban():
    assert KK.KODE_AKUN_BEBAN in _kode(_r(KK.rencana_hapus_buku(_Kon(beban_tipe="ASSET"), CTX, ADV, _hb())))
    assert _kode(_r(KK.rencana_hapus_buku(_Kon(), CTX, ADV, _hb()))) == []


def test_hapus_buku_melebihi_sisa_ditolak():
    assert KK.KODE_MELEBIHI in _kode(_r(KK.rencana_hapus_buku(_Kon(), CTX, ADV, _hb("500001"))))


def test_kasbon_tak_ada_none():
    class K(_Kon):
        async def fetchrow(self, q, *a):
            return None if "FROM employee_advances" in q else await super().fetchrow(q, *a)
    assert _r(KK.rencana_kembali(K(), CTX, ADV, _kembali())) is None


def _jurnal(kon):
    """-> (baris jurnal [(account, debit, kredit)], gerakan [(tipe, jumlah)], status_update)"""
    baris, gerak, status = [], [], None
    for q, a in kon.exec:
        if "INSERT INTO journal_lines" in q:
            baris.append((a[2], D(str(a[3])) if "VALUES ($1,$2,1,$3,$4,0" in q else D(0), D(str(a[3])) if "VALUES ($1,$2,2,$3,0,$4" in q else D(0)))
        if "INSERT INTO employee_advance_movements" in q:
            gerak.append((a[3], D(str(a[4]))))
        if "UPDATE employee_advances SET status = 'settled'" in q:
            status = "settled"
    return baris, gerak, status


def test_tulis_kembali_jurnal_seimbang_gerakan_negatif_tak_lunas():
    kon = _Kon(sisa="500000")
    r = _r(KK.rencana_kembali(kon, CTX, ADV, _kembali("100000")))
    kon.sisa = D("400000")   # sisa sesudah gerakan
    out = _r(KK.tulis_kembali(kon, CTX, ADV, _kembali("100000"), r))
    baris, gerak, status = _jurnal(kon)
    assert baris == [(KAS, D("100000"), D(0)), (PIUTANG, D(0), D("100000"))]
    assert gerak == [("repayment", D("-100000"))] and status is None and out["status"] == "active" and out["remaining_balance"] == 400000.0
    assert any(a[5] == KK.SRC_KEMBALI for q, a in kon.exec if "INSERT INTO journal_entries" in q)


def test_tulis_kembali_penuh_menyelesaikan_kasbon():
    kon = _Kon(sisa="500000")
    r = _r(KK.rencana_kembali(kon, CTX, ADV, _kembali("500000")))
    kon.sisa = D("0")
    out = _r(KK.tulis_kembali(kon, CTX, ADV, _kembali("500000"), r))
    assert _jurnal(kon)[2] == "settled" and out["status"] == "settled"


def test_tulis_hapus_buku_debit_beban_kredit_piutang():
    kon = _Kon(sisa="500000")
    r = _r(KK.rencana_hapus_buku(kon, CTX, ADV, _hb("500000")))
    kon.sisa = D("0")
    _r(KK.tulis_hapus_buku(kon, CTX, ADV, _hb("500000"), r))
    baris, gerak, status = _jurnal(kon)
    assert baris == [(BEBAN, D("500000"), D(0)), (PIUTANG, D(0), D("500000"))]
    assert gerak == [("writeoff", D("-500000"))] and status == "settled"
    assert any(a[5] == KK.SRC_HAPUS_BUKU for q, a in kon.exec if "INSERT INTO journal_entries" in q)


def test_cermin_bank_hanya_bila_akun_tertaut_rekening(monkeypatch):
    import app.services.bank_sync as BS
    panggilan = []

    async def cermin(conn, **k):
        panggilan.append(k)

    monkeypatch.setattr(BS, "create_bank_transaction_for_journal", cermin)
    kon = _Kon(rek={"id": uuid.uuid4(), "account_name": "BCA"})
    r = _r(KK.rencana_kembali(kon, CTX, ADV, _kembali("100000")))
    kon.sisa = D("400000")
    _r(KK.tulis_kembali(kon, CTX, ADV, _kembali("100000"), r))
    assert len(panggilan) == 1 and panggilan[0]["transaction_type"] == "deposit" and panggilan[0]["amount"] == D("100000")
    panggilan.clear()
    kon2 = _Kon(rek=None)
    r2 = _r(KK.rencana_kembali(kon2, CTX, ADV, _kembali("100000")))
    kon2.sisa = D("400000")
    _r(KK.tulis_kembali(kon2, CTX, ADV, _kembali("100000"), r2))
    assert panggilan == []

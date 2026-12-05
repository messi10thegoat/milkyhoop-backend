"""BG-1 pagar pembayaran gaji (4 Des 2026): rute NYATA (create/post/void run) dgn tiruan koneksi. Hanya menolak; jalur lurus tak berubah."""
import asyncio
import os
from datetime import date
from uuid import uuid4

os.environ.setdefault("OPENAI_API_KEY", "dummy-uji-lokal")

import pytest
from fastapi import HTTPException

from app.routers import payroll_payments as PP
from app.routers import payroll_runs as PR
from app.schemas.payroll import CreatePayrollPaymentRequest, VoidPayrollRequest
from app.services import payroll_bayar_pagar as BG

T = "t-uji"
RUN, PAY = uuid4(), uuid4()


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _Conn:
    """aktif = baris yang dikembalikan SQL_AKTIF_LAIN (None = tak ada); status argumen dicatat."""

    def __init__(self, run_status="posted", aktif=None, pay_status="draft", tipe="salary"):
        self.run_status, self.aktif, self.pay_status, self.tipe = run_status, aktif, pay_status, tipe
        self.log, self.aktif_args = [], []

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *a):
        self.log.append((" ".join(sql.split()), a))

    async def fetchval(self, sql, *a):
        if sql == BG.SQL_STATUS_RUN:
            return self.run_status
        if "SELECT payroll_id FROM payroll_payments" in sql:
            return RUN
        if "SUM(amount) FROM payroll_slip_lines" in sql:  # jumlah pph21/bpjs dari slip
            return 500
        if "FROM tenant_features" in sql:  # BG-3: void membaca flag gaji_validasi_v1 (mati = perilaku lama)
            return False
        raise AssertionError("fetchval tak dikenal: " + sql[:70])

    async def fetch(self, sql, *a):
        if "emp_net" in sql:
            return [{"method": "transfer", "total": 1000}]
        raise AssertionError("fetch tak dikenal: " + sql[:70])

    async def fetchrow(self, sql, *a):
        if sql == BG.SQL_AKTIF_LAIN:
            self.aktif_args.append(a)
            return self.aktif
        if "FROM payroll_runs WHERE id = $1 AND tenant_id = $2 AND status = 'posted'" in sql:
            return {"id": RUN, "status": "posted"} if self.run_status == "posted" else None
        if "SELECT * FROM payroll_payments WHERE id" in sql:
            return {"id": PAY, "payroll_id": RUN, "payment_type": self.tipe, "status": self.pay_status, "amount": 1000}
        if "INSERT INTO payroll_payments" in sql:
            self.log.append(("INSERT", a))
            return {"id": uuid4(), "status": "draft"}
        if "SELECT * FROM payroll_runs WHERE id = $1 AND tenant_id = $2" in sql:
            return {"id": RUN, "status": self.run_status, "journal_id": None}
        raise AssertionError("fetchrow tak dikenal: " + sql[:70])

    async def fetchrow_default(self):
        return None


class _Pool:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *a):
                return False

        return _A()


class _Req:
    class state:
        user = {"tenant_id": T, "user_id": str(uuid4())}


def _pasang(monkeypatch, conn):
    async def pool():
        return _Pool(conn)

    async def cakupan(*a, **k):
        return True

    for m in (PP, PR):
        monkeypatch.setattr(m, "get_pool", pool)
        monkeypatch.setattr(m, "run_dalam_cakupan", cakupan)


def _create(conn, monkeypatch, tipe="salary"):
    _pasang(monkeypatch, conn)
    body = CreatePayrollPaymentRequest(payroll_id=RUN, payment_type=tipe, payment_date=date(2026, 12, 4), bank_account_id=uuid4())
    return asyncio.run(PP.create_payment(_Req(), body))


def _kode(e):
    return e.value.detail["code"]


def test_buat_pembayaran_pertama_lolos_dan_dikunci_per_run_dan_jenis(monkeypatch):
    c = _Conn()
    r = _create(c, monkeypatch)
    assert r["success"] and any(x[0] == "INSERT" for x in c.log)
    assert ("SELECT pg_advisory_xact_lock(hashtext($1))", (f"PAYROLL_BAYAR:{RUN}:salary",)) in c.log
    assert c.aktif_args[0][2:4] == ("salary", ["draft", "posted"])  # draf DAN terbit dianggap aktif


def test_buat_pembayaran_kedua_ditolak_409_tanpa_insert(monkeypatch):
    c = _Conn(aktif={"id": uuid4(), "status": "posted"})
    with pytest.raises(HTTPException) as e:
        _create(c, monkeypatch)
    assert e.value.status_code == 409 and _kode(e) == "PEMBAYARAN_GAJI_GANDA" and "Pembayaran gaji " in e.value.detail["message"]
    assert not any(x[0] == "INSERT" for x in c.log)


def test_jenis_lain_dicek_terpisah(monkeypatch):
    c = _Conn()
    _create(c, monkeypatch, "pph21")
    assert c.aktif_args[0][2] == "pph21"


def test_terbit_ditolak_bila_run_sudah_void(monkeypatch):
    c = _Conn(run_status="voided")
    _pasang(monkeypatch, c)
    with pytest.raises(HTTPException) as e:
        asyncio.run(PP.post_payment(_Req(), PAY))
    assert e.value.status_code == 409 and _kode(e) == "RUN_GAJI_TIDAK_TERBIT" and "dibatalkan" in e.value.detail["message"]
    assert not any("journal" in s.lower() for s, _ in c.log if isinstance(s, str))  # berhenti SEBELUM jurnal apa pun


def test_terbit_ditolak_bila_ada_pembayaran_lain_terbit(monkeypatch):
    c = _Conn(aktif={"id": uuid4(), "status": "posted"})
    _pasang(monkeypatch, c)
    with pytest.raises(HTTPException) as e:
        asyncio.run(PP.post_payment(_Req(), PAY))
    assert e.value.status_code == 409 and _kode(e) == "PEMBAYARAN_GAJI_GANDA"
    a = c.aktif_args[0]
    assert a[3] == ["posted"] and a[4] == PAY  # hanya yang TERBIT, kecuali dirinya


def test_terbit_pembayaran_bukan_draf_tetap_400_lama(monkeypatch):
    c = _Conn(pay_status="posted")
    _pasang(monkeypatch, c)
    with pytest.raises(HTTPException) as e:
        asyncio.run(PP.post_payment(_Req(), PAY))
    assert e.value.status_code == 400 and e.value.detail == "Hanya pembayaran berstatus draf yang bisa diterbitkan."


def test_void_run_menutup_draf_pembayaran_sebelum_jurnal_pembalik(monkeypatch):
    c = _Conn()

    async def tak_ada_terbit(sql, *a):
        return []

    c.fetch = tak_ada_terbit
    _pasang(monkeypatch, c)
    try:
        asyncio.run(PR.void_payroll(_Req(), RUN, VoidPayrollRequest(reason="uji")))
    except Exception:
        pass  # sisa alur void (jurnal/periode) di luar lingkup tiruan ini; yang diuji = penutupan draf terjadi
    tutup = [(s, a) for s, a in c.log if s == " ".join(BG.SQL_TUTUP_DRAF.split())]
    assert tutup and tutup[0][1] == (T, RUN)


def test_sql_pagar_mengunci_tenant_run_jenis_status_dan_diri_sendiri():
    """TERBATAS: tiruan koneksi tak mengevaluasi SQL -> klausa pagar dikunci lewat teks SQL (bukan tes data PG nyata)."""
    import re
    q = re.sub(r"\s+", " ", BG.SQL_AKTIF_LAIN)
    for k in ("tenant_id = $1", "payroll_id = $2", "payment_type = $3", "status = ANY($4::text[])", "id <> $5::uuid"):
        assert k in q, k
    t = re.sub(r"\s+", " ", BG.SQL_TUTUP_DRAF)
    assert "tenant_id = $1" in t and "payroll_id = $2" in t and "status = 'draft'" in t and t.startswith("UPDATE payroll_payments SET status = 'voided'")

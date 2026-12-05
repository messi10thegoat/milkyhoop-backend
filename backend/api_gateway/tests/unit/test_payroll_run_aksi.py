"""Hapus run belum terbit + pratinjau jurnal terbit (flag gelap gaji_run_aksi_v1). Tiruan koneksi TIDAK mengevaluasi SQL."""
import asyncio
import inspect
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.middleware import permission_middleware as PM
from app.routers import payroll_runs as R
from app.services import payroll_run_aksi as RA

RUN = UUID("11111111-1111-1111-1111-111111111111")


class Conn:
    def __init__(self, status="draft", jurnal=None, jejak=False, flag=True):
        self.run = {"id": RUN, "status": status, "journal_id": jurnal, "payroll_number": "PAY-1"}
        self.jejak, self.flag, self.tulis, self.batal = jejak, flag, [], False

    async def fetchval(self, sql, *a):
        return self.flag if "tenant_features" in sql else self.jejak

    async def fetchrow(self, sql, *a):
        assert "tenant_id = $2" in sql and "FOR UPDATE" in sql
        return self.run

    async def execute(self, sql, *a):
        if sql.startswith("DELETE"):
            self.tulis.append((sql, a))

    def transaction(self):
        c = self

        class T:
            async def __aenter__(s):
                return c

            async def __aexit__(s, t, *a):
                c.batal = t is not None
                return False
        return T()


def _pasang(monkeypatch, conn, cakupan=True):
    class Pool:
        def acquire(self):
            class C:
                async def __aenter__(s):
                    return conn

                async def __aexit__(s, *a):
                    return False
            return C()

    async def pool():
        return Pool()

    async def dalam(*a):
        return cakupan

    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(R, "run_dalam_cakupan", dalam)
    return SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1", "user_id": "u1"}))


@pytest.mark.parametrize("status", RA.BOLEH_HAPUS)
def test_hapus_belum_terbit_anak_dulu_lalu_run(monkeypatch, status):
    c = Conn(status)
    assert asyncio.run(R.delete_payroll_run(_pasang(monkeypatch, c), RUN))["success"]
    assert len(c.tulis) == 6 and c.tulis[-1] == (RA.SQL_HAPUS, (RUN, "t1")) and "payroll_slip_lines" in c.tulis[0][0]


@pytest.mark.parametrize("kw,kode", [(dict(status="posted"), 409), (dict(status="approved"), 409), (dict(status="pending_approval"), 409), (dict(status="voided"), 409), (dict(jurnal="j"), 409),
                                     (dict(jejak=True), 409), (dict(flag=False), 404)])
def test_hapus_ditolak_tanpa_tulis(monkeypatch, kw, kode):
    c = Conn(**kw)
    with pytest.raises(HTTPException) as e:
        asyncio.run(R.delete_payroll_run(_pasang(monkeypatch, c), RUN))
    assert e.value.status_code == kode and c.tulis == []


def test_hapus_di_luar_cakupan_404(monkeypatch):
    c = Conn()
    with pytest.raises(HTTPException) as e:
        asyncio.run(R.delete_payroll_run(_pasang(monkeypatch, c, cakupan=False), RUN))
    assert e.value.status_code == 404 and c.tulis == []


def test_pratinjau_menangkap_hasil_dan_flag(monkeypatch):
    req = _pasang(monkeypatch, Conn())

    async def terbit(request, run_id):
        assert request.state.pratinjau_terbit is True
        raise RA.HasilPratinjau({"lines": []})

    monkeypatch.setattr(R, "post_payroll", terbit)
    assert asyncio.run(R.preview_post_payroll(req, RUN)) == {"success": True, "data": {"lines": []}}
    with pytest.raises(HTTPException) as e:
        asyncio.run(R.preview_post_payroll(_pasang(monkeypatch, Conn(flag=False)), RUN))
    assert e.value.status_code == 404


def test_kait_pratinjau_di_dalam_transaksi_sesudah_semua_tulisan():
    s = inspect.getsource(R.post_payroll)
    i = s.index("await RA.lempar_pratinjau(")
    assert i > s.index("INSERT INTO withholding_tax_records") > s.index("async with conn.transaction():")
    assert '\n            if getattr(request.state, "pratinjau_terbit", False):' in s  # 12 spasi = masih di blok transaksi
    assert i < s.index('return {"success": True, "message": "Diterbitkan"')


def test_susun_jurnal_seimbang():
    rows = [{"journal_number": "JV-PAY-1", "journal_date": date(2026, 9, 30), "account_code": "6-1", "akun": "Beban Gaji", "debit": D(100), "credit": D(0), "memo": None},
            {"journal_number": "JV-PAY-1", "journal_date": date(2026, 9, 30), "account_code": "2-1", "akun": "Hutang Gaji", "debit": D(0), "credit": D(100), "memo": None}]
    o = RA.susun_jurnal(rows)
    assert o["total_debit"] == o["total_credit"] == 100 and o["lines"][1]["credit_text"] == "100" and o["journal_date"] == "2026-09-30"


def test_izin_pratinjau_salinan_post_dan_hapus_memakai_pola_lama():
    s = open(PM.__file__).read()
    assert r'(r"^/api/payroll/[^/]+/post/preview$", ["POST"], "payroll", "P")' in s
    assert r'(r"^/api/payroll/[^/]+$", ["DELETE"], "payroll", "D")' in s

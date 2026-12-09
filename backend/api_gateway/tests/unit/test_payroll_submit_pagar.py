"""Ajukan persetujuan penggajian: run belum dihitung (tanpa slip / total NULL) -> 422 RUN_BELUM_DIHITUNG; sesudah dihitung lolos. Penjaga alur, bukan angka."""
import asyncio
import inspect
import types
from uuid import uuid4

import pytest

from app.routers import payroll_runs as PR
from app.services.galat_berkode import GalatBerkode


def test_kabel_pagar_sesudah_cek_draf_dan_sebelum_ubah_status():
    src = inspect.getsource(PR.submit_payroll)
    urut = ['run["status"] != "draft"', "_wajib_sudah_dihitung(", "THR.tolak_bila_basi(", "SET status = 'pending_approval'"]
    pos = [src.index(x) for x in urut]
    assert pos == sorted(pos)
    ap = inspect.getsource(PR.approve_payroll)
    pos = [ap.index(x) for x in ['!= "pending_approval"', "_wajib_sudah_dihitung(", "THR.tolak_bila_basi(", "SET status = 'approved'"]]
    assert pos == sorted(pos)                                                   # setujui JUGA dipagari
    q = PR.SQL_BELUM_DIHITUNG
    assert "payroll_slip_lines" in q and "total_net_salary IS NULL" in q and "tenant_id = $2" in q


class _C:
    def __init__(self, belum):
        self.belum = belum
        self.ubah = 0

    async def execute(self, sql, *a):
        if "UPDATE payroll_runs SET status" in sql:
            self.ubah += 1

    async def fetchrow(self, sql, *a):
        return {"id": uuid4(), "status": "draft"}

    async def fetchval(self, sql, *a):
        return self.belum


class _P:
    def __init__(self, c):
        self.c = c

    def acquire(self):
        c = self.c

        class _A:
            async def __aenter__(s):
                return c

            async def __aexit__(s, *e):
                return False
        return _A()


def _panggil(monkeypatch, belum):
    c = _C(belum)

    async def pool():
        return _P(c)

    async def cakupan(*a, **k):
        return True

    async def basi(*a, **k):
        return None
    monkeypatch.setattr(PR, "get_pool", pool)
    monkeypatch.setattr(PR, "run_dalam_cakupan", cakupan)
    import app.services.payroll_thr as THR
    monkeypatch.setattr(THR, "tolak_bila_basi", basi)
    req = types.SimpleNamespace(state=types.SimpleNamespace(user={"tenant_id": "t1", "user_id": str(uuid4())}))
    return c, asyncio.run(PR.submit_payroll(req, uuid4()))


def test_belum_dihitung_ditolak_dan_status_tak_berubah(monkeypatch):
    with pytest.raises(GalatBerkode) as e:
        _panggil(monkeypatch, True)
    assert (e.value.status_code, e.value.code) == (422, "RUN_BELUM_DIHITUNG")


def test_sudah_dihitung_lolos_dan_status_berubah(monkeypatch):
    c, r = _panggil(monkeypatch, False)
    assert r["success"] is True and c.ubah == 1


def test_setujui_run_kosong_ditolak(monkeypatch):
    c = _C(True)

    async def pool():
        return _P(c)

    async def cakupan(*a, **k):
        return True
    monkeypatch.setattr(PR, "get_pool", pool)
    monkeypatch.setattr(PR, "run_dalam_cakupan", cakupan)

    async def fr(sql, *a):
        return {"id": uuid4(), "status": "pending_approval"}
    c.fetchrow = fr
    req = types.SimpleNamespace(state=types.SimpleNamespace(user={"tenant_id": "t1", "user_id": str(uuid4())}))
    with pytest.raises(GalatBerkode) as e:
        asyncio.run(PR.approve_payroll(req, uuid4()))
    assert e.value.code == "RUN_BELUM_DIHITUNG" and c.ubah == 0

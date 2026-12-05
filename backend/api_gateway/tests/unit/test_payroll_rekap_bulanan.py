"""Rekap bulanan = SEMUA run terbit (dulu LIMIT 1) + rincian per komponen (flag gaji_rincian_v1). Tiruan koneksi TIDAK mengevaluasi SQL."""
import asyncio
import pathlib
from decimal import Decimal as D
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.routers import payroll_config as R
from app.services import pay_group_access as PG
from app.services import payroll_rekap_bulanan as RB

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _k(i, nama, jenis, komp, jumlah, urut=1):
    return {"employee_id": f"e{i}", "name": nama, "employee_code": f"K{i}", "component_type": jenis, "component_name": komp, "urut": urut, "jumlah": D(jumlah)}


BARIS = [_k(1, "Ani", "deduction", "BPJS JHT", "200000", 5), _k(1, "Ani", "earning", "Gaji Pokok", "5000000"),
         _k(1, "Ani", "employer_cost", "JHT Perusahaan", "370000", 9), _k(2, "Budi", "earning", "Gaji Pokok", "3000000"),
         _k(2, "Budi", "earning", "Lembur", "250000", 2)]


def test_rincian_kolom_urut_dan_total_koheren():
    out = RB.susun_rincian(BARIS, 2026, 9)
    assert [(k["jenis"], k["nama"]) for k in out["kolom"]] == [("earning", "Gaji Pokok"), ("earning", "Lembur"), ("deduction", "BPJS JHT"), ("employer_cost", "JHT Perusahaan")]
    a, b = out["karyawan"]
    assert (a["pendapatan"], a["potongan"], a["bersih"], a["iuran_perusahaan"]) == (5000000, 200000, 4800000, 370000)
    assert b["nilai"] == {"k0": 3000000, "k1": 250000, "k2": 0, "k3": 0} and b["nilai_text"]["k1"] == "250.000"
    t = out["total"]
    assert t["bersih"] == 8050000 == a["bersih"] + b["bersih"] and t["nilai"]["k0"] == 8000000 and out["jumlah_karyawan"] == 2


def test_tabel_ekspor_lebar_sama_dan_baris_total():
    kolom, baris, _ = RB.tabel_rincian(RB.susun_rincian(BARIS, 2026, 9))
    assert all(len(x) == len(kolom) for x in baris) and baris[-1][0] == "Total" and len(baris) == 3
    assert "JHT Perusahaan (perusahaan)" in kolom
    k2, b2, _ = RB.tabel_rincian(RB.susun_rincian([], 2026, 1))
    assert b2 == []


def test_sql_semua_run_terbit_tanpa_limit_dan_tenant():
    assert "status = 'posted'" in RB.SQL_RUN and "LIMIT" not in RB.SQL_RUN and "tenant_id = $1" in RB.SQL_RUN
    for q in (RB.SQL_KARYAWAN, RB.SQL_TOTAL, RB.SQL_KOMPONEN):
        assert "psl.tenant_id = $1" in q and "e.tenant_id = $1" in q and "psl.payroll_id = ANY($2::uuid[])" in q and "{saring}" in q


class Conn:
    def __init__(self, runs, flag=True):
        self.runs, self.flag, self.q = runs, flag, []

    async def fetchval(self, sql, *a):
        return self.flag

    async def fetch(self, sql, *a):
        self.q.append((sql, a))
        if "FROM payroll_runs" in sql:
            return self.runs
        return BARIS if "component_name" in sql else []

    async def fetchrow(self, sql, *a):
        self.q.append((sql, a))
        return {"total_gross": D(10), "total_deductions": D(1), "total_pph21": D(0), "total_employer_cost": D(0), "jumlah_karyawan": 2}


def _pasang(monkeypatch, conn, cakupan=(True, None)):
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

    async def acc(*a):
        return cakupan

    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(PG, "accessible_pay_group_filter", acc)
    return SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1", "user_id": "u1"}))


RUN1 = {"id": "r1", "payroll_number": "PAY-1", "employee_count": 7}
RUN2 = {"id": "r2", "payroll_number": "PAY-2", "employee_count": 3}


def test_rekap_dua_run_digabung(monkeypatch):
    c = Conn([RUN1, RUN2])
    d = asyncio.run(R.monthly_recap(_pasang(monkeypatch, c), 2026, 9))["data"]
    assert d["payroll_numbers"] == ["PAY-1", "PAY-2"] and d["payroll_number"] == "PAY-1, PAY-2" and d["employee_count"] == 2
    assert "jumlah_karyawan" not in d["totals"] and all(a == ("t1", ["r1", "r2"]) for s, a in c.q[1:])


def test_rekap_satu_run_angka_lama_dan_cakupan_grup(monkeypatch):
    c = Conn([RUN1])
    d = asyncio.run(R.monthly_recap(_pasang(monkeypatch, c, (False, ["g1"])), 2026, 9))["data"]
    assert d["payroll_number"] == "PAY-1" and d["employee_count"] == 7
    for s, a in c.q[1:]:
        assert "e.pay_group_id = ANY($3::uuid[])" in s and a == ("t1", ["r1"], ["g1"])


def test_rekap_tanpa_run(monkeypatch):
    assert asyncio.run(R.monthly_recap(_pasang(monkeypatch, Conn([])), 2026, 9))["data"] is None


def test_rincian_flag_mati_404_dan_nyala(monkeypatch):
    with pytest.raises(HTTPException) as e:
        asyncio.run(R.rincian_bulanan(_pasang(monkeypatch, Conn([RUN1], flag=False)), 2026, 9))
    assert e.value.status_code == 404
    d = asyncio.run(R.rincian_bulanan(_pasang(monkeypatch, Conn([RUN1])), 2026, 9))["data"]
    assert d["payroll_numbers"] == ["PAY-1"] and d["jumlah_karyawan"] == 2
    res = asyncio.run(R.rincian_bulanan_export(_pasang(monkeypatch, Conn([RUN1])), 2026, 9, "csv"))
    assert b"Gaji Pokok" in res.body and res.headers["x-ekspor-jumlah"] == "3"


def test_izin_salinan_monthly_recap():
    m = (APP / "middleware/permission_middleware.py").read_text()
    for rute in ("rincian\\-bulanan", "rincian\\-bulanan/export"):
        assert f'(r"^/api/payroll\\-config/reports/{rute}$", ["GET"], "payroll", "R")' in m


@pytest.mark.parametrize("rute", ["layar", "ekspor"])
def test_rincian_dan_ekspor_disaring_grup_gaji(monkeypatch, rute):
    c = Conn([RUN1])
    req = _pasang(monkeypatch, c, (False, ["g1"]))
    asyncio.run(R.rincian_bulanan(req, 2026, 9) if rute == "layar" else R.rincian_bulanan_export(req, 2026, 9, "csv"))
    sql, a = c.q[-1]
    assert "component_name" in sql and "e.pay_group_id = ANY($3::uuid[])" in sql and a == ("t1", ["r1"], ["g1"])

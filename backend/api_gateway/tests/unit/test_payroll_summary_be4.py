"""GET /api/payroll -> summary.total_net_salary ("Total gaji bersih"). Tanpa pg_dump: koneksi tiruan dengan baris SINTETIS; Σ dievaluasi dari SQL+param
yang dikirim router (klausa filter yang hilang = Σ berubah = merah). Aturan pemilik 13 Nov: Σ ikut filter daftar, BATAL tak ikut, DRAF ikut, Decimal."""
import asyncio
import re
from datetime import date
from decimal import Decimal as D

import pytest

from app.routers import payroll_runs as PR

T = "t1"
SINT = [  # (tenant, status, net, tahun) -- sintetis
    ("t1", "draft", D("1000.00"), 2031), ("t1", "posted", D("2000.50"), 2031), ("t1", "voided", D("99999.00"), 2031),
    ("t1", "posted", D("500.25"), 2032), ("t2", "posted", D("7777.00"), 2031),
]


class _Konn:
    def __init__(self, rows=SINT):
        self.rows, self.sql = rows, []

    async def execute(self, *a):
        pass

    def _cocok(self, sql, p):
        # dasar: hanya baris yang lolos klausa SQL yang benar-benar ada di kueri router
        out = [r for r in self.rows if r[0] == p[0]]
        i = sql.find("status = $")
        if i >= 0:
            out = [r for r in out if r[1] == p[int(re.match(r"\d+", sql[i + 10:]).group()) - 1]]
        m = re.search(r"EXTRACT\(YEAR FROM period_start\) = \$(\d+)", sql)
        if m:
            out = [r for r in out if r[3] == p[int(m.group(1)) - 1]]
        if "status <> 'voided'" in sql:
            out = [r for r in out if r[1] != "voided"]
        return out

    async def fetchval(self, sql, *p):
        self.sql.append(sql)
        if "SUM(total_net_salary)" in sql:
            return sum((r[2] for r in self._cocok(sql, p)), D("0"))
        return len(self._cocok(sql, p))

    async def fetch(self, sql, *p):
        self.sql.append(sql)
        return []


class _Acq:
    def __init__(self, c): self.c = c
    async def __aenter__(self): return self.c
    async def __aexit__(self, *a): return False


class _Pool:
    def __init__(self, c): self.c = c
    def acquire(self): return _Acq(self.c)


def _panggil(monkeypatch, status=None, year=None, peran="OWNER", ids=None, tenant=T):
    c = _Konn()

    async def pool(): return _Pool(c)

    async def pg(conn, ctx): return (peran, ids if ids is not None else [])

    async def sb(conn, tid, pasangan): return {}

    monkeypatch.setattr(PR, "get_pool", pool)
    monkeypatch.setattr(PR, "_pg_filter", pg)
    monkeypatch.setattr(PR, "peta_status_bayar", sb)
    monkeypatch.setattr(PR, "get_user_context", lambda req: {"tenant_id": tenant, "user_id": "u"})
    r = asyncio.run(PR.list_payroll_runs(object(), status=status, year=year, page=1, page_size=50))
    return r, c


def _sum(r):
    return D(r["summary"]["total_net_salary"])


def test_batal_tak_ikut_draf_ikut(monkeypatch):
    r, _ = _panggil(monkeypatch, year=2031)
    assert _sum(r) == D("3000.50")


def test_filter_daftar_sama_menentukan_sigma(monkeypatch):
    assert _sum(_panggil(monkeypatch, status="posted", year=2031)[0]) == D("2000.50")
    assert _sum(_panggil(monkeypatch, status="draft", year=2031)[0]) == D("1000.00")
    assert _sum(_panggil(monkeypatch, year=2032)[0]) == D("500.25")


def test_status_voided_tetap_nol(monkeypatch):
    assert _sum(_panggil(monkeypatch, status="voided", year=2031)[0]) == 0


def test_decimal_string_bukan_float_dan_label_server(monkeypatch):
    r, _ = _panggil(monkeypatch, year=2031)
    assert isinstance(r["summary"]["total_net_salary"], str) and r["summary"]["total_net_salary"] == "3000.50"
    assert r["summary"]["label"] == "Total gaji bersih"


def test_daftar_kosong_nol_dan_tenant_lain_terisolasi(monkeypatch):
    r, _ = _panggil(monkeypatch, year=2040)
    assert r["summary"]["total_net_salary"] == "0" and r["data"] == []
    assert _sum(_panggil(monkeypatch, year=2031, tenant="t3")[0]) == 0
    assert _sum(_panggil(monkeypatch, year=2031, tenant="t2")[0]) == D("7777.00")


def test_non_owner_tanpa_pay_group_nol_tanpa_kueri(monkeypatch):
    r, c = _panggil(monkeypatch, year=2031, peran="ACCOUNTANT", ids=[])
    assert r["summary"]["total_net_salary"] == "0" and r["data"] == [] and c.sql == []


def test_sum_tidak_dibatasi_halaman():
    import inspect
    s = inspect.getsource(PR.list_payroll_runs)
    i = s.index("SUM(total_net_salary)")
    assert "LIMIT" not in s[i - 200:i + 200]

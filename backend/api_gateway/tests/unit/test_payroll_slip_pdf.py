"""Slip gaji PDF (flag gelap gaji_slip_pdf_v1). Tiruan koneksi TIDAK mengevaluasi SQL."""
import asyncio
import re
from datetime import date
from decimal import Decimal as D
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException

from app.middleware import permission_middleware as PM
from app.routers import payroll_runs as R
from app.services import slip_gaji as SG
from app.services.pdf_service import get_pdf_service

RUN = UUID("11111111-1111-1111-1111-111111111111")
E1, E2 = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"


def _baris(eid, nama, tipe, jumlah, komponen="Gaji Pokok", **o):
    return {"employee_id": eid, "employee_name": nama, "employee_code": "E1", "position": "Staf", "department": None, "npwp": None,
            "nik": None, "component_name": komponen, "component_category": "x", "component_type": tipe, "amount": D(jumlah),
            "quantity": None, "rate": None, "job_reference": None, "work_order_id": None, "calculation_method": None, **o}


BARIS = [_baris(E1, "Ani", "earning", "5000000"), _baris(E1, "Ani", "deduction", "200000", "BPJS JHT"),
         _baris(E1, "Ani", "employer_cost", "370000", "JHT Perusahaan"), _baris(E2, "Budi", "earning", "3000000")]
KEPALA = {"payroll_number": "PAY-2026-09-001", "period_start": date(2026, 9, 1), "period_end": date(2026, 9, 30),
          "payment_date": date(2026, 9, 30), "status": "posted", "voided_at": None, "void_reason": None}
KOP = {"name": "UJI Usaha", "address": None, "phone": None, "npwp": None, "logo_data": None}


def test_susun_bersih_tanpa_iuran_perusahaan():
    a, b = SG.susun_slip(BARIS)
    assert (a["gross"], a["total_deductions"], a["net"]) == (5000000, 200000, 4800000) and len(a["employer_costs"]) == 1
    assert b["net"] == 3000000


@pytest.mark.parametrize("status,draf,batal", [("posted", False, False), ("calculated", True, False), ("voided", False, True)])
def test_html_satu_halaman_per_karyawan_dan_stempel(status, draf, batal):
    r = get_pdf_service().render_slip_gaji({**KEPALA, "status": status}, SG.susun_slip(BARIS), KOP)
    assert r.html.count('class="doc slip"') == 2
    assert "4.800.000" in r.html and "JHT Perusahaan" in r.html and "UJI Usaha" in r.html
    assert ("Penggajian belum diterbitkan" in r.html) is draf
    assert ("DIBATALKAN" in re.sub(r"<!--.*?-->", "", r.html)) is batal


class Conn:
    def __init__(self, flag=True, ada=True, baris=BARIS):
        self.flag, self.ada, self.baris, self.sql = flag, ada, baris, []

    async def fetchval(self, sql, *a):
        if "tenant_features" in sql:
            assert a == ("t1", "gaji_slip_pdf_v1")
            return self.flag
        return 1 if self.ada else None

    async def fetch(self, sql, *a):
        self.sql.append((sql, a))
        return self.baris

    async def fetchrow(self, sql, *a):
        assert "tenant_id = $2" in sql and a[1] == "t1"
        return KEPALA


def _panggil(monkeypatch, conn, peran=("OWNER", []), **kw):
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

    async def pg(c, ctx):
        return peran

    async def kop(c, tid):
        return KOP

    html = []
    asli = get_pdf_service()
    monkeypatch.setattr(R, "get_pool", pool)
    monkeypatch.setattr(R, "_pg_filter", pg)
    monkeypatch.setattr(R, "muat_kop", kop)
    monkeypatch.setattr(R, "get_pdf_service", lambda: SimpleNamespace(
        render_slip_gaji=asli.render_slip_gaji, tulis_pdf=lambda r: html.append(r.html) or b"%PDF-uji"))
    req = SimpleNamespace(state=SimpleNamespace(user={"tenant_id": "t1", "user_id": "u1"}))
    return asyncio.run(R.get_slips_pdf(req, RUN, **kw)), html


def _status(monkeypatch, conn, **kw):
    with pytest.raises(HTTPException) as e:
        _panggil(monkeypatch, conn, **kw)
    return e.value.status_code


def test_rute_semua_dan_satu_karyawan(monkeypatch):
    res, html = _panggil(monkeypatch, Conn(), employee_id=None)
    assert res.media_type == "application/pdf" and res.body == b"%PDF-uji" and html[0].count('class="doc slip"') == 2
    res, html = _panggil(monkeypatch, Conn(), employee_id=UUID(E2))
    assert html[0].count('class="doc slip"') == 1 and "Budi" in html[0] and "Ani" not in html[0]
    assert "Budi" in res.headers["content-disposition"]


def test_flag_mati_run_asing_karyawan_asing_dan_tanpa_baris_404(monkeypatch):
    assert _status(monkeypatch, Conn(flag=False), employee_id=None) == 404
    assert _status(monkeypatch, Conn(ada=None), employee_id=None) == 404
    assert _status(monkeypatch, Conn(), employee_id=RUN) == 404
    assert _status(monkeypatch, Conn(baris=[]), employee_id=None) == 404


def test_cakupan_grup_gaji(monkeypatch):
    c = Conn()
    assert _status(monkeypatch, c, peran=("VIEWER", []), employee_id=None) == 404 and c.sql == []
    c = Conn()
    _panggil(monkeypatch, c, peran=("STAFF", ["g1"]), employee_id=None)
    sql, a = c.sql[0]
    assert "e.pay_group_id = ANY($2::uuid[])" in sql and a == (RUN, ["g1"], "t1")


def test_izin_sama_dengan_slips():
    teks = open(PM.__file__).read()
    assert r'(r"^/api/payroll/[^/]+/slips/pdf$", ["GET"], "payroll", "R")' in teks

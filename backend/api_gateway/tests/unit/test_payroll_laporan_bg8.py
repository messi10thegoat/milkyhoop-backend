"""BG-8 Laporan Penggajian (read-only). Tiruan koneksi TIDAK mengevaluasi SQL: kebenaran SQL dikunci tes teks + uji nyata PG (scripts/ops/uji-nyata-gaji-bg8.py)."""
import pathlib
import re
from datetime import date
from decimal import Decimal as D

from app.services import payroll_laporan_tahunan as LT

APP = pathlib.Path(__file__).resolve().parents[2] / "app"


def _r(i, nama, **o):
    return {"employee_id": f"00000000-0000-0000-0000-00000000000{i}", "name": nama, "employee_code": f"E{i}", "jumlah_run": 12,
            "pendapatan": D("120000000.00"), "potongan": D("9000000.00"), "pph21": D("3000000"), "bpjs_karyawan": D("4800000"),
            "bpjs_perusahaan": D("8000000"), "pph21_perusahaan": D("0"), **o}


def test_rekap_bersih_total_dan_text():
    out = LT.susun_rekap([_r(1, "Ani"), _r(2, "Budi", pendapatan=D("60000000"), potongan=D("1000000"))], 2026)
    a, b = out["karyawan"]
    assert a["bersih"] == 111_000_000 and a["bersih_text"] == "111.000.000" and a["pendapatan_text"] == "120.000.000"
    assert b["bersih"] == 59_000_000
    t = out["total"]
    assert (t["pendapatan"], t["potongan"], t["bersih"]) == (180_000_000, 10_000_000, 170_000_000) and t["bersih_text"] == "170.000.000"
    assert out["tahun"] == 2026 and out["jumlah_karyawan"] == 2
    assert sum(k["bersih"] for k in out["karyawan"]) == t["bersih"]          # koherensi: Σ baris = total


def test_rekap_kosong_total_nol():
    out = LT.susun_rekap([], 2031)
    assert out["karyawan"] == [] and out["total"]["bersih"] == 0 and out["total"]["bersih_text"] == "0"


def test_pembayaran_total_dari_filter_bukan_halaman():
    row = {"id": "p1", "payment_date": date(2026, 9, 30), "payment_type": "salary", "amount": D("5000000"), "reference_number": None, "notes": None,
           "payroll_id": "r1", "payroll_number": "PAY-2026-09-001", "period_start": date(2026, 9, 1), "period_end": date(2026, 9, 30), "bank_nama": "BCA"}
    out = LT.susun_pembayaran([row], jumlah=40, total=D("200000000"), limit=1, offset=0)
    assert out["jumlah"] == 40 and out["total"] == 200_000_000 and out["total_text"] == "200.000.000"
    assert out["data"][0]["amount_text"] == "5.000.000" and out["data"][0]["payment_date"] == "2026-09-30" and len(out["data"]) == 1


def test_sql_rekap_hanya_run_terbit_tahun_tenant_dan_bpjs_pph():
    s = re.sub(r"\s+", " ", LT.SQL_REKAP)
    assert "pr.status = 'posted'" in s and "EXTRACT(YEAR FROM pr.period_start) = $2" in s
    assert "pr.tenant_id = $1" in s and "e.tenant_id = $1" in s and "psl.tenant_id = $1" in s
    assert "component_category = 'pph21'" in s and "component_type = 'deduction' AND psl.component_category LIKE 'bpjs\\_%'" in s and "component_type = 'employer_cost' AND psl.component_category LIKE 'bpjs\\_%'" in s
    assert "pph21_employer" in s and "{saring}" in LT.SQL_REKAP and "e.pay_group_id = ANY($3::uuid[])" in LT.SARING_GRUP


def test_sql_pembayaran_hanya_terbit_tenant_dan_saring_run_gagal_tertutup():
    s = re.sub(r"\s+", " ", LT.SQL_PEMBAYARAN)
    assert "pp.status = 'posted'" in s and "pp.tenant_id = $1" in s and "LIMIT $4 OFFSET $5" in s and "ba.tenant_id = pp.tenant_id" in s
    g = re.sub(r"\s+", " ", LT.SARING_RUN)
    assert "EXISTS (SELECT 1 FROM payroll_run_employees x WHERE x.payroll_id = pp.payroll_id)" in g          # run kosong = tidak
    assert "ee.pay_group_id IS NULL" in g and "NOT (ee.pay_group_id = ANY($6::uuid[]))" in g
    t = re.sub(r"\s+", " ", LT.SQL_PEMBAYARAN_TOTAL)
    assert "pp.status = 'posted'" in t and "pp.tenant_id = $1" in t and "{saring}" in LT.SQL_PEMBAYARAN_TOTAL


def test_kabel_rute_pagar_dan_izin():
    r = (APP / "routers" / "payroll_config.py").read_text()
    assert '@router.get("/reports/rekap-tahunan")' in r and '@router.get("/reports/pembayaran-gaji")' in r
    assert "await employee_in_scope(conn, ctx[\"tenant_id\"], ctx[\"user_id\"], employee_id)" in r and "accessible_pay_group_filter" in r
    assert r.index("employee_in_scope(conn") < r.index("conn.fetch(LT.SQL_REKAP")                       # pagar by-id SEBELUM kueri data
    assert 'LT.SARING_RUN.replace("$6", "$4")' in r                                                        # total memakai grup yang sama dengan daftar
    m = (APP / "middleware" / "permission_middleware.py").read_text()
    for rute in ("rekap\\-tahunan", "pembayaran\\-gaji"):
        assert f'(r"^/api/payroll\\-config/reports/{rute}$", ["GET"], "payroll", "R")' in m                 # salinan izin monthly-recap (butir 6)

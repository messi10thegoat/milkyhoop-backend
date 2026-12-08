"""Salin gaji periode lalu: izin = buat run; tak menghitung/menjurnal; work_order borongan tak ikut; cakupan grup gaji dipakai."""
import inspect
import uuid

from app.middleware.permission_middleware import izin_untuk_jalur
from app.routers import payroll_runs as PR


def test_izin_sama_dengan_buat_run():
    assert izin_untuk_jalur(f"/api/payroll/{uuid.uuid4()}/salin", "POST") == izin_untuk_jalur("/api/payroll", "POST") == ("payroll", "C")


def test_salin_tak_menjurnal_tak_menyalin_work_order_dan_bercakupan():
    s = inspect.getsource(PR.salin_payroll_run)
    assert "journal" not in s and "work_order_id" not in s and "payroll_slip_lines" not in s
    assert "_pg_filter(" in s and "e.pay_group_id = ANY($3::uuid[])" in s
    assert s.count("tenant_id = $1") >= 3


def test_flag_gelap_diperiksa_sebelum_membaca_run():
    s = inspect.getsource(PR.salin_payroll_run)
    assert PR.FLAG_SALIN == "gaji_salin_periode_v1" and s.index("SALIN_GAJI_NONAKTIF") < s.index("FROM payroll_runs")

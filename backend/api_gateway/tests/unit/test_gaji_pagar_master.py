"""Pagar masukan master gaji: UBAH karyawan menolak nilai di luar CHECK DB; komponen gaji tenant lain ditolak sebelum menulis."""
import inspect

import pytest
from pydantic import ValidationError

from app.routers import employees as R
from app.schemas.employees import UpdateEmployeeRequest as U


@pytest.mark.parametrize("medan,salah,sah", [("ptkp_status", "TK9", "KI3"), ("tax_method", "netto", "nett"), ("employee_type", "magang", "tidak_tetap"),
                                             ("jkk_risk_level", 6, 5), ("ptkp_status", "", "TK0")])
def test_ubah_karyawan_berpola(medan, salah, sah):
    with pytest.raises(ValidationError):
        U(**{medan: salah})
    assert getattr(U(**{medan: sah}), medan) == sah
    assert getattr(U(), medan) is None


def test_komponen_dicek_tenant_sebelum_menulis():
    s = inspect.getsource(R.set_salary_config)
    assert s.index("FROM salary_components WHERE tenant_id = $1") < s.index("KOMPONEN_TIDAK_DITEMUKAN") < s.index("INSERT INTO employee_salary_config")

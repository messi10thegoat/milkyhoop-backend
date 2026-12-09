"""Idempotensi gaji (opsional): kunci dibaca di dalam transaksi SEBELUM tulisan; jawaban disimpan di transaksi yang sama; tanpa kunci = jalur lama."""
import inspect

import pytest

from app.routers import payroll_payments as PP
from app.routers import payroll_runs as PR


@pytest.mark.parametrize("fn,prefix,sesudah", [(PR.create_payroll_run, "PAYROLL_RUN_CREATE", "_tulis_run_draf("),
                                               (PP.create_payment, "PAYROLL_PAYMENT_CREATE", "INSERT INTO payroll_payments"),
                                               (PP.post_payment, "PAYROLL_PAYMENT_POST", "INSERT INTO journal_entries")])
def test_urutan_kunci_tulis_simpan(fn, prefix, sesudah):
    s = inspect.getsource(fn)
    mulai, tulis, simpan = s.index("idem_buat.mulai_aksi("), s.index(sesudah), s.index("idem_buat.simpan(")
    assert s.index("async with conn.transaction():") < mulai < tulis < simpan
    assert s.count(f'"{prefix}"') == 2 and "if lama is not None:" in s and "if kp:" in s

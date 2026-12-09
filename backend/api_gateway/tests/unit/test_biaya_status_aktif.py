"""GET /api/expenses?status=aktif = semua kecuali void (daftar seragam 'Sembunyikan Dibatalkan'); aditif."""
import inspect

from app.routers import expenses as E


def test_status_aktif_diterima_dan_menyaring_bukan_void():
    src = inspect.getsource(E.list_expenses)
    assert '"aktif"' in src and "status <> 'void'" in src
    # status lain tetap sama: kesamaan $n, dan 'aktif' tidak menambah parameter
    assert src.index("status <> 'void'") < src.index('conditions.append(f"status = ${param_idx}")')

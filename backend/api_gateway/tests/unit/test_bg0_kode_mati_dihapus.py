"""BG-0 (4 Des 2026): kode mati dihapus — routers/payroll.py (1965 baris, tak pernah dipasang: main.py memasang payroll_runs) dan handler bayangan
GET /employees di expense_extended (tak terjangkau: employees.router terpasang lebih dulu di /api/employees). Pagar agar tak muncul lagi."""
import re
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "app"


def test_payroll_py_mati_tak_ada_lagi_dan_main_memasang_payroll_runs():
    assert not (APP / "routers" / "payroll.py").exists()
    main = (APP / "main.py").read_text()
    assert "from .routers import payroll_runs as payroll" in main and 'app.include_router(payroll.router, prefix="/api/payroll"' in main


def test_handler_employees_bayangan_tak_ada_di_expense_extended_dan_router_asli_lebih_dulu():
    src = (APP / "routers" / "expense_extended.py").read_text()
    assert not re.search(r'@router\.\w+\("/employees', src) and "async def list_employees" not in src
    main = (APP / "main.py").read_text()
    assert main.index("app.include_router(employees.router, prefix=\"/api/employees\"") < main.index("app.include_router(expense_extended.router")
    assert re.search(r'@router\.get\(""\)', (APP / "routers" / "employees.py").read_text())

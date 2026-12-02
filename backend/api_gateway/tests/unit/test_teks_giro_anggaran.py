"""Teks tampil aditif Giro (amount_text) + Anggaran vs Realisasi (*_text). Angka mentah tak berubah."""
import pathlib

import pytest

from app.schemas.budgets import BudgetVsActualItem
from app.schemas.cheques import ChequeItem
from app.services.teks_giro_anggaran import persen_text, uang_text

ROOT = pathlib.Path(__file__).resolve().parents[2] / "app/routers"


@pytest.mark.parametrize("x,h", [(1250000, "1.250.000"), ("500.5", "500,50"), (0, "0"), (-5000, "(5.000)"), (None, None)])
def test_uang_text(x, h):
    assert uang_text(x) == h


@pytest.mark.parametrize("x,h", [(0, "0%"), (85.5, "85,5%"), (100, "100%"), (-12.34, "-12,34%")])
def test_persen_text(x, h):
    assert persen_text(x) == h


def test_skema_aditif_default_none():
    c = ChequeItem(id="1", cheque_number="G1", cheque_date="2026-12-01", cheque_type="issued", amount=500.5, status="pending")
    assert c.amount == 500.5 and c.amount_text is None
    b = BudgetVsActualItem(account_id="00000000-0000-0000-0000-000000000001", account_code="5", account_name="x", account_type="EXPENSE",
                           budget_amount=10, actual_amount=4, variance=6, percentage_used=40.0)
    assert b.variance == 6 and b.variance_text is None and b.percentage_used_text is None


def test_router_mengisi_teks():
    c = (ROOT / "cheques.py").read_text()
    assert '"amount_text": uang_text(row["amount"])' in c
    b = (ROOT / "budgets.py").read_text()
    for k in ("budget_amount_text=", "actual_amount_text=", "variance_text=", "percentage_used_text=", "total_budget_text=", "total_actual_text=", "total_variance_text="):
        assert k in b

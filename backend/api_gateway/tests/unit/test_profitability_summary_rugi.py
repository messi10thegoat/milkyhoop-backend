"""Tiket KEPALA FE 1 Des: summary.is_loss_making (aditif) pada profitability/items."""
import asyncio
from decimal import Decimal

from app.services import profitability_query as PQ


class _Conn:
    def __init__(self, laba):
        self.laba = laba

    async def fetch(self, *a, **k):
        return []

    async def fetchrow(self, sql, *a):
        if "AS total_gross_profit" in sql:
            z = Decimal(0)
            return {"total_revenue_gross": z, "total_discount": z, "total_revenue_with_tax": z, "total_cogs": z,
                    "total_gross_profit": self.laba, "overall_margin_pct": None, "total_qty_sold": z,
                    "unique_items": 0, "unique_invoices": 0, "total_retur": z}
        return {"total": 0}


def _run(laba):
    fn = [getattr(PQ, n) for n in dir(PQ) if n.startswith("get_") and "item" in n][0]
    return asyncio.run(fn(_Conn(laba), "t", None, None))[1]


def test_rugi_true_untung_false_nol_false():
    assert _run(Decimal("-5")) ["is_loss_making"] is True
    assert _run(Decimal("5"))["is_loss_making"] is False
    assert _run(Decimal("0"))["is_loss_making"] is False

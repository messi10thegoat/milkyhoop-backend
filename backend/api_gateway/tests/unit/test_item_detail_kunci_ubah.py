"""GET /api/items/{id}: kunci prefill form Ubah (aditif): sales_tax_id, purchase_tax_id, inventory_account, cogs_account (+ yang sudah ada)."""
import inspect

from app.routers import items as IT


def test_kunci_detail_untuk_prefill_ada():
    src = inspect.getsource(IT.get_item)
    for k in ("sales_tax_id", "purchase_tax_id", "inventory_account", "cogs_account", "inventory_account_id", "cogs_account_id", "sales_account_id", "purchase_account_id",
              "sales_account", "purchase_account", "for_sales", "for_purchases", "track_serial", "barcode", "merek", "deskripsi", "sales_tax", "purchase_tax"):
        assert f'"{k}":' in src, k
    assert '"brand":' not in src                        # kunci merek = `merek`

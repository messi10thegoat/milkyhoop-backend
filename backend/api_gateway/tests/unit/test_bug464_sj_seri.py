"""BUG-464: detail Pengiriman (SJ) membawa nomor seri per baris (kartu stok INVOICE_FULFILLMENT transaksi yang sama)."""
import pathlib

SRC = (pathlib.Path(__file__).parents[2] / "app" / "routers" / "deliveries.py").read_text()


def test_detail_membawa_serials():
    assert "il.source_type = 'INVOICE_FULFILLMENT' AND il.source_id = $2 AND il.created_at = $3" in SRC
    assert "ils.arah = 'keluar'" in SRC and "il.tenant_id = $1" in SRC
    assert "_SG.untuk_tampil(seri_per_barang.pop(" in SRC

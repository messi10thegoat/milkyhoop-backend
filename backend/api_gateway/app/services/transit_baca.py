"""Celah 8: medan aditif `dalam_perjalanan` (saldo gudang sistem Transit) di laporan nilai/mutasi persediaan dan kartu stok barang.
BACA saja, sumber sama dengan laporan masing-masing (ledger gudang is_system; nilai = rumus laporan itu, bukan aturan baru).
None bila tak ada saldo Transit (qty dan nilai nol)."""
from decimal import ROUND_HALF_UP, Decimal
from typing import Optional

from . import teks_galat as tg
from . import teks_laporan_persediaan as TLP

JOIN_TRANSIT = "JOIN warehouses w ON w.id = il.warehouse_id AND w.tenant_id = il.tenant_id AND w.is_system"
_Q = "(COALESCE(il.quantity_in, 0) - COALESCE(il.quantity_out, 0))"

# laporan mutasi: nilai = Σ total_cost bertanda (basis laporan itu)
SQL_MUTASI = ("SELECT COALESCE(SUM(x.q), 0) AS qty, COALESCE(SUM(x.n), 0) AS nilai, COUNT(*) FILTER (WHERE x.q <> 0) AS barang FROM ("
              f"SELECT il.product_id, SUM({_Q}) AS q, SUM(CASE WHEN COALESCE(il.quantity_out, 0) > 0 THEN -il.total_cost ELSE il.total_cost END) AS n "
              f"FROM inventory_ledger il {JOIN_TRANSIT} WHERE il.tenant_id = $1 AND il.movement_date <= $2 GROUP BY il.product_id) x")
# laporan nilai: qty per barang (nilai = qty × HPP-akhir laporan itu)
SQL_NILAI = (f"SELECT il.product_id, COALESCE(SUM({_Q}), 0) AS qty FROM inventory_ledger il {JOIN_TRANSIT} "
             "WHERE il.tenant_id = $1 AND il.movement_date <= $2 GROUP BY il.product_id")
# kartu stok satu barang: qty Transit sampai tanggal + HPP-akhir barang itu sampai tanggal
SQL_KARTU_QTY = (f"SELECT COALESCE(SUM({_Q}), 0) FROM inventory_ledger il {JOIN_TRANSIT} "
                 "WHERE il.tenant_id = $1 AND il.product_id = $2 AND il.movement_date <= $3")
SQL_KARTU_HPP = ("SELECT il.average_cost FROM inventory_ledger il WHERE il.tenant_id = $1 AND il.product_id = $2 AND il.movement_date <= $3 "
                 "ORDER BY il.created_at DESC, il.id DESC LIMIT 1")


def _rp(n: int) -> str:
    return "Rp " + f"{n:,}".replace(",", ".")


def bentuk(qty, nilai, presisi: int, barang=None, dasar: str = "total", uraian=None) -> Optional[dict]:
    """Medan aditif lama (qty/qty_text/nilai/nilai_text) utuh; TAMBAH jumlah_barang + nilai_bulat(_text) (rupiah bulat HALF_UP, sama dgn daftar Gudang)
    dan `teks` = kalimat lengkap utk FE tampil apa adanya. Transit SUDAH termasuk dalam total/saldo laporan (laporan menjumlah SEMUA gudang tanpa saringan gudang)."""
    q, n = Decimal(str(qty or 0)), Decimal(str(nilai or 0))
    if q == 0 and n == 0:
        return None
    qt, nt = TLP.qty(q), tg.angka_laporan(n, presisi)
    bulat = int(n.quantize(Decimal(1), rounding=ROUND_HALF_UP))
    jb = None if barang is None else int(barang)
    awal = f"{uraian} dalam perjalanan antar gudang senilai {_rp(bulat)}" if uraian else f"{jb} barang dalam perjalanan antar gudang senilai {_rp(bulat)}" if jb else f"Dalam perjalanan antar gudang: senilai {_rp(bulat)}"
    return {"qty": float(q), "qty_text": qt, "nilai": float(n), "nilai_text": nt, "jumlah_barang": jb, "nilai_bulat": bulat, "nilai_bulat_text": _rp(bulat),
            "sudah_termasuk_total": True, "teks": f"{awal} (sudah termasuk dalam {dasar})"}

"""Riwayat barang (item_activities) untuk ubahan di luar daftar lama: Dapat dijual/dibeli, Bisa diretur/dikirim, Kode, SKU, dan akun bawaan
(penjualan/pembelian/persediaan/HPP; ditulis 'kode - nama'). Aditif: hanya menghasilkan baris teks 'Label: lama → baru' untuk yang BENAR berubah."""
from uuid import UUID

BENDERA = (("for_sales", "Dapat dijual"), ("for_purchases", "Dapat dibeli"), ("is_returnable", "Bisa diretur"), ("bisa_dikirim", "Bisa dikirim"))
TEKS = (("item_code", "Kode"), ("sku", "SKU"))
AKUN = ("sales_account_id", "purchase_account_id", "inventory_account_id", "cogs_account_id")
LABEL_AKUN = {"sales_account_id": "Akun penjualan", "purchase_account_id": "Akun pembelian", "inventory_account_id": "Akun persediaan", "cogs_account_id": "Akun HPP"}
SQL_AKUN = "SELECT id, account_code, name FROM chart_of_accounts WHERE tenant_id = $1 AND id = ANY($2::uuid[])"


def _ya(v) -> str:
    return "Ya" if v else "Tidak"


def _bendera_lama(lama, kol) -> bool:
    """for_sales/for_purchases kosong (NULL) = dijual/dibeli (bawaan skema True); bendera lain kosong = tidak."""
    v = lama.get(kol)
    return True if (v is None and kol in ("for_sales", "for_purchases")) else bool(v)


def _id(v):
    try:
        return str(UUID(str(v))) if v else None
    except (ValueError, TypeError):
        return None


async def perubahan_tambahan(conn, tenant_id: str, lama, baru: dict) -> list:
    """lama = baris products sebelum ubah (Record/dict, .get); baru = isian yang dikirim. -> daftar 'Label: lama → baru'."""
    out = []
    for kol, label in BENDERA:
        if kol in baru and baru[kol] is not None:
            sebelum = _bendera_lama(lama, kol)
            if sebelum != bool(baru[kol]):
                out.append(f"{label}: {_ya(sebelum)} \u2192 {_ya(baru[kol])}")
    for kol, label in TEKS:
        if kol in baru and (lama.get(kol) or None) != (baru[kol] or None):
            out.append(f"{label}: {lama.get(kol) or '-'} → {baru[kol] or '-'}")
    ubah = [(k, _id(lama.get(k)), _id(baru.get(k))) for k in AKUN if k in baru and _id(lama.get(k)) != _id(baru.get(k))]
    if ubah:
        ids = list({i for _, a, b in ubah for i in (a, b) if i})
        nama = {str(r["id"]): f"{r['account_code']} - {r['name']}" for r in await conn.fetch(SQL_AKUN, tenant_id, ids)} if ids else {}
        for k, a, b in ubah:
            out.append(f"{LABEL_AKUN[k]}: {nama.get(a, '-') if a else '-'} → {nama.get(b, '-') if b else '-'}")
    return out

"""BUG-449 (V519, 29 Nov 2026; ikut Accurate): nomor seri di baris Faktur Pembelian yang memasukkan stok langsung (tanpa GRN).
SATU penentu pratinjau (calculate / edit/preview / post/preview) dengan aturan SAMA pintu kartu stok (serial_gerak.blok_serial).
Nomor yang DIISI selalu dinilai; barang wajib seri tanpa nomor = SERIAL_WAJIB juga saat DRAF (putusan MASTER 29 Nov: Tinjau == tulis, seperti Terima/Kirim)."""
from decimal import Decimal

from . import satuan_dasar as SD
from . import serial_gerak as SG


async def nilai(conn, tid: str, items: list) -> tuple:
    """items: [{product_id, product_name, qty|quantity, unit, serials}] -> (info per baris [{track_serial, serials, serial_text}], blocks)."""
    pids = [str(i.get("product_id")) for i in items if i.get("product_id")]
    wajib = await SG.wajib_banyak(conn, tid, pids)
    ktx = await SD.muat(conn, tid, [i.get("product_id") for i in items if i.get("product_id") and str(i.get("product_id")) in wajib]) if wajib else {}
    info, bloks = [], []
    for n, it in enumerate(items, 1):
        pid, sr = it.get("product_id"), it.get("serials")
        ts = bool(pid) and str(pid) in wajib
        info.append({"track_serial": ts, **SG.untuk_tampil(sr)})
        if not pid or (sr is None and not ts):
            continue
        qty = Decimal(str(it.get("qty") if it.get("qty") is not None else it.get("quantity") or 0))
        if ts:
            h = SD.hitung(ktx, pid, it.get("unit"), qty, "konversi")
            qty = qty * (h.get("faktor") or 1)
        nama = it.get("product_name") or it.get("description") or "Barang"
        bs = await SG.blok_serial(conn, tid, pid, nama, sr, qty)
        if bs:
            bloks.append({"code": bs[0], "message": bs[1], "status": 422, "field": f"items[{n - 1}].serials"})
    return info, bloks


async def tolak(conn, tid: str, items: list) -> None:
    """Tulis draf/posting (buat & ubah Faktur Pembelian): penentu SAMA dgn pratinjau -> galat berkode blok pertama."""
    from .galat_berkode import GalatBerkode
    _, bloks = await nilai(conn, tid, items)
    if bloks:
        b = bloks[0]
        raise GalatBerkode(b["status"], b["code"], b["message"], field=b["field"])


def tempel(items_json: list, info: list) -> None:
    for d, i in zip(items_json or [], info):
        d.update(i)

"""B6a (flag gelap kasbank_kandidat_sumber_v1): kandidat DOKUMEN SUMBER untuk Uang keluar -- BACA SAJA.

Tagihan pembelian TERBUKA (sisa > 0) per vendor dari compute_ap_outstanding (Iron Law 1/16/29: sisa = jurnal, bukan SUM wrapper),
urut jatuh tempo efektif. Uang keluar TIDAK menautkan/menjurnal ke tagihan: tiap kandidat diarahkan ke alur Bayar Tagihan
yang sudah ada lewat `aksi = "bayar_tagihan"` (putusan relay MASTER 11 Des 10:38 "B6a baca-saja"; menautkan = aturan uang/AP = tanya pemilik).
Izin = kas_bank R (middleware) DAN baca Tagihan (purchase_invoice R, diperiksa di rute) -- irisan, tak memperluas akses kasir ke data AP.
Biaya tidak ikut: Biaya dicatat lunas saat dibuat (biaya terutang = ditunda, RANCANGAN-KELAS-B #16), jadi tak punya sisa terbuka."""
from datetime import date
from decimal import Decimal
from typing import Optional

from .teks_galat import tanggal_pendek
from .teks_giro_anggaran import uang_text

FLAG = "kasbank_kandidat_sumber_v1"
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
JALUR_BACA_TAGIHAN = "/api/bills"
MAKS = 200

SQL_KANDIDAT = """SELECT o.bill_id, o.bill_number, o.vendor_id, o.vendor_name, o.bill_date, o.due_date, o.bill_total, o.paid_amount, o.outstanding
FROM compute_ap_outstanding($1) o
WHERE o.bill_id IS NOT NULL AND o.outstanding > 0 AND ($2::uuid IS NULL OR o.vendor_id = $2::uuid)
ORDER BY COALESCE(o.due_date, o.bill_date), o.bill_number
LIMIT $3"""


def _int(x) -> int:
    return int(Decimal(str(x or 0)))


def baris(r, hari_ini: date) -> dict:
    jt = r["due_date"] or r["bill_date"]
    hari = (jt - hari_ini).days if jt else None
    jt_teks = "" if jt is None else (f"{tanggal_pendek(jt)}, lewat tempo" if hari < 0 else "Hari ini" if hari == 0 else tanggal_pendek(jt))
    return {"jenis": "tagihan", "id": str(r["bill_id"]), "nomor": r["bill_number"], "vendor_id": str(r["vendor_id"]) if r["vendor_id"] else None,
            "vendor_nama": r["vendor_name"], "tanggal": r["bill_date"].isoformat() if r["bill_date"] else None,
            "tanggal_text": tanggal_pendek(r["bill_date"]) if r["bill_date"] else "",
            "jatuh_tempo": jt.isoformat() if jt else None, "jatuh_tempo_text": jt_teks, "telat": hari is not None and hari < 0,
            "total": _int(r["bill_total"]), "total_text": uang_text(_int(r["bill_total"])),
            "sisa": _int(r["outstanding"]), "sisa_text": uang_text(_int(r["outstanding"])),
            "aksi": "bayar_tagihan"}     # FE mengarahkan ke alur Bayar Tagihan yang ada (POST /api/bills/{id}/payments), bukan menjurnal dari Uang keluar


def susun(rows: list, hari_ini: date, vendor_id: Optional[str]) -> dict:
    out = [baris(r, hari_ini) for r in rows[:MAKS]]
    total = sum(x["sisa"] for x in out)
    return {"vendor_id": vendor_id, "jumlah": len(out), "terpotong": len(rows) > MAKS, "total_sisa": total, "total_sisa_text": uang_text(total),
            "kandidat": out}

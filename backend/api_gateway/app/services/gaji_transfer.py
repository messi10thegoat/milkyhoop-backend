"""Berkas transfer gaji massal (CSV/XLSX generik; flag gelap gaji_csv_transfer_v1). BACA saja. Nominal = bersih per karyawan dari baris slip
(penghasilan - potongan), pembagian transfer/tunai SAMA dengan pembayaran gaji (employees.payment_method, bawaan = ada nomor rekening)."""
from decimal import Decimal

from . import teks_galat as tg
from .ekspor_laporan_persediaan import A

FLAG = "gaji_csv_transfer_v1"
STATUS_BOLEH = ("approved", "posted")
SQL_FLAG = "SELECT EXISTS (SELECT 1 FROM tenant_features WHERE tenant_id = $1 AND feature = $2 AND enabled)"
SQL_RUN = "SELECT payroll_number, status FROM payroll_runs WHERE id = $1 AND tenant_id = $2"
SQL_KARYAWAN = ("SELECT id, name, bank_name, bank_account_number, payment_method FROM employees WHERE tenant_id = $1 AND id = ANY($2::uuid[])")
KOLOM = ["Nama karyawan", "Bank", "Nomor rekening", "Jumlah", "Keterangan"]


def aman(teks) -> str:
    """Netralkan injeksi formula spreadsheet: awalan = + - @ (juga tab/CR) diberi tanda kutip."""
    t = str(teks or "").strip()
    return "'" + t if t[:1] in ("=", "+", "-", "@", "\t", "\r") else t


def bersih_per_karyawan(baris_slip) -> dict:
    net = {}
    for r in baris_slip:
        tanda = 1 if r["component_type"] == "earning" else -1 if r["component_type"] == "deduction" else 0
        net[r["employee_id"]] = net.get(r["employee_id"], Decimal(0)) + tanda * Decimal(str(r["amount"]))
    return net


def susun(nomor_run: str, net: dict, karyawan) -> tuple:
    """(kolom, baris, bawah, tanpa_rekening[nama]). Tunai dan bersih <= 0 tidak masuk berkas."""
    baris, kurang, total = [], [], Decimal(0)
    for e in sorted(karyawan, key=lambda x: x["name"].lower()):
        n = net.get(e["id"], Decimal(0))
        rek = (e["bank_account_number"] or "").strip()
        metode = e["payment_method"] or ("transfer" if rek else "cash")
        if metode != "transfer" or n <= 0:
            continue
        if not rek:
            kurang.append(e["name"])
            continue
        total += n
        baris.append([aman(e["name"]), aman(e["bank_name"]), aman(rek), A(tg.angka_laporan(n, 2 if n % 1 else 0), n), f"Gaji {nomor_run}"])
    bawah = [[], ["Total", None, None, tg.angka_laporan(total, 2 if total % 1 else 0)], ["Jumlah penerima", len(baris)]]
    return KOLOM, baris, bawah, kurang
